#!/usr/bin/env python3
"""What one connection may cost a door, asked of all four doors.

    python3 tests/unit/test_doorway.py

Each door is started as its pod starts it, by its own main(), and asked over
a socket. A request has a deadline that a slow caller does not move, is the
only one its connection carries, and takes one of a fixed number of places;
the kubelet's question has a port of its own. Each refusal sits next to its
control: once the places are given back, a whole request is answered.
"""
import importlib.util
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WORK = tempfile.mkdtemp()
with open(os.path.join(WORK, "secret"), "w", encoding="utf-8") as f:
    f.write("a-signing-secret-for-tests-only")
os.environ.update(SIGNING_SECRET_FILE=os.path.join(WORK, "secret"), PROJECTS="kind01,kind02",
                  JOB_TEMPLATE=os.path.join(ROOT, "manifests/receiver/job.json"),
                  MCP_POLICY=os.path.join(ROOT, "manifests/cloud-mcp/policy.json"))
sys.path.insert(0, os.path.join(ROOT, "manifests"))

DEADLINE = 1  # the doors' own is longer; the tests do not wait for it
CLOSED_BY = 3  # seconds within which a door that keeps the deadline has closed
HELD = 64  # more connections than any door has places


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def connect(port):
    return socket.create_connection(("127.0.0.1", port), timeout=5)


def read_all(c):
    """What the door says until it closes the connection."""
    said = b""
    try:
        while chunk := c.recv(4096):
            said += chunk
    except ConnectionResetError:
        pass  # closed with bytes of ours unread
    return said


def close(clients):
    for c in clients:
        c.close()


class Door:
    """The tests; each door below is one TestCase of them."""
    file = path = None
    token = ""  # a header line, for the door that reads no body without one

    @classmethod
    def setUpClass(cls):
        cls.door = load(cls.__name__.lower(), cls.file)
        cls.door.audit = lambda **line: None
        cls.own_deadline = cls.door.Handler.timeout
        if cls.own_deadline:
            cls.door.Handler.timeout = DEADLINE
        cls.port, cls.health_port = free_port(), free_port()
        os.environ["PORT"] = str(cls.port)
        doorway = sys.modules.get("doorway")
        if doorway:
            doorway.HEALTH_PORT, doorway.audit = cls.health_port, lambda **line: None
        threading.Thread(target=cls.door.main, daemon=True).start()
        for _ in range(50):
            try:
                connect(cls.port).close()
                break
            except OSError:
                time.sleep(0.1)
        time.sleep(0.2)

    def head(self, length=0, token=""):
        return ("POST %s HTTP/1.1\r\nHost: x\r\n%sContent-Length: %d\r\n\r\n" % (self.path, token, length)).encode()

    def answered(self):
        """The control: a whole request, unsigned or with no token, gets the
        door's own refusal and not a closed connection."""
        c = connect(self.port)
        try:
            c.sendall(self.head())
            return b" 401 " in c.recv(4096).split(b"\r\n")[0]
        finally:
            c.close()

    def closed_after(self, clients, sent):
        """Each client sends `sent`, one byte every 0.1 seconds: never silent
        for long, and never done. The seconds until the door had closed them
        all, or None if some were still open past CLOSED_BY."""
        self.said = b""
        waiting, started = list(clients), time.monotonic()
        for c in clients:
            c.setblocking(False)
        for i in range(len(sent)):
            for c in list(waiting):
                try:
                    said = c.recv(4096)
                    self.said += said
                    if not said:
                        waiting.remove(c)
                except BlockingIOError:
                    try:
                        c.send(sent[i:i + 1])  # open, and nothing said yet
                    except OSError:
                        waiting.remove(c)
                except OSError:
                    waiting.remove(c)  # reset: closed with bytes of ours unread
            took = time.monotonic() - started
            if not waiting:
                return took
            if took > CLOSED_BY:
                return None
            time.sleep(0.1)
        return None

    def test_the_deadline_is_the_doors_own(self):
        self.assertTrue(self.own_deadline and self.own_deadline <= 30, self.own_deadline)

    def test_a_silent_connection_is_closed(self):
        c = connect(self.port)
        c.settimeout(CLOSED_BY)
        try:
            self.assertEqual(c.recv(10), b"")
        except TimeoutError:
            self.fail("a silent connection was still open after %d seconds" % CLOSED_BY)
        finally:
            c.close()

    def test_a_slow_head_is_cut_off_at_the_deadline(self):
        held = [connect(self.port) for _ in range(HELD)]
        try:
            took = self.closed_after(held, b"POST / HTTP/1.1\r\nHost: x\r\nX-Slow: " + b"a" * 400)
            self.assertIsNotNone(took, "slow callers were still connected after %d seconds" % CLOSED_BY)
        finally:
            close(held)
        time.sleep(0.2)
        self.assertTrue(self.answered())

    def test_a_slow_body_is_cut_off_at_the_deadline(self):
        c = connect(self.port)
        try:
            c.sendall(self.head(400, self.token))
            took = self.closed_after([c], b" " * 400)
            self.assertIsNotNone(took, "a slow body was still being read after %d seconds" % CLOSED_BY)
            self.assertIn(b" 408 ", self.said.split(b"\r\n")[0])
        finally:
            c.close()

    def test_a_connection_carries_one_request(self):
        # Requests sent ahead are in the door's buffer, where no deadline
        # stops them: answered one by one, they would keep the place.
        c = connect(self.port)
        try:
            c.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n" * 3)
            try:
                said = read_all(c)
            except TimeoutError:
                self.fail("the connection was still open after its first answer")
            self.assertEqual(said.count(b"HTTP/1.1 405 "), 1)
        finally:
            c.close()

    def test_connections_past_the_places_are_closed_at_once(self):
        held = [connect(self.port) for _ in range(HELD)]
        try:
            time.sleep(0.2)
            started, extra = time.monotonic(), connect(self.port)
            extra.settimeout(CLOSED_BY)
            try:
                self.assertEqual(extra.recv(10), b"")
                self.assertLess(time.monotonic() - started, DEADLINE / 2)
            except ConnectionResetError:
                self.assertLess(time.monotonic() - started, DEADLINE / 2)
            except TimeoutError:
                self.fail("with %d connections held, one more was given a place" % HELD)
            finally:
                extra.close()
        finally:
            close(held)
        time.sleep(0.2)  # the held sockets' threads notice and give their places back
        self.assertTrue(self.answered())

    def test_the_kubelet_does_not_wait_for_a_place(self):
        held = [connect(self.port) for _ in range(HELD)]
        try:
            time.sleep(0.2)
            started = time.monotonic()
            try:
                c = connect(self.health_port)
            except ConnectionRefusedError:
                self.fail("the door has no port for its health")
            try:
                c.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
                self.assertIn(b" 200 ", c.recv(4096).split(b"\r\n")[0])
                self.assertLess(time.monotonic() - started, DEADLINE / 2)
            finally:
                c.close()
        finally:
            close(held)
        time.sleep(0.2)

    def test_the_health_port_takes_nothing_but_the_question(self):
        try:
            c = connect(self.health_port)
        except ConnectionRefusedError:
            self.fail("the door has no port for its health")
        try:
            c.sendall(self.head())
            self.assertIn(b" 501 ", read_all(c).split(b"\r\n")[0])
        finally:
            c.close()


class Receiver(Door, unittest.TestCase):
    file, path = "manifests/receiver/receiver.py", "/webhook"

    def test_whoever_stands_in_front_can_ask_whether_it_is_up(self):
        # The tunnel's check and the runner's port-forward ask on the door's
        # own port: scripts/live.sh, tests/e2e/run.sh.
        c = connect(self.port)
        try:
            c.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
            said = b""
            while not said.endswith(b'{"ok": true}'):
                chunk = c.recv(4096)
                self.assertTrue(chunk, said)
                said += chunk
        finally:
            c.close()


class Notifier(Door, unittest.TestCase):
    file, path = "manifests/notifier/notifier.py", "/notify"


class CloudMCP(Door, unittest.TestCase):
    file, path = "manifests/cloud-mcp/server.py", "/mcp"


class Results(Door, unittest.TestCase):
    """The door that reads no body before it knows the caller: a spec's own
    token gets its body read, and no more time than anyone."""
    file, path = "manifests/results/results.py", "/results"
    token = "Authorization: Bearer t\r\n"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        pod = "specs-kind02-7-x2b9q"
        cls.door.identify = lambda token: (cls.door.SPEC_RUNNER, pod, "u-1")
        cls.door.read_pod = cls.door.read_job = lambda name: {}


if __name__ == "__main__":
    unittest.main(verbosity=1)

#!/usr/bin/env python3
"""What one connection may cost a door, asked of all four doors.

    python3 tests/unit/test_doorway.py

Each door is started as its pod starts it, by its own main(), and asked over
a socket. A request has a deadline that a slow caller does not move, is the
only one its connection carries, has a head of a fixed size at most, and takes
one of a fixed number of places, of which one address has a share; the
kubelet's question has a port of its own. Each refusal sits next to its
control: once the places are given back, a whole request is answered.
"""
import importlib.util
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import types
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
PATIENT = 5  # a deadline that a test holding places does not meet
HELD = 64  # more connections than any door has places
HEAD = 32 * 1024  # a head that has not ended by here is refused


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def connect(port, source="127.0.0.1"):
    return socket.create_connection(("127.0.0.1", port), timeout=5, source_address=(source, 0))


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
    share = 4  # of the places, for one address

    @classmethod
    def setUpClass(cls):
        cls.door = load(cls.__name__.lower(), cls.file)
        cls.log = []
        cls.door.audit = lambda **line: cls.log.append(line)
        cls.handler = cls.door.Handler
        cls.own = cls.handler.timeout, getattr(cls.handler, "places", None), getattr(cls.handler, "share", None)
        cls.places = cls.own[1] or HELD
        cls.handler.share = None  # every connection here comes from one address
        cls.limited = bool(cls.own[0])
        cls.port, cls.health_port = free_port(), free_port()
        os.environ["PORT"] = str(cls.port)
        doorway = sys.modules.get("doorway")
        if doorway:
            doorway.HEALTH_PORT, doorway.audit = cls.health_port, cls.door.audit
            doorway.TELL_EVERY = 0
        threading.Thread(target=cls.door.main, daemon=True).start()
        for _ in range(50):
            try:
                connect(cls.port).close()
                break
            except OSError:
                time.sleep(0.1)
        time.sleep(0.2)

    def setUp(self):
        self.deadline(DEADLINE)

    def deadline(self, seconds):
        """The door's, made shorter: a door that has none keeps having none."""
        if self.limited:
            self.handler.timeout = seconds

    def hold(self, count):
        """Connections that say nothing, each in its place by now."""
        held = [connect(self.port) for _ in range(count)]
        time.sleep(0.2)
        return held

    def turned_away(self, message):
        """One more connection is closed at once, with nothing said."""
        started, extra = time.monotonic(), connect(self.port)
        extra.settimeout(CLOSED_BY)
        try:
            self.assertEqual(extra.recv(10), b"")
        except ConnectionResetError:
            pass
        except TimeoutError:
            self.fail(message)
        finally:
            extra.close()
        self.assertLess(time.monotonic() - started, PATIENT / 2, message)

    def on_record(self, **wanted):
        """The audit line with these fields, once the door has written it."""
        for _ in range(20):
            for line in list(self.log):
                if all(line.get(k) == v for k, v in wanted.items()):
                    return line
            time.sleep(0.05)
        self.fail("no audit line with %s" % wanted)

    def head(self, length=0, token=""):
        return ("POST %s HTTP/1.1\r\nHost: x\r\n%sContent-Length: %d\r\n\r\n" % (self.path, token, length)).encode()

    def answered(self, source="127.0.0.1", more=b""):
        """The control: a whole request, unsigned or with no token, gets the
        door's own refusal and not a closed connection."""
        c = connect(self.port, source)
        try:
            c.sendall(self.head()[:-2] + more + b"\r\n")
            return b" 401 " in read_all(c).split(b"\r\n")[0]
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

    def test_the_limits_are_the_ones_written_down(self):
        self.assertEqual(self.own, (15, 16, self.share))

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

    def test_every_place_is_served_and_no_more(self):
        self.deadline(PATIENT)
        held = self.hold(self.places - 1)
        try:
            self.assertTrue(self.answered(), "with one place left, a whole request was not answered")
            time.sleep(0.2)  # its place comes back just after its connection closes
            held += self.hold(1)
            self.turned_away("with %d connections held, one more was given a place" % len(held))
            self.assertGreaterEqual(self.on_record(event="no_place")["closed"], 1)
        finally:
            close(held)
        time.sleep(0.2)  # the held sockets' threads notice and give their places back
        self.assertTrue(self.answered())

    def test_one_address_has_a_share_of_the_places(self):
        self.deadline(PATIENT)
        self.handler.share = self.own[2]
        held = self.hold(4)
        try:
            self.turned_away("one address with 4 connections was given another")
            try:
                self.assertTrue(self.answered("127.0.0.2"), "another address was not answered")
            except OSError:
                self.skipTest("this machine has one loopback address")  # macOS; Verify runs on Linux
        finally:
            self.handler.share = None
            close(held)
        time.sleep(0.2)

    def test_a_head_has_a_size(self):
        self.assertTrue(self.answered(more=b"X-A: %s\r\n" % (b"a" * 1000) * 24), "a head of 24 KiB was not taken")
        c = connect(self.port)
        c.settimeout(CLOSED_BY)
        try:
            # As much as the door reads of it, so nothing unread resets the answer.
            c.sendall((self.head()[:-2] + b"X-A: %s\r\n" % (b"a" * 1000) * 40)[:HEAD])
            try:
                said = read_all(c)
            except TimeoutError:
                self.fail("a head of 32 KiB that had not ended was still being read")
            self.assertIn(b" 431 ", said.split(b"\r\n")[0])
        finally:
            c.close()

    def test_a_failure_of_the_doors_own_is_on_record_as_one(self):
        def broken(handler):
            raise KeyError("a mistake in the door")
        self.handler.do_PUT = broken
        c = connect(self.port)
        try:
            c.sendall(b"PUT / HTTP/1.1\r\nHost: x\r\n\r\n")
            read_all(c)
            line = self.on_record(event="door_error", error="KeyError")
            self.assertRegex(line["where"], r"^test_doorway\.py:\d+ broken$")
        finally:
            del self.handler.do_PUT
            c.close()

    def test_the_kubelet_does_not_wait_for_a_place(self):
        self.deadline(PATIENT)
        held = self.hold(HELD)
        try:
            started = time.monotonic()
            try:
                c = connect(self.health_port)
            except ConnectionRefusedError:
                self.fail("the door has no port for its health")
            try:
                c.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
                self.assertIn(b" 200 ", c.recv(4096).split(b"\r\n")[0])
                self.assertLess(time.monotonic() - started, PATIENT / 2)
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
    share = None

    def test_one_address_has_a_share_of_the_places(self):
        """Not here: every delivery comes from the address of whatever stands
        in front, so that address has all the places."""
        self.assertIsNone(self.own[2])

    def api(self, url, token=True):
        """Where the door asks for its Jobs, and whether it has a token to
        ask with."""
        account = tempfile.mkdtemp(dir=WORK)
        if token:
            with open(os.path.join(account, "token"), "w", encoding="utf-8") as f:
                f.write("not-a-token")
        self.door.SA_DIR, self.door.API = account, url
        self.door.ssl = types.SimpleNamespace(create_default_context=lambda cafile: None)

    def deliver(self, timestamp, run=7):
        raw = json.dumps({"runNumber": run, "runUrl": "https://cloud.cypress.io/projects/kind01/runs/%d" % run,
                          "projectId": "kind01", "status": "failed"}).encode()
        signed = self.door.sign(b"a-signing-secret-for-tests-only", timestamp, raw)
        c = connect(self.port)
        try:
            c.sendall(("POST /webhook HTTP/1.1\r\nHost: x\r\nX-Cypress-Timestamp: %s\r\nX-Cypress-Signature: %s\r\n"
                       "Content-Length: %d\r\n\r\n" % (timestamp, signed, len(raw))).encode() + raw)
            return read_all(c).split(b"\r\n")[0]
        finally:
            c.close()

    def test_a_run_the_api_server_gave_no_answer_about_can_be_delivered_again(self):
        # A token to ask with, and nothing listening where it asks.
        self.api("https://127.0.0.1:%d" % free_port())
        now = int(time.time())
        self.assertIn(b" 503 ", self.deliver(str(now)))
        self.assertIn(b" 503 ", self.deliver(str(now + 1)))
        self.on_record(decision="start_failed", run=7)

    def test_a_run_the_door_had_no_token_to_ask_for_can_be_delivered_again(self):
        self.api("https://127.0.0.1:%d" % free_port(), token=False)
        now = int(time.time())
        self.assertIn(b" 503 ", self.deliver(str(now), run=8))
        self.assertIn(b" 503 ", self.deliver(str(now + 1), run=8))
        self.on_record(decision="start_failed", run=8, reason="the API server was not asked, the door could not read "
                       "its own token or the server's CA: FileNotFoundError")

    def test_the_log_tells_no_answer_from_a_refusal(self):
        now = str(int(time.time()))
        self.api("https://127.0.0.1:%d" % free_port())
        self.assertIn(b" 503 ", self.deliver(now, run=9))
        self.on_record(decision="start_failed", run=9, reason="no answer from the API server: URLError")

        # The control: an API server that does answer is quoted.
        doorway = sys.modules["doorway"]

        class APIServer(doorway.Handler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send(403, {"message": "not yours to create"})

        server = doorway.Server(("127.0.0.1", 0), APIServer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.api("http://127.0.0.1:%d" % server.server_address[1])
        self.assertIn(b" 503 ", self.deliver(now, run=10))
        server.shutdown()
        server.server_close()
        self.on_record(decision="start_failed", run=10, reason="API server answered 403: not yours to create")

    def test_a_caller_that_drops_its_connection_is_on_record_as_that(self):
        c = connect(self.port)
        c.sendall(self.head(400))
        time.sleep(0.1)
        c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # closed with a reset
        c.close()
        self.on_record(event="connection_error", error="ConnectionResetError")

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

    def test_its_reads_fit_one_address_at_the_cloud_mcp_door(self):
        """Every agent's message is checked against Cypress from this one
        address, so many at once must not be turned away there."""
        doorway = sys.modules["doorway"]

        class CloudMCPDoor(doorway.Handler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                time.sleep(0.1)
                self.send(200, {"result": {"content": [{"text": "{}"}]}})

        door = doorway.Server(("127.0.0.1", 0), CloudMCPDoor)
        threading.Thread(target=door.serve_forever, daemon=True).start()
        with open(os.path.join(WORK, "token"), "w", encoding="utf-8") as f:
            f.write("not-a-token")
        self.door.CLOUD_MCP_TOKEN = os.path.join(WORK, "token")
        self.door.CLOUD_MCP_URL = "http://127.0.0.1:%d/mcp" % door.server_address[1]
        got = []

        def read(number):
            try:
                got.append(self.door.run_facts(("kind01", number)))
            except OSError as e:
                got.append(type(e).__name__)
        readers = [threading.Thread(target=read, args=(n,)) for n in range(self.places)]
        for r in readers:
            r.start()
        for r in readers:
            r.join()
        door.shutdown()
        door.server_close()
        self.assertEqual(got, [{}] * self.places)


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

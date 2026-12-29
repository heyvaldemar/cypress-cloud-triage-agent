"""How every door here takes a request, before the door decides anything.

The receiver, the results door, the Cloud MCP door and the notifier are each a
small HTTP server that a stranger, a spec or a fooled agent can connect to. A
connection costs its caller nothing, so what one may cost a door is fixed here,
once for all four:

  - a request has fifteen seconds from the moment it connects to be read
    whole, however its bytes are spread;
  - its head ends within 32 KiB; how long a body may be is each door's own;
  - it is the only one its connection carries;
  - a door serves sixteen connections at a time and closes the rest at once;
    one address has four of the places, so a pod cannot keep the others out;
  - the kubelet asks for the door's health on a port of its own, which no
    network policy opens and which takes none of the places.

Standard library only. The kustomization puts this file beside each door's own.
"""
import collections
import io
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEALTH_PORT = 8081
REQUEST_DEADLINE = 15
ANSWER_TIMEOUT = 10
MAX_HEAD = 32 * 1024
TELL_EVERY = 10  # seconds between two lines about callers turned away


def audit(**line):
    line["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(json.dumps(line, sort_keys=True), flush=True)


class HeadTooLarge(Exception):
    """A request whose head had not ended within MAX_HEAD."""


class RequestReader(io.RawIOBase):
    """A connection's bytes, until `seconds` after it was made. A socket's own
    timeout is the longest silence between two bytes, so a caller that sends
    one byte every fourteen seconds would never meet it. Here each read waits
    for what is left of the request's time, and past it there is none.

    Python's own limits let a head grow to a hundred lines of 64 KiB, parsed
    before a door has seen who is calling. Here it has MAX_HEAD bytes, until
    the handler says that it was read (`head` is then None)."""

    def __init__(self, raw, connection, seconds):
        self.raw, self.connection = raw, connection
        self.until = time.monotonic() + seconds
        self.head = MAX_HEAD

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.head is not None and self.head <= 0:
            raise HeadTooLarge
        left = self.until - time.monotonic()
        if left <= 0:
            raise TimeoutError("the request was not read in time")
        self.connection.settimeout(left)
        read = self.raw.readinto(buffer)
        if self.head is not None:
            self.head -= read or 0
        return read

    def close(self):
        self.raw.close()
        super().close()


class Answers(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    sys_version = ""
    timeout = ANSWER_TIMEOUT

    def log_message(self, *_):
        pass  # the audit line is the log

    def send(self, status, body=None, extra=None):
        data = b"" if body is None else json.dumps(body).encode()
        self.connection.settimeout(ANSWER_TIMEOUT)  # not what the reading left over
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        # One request a connection: with more of them already sent, a caller
        # that reads its answers slowly would keep its place past the deadline.
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)


class Handler(Answers):
    """What a door's own handler starts from."""
    timeout = REQUEST_DEADLINE  # for the whole request, from the connection on
    places = 16
    share = 4  # of the places, for one address; None where every caller arrives from the same one

    def setup(self):
        super().setup()
        self.rfile = io.BufferedReader(RequestReader(self.rfile.detach(), self.connection, self.timeout))

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except HeadTooLarge:
            self.requestline = self.request_version = self.command = ""  # not parsed, or not to the end
            audit(decision="head_too_large", status=431)
            self.send(431, {"error": "the request's head is larger than %d bytes" % MAX_HEAD})

    def parse_request(self):
        parsed = super().parse_request()
        self.rfile.raw.head = None  # read: what follows is the body, which the door limits
        return parsed


class Health(Answers):
    """The kubelet's question, on HEALTH_PORT."""

    def do_GET(self):
        if self.path == "/healthz":
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})


class AuditedServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """One audit line, as for every decision, and no message of the
        error's own: it can quote what a caller sent, or an address the door
        holds."""
        error = sys.exc_info()[1]
        name = type(error).__name__
        if isinstance(error, (ConnectionError, TimeoutError)):
            return audit(event="connection_error", error=name)  # the caller's: gone, or not reading its answer
        last = traceback.extract_tb(error.__traceback__)[-1]
        under = error.__cause__ or error.__context__
        audit(event="door_error", error=name, under=type(under).__name__ if under else None,
              where="%s:%d %s" % (os.path.basename(last.filename), last.lineno, last.name))


class Server(AuditedServer):
    """A thread per connection, for as many as the door has places: one more
    is closed at once rather than queued."""
    # Python's own is 5: a burst past it waits in the kernel, where a caller
    # sees neither an answer nor a close.
    request_queue_size = 128

    def __init__(self, address, handler):
        self.lock, self.held = threading.Lock(), collections.Counter()
        self.closed, self.told = 0, None
        super().__init__(address, handler)

    def take(self, caller):
        door = self.RequestHandlerClass
        with self.lock:
            if self.held.total() >= door.places or (door.share and self.held[caller] >= door.share):
                return False
            self.held[caller] += 1
            return True

    def give_back(self, caller):
        with self.lock:
            self.held[caller] -= 1
            if not self.held[caller]:
                del self.held[caller]

    def turn_away(self, request):
        """Closed with nothing said, and on record, though not one line each:
        the callers would then write the door's log."""
        self.shutdown_request(request)
        self.closed += 1
        now = time.monotonic()
        if self.told is None or now - self.told >= TELL_EVERY:
            audit(event="no_place", closed=self.closed)
            self.closed, self.told = 0, now

    def process_request(self, request, client_address):
        if not self.take(client_address[0]):
            return self.turn_away(request)
        try:
            super().process_request(request, client_address)
        except Exception:
            self.give_back(client_address[0])
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.give_back(client_address[0])


class HealthServer(AuditedServer):
    """The kubelet's own way in: it never competes with a caller for a place,
    so one that holds them all cannot get the door restarted."""


def serve(handler, port, **listening):
    """A door on its port and its health on HEALTH_PORT, until the pod ends."""
    door = Server(("0.0.0.0", port), handler)
    health = HealthServer(("0.0.0.0", HEALTH_PORT), Health)
    threading.Thread(target=health.serve_forever, daemon=True).start()
    audit(event="listening", port=port, **listening)
    door.serve_forever()

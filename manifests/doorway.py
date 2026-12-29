"""How every door here takes a request, before the door decides anything.

The receiver, the results door, the Cloud MCP door and the notifier are each a
small HTTP server that a stranger, a spec or a fooled agent can connect to. A
connection costs its caller nothing, so what one may cost a door is fixed here,
once for all four:

  - a request has fifteen seconds from the moment it connects to be read
    whole, however its bytes are spread;
  - it is the only one its connection carries;
  - a door serves `places` connections at a time and closes the rest at once;
  - the kubelet asks for the door's health on a port of its own, which no
    network policy opens and which takes none of the places.

Standard library only. The kustomization puts this file beside each door's own.
"""
import io
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEALTH_PORT = 8081
REQUEST_DEADLINE = 15
ANSWER_TIMEOUT = 10


def audit(**line):
    line["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(json.dumps(line, sort_keys=True), flush=True)


class RequestReader(io.RawIOBase):
    """A connection's bytes, until `seconds` after it was made. A socket's own
    timeout is the longest silence between two bytes, so a caller that sends
    one byte every fourteen seconds would never meet it. Here each read waits
    for what is left of the request's time, and past it there is none."""

    def __init__(self, raw, connection, seconds):
        self.raw, self.connection = raw, connection
        self.until = time.monotonic() + seconds

    def readable(self):
        return True

    def readinto(self, buffer):
        left = self.until - time.monotonic()
        if left <= 0:
            raise TimeoutError("the request was not read in time")
        self.connection.settimeout(left)
        return self.raw.readinto(buffer)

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

    def setup(self):
        super().setup()
        self.rfile = io.BufferedReader(RequestReader(self.rfile.detach(), self.connection, self.timeout))


class Health(Answers):
    """The kubelet's question, on HEALTH_PORT."""

    def do_GET(self):
        if self.path == "/healthz":
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})


class AuditedServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # One audit line, as for every decision, not a traceback: usually a
        # caller that dropped its connection.
        audit(event="connection_error", error=type(sys.exc_info()[1]).__name__)


class Server(AuditedServer):
    """A thread per connection, for as many as the door has places: one more
    is closed at once rather than queued."""
    # Python's own is 5: a burst past it waits in the kernel, where a caller
    # sees neither an answer nor a close.
    request_queue_size = 128

    def __init__(self, address, handler):
        self.slots = threading.BoundedSemaphore(handler.places)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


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

"""The results door: where a spec Job in the cluster hands in its run (ADR 7).

A spec is code anyone with a pull request writes, so the Job that runs it
holds no signing secret. When Cypress finishes, the spec Job's after:run
handler (cypress.config.js) posts the results here, with a Kubernetes token
bound to this door's audience. This door holds the secret and decides, the
first failure answering the request:

  1. who: the token is genuine for this door's audience (the API server's
     TokenReview), its ServiceAccount is spec-runner in the specs namespace,
     and the pod it is bound to is named for a run: specs-<project>-<run>-…;
     the body of a caller that is not is never read;
  2. which run: the run is read from the pod, never from the body. The pod
     and its Job are fetched from the API server: the pod must be the one
     the token names (its UID), and its controller the Job
     specs-<project>-<run> by that Job's UID, so a spec can report its own
     run and no other. The pod's specs volume names the image, by digest,
     that held the code which ran: that is written to this door's log, the
     cluster's own record of which bytes produced the failure;
  3. a project this door serves, and once per run: the run is kept as a
     ConfigMap of its own, created and never updated, so a second report of
     a run is refused even after this door restarts;
  4. the body: Cypress's after:run results, each test with a title, a state
     and an error, and totals that are the counts of those tests. The
     failure messages are passed on as written: they are the spec's to
     write, and the triage side already treats them as untrusted input.

Then it does what the end of the CI job does in layer 1: it turns the
results into the run Cypress Cloud would hold and the run.completed body it
would send (run_record below; scripts/results-to-run.py is the same code for
the runner), keeps the run where the Cloud MCP stand-in reads it (on kind,
where there is no Cypress Cloud: the ConfigMap run-<project>-<run> in
cloud-mcp), signs the body as Cypress Cloud signs, and sends it to the
receiver, which decides as it decides for any delivery. A run kept and not
delivered is answered 502 and not sent again: its ConfigMap stands.

A spec can open connections to this door, so a request has fifteen seconds
from the moment it connects to be read whole, however its bytes are spread,
and is the only one its connection carries; the door serves sixteen
connections at a time and closes the rest at once.
The kubelet asks for its health on a port of its own, which no spec reaches
(network-policies.yaml) and which takes none of the sixteen places.

Every decision is one JSON line on stdout. Standard library only, on a
pinned python:3.13-alpine.
"""
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRET_FILE = os.environ.get("SIGNING_SECRET_FILE", "/var/run/secrets/webhook/secret")
PROJECTS = [p for p in os.environ.get("PROJECTS", "").split(",") if p]
AUDIENCE = os.environ.get("RESULTS_AUDIENCE", "results.triage.heyvaldemar.com")
SPECS_NAMESPACE = os.environ.get("SPECS_NAMESPACE", "specs")
SPEC_RUNNER = "system:serviceaccount:%s:spec-runner" % SPECS_NAMESPACE
RECEIVER_URL = os.environ.get("RECEIVER_URL", "http://receiver.triage.svc.cluster.local:8080/webhook")
RUNS_NAMESPACE = os.environ.get("RUNS_NAMESPACE", "cloud-mcp")
API = "https://kubernetes.default.svc"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
HEALTH_PORT = 8081
TIMEOUT = 10
REQUEST_DEADLINE = 15
MAX_CONNECTIONS = 16
MAX_BODY = 256 * 1024
FAILURES = (urllib.error.URLError, OSError, ValueError, http.client.HTTPException)
MAX_TESTS = 500
PROJECT_ID = re.compile(r"[a-z0-9]{6}")
# The pod a spec Job makes: specs-<project>-<run>-<five characters>.
SPEC_POD = re.compile(r"specs-([a-z0-9]{6})-([1-9][0-9]{0,8})-[a-z0-9]{5}")
STATES = {"passed", "failed", "pending", "skipped"}
STATUSES = {"passed", "failed", "errored", "timedOut", "cancelled"}


# --- the run, as Cypress Cloud would hold it and send it -----------------------

def run_record(results, project_id, run_number, ci=None):
    """(run, body) for after:run `results`: the run as the Cloud MCP stand-in
    serves it, and the run.completed webhook body, version 1, with the fields
    docs.cypress.io lists for it. `ci` is the CI job's environment, or None
    in the cluster, where no CI job ran the specs."""
    ci = ci or {}
    if not PROJECT_ID.fullmatch(project_id):
        raise ValueError("a Cypress project ID is six lowercase letters and digits: %r" % project_id)
    run_number = int(run_number)
    tests = []
    for run in results.get("runs", []):
        spec = run["spec"]["relative"]
        for t in run.get("tests", []):
            tests.append({
                "spec": spec,
                "title": " > ".join(t["title"]),
                "state": t["state"],
                "attempts": len(t.get("attempts") or []),
                "durationMs": t.get("duration"),
                # The first line of the error, and the rest as a stack, the
                # way Cloud separates them.
                "error": (t.get("displayError") or "").split("\n    at ")[0] or None,
            })
    failed = results.get("totalFailed") or 0
    status = "failed" if failed else "passed"
    assert status in STATUSES
    run_url = "https://cloud.cypress.io/projects/%s/runs/%d" % (project_id, run_number)
    summary = {
        "projectId": project_id,
        "runNumber": run_number,
        "runUrl": run_url,
        "status": status,
        "createdAt": results.get("startedTestsAt"),
        "completedAt": results.get("endedTestsAt"),
        "totalDuration": results.get("totalDuration"),
        "totalTests": results.get("totalTests"),
        "totalPassed": results.get("totalPassed"),
        "totalFailed": failed,
        "totalPending": results.get("totalPending"),
        "totalSkipped": results.get("totalSkipped"),
        "totalSpecs": len(results.get("runs", [])),
        "cypressVersion": results.get("cypressVersion"),
    }
    body = {
        "runNumber": run_number,
        "runUrl": run_url,
        "projectId": project_id,
        "projectName": "cypress-cloud-triage-agent",
        "status": status,
        "statusReason": "Run %s" % status,
        "createdAt": summary["createdAt"],
        "completedAt": summary["completedAt"],
        "totalDuration": summary["totalDuration"],
        "totalTests": summary["totalTests"],
        "totalPassed": summary["totalPassed"],
        "totalFailed": failed,
        "totalPending": summary["totalPending"],
        "totalSkipped": summary["totalSkipped"],
        "flakyTestCount": 0,
        "totalSpecs": summary["totalSpecs"],
        "commitSha": ci.get("GITHUB_SHA"),
        "commitBranch": ci.get("GITHUB_REF_NAME"),
        "commitMessage": None,
        "commitAuthorName": None,
        "commitAuthorEmail": None,
        "commitUrl": None,
        "ciProvider": "githubActions" if ci.get("GITHUB_ACTIONS") else None,
        "ciBuildId": ci.get("GITHUB_RUN_ID"),
        "ciUrl": None,
        "ciPullRequestId": None,
        "ciPullRequestUrl": None,
        "tags": [],
        "groups": [],
    }
    return {"summary": summary, "tests": tests}, body


def signed_delivery(secret, raw, clock=time.time):
    """The headers Cypress Cloud sends with a run.completed body: HMAC-SHA256
    of "<timestamp>.<body>" under the webhook's signing secret."""
    timestamp = str(int(clock()))
    event_id = str(uuid.uuid4())
    return {
        "Content-Type": "application/json",
        "X-Cypress-Event": "run.completed",
        "X-Cypress-Event-Id": event_id,
        "X-Cypress-Event-Version": "1",
        "X-Cypress-Request-Id": str(uuid.uuid4()),
        "X-Cypress-Timestamp": timestamp,
        "X-Cypress-Idempotency-Key": event_id,
        "X-Cypress-Signature": "sha256=" + hmac.new(secret, timestamp.encode() + b"." + raw,
                                                    hashlib.sha256).hexdigest(),
    }


# --- the decisions ----------------------------------------------------------------

class Verdict:
    def __init__(self, status, decision, reason, run=None, specs=None, record=None, body=None):
        self.status, self.decision, self.reason = status, decision, reason
        self.run, self.specs, self.record, self.body = run, specs, record, body


def controller_uid(pod, job):
    """The UID the pod names for its controller, if that is the Job `job`."""
    for o in (pod.get("metadata") or {}).get("ownerReferences") or []:
        if o.get("kind") == "Job" and o.get("name") == job and o.get("controller") is True:
            return o.get("uid")
    return None


def specs_image(pod):
    for v in (pod.get("spec") or {}).get("volumes") or []:
        if v.get("name") == "specs" and isinstance(v.get("image"), dict):
            return v["image"].get("reference")
    return None


def bad_results(results):
    """None if `results` reads as Cypress's after:run results, else why not."""
    if not isinstance(results, dict):
        return "the results are not a JSON object"
    runs = results.get("runs")
    if not isinstance(runs, list):
        return "runs is not a list"
    counts = {s: 0 for s in STATES}
    n = 0
    for run in runs:
        if not isinstance(run, dict) or not isinstance(run.get("spec"), dict) \
                or not isinstance(run["spec"].get("relative"), str) or not isinstance(run.get("tests"), list):
            return "a run has no spec path or no tests"
        for t in run["tests"]:
            n += 1
            if n > MAX_TESTS:
                return "more than %d tests" % MAX_TESTS
            if not isinstance(t, dict) or not isinstance(t.get("title"), list) \
                    or not all(isinstance(x, str) for x in t["title"]):
                return "a test has no title"
            if t.get("state") not in STATES:
                return "a test's state is not one Cypress reports"
            if t.get("displayError") is not None and not isinstance(t["displayError"], str):
                return "a test's error is not text"
            if t.get("attempts") is not None and not isinstance(t["attempts"], list):
                return "a test's attempts are not a list"
            if t.get("duration") is not None and type(t["duration"]) is not int:
                return "a test's duration is not a number"
            counts[t["state"]] += 1
    totals = {"totalTests": n, "totalPassed": counts["passed"], "totalFailed": counts["failed"],
              "totalPending": counts["pending"], "totalSkipped": counts["skipped"]}
    for k, want in totals.items():
        if results.get(k) != want or type(results.get(k)) is not int:
            return "%s is not the count of the tests reported (%d)" % (k, want)
    for k in ("startedTestsAt", "endedTestsAt", "cypressVersion"):
        if results.get(k) is not None and not isinstance(results[k], str):
            return "%s is not text" % k
    if results.get("totalDuration") is not None and type(results["totalDuration"]) is not int:
        return "totalDuration is not a number"
    return None


class Door:
    def __init__(self, projects, namespace=SPECS_NAMESPACE):
        if not projects or not all(PROJECT_ID.fullmatch(p) for p in projects):
            raise ValueError("PROJECTS must name at least one six-character Cypress project ID")
        self.projects, self.namespace = set(projects), namespace
        self.runner = "system:serviceaccount:%s:spec-runner" % namespace
        self.reported = set()
        self.lock = threading.Lock()

    def caller(self, who, pod_name):
        """The run the caller's token names, or the Verdict refusing it. Read
        before the body: a caller refused here is not read further."""
        if who != self.runner:
            return Verdict(403, "not_a_spec_run", "only %s reports a run" % self.runner)
        m = SPEC_POD.fullmatch(pod_name or "")
        if not m:
            return Verdict(403, "not_a_spec_run", "the token's pod is not one a spec Job makes")
        return (m.group(1), int(m.group(2)))

    def check(self, who, pod_name, pod_uid, pod, job_obj, raw):
        """`who`, `pod_name` and `pod_uid` are what TokenReview said of the
        caller's token; `pod` is that pod and `job_obj` the Job its name says,
        as the API server has them, or None."""
        if who != self.runner:
            return Verdict(403, "not_a_spec_run", "only %s reports a run" % self.runner)
        m = SPEC_POD.fullmatch(pod_name or "")
        if not m:
            return Verdict(403, "not_a_spec_run", "the token's pod is not one a spec Job makes")
        run = (m.group(1), int(m.group(2)))
        job = "specs-%s-%d" % run
        meta = (pod or {}).get("metadata") or {}
        if not pod or meta.get("name") != pod_name or meta.get("namespace") != self.namespace \
                or not pod_uid or meta.get("uid") != pod_uid:
            return Verdict(403, "not_a_spec_run", "the token's pod is not the pod the API server has", run=run)
        owner = controller_uid(pod, job)
        jmeta = (job_obj or {}).get("metadata") or {}
        if not owner or jmeta.get("name") != job or jmeta.get("namespace") != self.namespace \
                or jmeta.get("uid") != owner:
            return Verdict(403, "not_a_spec_run", "the pod is not the Job %s's" % job, run=run)
        specs = specs_image(pod)
        if run[0] not in self.projects:
            return Verdict(403, "unknown_project", "this door does not report that project", run=run, specs=specs)
        try:
            results = json.loads(raw)
        except ValueError:
            return Verdict(400, "bad_body", "the body is not JSON", run=run, specs=specs)
        why = bad_results(results)
        if why:
            return Verdict(400, "bad_body", why, run=run, specs=specs)
        with self.lock:
            if run in self.reported:
                return Verdict(409, "duplicate", "this run was already reported", run=run, specs=specs)
            self.reported.add(run)
        record, body = run_record(results, run[0], run[1])
        return Verdict(202, "report", "the run is reported", run=run, specs=specs, record=record, body=body)

    def forget(self, run):
        """A report that could not be kept or sent: let the spec try again."""
        with self.lock:
            self.reported.discard(run)


# --- the API server ---------------------------------------------------------------

def api(method, path, body=None, content_type="application/json"):
    """(status, JSON answer) of one call with this door's own token."""
    with open(os.path.join(SA_DIR, "token"), encoding="utf-8") as f:
        own = f.read().strip()
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Content-Type": content_type, "Authorization": "Bearer " + own})
    ctx = ssl.create_default_context(cafile=os.path.join(SA_DIR, "ca.crt"))
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        with e:
            try:
                return e.code, json.load(e)
            except ValueError:
                return e.code, {}


def identify(token):
    """(ServiceAccount, pod name, pod UID) for a token the API server accepts
    for this door's audience, else None."""
    status, review = api("POST", "/apis/authentication.k8s.io/v1/tokenreviews",
                         {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview",
                          "spec": {"token": token, "audiences": [AUDIENCE]}})
    s = review.get("status", {}) if status == 201 or status == 200 else {}
    if not s.get("authenticated") or AUDIENCE not in s.get("audiences", []):
        return None
    user = s.get("user", {})
    extra = user.get("extra") or {}
    return (user.get("username", ""), (extra.get("authentication.kubernetes.io/pod-name") or [""])[0],
            (extra.get("authentication.kubernetes.io/pod-uid") or [""])[0])


def read(path, what):
    status, obj = api("GET", path)
    if status == 404:
        return None
    if status != 200:
        raise OSError("the API server answered %d for the %s" % (status, what))
    return obj


def read_pod(name):
    return read("/api/v1/namespaces/%s/pods/%s" % (SPECS_NAMESPACE, urllib.parse.quote(name, safe="")), "pod")


def read_job(name):
    return read("/apis/batch/v1/namespaces/%s/jobs/%s" % (SPECS_NAMESPACE, urllib.parse.quote(name, safe="")), "Job")


def kept_name(run):
    return "run-%s-%d" % run


def keep(run, record, specs):
    """Keep the run where the Cloud MCP stand-in reads it: a ConfigMap of its
    own, run-<project>-<run>, which this door may create and not change. The
    API server's answer: 201 kept, 409 kept before (by this door, before a
    restart), anything else not kept."""
    status, _ = api("POST", "/api/v1/namespaces/%s/configmaps" % RUNS_NAMESPACE, {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": kept_name(run), "labels": {"app.kubernetes.io/name": "kept-run",
                                                        "triage.heyvaldemar.com/project": run[0]},
                     "annotations": {"triage.heyvaldemar.com/specs": specs or ""}},
        "data": {"run.json": json.dumps(record, indent=2, ensure_ascii=False)}})
    return status


def send(secret, body):
    """The receiver's (status, answer) for the signed run.completed body."""
    raw = json.dumps(body, separators=(",", ":")).encode()
    req = urllib.request.Request(RECEIVER_URL, data=raw, method="POST", headers=signed_delivery(secret, raw))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never a proxy from the environment
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            return r.status, r.read(2048).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read(2048).decode("utf-8", "replace")


DOOR = None
SECRET = None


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
    server_version = "triage-results"
    sys_version = ""
    timeout = TIMEOUT

    def log_message(self, *_):
        pass  # the audit line is the log

    def send(self, status, body):
        data = json.dumps(body).encode()
        self.connection.settimeout(TIMEOUT)  # not what the reading left over
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        # One request a connection: with more of them already sent, a caller
        # that reads its answers slowly would keep its place past the deadline.
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)


class Health(Answers):
    """The kubelet's question, on HEALTH_PORT."""

    def do_GET(self):
        if self.path == "/healthz":
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})


class Handler(Answers):
    timeout = REQUEST_DEADLINE  # for the whole request, from the connection on

    def setup(self):
        super().setup()
        self.rfile = io.BufferedReader(RequestReader(self.rfile.detach(), self.connection, self.timeout))

    def do_GET(self):
        self.send(405, {"error": "POST only"})

    def answer(self, status, decision, reason, **line):
        audit(decision=decision, status=status, reason=reason, **line)
        return self.send(status, {"decision": decision, "reason": reason})

    def refuse(self, status, decision, reason, **line):
        """Answer without reading the body, and close the connection, so the
        unread body is never parsed as a next request."""
        self.close_connection = True
        return self.answer(status, decision, reason, **line)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            return self.refuse(413, "too_large", "the body is larger than %d bytes" % MAX_BODY)
        if self.path != "/results":
            self.close_connection = True
            return self.send(404, {"error": "not found"})
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return self.refuse(401, "unauthenticated", "no bearer token")
        try:
            identity = identify(auth[len("Bearer "):].strip())
        except FAILURES as e:
            return self.refuse(503, "unavailable", "identity check unavailable: %s" % type(e).__name__)
        if identity is None:
            return self.refuse(401, "unauthenticated", "token not accepted for this audience")
        who, pod_name, pod_uid = identity
        named = DOOR.caller(who, pod_name)
        if isinstance(named, Verdict):
            return self.refuse(named.status, named.decision, named.reason, identity=who, pod=pod_name)
        try:
            pod = read_pod(pod_name)
            job = read_job("specs-%s-%d" % named)
        except FAILURES as e:
            return self.refuse(503, "unavailable", "the pod or its Job could not be read: %s" % type(e).__name__,
                               identity=who, pod=pod_name)
        try:
            raw = self.rfile.read(length) if length else b""
        except TimeoutError:
            return self.refuse(408, "too_slow", "the request was not read within its time", identity=who, pod=pod_name)
        except OSError:
            self.close_connection = True
            return
        v = DOOR.check(who, pod_name, pod_uid, pod, job, raw)
        line = {"identity": who, "pod": pod_name}
        if v.run:
            line.update(project=v.run[0], run=v.run[1], job="specs-%s-%d" % v.run)
        if v.specs:
            line["specs"] = v.specs
        if v.decision != "report":
            return self.answer(v.status, v.decision, v.reason, **line)
        line.update(tests=v.record["summary"]["totalTests"], failed=v.record["summary"]["totalFailed"])
        try:
            kept = keep(v.run, v.record, v.specs)
        except FAILURES as e:
            kept = type(e).__name__
        if kept == 409:
            return self.answer(409, "duplicate", "this run was already reported", **line)
        if kept != 201:
            DOOR.forget(v.run)
            return self.answer(503, "unavailable", "the run could not be kept: %s" % kept, **line)
        line["kept"] = "%s/%s" % (RUNS_NAMESPACE, kept_name(v.run))
        try:
            status, answer = send(SECRET, v.body)
        except FAILURES as e:
            status, answer = 0, type(e).__name__
        line["receiver"] = status
        if not 200 <= status < 300:
            # Kept and not delivered: not sent again, since its ConfigMap stands.
            return self.answer(502, "not_delivered", "the receiver answered %s" % (status or answer), **line)
        return self.answer(202, "reported", "kept and delivered, signed", **line)


class AuditedServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # One audit line, as for every decision, not a traceback: usually a
        # caller that dropped its connection.
        audit(event="connection_error", error=type(sys.exc_info()[1]).__name__)


class Server(AuditedServer):
    """A thread per connection, MAX_CONNECTIONS at most: one more is closed
    at once rather than queued."""
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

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
    """The kubelet's own way in: it never competes with the specs for a place,
    so a spec that holds every one cannot get this door restarted."""


def main():
    global DOOR, SECRET
    with open(SECRET_FILE, "rb") as f:
        SECRET = f.read().strip()
    if len(SECRET) < 16:
        raise ValueError("the signing secret is shorter than 16 bytes")
    DOOR = Door(PROJECTS)
    port = int(os.environ.get("PORT", "8080"))
    httpd = Server(("0.0.0.0", port), Handler)
    health = HealthServer(("0.0.0.0", HEALTH_PORT), Health)
    threading.Thread(target=health.serve_forever, daemon=True).start()
    audit(event="listening", port=port, projects=sorted(DOOR.projects), runner=DOOR.runner, audience=AUDIENCE)
    httpd.serve_forever()


if __name__ == "__main__":
    sys.exit(main())

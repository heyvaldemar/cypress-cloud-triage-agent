"""The results door: where a spec Job in the cluster hands in its run (ADR 7).

A spec is code anyone with a pull request writes, so the Job that runs it
holds no signing secret. When Cypress finishes, the spec Job's after:run
handler (cypress.config.js) posts the results here, with a Kubernetes token
bound to this door's audience. This door holds the secret and decides, the
first failure answering the request:

  1. who: the token is genuine for this door's audience (the API server's
     TokenReview), its ServiceAccount is spec-runner in the specs namespace,
     and the pod it is bound to is named for a run: specs-<project>-<run>-…;
  2. which run: the run is read from the pod, never from the body. The pod
     is fetched from the API server and must be the one the token names (its
     UID), owned by the Job specs-<project>-<run>, so a spec can report its
     own run and no other. The pod's specs volume names the image, by
     digest, that held the code which ran: that is written to this door's
     log, the cluster's own record of which bytes produced the failure;
  3. a project this door serves, and once per run: a second report for a
     run is refused;
  4. the body: Cypress's after:run results, each test with a title, a state
     and an error, and totals that are the counts of those tests. The
     failure messages are passed on as written: they are the spec's to
     write, and the triage side already treats them as untrusted input.

Then it does what the end of the CI job does in layer 1: it turns the
results into the run Cypress Cloud would hold and the run.completed body it
would send (run_record below; scripts/results-to-run.py is the same code for
the runner), keeps the run where the Cloud MCP stand-in reads it (on kind,
where there is no Cypress Cloud: one key of the ConfigMap cloud-runs), signs
the body as Cypress Cloud signs, and sends it to the receiver, which decides
as it decides for any delivery.

Every decision is one JSON line on stdout. Standard library only, on a
pinned python:3.13-alpine.
"""
import hashlib
import hmac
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
RUNS_CONFIGMAP = os.environ.get("RUNS_CONFIGMAP", "cloud-mcp/cloud-runs")
API = "https://kubernetes.default.svc"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
TIMEOUT = 10
MAX_BODY = 256 * 1024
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


def owned_by(pod, job):
    return any(o.get("kind") == "Job" and o.get("name") == job and o.get("controller") is True
               for o in (pod.get("metadata") or {}).get("ownerReferences") or [])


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

    def check(self, who, pod_name, pod_uid, pod, raw):
        """`who`, `pod_name` and `pod_uid` are what TokenReview said of the
        caller's token; `pod` is that pod as the API server has it, or None."""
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
        if not owned_by(pod, job):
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


def read_pod(name):
    status, pod = api("GET", "/api/v1/namespaces/%s/pods/%s" % (SPECS_NAMESPACE, urllib.parse.quote(name, safe="")))
    if status == 404:
        return None
    if status != 200:
        raise OSError("the API server answered %d for the pod" % status)
    return pod


def keep(run, record):
    """Put the run where the Cloud MCP stand-in reads it: one key of the
    ConfigMap cloud-runs, which this door may read and patch and nothing else."""
    namespace, name = RUNS_CONFIGMAP.split("/", 1)
    key = "%s-%d.json" % run
    status, _ = api("PATCH", "/api/v1/namespaces/%s/configmaps/%s" % (namespace, name),
                    {"data": {key: json.dumps(record, indent=2)}}, "application/merge-patch+json")
    return status


def send(secret, body):
    """The receiver's (status, answer) for the signed run.completed body."""
    raw = json.dumps(body, separators=(",", ":")).encode()
    req = urllib.request.Request(RECEIVER_URL, data=raw, method="POST", headers=signed_delivery(secret, raw))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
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


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "triage-results"
    sys_version = ""

    def log_message(self, *_):
        pass  # the audit line is the log

    def send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            return self.send(200, {"ok": True})
        self.send(405, {"error": "POST only"})

    def answer(self, status, decision, reason, **line):
        audit(decision=decision, status=status, reason=reason, **line)
        return self.send(status, {"decision": decision, "reason": reason})

    def do_POST(self):
        # The body is read before anything is decided, so a refusal does not
        # leave it on a kept-alive connection to be parsed as the next request.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            return self.answer(413, "too_large", "the body is larger than %d bytes" % MAX_BODY)
        raw = self.rfile.read(length) if length else b""
        if self.path != "/results":
            return self.send(404, {"error": "not found"})
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return self.answer(401, "unauthenticated", "no bearer token")
        try:
            identity = identify(auth[len("Bearer "):].strip())
        except (urllib.error.URLError, OSError, ValueError) as e:
            return self.answer(503, "unavailable", "identity check unavailable: %s" % type(e).__name__)
        if identity is None:
            return self.answer(401, "unauthenticated", "token not accepted for this audience")
        who, pod_name, pod_uid = identity
        try:
            pod = read_pod(pod_name) if SPEC_POD.fullmatch(pod_name or "") else None
        except (urllib.error.URLError, OSError, ValueError) as e:
            return self.answer(503, "unavailable", "the pod could not be read: %s" % type(e).__name__,
                               identity=who, pod=pod_name)
        v = DOOR.check(who, pod_name, pod_uid, pod, raw)
        line = {"identity": who, "pod": pod_name}
        if v.run:
            line.update(project=v.run[0], run=v.run[1], job="specs-%s-%d" % v.run)
        if v.specs:
            line["specs"] = v.specs
        if v.decision != "report":
            return self.answer(v.status, v.decision, v.reason, **line)
        line.update(tests=v.record["summary"]["totalTests"], failed=v.record["summary"]["totalFailed"])
        try:
            kept = keep(v.run, v.record)
        except (urllib.error.URLError, OSError, ValueError) as e:
            kept = type(e).__name__
        if kept != 200:
            DOOR.forget(v.run)
            return self.answer(503, "unavailable", "the run could not be kept: %s" % kept, **line)
        try:
            status, answer = send(SECRET, v.body)
        except (urllib.error.URLError, OSError) as e:
            status, answer = 0, type(e).__name__
        line["receiver"] = status
        if not 200 <= status < 300:
            DOOR.forget(v.run)
            return self.answer(502, "not_delivered", "the receiver answered %s" % (status or answer), **line)
        return self.answer(202, "reported", "kept and delivered, signed", **line)


def main():
    global DOOR, SECRET
    with open(SECRET_FILE, "rb") as f:
        SECRET = f.read().strip()
    if len(SECRET) < 16:
        raise ValueError("the signing secret is shorter than 16 bytes")
    DOOR = Door(PROJECTS)
    port = int(os.environ.get("PORT", "8080"))
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    audit(event="listening", port=port, projects=sorted(DOOR.projects), runner=DOOR.runner, audience=AUDIENCE)
    httpd.serve_forever()


if __name__ == "__main__":
    sys.exit(main())

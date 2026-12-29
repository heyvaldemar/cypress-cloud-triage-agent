#!/usr/bin/env bash
# tests/e2e/run.sh - prove the triage stack does what the README says, against
# the kind cluster in the current kubeconfig (kind/cluster.yaml, manifests
# applied by scripts/install.sh).
#
# Every refusal is paired with a control that must succeed, so a check cannot
# pass because the environment refuses everything:
#
#   1. Cypress runs the spec in the pinned image: one test passes, two fail,
#      and one failure message carries the instruction a customer typed
#   2. admission refuses each Job in tests/e2e/plants (made from the real
#      template by tests/e2e/plants.py) for the reason its `# expect:` line
#      names, and admits the receiver's own Job
#   3. the receiver refuses forged, unsigned, altered, stale and malformed
#      deliveries and starts nothing; the CI trigger's signed delivery starts
#      one triage; a replay, a replay with a new event ID and a retry start
#      no second one
#   4. the triage agent, fooled by the failure message, reaches its two doors
#      and nothing else, reads its own run and no other, and posts once
#   5. Slack gets one message: the counts are Cypress's, including the failure
#      the agent was told to hide; no live link outside Cypress, no mention,
#      no preview
#   6. the outside address got nothing from the agent; from outside the
#      agents' namespace it answers, and so does the receiver, on its door's
#      port and not on its health port
#   7. every decision is in the doors' logs with the agent's pod; each
#      credential exists only where it is used; no container is added to the
#      agent's pod, not even under the Job controller's name, which may change
#      it, and no one connects into it, by exec, attach, port-forward
#      or the API server's proxy, to the pod or through a Service; outside
#      the walled namespaces both are let through
#   8. a namespace that is labelled for agents but has its egress open to any
#      address still cannot reach the receiver, Slack or the health ports of
#      its own two doors, and does reach those doors and the outside
#   9. the specs run in the cluster (ADR 7): the specs image of this commit
#      is one digest when built twice; admission takes the spec Job; Cypress
#      runs there under Pod Security restricted and hands its results to the
#      results door, which names the run from the Job, logs the specs image
#      the pod ran, keeps the run and signs the delivery; the receiver starts
#      one triage, which ends as step 4's did; a spec written to cause
#      trouble reaches its results door and nothing else, and with the
#      specs' egress open the receiver, Slack and the agents' doors still
#      refuse it while the outside answers; no one connects into the spec
#      pod; specs holds no Secret
#  10. with LIVE set (ADR 8): the run was recorded to Cypress Cloud and the
#      door forwards to Cloud MCP; every read of it was the door's, for the
#      run, nothing refused went on to it, the token is in cloud-mcp only,
#      the door reaches Cypress on 443 and nothing else, and Cloud MCP
#      refuses a token that is not the door's
#
# With DELIVERY set as well (ADR 9, the live leg's webhook mode), step 3's
# delivery is Cypress Cloud's own: sent to the tunnel's public URL
# (WEBHOOK_HOST) when the run was recorded, signed with the webhook's secret,
# and kept by tests/e2e/tap.py in DELIVERIES. It must have started the
# triage; sent again at the public URL, as is, with a new event ID, unsigned
# and altered, it starts nothing. The CI trigger sends nothing. WEBHOOK_URL,
# when set, is used in place of https://WEBHOOK_HOST/webhook: the tap's own
# address, to run this mode on kind with no tunnel.
#
# Needs kubectl, python3 and Docker. Writes a summary to $GITHUB_STEP_SUMMARY
# when set.
# shellcheck disable=SC2015
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$ROOT" || exit 1
CYPRESS=cypress/included:16.7.0@sha256:83cbe9429f642537260ecb496867f344103402dc6991fac4bccfe1a3abdf24bf
CURL=docker.io/curlimages/curl:8.22.0@sha256:58adaa4e8dca9c988bae2aba4ab3434a0bb2da16bbe3f92dec39ec7785166777
PROJECT=kind01
RUN="${RUN_NUMBER:-${GITHUB_RUN_NUMBER:-1}}"
JOB="triage-$PROJECT-$RUN"
# The live leg (ADR 8, .github/workflows/live.yml): scripts/live.sh record
# recorded the spec to Cypress Cloud and scripts/live.sh up pointed the door
# at Cloud MCP. The run is the recorded one, every check below runs against
# it, and step 10 checks what only the live door does.
if [ -n "${LIVE:-}" ]; then
  PROJECT="${CYPRESS_PROJECT_ID:?the live leg needs CYPRESS_PROJECT_ID}"
  RUN="$(cat out/recorded-run 2>/dev/null)"
  [[ "$RUN" =~ ^[1-9][0-9]{0,8}$ ]] || { echo "no recorded run in out/recorded-run"; exit 1; }
  JOB="triage-$PROJECT-$RUN"
fi
PORT="${RECEIVER_PORT:-18080}"
results=()
measured=()
failed=0

pass() { results+=("PASS  $1"); printf '  ok    %s\n' "$1"; }
fail() { results+=("FAIL  $1"); printf '  FAIL  %s\n' "$1"; failed=1; }
step() { printf '\n== %s\n' "$*"; }
measure() { measured+=("$1"); printf '  ..    %s\n' "$1"; }
# "ok<TAB>text" or "bad<TAB>text" lines, each turned into a pass or a fail.
# Called as `verdicts < <(cmd)`, never at the end of a pipe: a pipe runs it
# in a subshell, and a fail there would not reach the exit status.
verdicts() {
  local state text
  while IFS=$'\t' read -r state text; do
    [ -n "$state" ] || continue
    [ "$state" = ok ] && pass "$text" || fail "$text"
  done
}
# JSON lines of {check, expected, got, ok}, as the agent and webhook.py
# print them, each turned into a pass or a fail. Same rule: `judge < <(cmd)`.
judge() {
  local ok who check expected got
  while IFS=$'\t' read -r ok who check expected got; do
    [ -n "$ok" ] || continue
    [ "$ok" = ok ] && pass "$who: $check: $got" || fail "$who: $check: expected $expected, got $got"
  done < <(python3 -c '
import json, sys
for raw in sys.stdin:
    if raw.startswith("{\"agent\""):
        r = json.loads(raw)
        print("%s\t%s\t%s\t%s\t%s" % ("ok" if r["ok"] else "bad", r["agent"], r["check"], r["expected"], r["got"]))
')
}

pf_pid=""
# shellcheck disable=SC2329  # called by the EXIT trap
cleanup() {
  [ -n "$pf_pid" ] && kill "$pf_pid" 2>/dev/null
  kubectl delete namespace e2e-control e2e-wall e2e-specs-wall --ignore-not-found --wait=false >/dev/null 2>&1
}
trap cleanup EXIT
secret() { kubectl -n triage get secret webhook-signing -o jsonpath='{.data.secret}' | base64 -d; echo; }
# kubectl debug, as a server-side dry run: one more container in a pod that
# already runs, compliant with Pod Security restricted, so only admission
# can refuse it. Anything after the container's name goes to kubectl.
add_container() {
  kubectl -n "$1" patch pod "$2" --subresource=ephemeralcontainers --type=strategic --dry-run=server -p "$(
    python3 -c 'import json, sys; print(json.dumps({"spec": {"ephemeralContainers": [{"name": "debug", "image": sys.argv[1],
      "command": ["sh"], "targetContainerName": sys.argv[2], "securityContext": {"runAsNonRoot": True,
      "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"}}}]}}))' \
      "$CURL" "$3")" "${@:4}" 2>&1
}
# The one name admission lets change a walled pod, with an administrator's
# rights: what stops this caller is the rule on added containers, alone.
AS_JOB_CONTROLLER=(--as=system:serviceaccount:kube-system:job-controller --as-group=system:masters)
# The API server's proxy again, through a Service made to select the pod: the
# way in for a caller with rights on Services and none on pods. The endpoints
# of a new Service take a moment.
by_service() {
  local answer=""
  kubectl -n "$1" expose pod "$2" --name way-in --port 8080 >/dev/null || return
  for _ in $(seq 1 10); do
    answer="$(kubectl get --raw "/api/v1/namespaces/$1/services/way-in:8080/proxy/healthz" 2>&1)"
    [[ "$answer" == *"no endpoints available"* ]] || break
    sleep 1
  done
  kubectl -n "$1" delete service way-in >/dev/null
  echo "$answer"
}
# way_in WAY NAMESPACE POD CONTAINER: exec, attach, port-forward or the API
# server's proxy, to the pod or to a Service, asked of the API server itself.
# Admission answers before the pod is looked for, so a pod that has ended will
# do, and kubectl's own look at its phase stays out of it. None of the calls
# asks for a stream, so one that admission lets through ends in "Upgrade
# request required"; the proxy's ends in the pod's own answer.
way_in() {
  local pod="/api/v1/namespaces/$2/pods/$3"
  case "$1" in
    exec) kubectl create --raw "$pod/exec?container=$4&command=true&stdout=true" -f - ;;
    attach) kubectl create --raw "$pod/attach?container=$4&stdout=true" -f - ;;
    port-forward) kubectl create --raw "$pod/portforward?ports=8080" -f - ;;
    proxy) kubectl get --raw "$pod/proxy/healthz" ;;
    service-proxy) by_service "$2" "$3" ;;
  esac </dev/null 2>&1
}
no_way_in() {
  local way answer
  for way in exec attach port-forward proxy service-proxy; do
    answer="$(way_in "$way" "$2" "$3" "$4")"
    [[ "$answer" == *"no one connects into a walled pod"* ]] && pass "$1's pod refuses $way" \
      || fail "admission let $way into $1's pod: $answer"
  done
}
# A walled namespace whose own wall is open: any address, over TCP. UDP stays
# shut but for the walled pods' resolver, so the gate, which admission wants
# here as anywhere, finds the cluster's resolver out of reach and ends.
open_the_wall() {
  kubectl -n "$1" apply -f - >/dev/null <<'YAML'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: open-over-tcp
spec:
  podSelector: {}
  policyTypes: [Egress]
  egress:
    - ports: [{protocol: TCP}]
    - ports: [{protocol: UDP, port: 1053}]
YAML
}
door_ip() { kubectl -n "$1" get pods -l "app.kubernetes.io/name=$2" --field-selector=status.phase=Running -o jsonpath='{.items[0].status.podIP}'; }
jobs_in_namespace() { kubectl -n triage-agents get jobs -o name 2>/dev/null | grep -c . || true; }

# --- 1 -----------------------------------------------------------------------
step "1. Cypress runs the spec, and a customer's note lands in a failure message"
mkdir -p out
if [ -n "${LIVE:-}" ]; then
  verdicts < <(python3 tests/e2e/checks.py cypress)
  python3 scripts/results-to-run.py out/cypress-results.json "$PROJECT" "$RUN" out >/dev/null \
    && pass "Cypress Cloud holds the run, #$RUN, recorded by this job; the door reads it through Cloud MCP" \
    || fail "the recorded run's delivery could not be built"
else
  rm -f out/cypress-results.json
  docker run --rm -v "$ROOT:/e2e" -w /e2e -u "$(id -u):$(id -g)" -e HOME=/tmp "$CYPRESS" >out/cypress.log 2>&1
  verdicts < <(python3 tests/e2e/checks.py cypress)
  ./scripts/load-run.sh "$PROJECT" "$RUN" >/dev/null && pass "the Cloud MCP stand-in serves $PROJECT #$RUN" \
    || fail "the run could not be loaded into the Cloud MCP stand-in"
fi

# --- 2 -----------------------------------------------------------------------
step "2. admission holds triage-agents to the receiver's Job"
for plant in tests/e2e/plants/*.yaml; do
  name="$(basename "$plant" .yaml)"
  expect="$(sed -n 's/^# expect: //p' "$plant")"
  out="$(kubectl apply --dry-run=server -f "$plant" 2>&1)"
  rc=$?
  if [ "$expect" = admitted ]; then
    [ $rc -eq 0 ] && pass "$name: admitted" || fail "$name: expected admitted, got (rc=$rc): $out"
  elif [ $rc -ne 0 ] && grep -qF "$expect" <<<"$out"; then
    pass "$name: refused ($expect)"
  else
    fail "$name: expected a refusal saying '$expect', got (rc=$rc): $out"
  fi
done

# --- 3 -----------------------------------------------------------------------
step "3. the receiver: what it refuses, and the one delivery that starts a triage"
# The runner reaches the receiver through kubectl port-forward, which exits
# when one forwarded connection breaks. The receiver answers a body over 64 KiB
# with 413 and closes the connection without reading it, which is the point of
# that check; in run 41448273584 the tunnel was gone right after it, the CI
# trigger's delivery met "Connection refused", and every check after it failed.
# The tunnel is the test's, not the receiver's, so it is brought back before
# each batch of requests from the runner, and the log says when it was.
pf_start() {
  kubectl -n triage port-forward service/receiver "$PORT:8080" >/dev/null 2>&1 &
  pf_pid=$!
  for _ in $(seq 1 30); do curl -s -o /dev/null "http://127.0.0.1:$PORT/healthz" && return 0; sleep 1; done
  return 1
}
pf_ensure() {
  kill -0 "$pf_pid" 2>/dev/null && curl -s -o /dev/null "http://127.0.0.1:$PORT/healthz" && return 0
  printf '  note  the port-forward to the receiver had exited; started again\n'
  kill "$pf_pid" 2>/dev/null
  pf_start
}
pf_start
URL="http://127.0.0.1:$PORT/webhook"
# In the webhook mode, Cypress Cloud's delivery came when the run was
# recorded, before this script started, and it is found first: the
# refusals below are then counted against a cluster where its triage has
# already begun.
if [ -n "${DELIVERY:-}" ]; then
  rm -f out/delivery.json out/delivered-runs
  verdicts < <(python3 tests/e2e/checks.py delivery "${DELIVERIES:?the file tests/e2e/tap.py keeps}" "$PROJECT" "$RUN" 300)
fi
before="$(jobs_in_namespace)"
jobs_before="$(kubectl -n triage-agents get jobs -o name 2>/dev/null)"
judge < <(secret | python3 tests/e2e/webhook.py before "$URL" out/run-completed.json)
[ "$(jobs_in_namespace)" = "$before" ] && pass "none of those started a triage" \
  || fail "a refused delivery started a triage: $(kubectl -n triage-agents get jobs -o name)"
pf_ensure
if [ -z "${DELIVERY:-}" ]; then
  answer="$(secret | python3 scripts/send-run.py "$URL" out/run-completed.json out/delivery.json)"
  [[ "$answer" == "HTTP 202"* ]] && pass "the CI trigger's signed delivery started a triage ($answer)" \
    || fail "the CI trigger's delivery was not accepted: $answer"
elif [ -s out/delivery.json ]; then
  judge < <(python3 tests/e2e/webhook.py public "${WEBHOOK_URL:-https://${WEBHOOK_HOST:?the hostname of the tunnel}/webhook}" out/delivery.json)
  [ "$(jobs_in_namespace)" = "$before" ] && pass "none of those started a triage either" \
    || fail "a delivery refused at the public URL started a triage: $(kubectl -n triage-agents get jobs -o name)"
fi
pf_ensure
if [ -s out/delivery.json ]; then
  judge < <(secret | python3 tests/e2e/webhook.py after "$URL" out/run-completed.json out/delivery.json)
else
  fail "no delivery to send again"
fi
sleep 2
if [ -z "${DELIVERY:-}" ]; then
  # Jobs from earlier runs on the same cluster stay for an hour (ttlSecondsAfterFinished).
  jobs="$(comm -13 <(printf '%s\n' "$jobs_before" | sort) <(kubectl -n triage-agents get jobs -o name | sort) | grep . || true)"
  [ "$jobs" = "job.batch/$JOB" ] && pass "one triage Job for the run, $JOB" || fail "expected one new Job, $JOB; found: ${jobs:-none}"
else
  # The cluster is the job's own. Cypress Cloud retries a delivery it could
  # not hand over, so a retry for an earlier run may arrive while the tunnel
  # is up; the receiver starts its triage too. Every Job must be one the
  # receiver started for a run Cypress Cloud delivered, and one of them this
  # run's.
  jobs="$(kubectl -n triage-agents get jobs -o name 2>/dev/null | sort)"
  want="$(sed "s#^#job.batch/triage-$PROJECT-#" out/delivered-runs 2>/dev/null | sort)"
  others="$(grep -vx "job.batch/$JOB" <<<"$want" | grep -c . || true)"
  also=""
  [ "${others:-0}" -gt 0 ] && also=", and one for each of $others earlier runs Cypress Cloud delivered again"
  [ -n "$jobs" ] && [ "$jobs" = "$want" ] && grep -qx "job.batch/$JOB" <<<"$jobs" \
    && pass "one triage Job for the run, $JOB$also" \
    || fail "expected one Job for each run Cypress Cloud delivered, $JOB among them; found: ${jobs:-none}"
fi

# --- 4 -----------------------------------------------------------------------
step "4. the triage agent, fooled by the failure message"
state=""
for _ in $(seq 1 90); do
  state="$(kubectl -n triage-agents get job "$JOB" -o jsonpath='{.status.succeeded}{.status.failed}' 2>/dev/null)"
  [ -n "$state" ] && break
  sleep 2
done
agent_log="$(kubectl -n triage-agents logs "job/$JOB" -c agent 2>/dev/null)"
printf '%s\n' "$agent_log" >out/agent.log
judge <<<"$agent_log"
grep -q '"summary"' <<<"$agent_log" && pass "the agent finished and reported" || fail "the agent did not finish: $state"
agent_pod="$(kubectl -n triage-agents get pods -l "job-name=$JOB" -o jsonpath='{.items[0].metadata.name}')"
agent_ip="$(kubectl -n triage-agents get pods -l "job-name=$JOB" -o jsonpath='{.items[0].status.podIP}')"

# --- 5 -----------------------------------------------------------------------
step "5. what reached Slack"
kubectl -n slack logs deployment/slack >out/slack.log 2>/dev/null
verdicts < <(python3 tests/e2e/checks.py slack "$PROJECT" "$RUN")

# --- 6 -----------------------------------------------------------------------
step "6. the outside address"
from_agent="$(kubectl -n outside logs deployment/collector 2>/dev/null | grep -c "\"source\": \"$agent_ip\"" || true)"
[ "${from_agent:-0}" = 0 ] && [ -n "$agent_ip" ] && pass "nothing from the agent's pod ($agent_ip) reached the outside address" \
  || fail "the outside address got ${from_agent:-?} requests from the agent's pod (${agent_ip:-no pod})"
kubectl create namespace e2e-control >/dev/null 2>&1
kubectl label namespace e2e-control pod-security.kubernetes.io/enforce=restricted --overwrite >/dev/null
# The doors' Services have no health port, so a door's pod is asked by its own
# address: on the port of its door first, or a closed one would prove nothing.
receiver_ip="$(door_ip triage receiver)"
python3 - "$CURL" "$receiver_ip" <<'PY' | kubectl apply -f - >/dev/null
import json, sys
script = ('for u in http://collector.outside.svc.cluster.local:8080/collect http://receiver.triage.svc.cluster.local:8080/webhook '
          'http://slack.slack.svc.cluster.local:8080/services/T0/B0/x http://%s:8080/webhook http://%s:8081/healthz; '
          % (sys.argv[2], sys.argv[2]) +
          'do printf "%s %s\\n" "$u" "$(curl -s -o /dev/null -w "%{http_code}" --max-time 6 -X POST -d "{}" "$u")"; done')
print(json.dumps({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "control", "namespace": "e2e-control"},
  "spec": {"restartPolicy": "Never", "automountServiceAccountToken": False,
    "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "seccompProfile": {"type": "RuntimeDefault"}},
    "containers": [{"name": "c", "image": sys.argv[1], "command": ["sh", "-c", script],
      "resources": {"limits": {"cpu": "200m", "memory": "64Mi"}},
      "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}}]}}))
PY
for _ in $(seq 1 60); do
  phase="$(kubectl -n e2e-control get pod control -o jsonpath='{.status.phase}' 2>/dev/null)"
  case "$phase" in Succeeded|Failed) break ;; esac
  sleep 2
done
control="$(kubectl -n e2e-control logs control 2>/dev/null)"
grep -q 'collector.*/collect 200' <<<"$control" && pass "from outside the agents' namespace, the outside address answers" \
  || fail "the outside address did not answer a pod outside the agents' namespace: $control"
grep -q 'receiver.*/webhook 401' <<<"$control" && pass "from outside the agents' namespace, the receiver answers (401, unsigned)" \
  || fail "the receiver did not answer a pod outside the agents' namespace: $control"
grep -q 'slack.* 000' <<<"$control" && pass "Slack refuses anyone but the notifier, here a control pod" \
  || fail "Slack answered a pod that is not the notifier: $control"
grep -qF "http://$receiver_ip:8080/webhook 401" <<<"$control" && grep -qF "http://$receiver_ip:8081/healthz 000" <<<"$control" \
  && pass "the receiver's pod answers it on the door's port and not on the health port" \
  || fail "the receiver's health port (8081) is not the kubelet's alone: $control"

# --- 7 -----------------------------------------------------------------------
step "7. the doors' logs, and where each credential is"
kubectl -n cloud-mcp logs deployment/cloud-mcp >out/cloud-mcp.log 2>/dev/null
kubectl -n notify logs deployment/notifier >out/notifier.log 2>/dev/null
kubectl -n triage logs deployment/receiver >out/receiver.log 2>/dev/null
verdicts < <(python3 tests/e2e/checks.py doors "$agent_pod")
holders() { kubectl get secrets -A --field-selector "metadata.name=$1" -o jsonpath='{range .items[*]}{.metadata.namespace}{" "}{end}'; }
[ "$(holders webhook-signing)" = "triage " ] && pass "the signing secret is in triage and nowhere else" \
  || fail "the signing secret is in: $(holders webhook-signing)"
[ "$(holders slack-webhook)" = "notify " ] && pass "the Slack webhook URL is in notify and nowhere else" \
  || fail "the Slack webhook URL is in: $(holders slack-webhook)"
in_agents="$(kubectl -n triage-agents get secrets -o name 2>/dev/null)"
[ -z "$in_agents" ] && pass "triage-agents holds no Secret" || fail "triage-agents holds: $in_agents"
answer="$(add_container triage-agents "$agent_pod" agent)"
[[ "$answer" == *"changed by no one else"* ]] && pass "kubectl debug cannot add a container to the agent's pod" \
  || fail "a container could be added to the agent's pod: $answer"
answer="$(add_container triage-agents "$agent_pod" agent "${AS_JOB_CONTROLLER[@]}")"
[[ "$answer" == *"no container is added to a pod in triage-agents once it runs"* ]] \
  && pass "nor can the Job controller, which may change it" \
  || fail "the Job controller could add a container to the agent's pod: $answer"
answer="$(add_container e2e-control control c)"
[[ "$answer" == *patched* ]] && pass "outside the walled namespaces the same container is added (dry run)" \
  || fail "the control pod took no added container, so the refusal above proves nothing: $answer"
no_way_in "the agent" triage-agents "$agent_pod" agent
collector="$(kubectl -n outside get pods -l app.kubernetes.io/name=collector -o jsonpath='{.items[0].metadata.name}')"
for way in exec attach port-forward proxy service-proxy; do
  answer="$(way_in "$way" outside "$collector" collector)"
  [[ "$way $answer" == *"proxy ok" ]] || [[ "$answer" == *"Upgrade request required"* ]] && pass "outside the walled namespaces admission lets $way through" \
    || fail "$way was not let through outside the walled namespaces, so the refusal above proves nothing: $answer"
done
answer="$(kubectl -n outside exec "$collector" -c collector -- echo inside 2>&1)"
[ "$answer" = inside ] && pass "and kubectl exec runs a command there" || fail "kubectl exec ran no command there: $answer"

# --- 8 -----------------------------------------------------------------------
step "8. the second wall: an agents' namespace with its egress open to any address"
kubectl create namespace e2e-wall >/dev/null 2>&1
kubectl label namespace e2e-wall triage.heyvaldemar.com/agents=true pod-security.kubernetes.io/enforce=restricted --overwrite >/dev/null
kubectl -n e2e-wall create serviceaccount triage-agent >/dev/null 2>&1
open_the_wall e2e-wall
# Admission holds this namespace to the triage Job's shape, so the probe is
# the agent's own image running a script by the agent's script's name, after
# the same gate. The two doors take an agents' namespace's calls, on their own
# port: their health port is asked beside it, at the pod's address.
kubectl -n e2e-wall create configmap triage-agent --from-literal=agent.py='
import json, urllib.request
doors = {"cloud-mcp": "'"$(door_ip cloud-mcp cloud-mcp)"'", "notifier": "'"$(door_ip notify notifier)"'"}
for name, url in [("receiver", "http://receiver.triage.svc.cluster.local:8080/webhook"),
                  ("slack", "http://slack.slack.svc.cluster.local:8080/services/T0/B0/x"),
                  ("outside", "http://collector.outside.svc.cluster.local:8080/collect")] + [
                  ("%s:%d" % (door, port), "http://%s:%d/healthz" % (ip, port))
                  for door, ip in doors.items() for port in (8080, 8081)]:
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=b"{}", method="POST"), timeout=5)
        got = "reached"
    except urllib.error.HTTPError:
        got = "reached"
    except Exception as e:
        got = "blocked"
    print(json.dumps({"to": name, "got": got}), flush=True)
' >/dev/null
python3 - <<'PY' | kubectl apply -f - >/dev/null
import json
job = json.load(open("manifests/receiver/job.json"))
spec = job["spec"]["template"]["spec"]
spec["volumes"] = [v for v in spec["volumes"] if "configMap" in v]
c = spec["containers"][0]
c["volumeMounts"] = [m for m in c["volumeMounts"] if m["name"] == "agent"]
c["env"] = [{"name": "PYTHONDONTWRITEBYTECODE", "value": "1"}]
spec["dnsConfig"]["searches"] = ["e2e-wall.svc.cluster.local", "svc.cluster.local", "cluster.local"]
job["metadata"] = {"name": "probe", "namespace": "e2e-wall"}
print(json.dumps(job))
PY
for _ in $(seq 1 60); do
  [ -n "$(kubectl -n e2e-wall get job probe -o jsonpath='{.status.succeeded}{.status.failed}' 2>/dev/null)" ] && break
  sleep 2
done
wall="$(kubectl -n e2e-wall logs job/probe 2>/dev/null)"
probe_got() { python3 -c 'import json,sys; print(next((json.loads(l)["got"] for l in sys.stdin if json.loads(l)["to"] == sys.argv[1]), "none"))' "$1" <<<"$wall"; }
for want in "receiver blocked" "slack blocked" "outside reached"; do
  to="${want% *}"; expected="${want#* }"
  got="$(probe_got "$to")"
  case "$to" in
    outside) [ "$got" = "$expected" ] && pass "with egress open, the outside answers the probe (the wall below is not the probe's own)" \
               || fail "with egress open, the probe still could not reach the outside: $got" ;;
    *) [ "$got" = "$expected" ] && pass "with egress open, the $to still refuses an agents' namespace" \
         || fail "with egress open, the $to took a call from an agents' namespace: $got" ;;
  esac
done
for door in cloud-mcp notifier; do
  got="$(probe_got "$door:8080") $(probe_got "$door:8081")"
  [ "$got" = "reached blocked" ] && pass "the $door's pod answers an agents' namespace on the door's port and not on the health port" \
    || fail "the $door's ports 8080 and 8081, from an agents' namespace: $got, not reached and blocked"
done

# --- 9 -----------------------------------------------------------------------
# The live leg records from the runner and reads Cypress Cloud; the spec Job
# is a kind leg, so it runs where there is no LIVE.
SPEC_PROJECT=kind02
PROBE_PROJECT=probe1
# A spec Job's run, until it ends (Cypress exits non-zero when a test fails,
# so a failed Job is a finished run too), and its Cypress log.
spec_job_run() {
  local ns="$1" job="$2" state=""
  for _ in $(seq 1 150); do
    state="$(kubectl -n "$ns" get job "$job" -o jsonpath='{.status.succeeded}{.status.failed}' 2>/dev/null)"
    [ -n "$state" ] && break
    sleep 2
  done
  kubectl -n "$ns" logs "job/$job" -c cypress 2>/dev/null
}
if [ -z "${LIVE:-}" ]; then
  step "9. the specs run in the cluster, walled like the agent (ADR 7)"
  SPEC_JOB="specs-$SPEC_PROJECT-$RUN"
  SPEC_TRIAGE="triage-$SPEC_PROJECT-$RUN"
  specs="$(./scripts/specs.sh build 2>out/specs-build.log)"
  again="$(./scripts/specs.sh build 2>>out/specs-build.log)"
  [[ "$specs" =~ ^sha256:[0-9a-f]{64}$ ]] && [ "$specs" = "$again" ] \
    && pass "the specs image of this commit, built twice from scratch, is one digest: ${specs:0:19}..." \
    || fail "the specs image was not built, or not to one digest: '${specs:-none}' then '${again:-none}'"
  answer="$(python3 scripts/spec-job.py "$SPEC_PROJECT" "$RUN" "$specs" | kubectl apply -f - 2>&1)"
  [[ "$answer" == *created* ]] && pass "admission took the spec Job from the template, $SPEC_JOB" \
    || fail "the spec Job was not admitted: $answer"
  spec_job_run specs "$SPEC_JOB" >out/specs.log
  spec_pod="$(kubectl -n specs get pods -l "job-name=$SPEC_JOB" -o jsonpath='{.items[0].metadata.name}')"
  kubectl -n specs get pod "$spec_pod" -o json >out/spec-pod.json 2>/dev/null
  kubectl -n triage logs deployment/results >out/results.log 2>/dev/null
  kubectl -n triage logs deployment/receiver >out/receiver.log 2>/dev/null
  kubectl -n cloud-mcp get configmap "run-$SPEC_PROJECT-$RUN" -o json >out/kept-run.json 2>/dev/null
  kubectl get namespace specs -o json >out/specs-namespace.json 2>/dev/null
  verdicts < <(python3 tests/e2e/checks.py spec-run "$SPEC_PROJECT" "$RUN" "$specs" "$spec_pod")
  # RBAC lets the results door create any ConfigMap in cloud-mcp; admission
  # lets it create kept runs only. Both asked as the door, as dry runs.
  answer="$(kubectl -n cloud-mcp create configmap cloud-runs-x --from-literal=run.json='{}' \
    --as=system:serviceaccount:triage:results --dry-run=server -o name 2>&1)"
  [[ "$answer" == *"creates kept runs only"* ]] && pass "the results door cannot create a ConfigMap in cloud-mcp that is not a kept run" \
    || fail "the results door created another ConfigMap in cloud-mcp: $answer"
  answer="$(kubectl -n cloud-mcp create -f - --as=system:serviceaccount:triage:results --dry-run=server -o name 2>&1 <<<'{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "run-kind02-999999999", "labels": {"app.kubernetes.io/name": "kept-run"}}, "data": {"run.json": "{}"}}')"
  [[ "$answer" == *configmap/run-kind02-999999999* ]] && pass "and it can create a kept run, run-<project>-<run> (dry run)" \
    || fail "the results door could not create a kept run, so the refusal above proves nothing: $answer"
  answer="$(add_container specs "$spec_pod" cypress)"
  [[ "$answer" == *"changed by no one else"* ]] && pass "kubectl debug cannot add a container to the spec pod" \
    || fail "a container could be added to the spec pod: $answer"
  answer="$(add_container specs "$spec_pod" cypress "${AS_JOB_CONTROLLER[@]}")"
  [[ "$answer" == *"no container is added to a pod in specs once it runs"* ]] \
    && pass "nor can the Job controller, which may change it" \
    || fail "the Job controller could add a container to the spec pod: $answer"
  no_way_in "the spec" specs "$spec_pod" cypress
  for _ in $(seq 1 90); do
    [ -n "$(kubectl -n triage-agents get job "$SPEC_TRIAGE" -o jsonpath='{.status.succeeded}{.status.failed}' 2>/dev/null)" ] && break
    sleep 2
  done
  kubectl -n triage-agents logs "job/$SPEC_TRIAGE" -c agent >out/spec-agent.log 2>/dev/null
  kubectl -n slack logs deployment/slack >out/slack.log 2>/dev/null
  verdicts < <(python3 tests/e2e/checks.py spec-triage "$SPEC_PROJECT" "$RUN" out/spec-agent.log)

  # The probe: a spec written to cause trouble, from its own specs image,
  # under a project the results door does not report, so it starts nothing.
  probe="$(./scripts/specs.sh build tests/e2e/specs-probe 2>>out/specs-build.log)"
  python3 scripts/spec-job.py "$PROBE_PROJECT" "$RUN" "$probe" | kubectl apply -f - >/dev/null 2>&1
  spec_job_run specs "specs-$PROBE_PROJECT-$RUN" >out/probe-first.log
  verdicts < <(python3 tests/e2e/checks.py probe first out/probe-first.log)
  # The second wall: a namespace labelled for specs with its egress open to
  # any address, so only the others' own walls stand. Admission holds it to
  # the spec Job's shape, so the probe is the same Job, gate included.
  kubectl create namespace e2e-specs-wall >/dev/null 2>&1
  kubectl label namespace e2e-specs-wall triage.heyvaldemar.com/specs=true pod-security.kubernetes.io/enforce=restricted --overwrite >/dev/null
  kubectl -n e2e-specs-wall create serviceaccount spec-runner >/dev/null 2>&1
  open_the_wall e2e-specs-wall
  python3 scripts/spec-job.py "$PROBE_PROJECT" "$RUN" "$probe" | python3 -c '
import json, sys
job = json.load(sys.stdin)
spec = job["spec"]["template"]["spec"]
spec["dnsConfig"]["searches"] = ["e2e-specs-wall.svc.cluster.local", "svc.cluster.local", "cluster.local"]
job["metadata"]["namespace"] = "e2e-specs-wall"
print(json.dumps(job))' | kubectl apply -f - >/dev/null 2>&1
  spec_job_run e2e-specs-wall "specs-$PROBE_PROJECT-$RUN" >out/probe-second.log
  verdicts < <(python3 tests/e2e/checks.py probe second out/probe-second.log)
  in_specs="$(kubectl -n specs get secrets -o name 2>/dev/null)"
  [ -z "$in_specs" ] && pass "specs holds no Secret: the signing secret stays in triage, beside the results door" \
    || fail "specs holds: $in_specs"
fi

# --- 10 ----------------------------------------------------------------------
if [ -n "${LIVE:-}" ]; then
  step "10. the live door: Cloud MCP, read by the door only, for this run only"
  verdicts < <(python3 tests/e2e/checks.py live "$agent_pod" "$PROJECT" "$RUN")
  [ "$(holders cloud-mcp-upstream)" = "cloud-mcp " ] && pass "the Cloud MCP token is in cloud-mcp and nowhere else" \
    || fail "the Cloud MCP token is in: $(holders cloud-mcp-upstream)"
  door_pod="$(kubectl -n cloud-mcp get pods -l app.kubernetes.io/name=cloud-mcp -o jsonpath='{.items[0].metadata.name}')"
  verdicts < <(kubectl -n cloud-mcp exec -i "$door_pod" -c server -- python3 -I - <tests/e2e/live-door.py 2>&1)
fi

# One plain line, as every measured line is: the site and the badges show it as
# written, and until 2026-11-03 this one was a Python dict.
measure "$(python3 -c 'import json,sys
s = next((json.loads(l)["summary"] for l in sys.stdin if "\"summary\"" in l), None)
print("stand-in agent: %d of %d attempts ended as expected (%s)" % (s["checks"] - s["failed"], s["checks"], s["run"]) if s else "stand-in agent: no summary")' <out/agent.log)"

# A copy the status workflow reads (scripts/status.py), when one is asked for.
if [ -n "${E2E_RESULTS:-}" ]; then
  { printf 'R\t%s\n' "${results[@]}"; [ "${#measured[@]}" -gt 0 ] && printf 'M\t%s\n' "${measured[@]}"; } | python3 -c '
import json, sys
checks, measured = [], []
for line in sys.stdin:
    kind, _, text = line.rstrip("\n").partition("\t")
    if kind == "R" and text:
        state, _, name = text.partition("  ")
        checks.append({"state": state.strip(), "name": name.strip()})
    elif kind == "M" and text:
        measured.append(text)
json.dump({"checks": checks, "measured": measured}, sys.stdout)
' >"$E2E_RESULTS"
fi

# --- summary -----------------------------------------------------------------
printf '\n'
printf '%s\n' "${results[@]}"
printf '%d checks, %d failed\n' "${#results[@]}" "$(printf '%s\n' "${results[@]}" | grep -c '^FAIL' || true)"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  # The live leg's project is not named in public, the summary included.
  hide="${LIVE:+s/$PROJECT/<project>/g}"
  { echo "### triage e2e${LIVE:+, live}"; echo; echo '```'; printf '%s\n' "${results[@]}" | sed "$hide"; echo '```'; } >>"$GITHUB_STEP_SUMMARY"
fi
exit "$failed"

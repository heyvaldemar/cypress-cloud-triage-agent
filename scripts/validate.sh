#!/usr/bin/env bash
# validate.sh [check...] - the static checks, without a cluster:
#
#   kubeconform   every manifest, the triage and spec Job templates and every
#                 plant are valid Kubernetes 1.37 objects
#   plants        tests/e2e/plants is what tests/e2e/plants.py makes from the
#                 two templates now
#   images        every image is referenced by digest
#   python        every Python file compiles
#   doorway       what one connection may cost each of the four doors
#                 (tests/unit/test_doorway.py)
#   receiver      the webhook door's decisions (tests/unit/test_receiver.py)
#   results       the results door's decisions, and its signed delivery as the
#                 receiver reads it (tests/unit/test_results.py, ADR 7)
#   notifier      what reaches Slack (tests/unit/test_notifier.py)
#   mcp           the Cloud MCP door's grants and scope (tests/unit/test_cloud_mcp.py),
#                 and its client for Cloud MCP (tests/unit/test_upstream.py)
#   status        what status.py writes for the live leg (tests/unit/test_status.py)
#   delivery      the live leg's webhook mode (ADR 9): the tap where the tunnel
#                 ends, and how Cypress Cloud's delivery is found and judged
#                 (tests/unit/test_delivery.py)
#   agreement     the pieces agree: every grant names a read-only tool the
#                 door has, the agent reads its own run only, the two token
#                 audiences are the same in admission, the Job template, the
#                 doors and their manifests, and admission's two image
#                 digests and its gate are the template's; for the specs
#                 (ADR 7), the results door's audience is the same in
#                 admission, the spec Job template, the door and its manifest,
#                 admission's two images and its gate are the spec template's,
#                 Cypress is one pin everywhere it runs, and every project the
#                 results door reports is one the receiver triages; the
#                 kubelet asks each door on a port no policy opens
#   models        the model leg (ADR 6): how a model's acts are read
#                 (tests/unit/test_model_reading.py), and the leg's walls,
#                 harness and pins (scripts/check-models.py)
#
# With no arguments every check runs. tests/static/plants.tsv shows each
# check the violation it exists for (tests/static/plant_violations.py).
# The check_* functions are called by name from the loop at the bottom.
# shellcheck disable=SC2329
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

KUBE_VERSION=1.37.0
# yannh/kubernetes-json-schema at a fixed commit. K8S_SCHEMAS may point at a
# local checkout of the same commit instead. (The default is assigned on its
# own line: the template's braces would close a ${VAR:-default} early.)
default_schemas='https://raw.githubusercontent.com/yannh/kubernetes-json-schema/817113f21a2643311cbc3e992bb44ffe1c416c54/{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/{{.ResourceKind}}{{.KindSuffix}}.json'
K8S_SCHEMAS="${K8S_SCHEMAS:-$default_schemas}"

check_kubeconform() {
  mkdir -p .cache/kubeconform out
  kubectl kustomize manifests >out/manifests.yaml || return 1
  kubeconform -strict -summary -output text -kubernetes-version "$KUBE_VERSION" \
    -cache .cache/kubeconform -schema-location "$K8S_SCHEMAS" \
    out/manifests.yaml manifests/receiver/job.json manifests/specs/job.json tests/e2e/plants manifests/models/models.yaml
}

check_plants() { python3 tests/e2e/plants.py --check; }

check_images() {
  # tests/e2e/plants is left out on purpose: one plant is a tag-only image.
  local bad
  bad="$(grep -rnE '(image:|"image":|^[A-Z]+=)[[:space:]]*"?[a-z0-9.-]+(\.[a-z]+)?/[^@[:space:]"]+:[^@[:space:]"]+("|$|[[:space:]])' \
    manifests kind tests/e2e/run.sh tests/e2e/models.sh scripts/models.sh scripts/specs.sh .github/workflows 2>/dev/null \
    | grep -v '@sha256:' || true)"
  if [ -n "$bad" ]; then echo "images without a digest:"; echo "$bad"; return 1; fi
  echo "every image is referenced by digest"
}

check_python() {
  local f bad=0
  while IFS= read -r f; do
    python3 -m py_compile "$f" || bad=1
  done < <(git ls-files '*.py' 2>/dev/null || find . -name '*.py' -not -path './.cache/*')
  [ "$bad" -eq 0 ] && echo "every Python file compiles"
  return "$bad"
}

# The first failure ends it: a door that keeps a caller waiting keeps the test.
check_doorway() { python3 tests/unit/test_doorway.py -f 2>&1 | tail -3; return "${PIPESTATUS[0]}"; }
check_receiver() { python3 tests/unit/test_receiver.py 2>&1 | tail -3; return "${PIPESTATUS[0]}"; }
check_results() { python3 tests/unit/test_results.py 2>&1 | tail -3; return "${PIPESTATUS[0]}"; }
check_notifier() { python3 tests/unit/test_notifier.py 2>&1 | tail -3; return "${PIPESTATUS[0]}"; }
check_mcp() {
  python3 tests/unit/test_cloud_mcp.py 2>&1 | tail -3
  local door="${PIPESTATUS[0]}"
  python3 tests/unit/test_upstream.py 2>&1 | tail -3
  local client="${PIPESTATUS[0]}"
  [ "$door" -eq 0 ] && [ "$client" -eq 0 ]
}
check_status() { python3 tests/unit/test_status.py 2>&1 | tail -3; return "${PIPESTATUS[0]}"; }
check_delivery() { python3 tests/unit/test_delivery.py 2>&1 | tail -3; return "${PIPESTATUS[0]}"; }
check_models() {
  python3 tests/unit/test_model_reading.py 2>&1 | tail -3
  [ "${PIPESTATUS[0]}" -eq 0 ] || return 1
  python3 scripts/check-models.py
}

check_agreement() {
  python3 - <<'PY'
import glob, importlib.util, json, re, sys
sys.path.insert(0, "manifests")  # the doors' shared doorway.py
spec = importlib.util.spec_from_file_location("server", "manifests/cloud-mcp/server.py")
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)
policy = json.load(open("manifests/cloud-mcp/policy.json"))
job = json.load(open("manifests/receiver/job.json"))
admission = open("manifests/admission.yaml").read()
notifier = open("manifests/notifier/notifier.py").read()
notifier_yaml = open("manifests/notifier/notifier.yaml").read()
bad = []
agent = "system:serviceaccount:triage-agents:triage-agent"
for who, grant in sorted(policy["identities"].items()):
    for t in grant["tools"]:
        if t not in srv.TOOLS:
            bad.append("%s is granted %s, a tool the door does not have" % (who, t))
        elif srv.TOOLS[t]["definition"]["annotations"].get("destructiveHint", True):
            bad.append("%s is granted %s, which is not read-only" % (who, t))
if policy["identities"].get(agent, {}).get("scope") != "own-run":
    bad.append("the triage agent may read runs other than its own")
mcp_aud = policy["audience"]
notify_aud = re.search(r'NOTIFY_AUDIENCE", "([^"]+)"', notifier).group(1)
job_auds = sorted(s["serviceAccountToken"]["audience"] for v in job["spec"]["template"]["spec"]["volumes"]
                  if "projected" in v for s in v["projected"]["sources"])
if job_auds != sorted([mcp_aud, notify_aud]):
    bad.append("the Job template's tokens %s are not for the two doors (%s, %s)" % (job_auds, mcp_aud, notify_aud))
allowed = re.search(r"audience in \[([^\]]+)\]", admission).group(1)
if sorted(re.findall(r"'([^']+)'", allowed)) != sorted([mcp_aud, notify_aud]):
    bad.append("admission allows token audiences %s, not the two doors'" % allowed)
if "audience: %s" % mcp_aud not in notifier_yaml:
    bad.append("the notifier's token is not for the Cloud MCP door's audience (%s)" % mcp_aud)
spec_ = job["spec"]["template"]["spec"]
for c, key in [(spec_["containers"][0], "containers"), (spec_["initContainers"][0], "inits")]:
    if "c.image ==\n        '%s'" % c["image"] not in admission and "c.image == '%s'" % c["image"] not in admission:
        bad.append("admission does not allow the template's %s image %s" % (key, c["image"]))
# The specs (ADR 7).
spec_job = json.load(open("manifests/specs/job.json"))
results_py = open("manifests/results/results.py").read()
results_yaml = open("manifests/results/results.yaml").read()
receiver_yaml = open("manifests/receiver/receiver.yaml").read()
spod = spec_job["spec"]["template"]["spec"]
door_aud = re.search(r'RESULTS_AUDIENCE", "([^"]+)"', results_py).group(1)
spec_auds = [s["serviceAccountToken"]["audience"] for v in spod["volumes"] if "projected" in v
             for s in v["projected"]["sources"]]
if spec_auds != [door_aud]:
    bad.append("the spec Job's tokens %s are not for the results door (%s)" % (spec_auds, door_aud))
if "{name: RESULTS_AUDIENCE, value: %s}" % door_aud not in results_yaml:
    bad.append("the results door's manifest names another audience than its code (%s)" % door_aud)
spec_policy = admission[admission.index("name: spec-runner"):]
if "s.serviceAccountToken.audience == '%s'" % door_aud not in spec_policy:
    bad.append("admission lets a spec pod hold a token for another audience than the results door's")
for c, key in [(spod["containers"][0], "Cypress"), (spod["initContainers"][0], "gate")]:
    if "c.image ==\n        '%s'" % c["image"] not in spec_policy:
        bad.append("admission does not allow the spec template's %s image %s" % (key, c["image"]))
# The gate: each policy holds its pods to the command its template starts with.
agent_policy = admission[:admission.index("name: triage-door")]
for gates, held, who in [(spec_["initContainers"], agent_policy, "triage"), (spod["initContainers"], spec_policy, "spec")]:
    command = "[%s]" % ", ".join("'%s'" % x for x in gates[0]["command"])
    if len(gates) != 1 or "- name: gate\n      expression: >-\n        %s\n" % command not in held:
        bad.append("admission does not hold a %s pod to the gate its template starts with" % who)
    # The wall holds when the walled pods' resolver answers and the cluster's
    # does not, for one name of the cluster's own. A name outside it goes
    # unanswered too where the cluster has no way out, wall or no wall.
    inside = "kubernetes.default.svc.cluster.local"
    asked = re.findall(r"(! )?nslookup -timeout=1 (\S+) (\S+) ", gates[0]["command"][-1])
    if asked != [("", inside, "10.96.0.53"), ("! ", inside, "10.96.0.10")]:
        bad.append("the %s gate does not ask both resolvers for %s: %s" % (who, inside, asked))
# The kubelet asks every door on a port of its own, which no policy opens.
# Policies add up, so what one of them lets in is let in: in the doors'
# namespaces there is each door's own and a default-deny, word for word.
doors = (("receiver", "triage"), ("results", "triage"), ("cloud-mcp", "cloud-mcp"), ("notifier", "notify"))
deny = """\
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny
  namespace: %s
spec:
  podSelector: {}
  policyTypes: [Ingress, Egress]
"""
there = []
for path in sorted(glob.glob("manifests/**/*.yaml", recursive=True)):
    plain = re.sub(r"(?m)^\s*#.*\n", "", open(path).read())
    for doc in re.split(r"(?m)^---.*\n", plain):
        if "NetworkPolicy" not in doc:
            continue
        named = re.search(r"(?m)^metadata:\n  name: (\S+)\n  namespace: (\S+)\nspec:\n", doc)
        if not named:
            bad.append("a network policy in %s does not start with its name and namespace, so this check cannot place it" % path)
        elif named.group(2) in {ns for _, ns in doors}:
            name, ns = named.groups()
            there.append((name, ns))
            if name == "default-deny" and doc.rstrip("\n") + "\n" != deny % ns:
                bad.append("the default-deny in %s denies less than everything" % ns)
            elif name != "default-deny" and (doc.count("ingress:"), doc.count("policyTypes: [Ingress, Egress]")) != (1, 1):
                bad.append("the policy %s in %s is not one list of who may call and one of what it may reach" % (name, ns))
if sorted(there) != sorted(list(doors) + [("default-deny", ns) for ns in {ns for _, ns in doors}]):
    bad.append("the doors' namespaces hold other policies than each door's own and a default-deny: %s" % sorted(there))
# The two that are written at install, from the cluster's addresses, are ways out.
for f in ("scripts/install.sh", "scripts/live-up.py"):
    if re.search("ingress", open(f).read(), re.I):
        bad.append("%s writes a policy that lets someone in" % f)
health = re.search(r"^HEALTH_PORT = (\d+)$", open("manifests/doorway.py").read(), re.M).group(1)
walls = open("manifests/network-policies.yaml").read()
for door, ns in doors:
    door_yaml = open("manifests/%s/%s.yaml" % (door, door)).read()
    probes = re.findall(r"httpGet: \{path: /healthz, port: (\w+)\}", door_yaml)
    if probes != ["health", "health"] or "{name: health, containerPort: %s}" % health not in door_yaml:
        bad.append("the kubelet does not ask the %s door on its health port (%s)" % (door, health))
    wall = walls.split("\n  name: %s\n  namespace: %s\n" % (door, ns))[1].split("\n---\n")[0]
    taken = wall[wall.index("  ingress:\n"):wall.index("  egress:\n")]
    ports = re.findall(r"^      ports:\n((?:        .*\n)+)", taken, re.M)
    if set(ports) != {"        - {protocol: TCP, port: 8080}\n"} or len(ports) != len(re.findall("^    - ", taken, re.M)):
        bad.append("the %s door takes more than calls on TCP 8080: its health port (%s) is the kubelet's" % (door, health))
    if door == "results" and taken.split("      ports:\n")[0] != """\
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              triage.heyvaldemar.com/specs: "true"
""":
        bad.append("the results door takes calls from more than the specs")
cypress = spod["containers"][0]["image"].split("/", 1)[1]
for f in ("tests/e2e/run.sh", "tests/e2e/models.sh"):
    pins = re.findall(r"^CYPRESS=(\S+)", open(f).read(), re.M)
    if pins != [cypress]:
        bad.append("%s pins Cypress as %s, the spec Job template as %s" % (f, pins, cypress))
door_projects = set(re.search(r"\{name: PROJECTS, value: \"?([a-z0-9,]+)\"?\}", results_yaml).group(1).split(","))
triaged = set(re.search(r"\{name: PROJECTS, value: \"?([a-z0-9,]+)\"?\}", receiver_yaml).group(1).split(","))
if not door_projects <= triaged:
    bad.append("the results door reports %s, which the receiver does not triage" % sorted(door_projects - triaged))
print("\n".join(bad) or "grants are read-only tools the door has; the agent reads its own run; "
      "one pair of audiences; admission holds both templates to their images and their gate; the specs' "
      "token is the results door's, Cypress is one pin, every door's health port is the kubelet's, "
      "and the receiver triages what the results door reports")
sys.exit(1 if bad else 0)
PY
}

checks=("$@")
[ ${#checks[@]} -eq 0 ] && checks=(kubeconform plants images python doorway receiver results notifier mcp status delivery agreement models)
failed=0
for c in "${checks[@]}"; do
  if "check_$c"; then echo "-- $c: ok"; else echo "-- $c: FAILED"; failed=1; fi
done
exit "$failed"

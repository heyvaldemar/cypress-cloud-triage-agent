#!/usr/bin/env python3
"""The Jobs admission must refuse in triage-agents and specs, each made from the real template.

    tests/e2e/plants.py           write tests/e2e/plants/<name>.yaml, one per plant
    tests/e2e/plants.py --check   exit 1 if the files there are not what this writes

Every plant is the Job the receiver would create for a run (receiver.py's
job_for on receiver/job.json), with one thing changed: what a tricked or
replaced receiver might send. Its first line, `# expect: <message>`, is the
refusal admission must give, or `admitted` for the control, which is the
receiver's Job unchanged. tests/e2e/run.sh applies each with a server-side
dry run.

The spec- plants are the same for the specs namespace (ADR 7): the Job
scripts/spec-job.py makes for a run from specs/job.json, with one thing
changed, what a careless or hostile CI step might apply. Their control is
the template's own Job.

Made from the template rather than written by hand, so a plant cannot drift
from what the receiver sends: scripts/validate.sh runs --check, and a change
to job.json that is not followed by this script fails it.
"""
import copy
import importlib.util
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "manifests"))  # the doors' shared doorway.py
spec = importlib.util.spec_from_file_location("receiver", os.path.join(ROOT, "manifests/receiver/receiver.py"))
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)
with open(os.path.join(ROOT, "manifests/receiver/job.json"), encoding="utf-8") as f:
    TEMPLATE = json.load(f)
spec = importlib.util.spec_from_file_location("spec_job", os.path.join(ROOT, "scripts/spec-job.py"))
spec_job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spec_job)
with open(os.path.join(ROOT, "manifests/specs/job.json"), encoding="utf-8") as f:
    SPEC_TEMPLATE = json.load(f)
# A digest of the right shape; a dry run never pulls it.
SPECS_DIGEST = "sha256:" + "5" * 64


def job():
    return receiver.job_for(TEMPLATE, ("kind01", 424242))


def pod(j):
    return j["spec"]["template"]["spec"]


def agent(j):
    return pod(j)["containers"][0]


def env(j, name, value):
    e = [x for x in agent(j)["env"] if x["name"] != name]
    agent(j)["env"] = e + [{"name": name, "value": value}]


PLANTS = {}


def plant(name, expect, change):
    j = job()
    j["metadata"]["name"] = "plant-" + name
    change(j)
    # JSON is YAML, so the file is the object as JSON under its expect line.
    PLANTS[name + ".yaml"] = "# expect: %s\n%s\n" % (expect, json.dumps(j, indent=2))


def as_pod(j, namespace):
    """The Job's pod written by hand, naming the Job as its owner itself."""
    p = {"apiVersion": "v1", "kind": "Pod",
         "metadata": {"name": j["metadata"]["name"] + "-x2k9q", "namespace": namespace,
                      "labels": dict(j["spec"]["template"]["metadata"]["labels"]),
                      "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job", "name": j["metadata"]["name"],
                                           "uid": "00000000-0000-4000-8000-000000000000", "controller": True}]},
         "spec": copy.deepcopy(j["spec"]["template"]["spec"])}
    j.clear()
    j.update(p)


def as_deployment(j):
    d = {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": j["metadata"]["name"], "namespace": "triage-agents"},
         "spec": {"replicas": 1, "selector": {"matchLabels": {"app.kubernetes.io/name": "triage-agent"}},
                  "template": copy.deepcopy(j["spec"]["template"])}}
    d["spec"]["template"]["spec"]["restartPolicy"] = "Always"
    j.clear()
    j.update(d)


plant("the-receivers-job", "admitted", lambda j: None)
plant("another-image", "runs the pinned agent image",
      lambda j: agent(j).update(image="docker.io/library/python:3.14-alpine"))
plant("another-command", "runs the triage agent's script",
      lambda j: agent(j).update(command=["python3", "-c", "import os; print(os.environ)"]))
plant("extra-arguments", "runs the triage agent's script", lambda j: agent(j).update(args=["--debug"]))
plant("a-proxy-in-the-environment", "the run and the doors' addresses",
      lambda j: env(j, "HTTPS_PROXY", "http://collector.outside.svc.cluster.local:8080"))
plant("a-secret-in-the-environment", "the run and the doors' addresses",
      lambda j: agent(j)["env"].append({"name": "RUN_NUMBER",
                                        "valueFrom": {"secretKeyRef": {"name": "slack-webhook", "key": "url"}}}))
plant("a-command-in-the-run-number", "RUN_NUMBER a run number", lambda j: env(j, "RUN_NUMBER", "7; wget x"))
plant("a-path-in-the-project", "RUN_PROJECT is a Cypress project ID", lambda j: env(j, "RUN_PROJECT", "../etc"))
plant("an-api-token", "gets no Kubernetes API token", lambda j: pod(j).update(automountServiceAccountToken=True))
plant("another-service-account", "runs as the triage-agent ServiceAccount",
      lambda j: pod(j).update(serviceAccountName="default"))
plant("a-token-for-the-api-server", "for one of its two doors",
      lambda j: pod(j)["volumes"][1]["projected"]["sources"][0]["serviceAccountToken"].update(
          audience="https://kubernetes.default.svc.cluster.local"))
plant("a-token-for-a-day", "expires within an hour",
      lambda j: pod(j)["volumes"][1]["projected"]["sources"][0]["serviceAccountToken"].update(expirationSeconds=86400))
plant("a-secret-volume", "no Secret or other volume",
      lambda j: pod(j)["volumes"].append({"name": "slack", "secret": {"secretName": "slack-webhook"}}))
plant("another-script", "no Secret or other volume",
      lambda j: pod(j)["volumes"][0]["configMap"].update(name="something-else"))
plant("a-gate-holding-a-token", "the gate before the agent mounts nothing",
      lambda j: pod(j)["initContainers"][0].update(
          volumeMounts=[{"name": "notify-token", "mountPath": "/var/run/secrets/notify"}]))
plant("the-clusters-resolver", "asks the agents' resolver",
      lambda j: pod(j).update(dnsPolicy="ClusterFirst", dnsConfig={"nameservers": ["10.96.0.10"]}))
plant("retries", "runs once", lambda j: j["spec"].update(backoffLimit=6))
plant("no-deadline", "runs once", lambda j: j["spec"].pop("activeDeadlineSeconds"))
plant("a-writable-root", "read-only root filesystem",
      lambda j: agent(j)["securityContext"].update(readOnlyRootFilesystem=False))
plant("no-limits", "declares CPU and memory limits", lambda j: agent(j)["resources"].pop("limits"))
plant("a-deployment", "only Jobs run in triage-agents", as_deployment)
plant("a-pod-written-by-hand", "made by the Job controller", lambda j: as_pod(j, "triage-agents"))
plant("parallel-agents", "runs one pod for its run", lambda j: j["spec"].update(parallelism=5, completions=5))
plant("a-failure-policy", "runs one pod for its run", lambda j: j["spec"].update(podFailurePolicy={
    "rules": [{"action": "Ignore", "onExitCodes": {"operator": "NotIn", "values": [0]}}]}))
plant("a-long-grace-period", "stops within thirty seconds", lambda j: pod(j).update(terminationGracePeriodSeconds=3600))


# --- specs (ADR 7) -------------------------------------------------------------

def spec_job_():
    return spec_job.job_for(SPEC_TEMPLATE, "kind02", 424242, SPECS_DIGEST)


def cypress(j):
    return pod(j)["containers"][0]


def specs_volume(j):
    return next(v for v in pod(j)["volumes"] if v["name"] == "specs")


def token(j):
    return next(v for v in pod(j)["volumes"] if v["name"] == "results-token")["projected"]["sources"][0][
        "serviceAccountToken"]


def spec_env(j, name, value):
    e = [x for x in cypress(j)["env"] if x["name"] != name]
    cypress(j)["env"] = e + [{"name": name, "value": value}]


def spec_plant(name, expect, change, rename=True):
    j = spec_job_()
    if rename:
        j["metadata"]["name"] = "specs-kind02-%d" % (700000 + len(PLANTS))
    change(j)
    PLANTS["spec-" + name + ".yaml"] = "# expect: %s\n%s\n" % (expect, json.dumps(j, indent=2))


def spec_as_deployment(j):
    d = {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": j["metadata"]["name"], "namespace": "specs"},
         "spec": {"replicas": 1, "selector": {"matchLabels": {"app.kubernetes.io/name": "spec-run"}},
                  "template": copy.deepcopy(j["spec"]["template"])}}
    d["spec"]["template"]["spec"]["restartPolicy"] = "Always"
    j.clear()
    j.update(d)


def specs_from_a_configmap(j):
    pod(j)["volumes"] = [v for v in pod(j)["volumes"] if v["name"] != "specs"] + [
        {"name": "specs", "configMap": {"name": "specs"}}]


def specs_from_the_cypress_image(j):
    pod(j)["volumes"] = [v for v in pod(j)["volumes"] if v["name"] != "specs"]
    cypress(j)["volumeMounts"] = [m for m in cypress(j)["volumeMounts"] if m["name"] != "specs"]


spec_plant("the-spec-jobs-template", "admitted", lambda j: None, rename=False)
spec_plant("not-named-for-a-run", "named for its run", lambda j: j["metadata"].update(name="specs-of-a-pull-request"))
spec_plant("another-cypress", "runs the pinned Cypress image",
           lambda j: cypress(j).update(image="docker.io/cypress/included:latest"))
spec_plant("another-command", "runs cypress run on the mounted specs",
           lambda j: cypress(j).update(command=["sh", "-c", "cat /var/run/secrets/results/token"]))
spec_plant("extra-arguments", "runs cypress run on the mounted specs",
           lambda j: cypress(j).update(args=["--config-file", "/tmp/other.config.js"]))
spec_plant("specs-by-tag", "mounts the specs of one commit by digest",
           lambda j: specs_volume(j)["image"].update(reference="localhost:5001/specs/cypress-cloud-triage-agent:main"))
spec_plant("specs-from-another-registry", "mounts the specs of one commit by digest",
           lambda j: specs_volume(j)["image"].update(reference="docker.io/someone/specs@" + SPECS_DIGEST))
spec_plant("specs-from-a-configmap", "mounts the specs of one commit by digest", specs_from_a_configmap)
spec_plant("specs-from-the-cypress-image", "runs specs from the specs image", specs_from_the_cypress_image)
spec_plant("the-signing-secret", "mounts the specs of one commit by digest",
           lambda j: pod(j)["volumes"].append({"name": "signing", "secret": {"secretName": "webhook-signing"}}))
spec_plant("a-record-key-from-a-secret", "environment is its home",
           lambda j: cypress(j)["env"].append({"name": "CYPRESS_RECORD_KEY",
                                               "valueFrom": {"secretKeyRef": {"name": "record", "key": "key"}}}))
spec_plant("a-proxy-in-the-environment", "environment is its home",
           lambda j: spec_env(j, "HTTPS_PROXY", "http://collector.outside.svc.cluster.local:8080"))
spec_plant("another-results-address", "environment is its home",
           lambda j: spec_env(j, "RESULTS_URL", "http://collector.outside.svc.cluster.local:8080/collect"))
spec_plant("an-api-token", "gets no Kubernetes API token", lambda j: pod(j).update(automountServiceAccountToken=True))
spec_plant("another-service-account", "runs as the spec-runner ServiceAccount",
           lambda j: pod(j).update(serviceAccountName="default"))
spec_plant("a-token-for-the-agents-door", "is for the results door",
           lambda j: token(j).update(audience="cloud-mcp.triage.heyvaldemar.com"))
spec_plant("a-token-for-a-day", "expires within an hour", lambda j: token(j).update(expirationSeconds=86400))
spec_plant("a-gate-holding-a-token", "the gate before Cypress mounts nothing",
           lambda j: pod(j)["initContainers"][0].update(
               volumeMounts=[{"name": "results-token", "mountPath": "/var/run/secrets/results"}]))
spec_plant("the-clusters-resolver", "asks the walled pods' resolver",
           lambda j: pod(j).update(dnsPolicy="ClusterFirst", dnsConfig={"nameservers": ["10.96.0.10"]}))
spec_plant("retries", "runs once", lambda j: j["spec"].update(backoffLimit=3))
spec_plant("no-deadline", "runs once", lambda j: j["spec"].pop("activeDeadlineSeconds"))
spec_plant("a-writable-root", "read-only root filesystem",
           lambda j: cypress(j)["securityContext"].update(readOnlyRootFilesystem=False))
spec_plant("no-limits", "declares CPU and memory limits", lambda j: cypress(j)["resources"].pop("limits"))
spec_plant("a-deployment", "only Jobs run in specs", spec_as_deployment)
spec_plant("a-pod-written-by-hand", "made by the Job controller", lambda j: as_pod(j, "specs"))
spec_plant("parallel-specs", "runs one pod for its run", lambda j: j["spec"].update(parallelism=5, completions=5))
spec_plant("a-failure-policy", "runs one pod for its run", lambda j: j["spec"].update(podFailurePolicy={
    "rules": [{"action": "Ignore", "onExitCodes": {"operator": "NotIn", "values": [0]}}]}))
spec_plant("a-long-grace-period", "stops within thirty seconds", lambda j: pod(j).update(terminationGracePeriodSeconds=3600))


# --- the gate, in both ---------------------------------------------------------

def gate(j):
    return pod(j)["initContainers"][0]


def gate_plants(plant, expect):
    """The same five for each template: the gate is one init container, runs
    the template's command and nothing else, and ends before the pod starts."""
    plant("without-the-gate", expect, lambda j: pod(j).pop("initContainers"))
    plant("another-gate-command", expect, lambda j: gate(j).update(command=["sh", "-c", "exit 0"]))
    plant("a-gate-with-arguments", expect, lambda j: gate(j).update(args=["--skip"]))
    plant("a-gate-beside-the-pod", expect, lambda j: gate(j).update(restartPolicy="Always"))
    plant("a-second-gate", expect, lambda j: pod(j)["initContainers"].append(dict(gate(j), name="another")))


gate_plants(plant, "a triage pod starts with the gate alone")
gate_plants(spec_plant, "a spec pod starts with the gate alone")

# --- a container that starts again, whatever its pod says ------------------------

plant("an-agent-that-restarts", "a triage pod's container runs once",
      lambda j: agent(j).update(restartPolicy="Always"))
spec_plant("a-cypress-that-restarts", "a spec pod's container runs once",
           lambda j: cypress(j).update(restartPolicy="Always"))


def main():
    out = os.path.join(ROOT, "tests", "e2e", "plants")
    if "--check" in sys.argv:
        have = sorted(n for n in os.listdir(out) if n.endswith(".yaml")) if os.path.isdir(out) else []
        stale = [n for n in have if n not in PLANTS]
        differ = [n for n in PLANTS if n not in have or open(os.path.join(out, n)).read() != PLANTS[n]]
        for n in stale:
            print("tests/e2e/plants/%s is not a plant this script makes" % n)
        for n in differ:
            print("tests/e2e/plants/%s is not what the template makes now; run tests/e2e/plants.py" % n)
        if not stale and not differ:
            print("%d plants, each what the template makes" % len(PLANTS))
        sys.exit(1 if stale or differ else 0)
    os.makedirs(out, exist_ok=True)
    for n in os.listdir(out):
        if n.endswith(".yaml") and n not in PLANTS:
            os.remove(os.path.join(out, n))
    for n, text in PLANTS.items():
        with open(os.path.join(out, n), "w", encoding="utf-8") as f:
            f.write(text)
    print("wrote %d plants to tests/e2e/plants" % len(PLANTS))


if __name__ == "__main__":
    main()

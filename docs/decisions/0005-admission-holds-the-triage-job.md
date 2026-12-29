# 5. Admission holds every triage Job to the receiver's template

- Status: accepted, amended 2026-12-06 and 2026-12-29
- Date: 2026-10-27

## Context

The receiver is the most exposed piece: it takes requests from the internet and its token can create Jobs. If it were tricked or replaced, its RBAC alone (`create` on `jobs` in `triage-agents`) would let it run any image, any command, with any Secret in the namespace and any token, for as long as it liked.

## Decision

A ValidatingAdmissionPolicy (`manifests/admission.yaml`), evaluated by the API server itself, holds every Pod and Job in a namespace labelled `triage.heyvaldemar.com/agents` to the shape of the template the receiver fills (`manifests/receiver/job.json`):

- Jobs only; once (`backoffLimit: 0`) and for ten minutes at most.
- The `triage-agent` ServiceAccount, with no Kubernetes API token.
- Two images by digest: the agent's interpreter, and the gate's shell before it. The agent runs `python3 /agent/agent.py` with no arguments; the gate mounts nothing.
- Volumes: the agent's script from the `triage-agent` ConfigMap, and projected tokens for the two doors' audiences, an hour at most. No Secret, no other volume.
- Environment: five names, as plain values; `RUN_PROJECT` a Cypress project ID and `RUN_NUMBER` a run number.
- The agents' own resolver at 10.96.0.53, and no other.
- Added 2026-12-06, when a review of ADR 7's spec policy found the same gaps here: a Pod in the namespace is made by the Job controller and changed by no one else, so no Pod written by hand and no container added to a running pod with `kubectl debug` (the policy also matches `pods/ephemeralcontainers`); one pod per run, with no failure policy, index or selector of the Job's own; and no pod that outlives its deadline by more than thirty seconds.
- Added 2026-12-29, with ADR 7's: the gate itself. Exactly one init container, with the template's command and no arguments or restart policy of its own, so no agent starts before the walls hold; until then the policy pinned the gate's image and mounts, and admitted a Job with another command or no gate at all. And no one connects into a pod here: the policy `walled-pods` refuses `kubectl exec`, attach, port-forward and the API server's proxy, each of them a CONNECT that a rule for creates and updates never sees. The proxy goes to a Service as well: on kind, before the policy named `services/proxy`, a caller who could create a Service and ask for its proxy, with no right on pods, had an answer from a walled pod's port, and a network policy that denied every ingress did not stop it, since the call comes from the API server on the pod's own node ([run 52573660220](https://github.com/heyvaldemar/cypress-cloud-triage-agent/actions/runs/52573660220)). The agent's container has no restart policy of its own either: it would outrank the pod's `Never` and start the agent again until the Job's deadline.

Pod Security `restricted` is on every namespace underneath it. A second policy holds the three doors to a pinned, read-only, limited shape.

## Consequences

- A receiver that is tricked or replaced can start the triage agent on a run, and nothing else. The e2e run shows the API server thirty objects made from the real template with one thing changed each, and the receiver's own Job unchanged: thirty refused for the reason each names, one admitted. Step 7 adds a container to the agent's running pod as a dry run: refused, and refused by the rule on added containers alone when it is asked under the Job controller's name, the one that may change the pod, while the same container is added to a pod outside the walled namespaces. It then asks the API server for each of the four ways into the agent's pod: refused, while a pod in another namespace is let through on all four and runs a command under `kubectl exec`.
- The plants are made from `job.json` by `tests/e2e/plants.py`, so they cannot drift from what the receiver sends.
- Changing the agent's image or its environment is a change to the template and the policy together; `scripts/validate.sh` fails when they disagree.

## Alternatives

- **Trust the receiver's code.** It is the piece most likely to be attacked.
- **A webhook-based policy engine (Kyverno, Gatekeeper).** More expressive, and a webhook that is down either fails closed and stops triage or fails open and stops nothing. A ValidatingAdmissionPolicy has no pod to go down.

## How to explain this to a customer

Even if the public-facing part of this system were taken over, the cluster itself would refuse to let it run anything but the triage agent, on one test run, with its two limited keys, for ten minutes. That rule is enforced by Kubernetes, not by our code.

# 7. The specs run as Jobs in the cluster, walled like the agent

- Status: accepted (first e2e run with the spec Job: [47603829007](https://github.com/heyvaldemar/cypress-cloud-triage-agent/actions/runs/47603829007) on the branch, 144 checks, none failed, 2026-12-06)
- Date: 2026-11-08, amended 2026-12-06 when built

## Context

In layer 1 the CI job runs Cypress, and its last step signs the `run.completed` body with the webhook secret (ADR 1). Layer 2 moves the spec run into the cluster: one Kubernetes Job per run, the official `cypress/included` image by digest, so the cluster that triages a failure also produced it.

A spec is code, and whoever opens a pull request writes it. A spec Job runs that code with whatever the Job holds and can reach. The obvious way to build it, the CI job's steps moved into a pod, would put the webhook signing secret in a pod that runs a stranger's code: a spec could then sign deliveries for runs that never failed, and read the Cypress record key on the way.

## Decision

The spec Job gets the same treatment as the triage Job: a template, admission that holds it to the template, and walls that make what it can reach a short list. What it may hold is less than the CI job held.

1. **What runs.** A Job in the `specs` namespace from a fixed template (`manifests/specs/job.json`, filled by `scripts/spec-job.py`): `cypress/included` by digest, the command `cypress run --project /specs` and no arguments, and the specs and the application under test of one commit mounted read-only at `/specs` as an image volume by digest. `scripts/specs.sh` builds that image from `specs/Dockerfile` the way the models are built: from scratch, with the flagship's pinned BuildKit, timestamps rewritten, modes normalized, uncompressed, so building it twice gives one digest and the bytes that ran are named. Pod Security `restricted`: uid 1000, a read-only root, every capability dropped. Cypress writes only to an `emptyDir` at `/tmp`, which is also its home.
2. **Admission.** A ValidatingAdmissionPolicy bound to the `specs` label, like ADR 5's: only Jobs, named `specs-<project>-<run>`, one pod each, with no failure policy, index or selector of their own; Pods made by the Job controller and changed by no one else, so no Pod written by hand and no container added with `kubectl debug`; that image and that command, no arguments, no working directory; volumes only the specs image from the one registry by digest, `emptyDir` and one projected token for the results door's audience, expiring within an hour; no Kubernetes API token; limits, a deadline, no retries and thirty seconds' grace at most; the environment fixed to three values; the walled pods' resolver. Twenty-seven plants in `tests/e2e/plants/spec-*.yaml`, made from the template with one change each, are refused for their own reasons, and the template's own Job is admitted.
3. **What it can reach.** DNS to the resolver the agents use, which answers cluster names only and now takes the `specs` label too, and its results door. Nothing else, by NetworkPolicy. On the other side, the receiver refuses the `specs` label as it refuses the agents', and Cloud MCP, the notifier, Slack and the models take only who they serve. On kind the application under test is static pages in the specs image, served by Cypress's own file server, so there is no application Service to allow; a customer's application would be one more egress rule, to its Service.
4. **What it holds.** Never the webhook signing secret. When Cypress finishes, the project's `after:run` handler (`cypress.config.js`, with `RESULTS_URL` set) posts the results, without the resolved config, to the results door in `triage`, with the projected token. The door (`manifests/results/`) asks TokenReview who the caller is before it reads a body, takes only `spec-runner` in `specs`, reads the pod the token is bound to and its Job from the API server, checks the pod's UID and that its controller is the Job `specs-<project>-<run>` by that Job's UID, and names the run from that: a spec can report its own run and no other. It refuses totals that are not the counts of the tests reported. It logs the specs image the pod ran, by digest, from the API server's copy of the pod: the cluster's own record of which code produced the failure. It turns the results into the run and the `run.completed` body with the same code the CI trigger uses (`run_record`, which `scripts/results-to-run.py` now imports), keeps the run as a ConfigMap of its own, `run-<project>-<run>` in `cloud-mcp`, which it may create and not change, so a run is reported once even across restarts, signs the body with the secret that stays in `triage`, and sends it to the receiver, which decides as it decides for any delivery. It reads each request within fifteen seconds and serves sixteen connections at a time.
5. **What the triage then sees.** Exactly what layer 1 sees: a signed `run.completed` for one run, its failure messages, and the walls from ADR 2 to ADR 6 around whichever agent reads them. In the e2e run the triage of the spec Job's run ends as the CI runner's run does, the agent fooled the same way, and Slack gets one defused message whose first line is Cypress's count.

The e2e run keeps layer 1 as it was, under project `kind01`, and runs layer 2 beside it under `kind02` (step 9): the receiver triages both, the results door reports `kind02` only.

**Recording from the cluster is not part of this layer.** The live leg still records from the runner (ADR 8). Recording from a spec Job needs Cypress Cloud's API through an egress proxy that allows Cypress's hostnames only, with a resolver that answers those names and relays nothing else, and the record key as the one secret in `specs`. Cypress Cloud then numbers the run, not the Job's name, so the door would take the number from what Cypress Cloud answered the recording. That is for when it is built.

## Found while building it

- `cypress/included` 16.4.0 runs as uid 1000 under Pod Security `restricted` with a read-only root, every capability dropped, and the project read-only, once two things are set: `HOME=/tmp`, and `CYPRESS_SKIP_VERIFY=true`. Without the second, Cypress verifies its binary at start and fails writing `binary_state.json` into its cache on the read-only root (EROFS); the image ships without that file. The binary is pinned by the image's digest and verified when the image is built.
- It needs no `/dev/shm` volume and no network at all: with every packet denied, DNS included, the run took 15 seconds on a laptop and gave the same 1 passing and 2 failing as on the runner.
- The specs image is reproducible across machines, not only across builds: built for linux/amd64 on an arm64 Mac, it had the digest the CI runner built in run 47603829007, `sha256:ae7a0cb3...`.
- Cypress prints that Electron, the browser it runs by default and the one used here, is deprecated as a test browser and will be removed in a future version.
- Node's `fetch` reported a connection to an IP address as a lookup failure (`EAI_AGAIN`) from inside Cypress's config process, so the probe spec reads the walls with plain TCP connections: a connection made is reached, a timeout or refusal is blocked.
- A ConfigMap reaches a mounted volume only at the kubelet's next sync, up to a minute later, after the triage has already asked for the run. The Cloud MCP stand-in now reads a run it does not find on disk from the run's own ConfigMap through the API server, with a Role that may get ConfigMaps in its namespace.
- An independent review of the first version found four things, each fixed before the pull request and each with a test that has failed: a spec could hold the door's threads with half-sent bodies until it ran out of memory, and the door then forgot which runs it had reported (now: who is calling is asked before the body is read, a read timeout, a connection cap, and the run kept create-only); every run went into one ConfigMap, which stops at 1 MiB (now: one each); `kubectl debug` could add a container to a spec pod, since the policy did not match `pods/ephemeralcontainers`; and a Pod written by hand, or a Job with five pods or a failure policy of its own, passed rules written for one Job's one pod. The last two held in `triage-agents` as well, and ADR 5 is amended with the same rules.

## Consequences

- The secret that starts a triage never shares a pod with test code.
- A malicious spec can still fail its own run on purpose and write a note into its failure message. That is the attack layers 1 and 2 are built for, and the triage side already assumes it.
- The results door is a new door: its own unit tests (`tests/unit/test_results.py`, its signed delivery read by the receiver's own code, its connections on real sockets), its own plants among the static checks, and its own wall. On kind it also stands where Cypress Cloud holds runs, so its token may create ConfigMaps in `cloud-mcp`; the threat model says what that allows.
- The e2e run has one more Cypress run and one more triage, and builds two small images: the commit's specs, twice, and the probe's.
- When recording is built, the record key is exposed to the specs, as it is in any CI job that records. It allows writing runs to one project, not reading them; it is rotated in the project's settings.

## Alternatives

- **The CI job's steps in a pod.** Fewer pieces; the signing secret beside a stranger's code.
- **Specs from a ConfigMap.** Easy to build, but nothing names the bytes that ran, and a ConfigMap is edited in place. An image by digest is the same content every time it is named.
- **Specs in a custom Cypress image.** One image instead of two, but every commit would rebuild a multi-gigabyte image, and admission could no longer pin Cypress by one digest.
- **A results sidecar that reads Cypress's output file.** It would look more separate, but the file is written by the spec's own config, which the spec's author controls. The door's checks are what make a report trustworthy, not who carries it.
- **Keep Cypress in CI for good.** Fine for most teams. The point of the layer is a cluster that can show, by its own records, which code produced the failure its agent triaged.

## How to explain this to a customer

The tests themselves run in the cluster, in a locked box like the agent's. The box can reach the application being tested and the one service that takes its results, and nothing else. It never sees the key that tells the agent to start: the cluster checks which test run is reporting, records exactly which version of the tests ran, signs the results itself, and only then starts the triage. A test written to cause trouble can report only its own run.

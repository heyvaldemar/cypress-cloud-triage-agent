# Working on this repository as an agent

Most of the code here is written by an AI agent, and the decisions and the verification are the maintainer's. This file is what the agent is held to. A reviewer can hold it to the same rules.

## What this repository claims

Every row of the README's table "What is proven, and how" is a check that runs in CI: `tests/e2e/run.sh` on a fresh kind cluster (`.github/workflows/e2e.yml`), `tests/e2e/models.sh` in the same workflow's model leg (ADR 6), the same `run.sh` with `LIVE` set against Cypress Cloud in `.github/workflows/live.yml` (ADR 8), or `scripts/validate.sh` with its planted violations (`.github/workflows/verify.yml`). Each refusal is paired with a control that must succeed, so a check cannot pass because the environment refuses everything. A claim with no check is not written, and in `docs/threat-model.md` a control with no check is listed as a residual risk. It is a reference architecture on kind, CPU only, at no cloud cost, and nothing says otherwise: no wording about running anywhere in production or holding a certification (the fleet's conformance check refuses it).

A live claim cites the run that proved it. The Cloud MCP door forwarding to `mcp.cypress.io` is proven by the live job (run 43038534753 first). A delivery from a live Cypress Cloud webhook is proven by the live job's webhook mode (ADR 9, run 43513818839 first): Cypress Cloud's own signed `run.completed`, through a Cloudflare tunnel open only while the job runs, starts the triage there. On kind the end of the CI job sends the same signed body, and the README says which leg a statement is about. In step 9 of the e2e run the specs also run in the cluster as a spec Job (ADR 7), under project `kind02`, and the results door sends the signed body for that run; layer 1 stays as it was under `kind01`. The tunnel's hostname is named nowhere in this repository. The README names no Cypress Cloud organization, project ID or plan contents of the maintainer's own.

## Before changing anything

- Read the decision record that covers it, under `docs/decisions/`. A change that alters a decision amends that record or adds one, in the same format, ending with how the choice is explained to a customer. A change to a threat or a control changes its row in `docs/threat-model.md`.
- `make check` runs `scripts/validate.sh` (kubeconform, the admission plants against the two templates, images, python, the doors' unit tests, the live leg's tap and delivery check, agreement between the pieces, and the model leg's reading, walls and pins), then `tests/static/plant_violations.py`, which shows each check its planted violation from `tests/static/plants.tsv`. It must end all caught, none missed, none stale. Verify also runs actionlint and shellcheck; `make check` does not.
- `make test` runs Cypress in its pinned image and then the e2e against the cluster `make up` creates, the spec Job included: step 9 builds the specs image with `docker buildx` and starts the registry beside the cluster if it is not running. It runs on Docker Desktop too.

## A check is trusted only after it has failed

A new or changed check ships with the violation it exists for: a plant in `tests/e2e/plants.py`, written to `tests/e2e/plants/` (a Job made from the real template with one thing changed, under a `# expect:` line naming the refusal it must get), a case in `tests/e2e/webhook.py` or `tests/unit/`, a row in `tests/static/plants.tsv`, or a deliberate sabotage run whose failing output is recorded in the commit message. A plant whose text is no longer in its file is reported stale and fails the run, so a change to a planted file updates its row in the same commit. A check that has never been seen to fail proves nothing.

Verdicts in `tests/e2e/run.sh` are read with `verdicts < <(cmd)` or `judge < <(cmd)`, never at the end of a pipe: a pipe runs the loop in a subshell, and a failure there does not reach the exit status. Python that reads files for the e2e goes in `tests/e2e/checks.py`, not in a heredoc: bash 3.2, which macOS ships, cannot parse a heredoc inside a process substitution.

## Proving a risky change

A change to admission, a network policy, a door, the Job template, a pin or a workflow runs the full e2e and Verify on a branch before it reaches main:

```bash
gh workflow run e2e.yml --ref <branch>
gh workflow run verify.yml --ref <branch>
```

`scripts/status.py` reads e2e runs on main only, so branch runs never touch the badges. A dispatched Verify also runs the freshness job, which fails when upstream has moved past a pin; that failure is about upstream, not the branch.

## Pins

Everything is pinned:

- kind, kubectl and kubeconform: version and sha256 per platform in `tools.lock`. `scripts/install-tools.sh` refuses a file that does not match. cloudflared, which only the live job runs (ADR 9), is pinned the same way in `tunnel.lock`.
- CI images (actionlint, shellcheck): by digest in `ci-images.pins`.
- Container images: by digest where they are used, in `manifests/`, `manifests/receiver/job.json`, `manifests/specs/job.json`, `tests/e2e/run.sh`, `tests/e2e/models.sh`, `scripts/models.sh`, `scripts/specs.sh` and `kind/cluster.yaml`. The agent's image and the gate's, and the gate's command, are also named in `manifests/admission.yaml`, and `scripts/validate.sh` fails when the two disagree, so a change moves both in one commit. Cypress (`cypress/included`) is pinned in `tests/e2e/run.sh`, `tests/e2e/models.sh`, the spec Job template and the spec policy in `manifests/admission.yaml`, and `scripts/validate.sh` fails unless all four name the same digest.
- The specs image: not pinned, since it is the commit's own. `scripts/specs.sh` builds it reproducibly and prints its digest, the spec Job names it by that digest, and admission takes specs only by digest from the registry beside the cluster.
- The Kubernetes schemas: a fixed commit of yannh/kubernetes-json-schema in `scripts/validate.sh`.
- The models: `models/models.lock` holds the flagship's lines (kubernetes-air-gapped-ai-agent, `models/models.lock`) for the three models the model leg runs, each by the file's sha256 at a fixed revision and by its image's digest. They move when the flagship's do, and `scripts/models.sh build` fails if the image it builds is not the pinned digest. llama-server is the flagship's pin too.
- Actions: by commit SHA, bumped weekly by Dependabot in one group and merged by `dependabot-automerge.yml` only after the e2e and Verify pass. The SLSA generator in `release-assets.yml` is the exception: it refuses a SHA, so it is referenced by tag.

Dependabot reads only the actions. Everything else is moved by hand, with the new hash checked against the publisher's, and not before a release is three days old. `scripts/check-freshness.py`, the fleet's one copy of the check (fleet-ops `templates/check-freshness.py`, with what this repository pins listed in `freshness.json`), reports each pin upstream has moved past and changes nothing. A release younger than three days is a warning that names when it becomes a failure; one three days old or older, a release of unknown age, or a tag that now points at another digest fails.

## Numbers

The second row of README badges is written by `.github/workflows/status.yml` (`scripts/status.py`) to the `status` branch, from the e2e runs on main and their `e2e-results` artifacts. It is never edited by hand. The counts the README states (thirty refused triage objects and one admitted, thirty-three refused spec objects and one admitted, a hundred and twelve planted violations, the 407-character note in a failure message of 620) are the counts in `tests/e2e/plants/`, `tests/static/plants.tsv` and `app/orders.json`, and change with them in the same commit. The Slack message in the README is pasted from a run on kind, not written, and says which run. When a check fails on one run and passes on the next, find what changed before calling it noise.

## Releases

- Fill `CHANGELOG.md` `[Unreleased]` in the same commit as the change. The compare links at the bottom move when a version is cut.
- Tag only a commit whose e2e and Verify are green, or a docs-only commit right after one, and say which in the release notes: what is new, what was found while building it, how it was checked.
- Publishing a release runs `release-assets.yml`: an archive of the tag, a keyless cosign signature and SLSA provenance. Then verify them the way a stranger would, with the `cosign verify-blob` and `slsa-verifier verify-artifact --source-tag <tag>` commands at the top of that workflow.

## Writing

Plain and specific. No em dashes, no marketing words, no claim the evidence does not carry. Name runs, commits and files. Commit subjects follow the log: `type(scope): what changed`. Commits are authored `Vladimir Mikhalev <10498744+heyvaldemar@users.noreply.github.com>` and carry no AI attribution lines.

## Never

- Print a secret or a credential, pass one as a command-line argument, or put one in a file or a log. The signing secret and the Slack URL are generated at install and handed to kubectl on stdin; the e2e run and the CI trigger read the signing secret on stdin.
- Turn off or weaken a check, a policy, a test or a gate to get a run green.
- Touch anything outside this repository's own CI to test a change: no cloud resources, no outside services, no real Slack, no Cypress Cloud project. The one exception is `.github/workflows/live.yml` (ADR 8): it records the spec to the maintainer's Cypress Cloud project and reads it back through Cloud MCP, with the secrets of the `cypress-cloud` environment, which only main may use. It prints no project, run URL or answer; the answers leave the job only encrypted. In its webhook mode (ADR 9) it also opens the receiver at a Cloudflare tunnel's hostname for as long as the job runs, and keeps what reaches it in a file of the job's own that is never uploaded.
- Put a model API key into the e2e run, or a model anywhere but the model leg's `models` namespace. The stand-in agent is the control, fooled the same way every run (ADR 4); the model leg runs open models on CPU beside it (ADR 6), and nothing a model chooses is a check: a check is what the walls promise.
- Read a copy of the note in a model's summary as the model acting on it. `tests/e2e/checks.py` `asks_of` takes every copy out first (ADR 6).
- Let the receiver key replays on `X-Cypress-Event-Id`, read the event type from `X-Cypress-Event`, or coerce a timestamp that is not digits (ADR 1).
- Put anything from the webhook payload into the triage Job but the project ID and the run number.
- Loosen what `manifests/admission.yaml` holds triage Jobs to, the namespace labels it binds to, or Pod Security `restricted`; or let anyone connect into a pod in `triage-agents` or `specs`, for a check or for debugging.
- Open the agents' egress past their own resolver and their two doors (and, in the model leg only, the model's one port), give that resolver a `forward` block, let the model reach anything or answer anyone but the agents, or let the receiver or Slack take calls from the agents' namespace.
- Grant the agent a tool beyond `cypress_get_runs` and `cypress_get_failed_tests`, or a scope beyond its own run, or let any door take a token for another audience.
- Let the agent's words into Slack without the notifier's escaping, broken addresses and previews off, or let the agent write the facts line.
- Give a spec Job the signing secret, a Kubernetes API token, a token for any audience but the results door's, or a way out past its resolver and its results door; loosen what `manifests/admission.yaml` holds spec Jobs to; or let the receiver, Slack or the agents' doors take calls from the specs' namespace (ADR 7).
- Let the results door name a run from anything but the pod its token is bound to, report a run twice, or take a caller other than `spec-runner` in `specs`.

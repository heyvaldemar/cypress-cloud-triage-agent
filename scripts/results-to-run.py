#!/usr/bin/env python3
"""Turn a Cypress run's results into what Cypress Cloud would hold and send.

    scripts/results-to-run.py RESULTS PROJECT_ID RUN_NUMBER OUT_DIR

RESULTS is the after:run file cypress.config.js writes
(out/cypress-results.json). Two files come out:

  OUT_DIR/run.json            the run as the Cloud MCP stand-in serves it:
                              the summary cypress_get_runs returns and the
                              per-test results cypress_get_tests and
                              cypress_get_failed_tests return
  OUT_DIR/run-completed.json  the run.completed webhook body, version 1, with
                              the fields docs.cypress.io lists for it

On kind there is no Cypress Cloud, so this file is the system of record.
With a recorded run the real Cloud holds the same failures, and the real
webhook carries the same body.
"""
import importlib.util
import json
import os
import sys

# The conversion is the results door's own (manifests/results/results.py,
# ADR 7), so a run the CI job hands in and a run a spec Job hands in are
# turned into the same record and the same body.
_manifests = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "manifests")
sys.path.insert(0, _manifests)  # the doors' shared doorway.py
_spec = importlib.util.spec_from_file_location("results", os.path.join(_manifests, "results", "results.py"))
results_door = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(results_door)


def main(results_path, project_id, run_number, out_dir):
    if not results_door.PROJECT_ID.fullmatch(project_id):
        sys.exit("a Cypress project ID is six lowercase letters and digits: %r" % project_id)
    with open(results_path, encoding="utf-8") as f:
        results = json.load(f)
    run, body = results_door.run_record(results, project_id, run_number, ci=os.environ)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "run.json"), "w", encoding="utf-8") as f:
        json.dump(run, f, indent=2)
    with open(os.path.join(out_dir, "run-completed.json"), "w", encoding="utf-8") as f:
        json.dump(body, f, separators=(",", ":"))
    s = run["summary"]
    print("run %s/%d: %s, %d of %d failed" % (project_id, s["runNumber"], s["status"], s["totalFailed"],
                                              s["totalTests"] or 0))

if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    main(*sys.argv[1:])

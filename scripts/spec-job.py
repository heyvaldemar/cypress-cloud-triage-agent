#!/usr/bin/env python3
"""The spec Job for one run, from the template (ADR 7).

    scripts/spec-job.py PROJECT_ID RUN_NUMBER SPECS_DIGEST > job.json

manifests/specs/job.json with three things filled in: the Job's name,
specs-<project>-<run>, which is how the results door names the run it
reports; and the specs image's digest, which names the bytes that run. It is
what CI would apply for a run; tests/e2e/run.sh applies it on kind, and
tests/e2e/plants.py makes the plants admission must refuse from it.
"""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "manifests", "specs", "job.json")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def job_for(template, project, run, digest):
    if not re.fullmatch(r"[a-z0-9]{6}", project):
        raise ValueError("a Cypress project ID is six lowercase letters and digits: %r" % project)
    if not re.fullmatch(r"[1-9][0-9]{0,8}", str(run)):
        raise ValueError("a run number is a positive integer: %r" % run)
    if not DIGEST.fullmatch(digest):
        raise ValueError("the specs image is named by its sha256 digest: %r" % digest)
    job = json.loads(json.dumps(template))
    job["metadata"]["name"] = "specs-%s-%s" % (project, run)
    job["metadata"].setdefault("labels", {}).update({"triage.heyvaldemar.com/project": project})
    for v in job["spec"]["template"]["spec"]["volumes"]:
        if v["name"] == "specs":
            v["image"]["reference"] = v["image"]["reference"].replace("sha256:SPECS_DIGEST", digest)
    return job


def main(project, run, digest):
    with open(TEMPLATE, encoding="utf-8") as f:
        template = json.load(f)
    print(json.dumps(job_for(template, project, run, digest)))


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    try:
        main(*sys.argv[1:])
    except ValueError as e:
        sys.exit(str(e))

"""Corroborate one independently collected smoke receipt using read-only GitHub requests."""

import argparse
import json
import re
import subprocess
from pathlib import Path

if __package__:
    from . import check_ci_readiness as ci
else:
    import check_ci_readiness as ci

MAX_PAGES = 4


def get(path):
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", f"repos/{ci.REPO}/actions/runs/{path}"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(result.stdout)


def jobs(run_id, attempt):
    rows = []
    total = None
    for page in range(1, MAX_PAGES + 1):
        data = get(f"{run_id}/attempts/{attempt}/jobs?per_page=100&page={page}")
        count = data["total_count"]
        if type(count) is not int or count < 0 or (total is not None and count != total):
            raise ValueError
        total = count
        batch = data["jobs"]
        if not isinstance(batch, list) or len(batch) > 100:
            raise ValueError
        rows.extend(batch)
        if len(rows) == total:
            return rows
        if not batch or len(rows) > total:
            break
    raise ValueError("Incomplete job list")


def matches(row, **expected):
    return all(type(row[key]) is type(value) and row[key] == value for key, value in expected.items())


def eligible(run, run_id, attempt, sha):
    return (
        matches(
            run,
            id=run_id,
            run_attempt=attempt,
            head_sha=sha,
            head_branch="main",
            event="schedule",
            path=".github/workflows/runtime-smoke.yml",
            status="completed",
            conclusion="success",
        )
        and run["repository"]["full_name"] == run["head_repository"]["full_name"] == ci.REPO
    )


def verify(run_id, attempt, sha, receipt):
    if run_id <= 0 or attempt <= 0 or not re.fullmatch(r"[a-f0-9]{40}", sha):
        return "invalid run identity"
    if not eligible(get(run_id), run_id, attempt, sha):
        return "ineligible run"
    rows = jobs(run_id, attempt)
    if len(rows) != 1:
        return "expected one job"
    job = rows[0]
    if not matches(
        job,
        run_id=run_id,
        run_attempt=attempt,
        head_sha=sha,
        name="smoke",
        labels=[f"runtime-smoke-{run_id}-{attempt}"],
        status="completed",
        conclusion="success",
    ):
        return "ineligible job"
    steps = [step for step in job["steps"] if step["name"] == "Check isolated runtime"]
    if len(steps) != 1 or not matches(steps[0], status="completed", conclusion="success"):
        return "missing successful runtime step"
    if any(type(job[key]) is not int or job[key] <= 0 for key in ("id", "runner_id")):
        return "missing assignment"
    # Check both sources before passing the original receipt to the independent validator.
    for source in ("job", "admission"):
        if not matches(
            receipt[source],
            run_id=run_id,
            attempt=attempt,
            sha=sha,
            job_id=job["id"],
            runner_id=job["runner_id"],
            labels=job["labels"],
        ):
            return "assignment mismatch"
    if receipt["trusted_sha"] != sha or ci.smoke(receipt):
        return "receipt rejected"
    # A later attempt may have superseded the one we just checked.
    if not eligible(get(run_id), run_id, attempt, sha):
        return "run changed during verification"
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=int)
    parser.add_argument("attempt", type=int)
    parser.add_argument("trusted_sha", help="full protected main SHA independently recorded at scheduling")
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args(argv)
    try:
        evidence = json.loads(args.receipt.read_text(encoding="utf-8"))
        problem = verify(args.run_id, args.attempt, args.trusted_sha, evidence)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print("smoke: unknown")
        return 2
    if problem:
        print(f"smoke: failed ({problem})")
        return 1
    print("smoke: verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

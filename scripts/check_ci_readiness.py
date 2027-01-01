"""Read-only comparison of main checks and independently supplied smoke evidence."""

import argparse
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path

REPO = "alexhawat/my-ci"
TEMPLATE = Path(__file__).resolve().parents[1] / ".github/rulesets/protect-main.json"
CHECKS = (
    "CI gate",
    "mergeCraft review",
    "CodeQL (actions)",
    "CodeQL (python)",
    "CodeQL (javascript-typescript)",
)
CASES = ("ordinary", "docs", "promotion")
STAGES = (
    "PASS nested Docker --privileged",
    "PASS nested Docker --runtime=sysbox-runc",
    "PASS smoke_parallel.py",
    "PASS smoke_sysbox.py",
    "PASS smoke.py",
    "PASS smoke_artifacts.py",
    "PASS cleanup",
)


def compare(source, pairs, expected=CHECKS):
    seen = defaultdict(list)
    for name, app in pairs:
        seen[name].append(app)
    errors = []
    for name in expected:
        if not seen[name]:
            errors.append(f"{source}: missing {name}")
        elif len(seen[name]) > 1:
            errors.append(f"{source}: duplicate {name}")
        elif seen[name] != [15368]:
            errors.append(f"{source}: wrong source {name}")
    return errors


def rules(pages, source="main"):
    if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
        raise ValueError
    return compare(
        source,
        (
            (check["context"], check.get("integration_id"))
            for page in pages
            for rule in page
            if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]
        ),
    )


def unpack(pages, key):
    rows = [row for page in pages for row in page[key]]
    if not pages or any(page["total_count"] != len(rows) for page in pages):
        raise ValueError
    return rows


def policy(data):
    errors = rules([json.loads(TEMPLATE.read_text())["rules"]], "template")
    errors.extend(rules(data["rules"]))
    for case in CASES:
        jobs = unpack(data[case], "check_runs")
        expected = [name for name in CHECKS if case == "promotion" or name != "mergeCraft review"]
        errors.extend(compare(case, ((job["name"], (job["app"] or {}).get("id")) for job in jobs), expected))
    return errors


def api(path):
    result = subprocess.run(
        ["gh", "api", "--method", "GET", "--paginate", "--slurp", f"repos/{REPO}/{path}"],
        check=True,
        capture_output=True,
        timeout=90,
    )
    return json.loads(result.stdout)


def live_rules():
    return rules(api("rules/branches/main?per_page=100"))


def emitted(number, head, base):
    # Push and PR runs can share a SHA. Only accept suites tied to this PR.
    sha = head["sha"]
    runs = unpack(api(f"actions/runs?head_sha={sha}&per_page=100"), "workflow_runs")
    suites = {}
    for run in runs:
        if run["event"] not in ("pull_request", "pull_request_target"):
            continue
        if run["head_sha"] != sha or run["head_branch"] != head["ref"]:
            continue
        if not any(
            pr["number"] == number and pr["base"]["ref"] == base and pr["head"]["sha"] == sha
            for pr in run["pull_requests"]
        ):
            continue
        suites[run["check_suite_id"]] = (run["event"], run["path"])
    if not suites:
        raise ValueError
    jobs = unpack(api(f"commits/{sha}/check-runs?filter=latest&per_page=100"), "check_runs")
    found = []
    for job in jobs:
        suite = job["check_suite"]["id"]
        name = job["name"]
        if suite not in suites or name not in CHECKS:
            continue
        workflow = {"CI gate": "ci", "mergeCraft review": "mergecraft"}.get(name, "codeql")
        event = "pull_request_target" if workflow == "mergecraft" else "pull_request"
        if suites[suite] != (event, f".github/workflows/{workflow}.yml"):
            raise ValueError
        found.append(job)
    return [{"total_count": len(found), "check_runs": found}]


def live_policy(prs):
    data = {"rules": api("rules/branches/main?per_page=100")}
    if len(set(prs)) != 3 or min(prs) <= 0:
        raise ValueError
    for case, number in zip(CASES, prs, strict=True):
        path = f"pulls/{number}"
        (pr,) = api(path)
        head = pr["head"]
        sha = head["sha"]
        if not re.fullmatch("[0-9a-f]{40}", sha) or head["repo"]["full_name"] != REPO:
            raise ValueError
        if case == "promotion":
            if head["ref"] != "test" or pr["base"]["ref"] != "main":
                raise ValueError
        else:
            files = [file["filename"] for page in api(path + "/files?per_page=100") for file in page]
            if not files or len(files) != pr["changed_files"] or pr["base"]["ref"] != "test":
                raise ValueError
            if all(name.startswith("docs/") or name.endswith(".md") for name in files) != (case == "docs"):
                raise ValueError
        data[case] = emitted(number, head, pr["base"]["ref"])
        latest = api(path)[0]
        if latest["head"]["sha"] != sha or latest["base"]["ref"] != pr["base"]["ref"]:
            raise ValueError
    return policy(data)


def smoke(data):
    job = data["job"]
    if job != data["admission"]:
        return ["assignment mismatch"]
    for field in ("job_id", "runner_id", "run_id", "attempt"):
        if type(job[field]) is not int or job[field] <= 0:
            return ["invalid identity"]
    sha = data["trusted_sha"]
    expected = dict(
        repository=REPO,
        workflow=".github/workflows/runtime-smoke.yml",
        event="schedule",
        ref="refs/heads/main",
        sha=sha,
        labels=[f"runtime-smoke-{job['run_id']}-{job['attempt']}"],
        environment="runtime-smoke",
    )
    if not re.fullmatch("[0-9a-f]{40}", sha) or any(job[k] != v for k, v in expected.items()):
        return ["untrusted job"]
    required = dict(
        status="completed",
        conclusion="success",
        run_status="completed",
        run_conclusion="success",
        branches=["main"],
        token_scopes=["runtime-smoke"],
        jobs_on_vm=[job["job_id"]],
        stages=list(STAGES),
    )
    errors = [key for key, value in required.items() if data.get(key) != value]
    return errors + [
        key
        for key in ("admitted_before_steps", "ephemeral", "deregistered", "destroyed")
        if data.get(key) is not True
    ]


def report(name, check):
    try:
        errors = check()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, subprocess.SubprocessError):
        print(f"{name}: unknown")
        return False
    print(f"{name}: " + (", ".join(errors) if errors else "verified"))
    return not errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--policy", type=Path)
    source.add_argument("--prs", type=int, nargs=3, metavar=("ORDINARY", "DOCS", "PROMOTION"))
    source.add_argument("--rules-only", action="store_true")
    parser.add_argument("--smoke", type=Path)
    args = parser.parse_args()
    if args.rules_only:
        return int(not report("effective checks", live_rules))
    checks = report(
        "policy",
        lambda: policy(json.loads(args.policy.read_text())) if args.policy else live_policy(args.prs),
    )
    runtime = report("smoke", lambda: smoke(json.loads(args.smoke.read_text()) if args.smoke else {}))
    return int(not (checks and runtime))


if __name__ == "__main__":
    raise SystemExit(main())

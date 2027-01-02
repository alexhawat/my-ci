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
        elif type(seen[name][0]) is not int or seen[name][0] != 15368:
            errors.append(f"{source}: wrong source {name}")
    return errors


def rules(pages, source="main"):
    if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
        raise ValueError
    checks = [
        rule["parameters"] for page in pages for rule in page if rule["type"] == "required_status_checks"
    ]
    errors = compare(
        source,
        (
            (check["context"], check.get("integration_id"))
            for params in checks
            for check in params["required_status_checks"]
        ),
    )
    if any(
        params["strict_required_status_checks_policy"] is not True
        and any(item["context"] in CHECKS for item in params["required_status_checks"])
        for params in checks
    ):
        errors.append(f"{source}: strict checks disabled")
    return errors


def positive(value):
    # JSON booleans compare equal to integers in Python.
    if type(value) is not int or value <= 0:
        raise ValueError
    return value


def unpack(pages, key):
    if not isinstance(pages, list) or not pages or any(not isinstance(page[key], list) for page in pages):
        raise ValueError
    rows = [row for page in pages for row in page[key]]
    if any(type(page["total_count"]) is not int or page["total_count"] != len(rows) for page in pages):
        raise ValueError
    return rows


def identity(pr, case):
    head = pr["head"]
    base = pr["base"]["ref"]
    if (
        head["repo"]["full_name"] != REPO
        or not re.fullmatch("[0-9a-f]{40}", head["sha"])
        or not isinstance(head["ref"], str)
        or not head["ref"]
        or type(pr["draft"]) is not bool
        or base != ("main" if case == "promotion" else "test")
        or (case == "promotion" and head["ref"] != "test")
    ):
        raise ValueError
    return positive(pr["number"]), head["sha"], head["ref"], base, pr["draft"]


def check_sample(case, data):
    pr = data["pr"]
    number, sha, branch, base, draft = identity(pr, case)
    if draft:
        return [f"{case}: draft"]
    if case != "promotion":
        files = [file["filename"] for page in data["files"] for file in page]
        if len(files) != positive(pr["changed_files"]) or any(not isinstance(f, str) or not f for f in files):
            raise ValueError
        if all(name.startswith("docs/") or name.endswith(".md") for name in files) != (case == "docs"):
            raise ValueError

    # A branch push or manual run can share a PR's exact SHA and check names.
    suites = {}
    for run in unpack(data["runs"], "workflow_runs"):
        if run["event"] not in ("pull_request", "pull_request_target"):
            continue
        if run["head_sha"] != sha or run["head_branch"] != branch:
            continue
        if not any(
            positive(link["number"]) == number and link["base"]["ref"] == base and link["head"]["sha"] == sha
            for link in run["pull_requests"]
        ):
            continue
        suite = positive(run["check_suite_id"])
        if suite in suites:
            raise ValueError
        suites[suite] = (run["event"], run["path"])
    if not suites:
        raise ValueError

    expected = [name for name in CHECKS if case == "promotion" or name != "mergeCraft review"]
    pairs = []
    errors = []
    for job in unpack(data["jobs"], "check_runs"):
        name = job["name"]
        if name not in expected:
            continue
        suite = positive(job["check_suite"]["id"])
        if suite not in suites:
            continue
        pairs.append((name, (job["app"] or {}).get("id")))
        workflow = {"CI gate": "ci", "mergeCraft review": "mergecraft"}.get(name, "codeql")
        event = "pull_request_target" if workflow == "mergecraft" else "pull_request"
        if suites[suite] != (event, f".github/workflows/{workflow}.yml"):
            errors.append(f"{case}: wrong workflow {name}")
        elif job["head_sha"] != sha:
            errors.append(f"{case}: wrong head {name}")
        elif job["status"] != "completed":
            errors.append(f"{case}: incomplete {name}")
        elif job["conclusion"] != "success":
            errors.append(f"{case}: unsuccessful {name}")
    return errors + compare(case, pairs, expected)


def policy(data):
    errors = rules([json.loads(TEMPLATE.read_text())["rules"]], "template")
    errors.extend(rules(data["rules"]))
    if len({positive(data[case]["pr"]["number"]) for case in CASES}) != len(CASES):
        raise ValueError
    for case in CASES:
        errors.extend(check_sample(case, data[case]))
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


def live_policy(prs):
    data = {"rules": api("rules/branches/main?per_page=100")}
    if len({positive(number) for number in prs}) != len(CASES):
        raise ValueError
    for case, number in zip(CASES, prs, strict=True):
        path = f"pulls/{number}"
        (pr,) = api(path)
        before = identity(pr, case)
        if before[0] != number:
            raise ValueError
        sha = pr["head"]["sha"]
        sample = {"pr": pr}
        if case != "promotion":
            sample["files"] = api(path + "/files?per_page=100")
        sample["runs"] = api(f"actions/runs?head_sha={sha}&per_page=100")
        sample["jobs"] = api(f"commits/{sha}/check-runs?filter=latest&per_page=100")
        (latest,) = api(path)
        if identity(latest, case) != before:
            raise ValueError
        data[case] = sample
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
    if args.rules_only and args.smoke:
        parser.error("--smoke requires --prs or --policy")
    if args.rules_only:
        return int(not report("effective checks", live_rules))
    checks = report(
        "policy",
        lambda: policy(json.loads(args.policy.read_text())) if args.policy else live_policy(args.prs),
    )
    if not args.smoke:
        print("smoke: not requested")
        return int(not checks)
    runtime = report("smoke", lambda: smoke(json.loads(args.smoke.read_text())))
    return int(not (checks and runtime))


if __name__ == "__main__":
    raise SystemExit(main())

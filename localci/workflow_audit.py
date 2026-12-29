"""Deterministic GitHub Actions workflow hygiene audits for configured repositories."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from localci.policy import workflow

Status = Literal["pass", "fail", "n_a"]
Finding = dict[str, str]

SHA_SUFFIX = re.compile(r"@[0-9a-f]{40}\b", re.I)
LOCAL_USES = re.compile(r"^\./")
DOCKER_USES = re.compile(r"^docker://", re.I)
DEP_STEP = re.compile(
    r"setup-(?:node|python|uv|go|java|ruby)|npm ci|pip install|uv sync|poetry install|"
    r"bundle install|yarn install|pnpm install",
    re.I,
)
BUILD_STEP = re.compile(
    r"cargo build|mvn |gradle |make\b|go build|docker build",
    re.I,
)
TEST_HINT = re.compile(r"\btest\b|pytest|jest|vitest|mocha|cargo test", re.I)
CHECKOUT_USES = re.compile(r"actions/checkout\b", re.I)
CACHE_USES = re.compile(r"actions/cache\b", re.I)
FULL_DEPTH = re.compile(r"""^[^#]*\bfetch-depth["']?:\s*["']?0\b""")
PATHS_FILTER = re.compile(r"dorny/paths-filter|changed-files|tj-actions/changed-files", re.I)
# These two cache unless a workflow turns it off.
CACHES_BY_DEFAULT = re.compile(r"actions/setup-go@|astral-sh/setup-uv@", re.I)
PIN_THRESHOLD = 0.95


@dataclass
class WorkflowDoc:
    path: str
    text: str
    data: dict
    lines: list[str] = field(init=False)

    def __post_init__(self):
        self.lines = self.text.splitlines()


def _status(passing: bool, applicable: bool) -> Status:
    if not applicable:
        return "n_a"
    return "pass" if passing else "fail"


def _jobs(doc: WorkflowDoc) -> list[tuple[str, dict]]:
    jobs = doc.data.get("jobs")
    if not isinstance(jobs, dict):
        return []
    return [(name, job) for name, job in jobs.items() if isinstance(job, dict)]


def _steps(job: dict) -> list[dict]:
    steps = job.get("steps")
    if not isinstance(steps, list):
        return []
    return [step for step in steps if isinstance(step, dict)]


def _uses_value(step: dict) -> str | None:
    uses = step.get("uses")
    return uses if isinstance(uses, str) else None


def _third_party_uses(uses: str) -> bool:
    if LOCAL_USES.match(uses) or DOCKER_USES.match(uses):
        return False
    if "@" not in uses:
        return False
    return "/" in uses.split("@", 1)[0]


def _pinned(uses: str) -> bool:
    return bool(SHA_SUFFIX.search(uses))


def _step_uses_cache(step: dict) -> bool:
    uses = _uses_value(step)
    if not uses:
        return False
    if CACHE_USES.search(uses):
        return True
    with_block = step.get("with")
    options = with_block if isinstance(with_block, dict) else {}
    # setup-node and setup-python name the package manager (``cache: npm``).
    values = [
        options[key]
        for key in ("cache", "enable-cache", "cache-dependencies", "go-cache", "gradle-cache")
        if key in options
    ]
    if values:
        return any(str(value).strip().casefold() not in {"", "false"} for value in values)
    return bool(CACHES_BY_DEFAULT.search(uses))


def _job_text(job: dict) -> str:
    """What this job's own steps use and run; other jobs in the file do not count."""
    return "\n".join(
        str(step[key]) for step in _steps(job) for key in ("uses", "run") if isinstance(step.get(key), str)
    )


def _job_needs_caching(job: dict) -> bool:
    return bool(DEP_STEP.search(_job_text(job)))


def _job_needs_build_cache(job: dict) -> bool:
    return bool(BUILD_STEP.search(_job_text(job)))


def _workflow_triggers_pr(data: dict) -> bool:
    events = data.get("on") or {}
    if events == "pull_request":
        return True
    if isinstance(events, list):
        return "pull_request" in events
    if isinstance(events, dict):
        return "pull_request" in events
    return False


def _has_change_scope(data: dict, doc: WorkflowDoc) -> bool:
    events = data.get("on") or {}
    if isinstance(events, dict):
        for key in ("pull_request", "push"):
            trigger = events.get(key)
            if isinstance(trigger, dict) and ("paths" in trigger or "paths-ignore" in trigger):
                return True
    return bool(PATHS_FILTER.search(doc.text))


def _checkout_fetch_depth(step: dict, doc: WorkflowDoc, step_index: int, job_name: str) -> int | None:
    uses = _uses_value(step)
    if not uses or not CHECKOUT_USES.search(uses):
        return None
    with_block = step.get("with")
    if isinstance(with_block, dict) and "fetch-depth" in with_block:
        try:
            return int(with_block["fetch-depth"])
        except (TypeError, ValueError):
            return 0
    return 1


def _checkout_depth_comment_ok(doc: WorkflowDoc, line_no: int) -> bool:
    # Comments only: the setting itself always says "fetch-depth".
    window = doc.lines[max(0, line_no - 8) : line_no + 1]
    joined = "\n".join(line.partition("#")[2] for line in window).casefold()
    return any(
        token in joined
        for token in (
            "full history",
            "fetch-depth",
            "shallow",
            "every commit",
            "release test",
            "git log",
            "git blame",
        )
    )


def check_dependency_caching(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = False
    for doc in docs:
        for job_name, job in _jobs(doc):
            if not _job_needs_caching(job):
                continue
            applicable = True
            if any(_step_uses_cache(step) for step in _steps(job)):
                continue
            findings.append(
                {
                    "file": doc.path,
                    "job": job_name,
                    "detail": "Dependency or setup steps found without actions/cache or setup-* cache options",
                }
            )
    return {
        "id": "dependency_caching",
        "title": "Dependency caching",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def check_build_cache(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = False
    for doc in docs:
        for job_name, job in _jobs(doc):
            if not _job_needs_build_cache(job):
                continue
            applicable = True
            if any(_step_uses_cache(step) for step in _steps(job)):
                continue
            findings.append(
                {
                    "file": doc.path,
                    "job": job_name,
                    "detail": "Build tooling detected without a cache step or setup cache",
                }
            )
    return {
        "id": "build_tool_cache",
        "title": "Build and tool cache",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def check_shallow_checkout(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = False
    for doc in docs:
        # Jobs keep the file's order, so the nth full checkout is the nth such line.
        full = iter([n for n, line in enumerate(doc.lines) if FULL_DEPTH.search(line)])
        for job_name, job in _jobs(doc):
            for index, step in enumerate(_steps(job)):
                depth = _checkout_fetch_depth(step, doc, index, job_name)
                if depth is None:
                    continue
                applicable = True
                if depth == 0:
                    line_no = next(full, None)
                    if line_no is None or not _checkout_depth_comment_ok(doc, line_no):
                        findings.append(
                            {
                                "file": doc.path,
                                "job": job_name,
                                "detail": "actions/checkout uses fetch-depth: 0 without an explanatory comment",
                            }
                        )
    return {
        "id": "shallow_checkout",
        "title": "Shallow checkout",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def _job_runs_tests(job_name: str, job: dict) -> bool:
    if "test" in job_name.casefold():
        return True
    return any(isinstance(step.get("run"), str) and TEST_HINT.search(step["run"]) for step in _steps(job))


def check_test_sharding(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = False
    for doc in docs:
        for job_name, job in _jobs(doc):
            if not _job_runs_tests(job_name, job):
                continue
            applicable = True
            matrix = job.get("strategy")
            parallel = isinstance(matrix, dict) and isinstance(matrix.get("matrix"), dict)
            runs = " ".join(step.get("run", "") for step in _steps(job) if isinstance(step.get("run"), str))
            flagged_parallel = bool(re.search(r"pytest\s+-n|--parallel|matrix\.", runs, re.I))
            if parallel or flagged_parallel:
                continue
            findings.append(
                {
                    "file": doc.path,
                    "job": job_name,
                    "detail": "Test job has no strategy.matrix or explicit parallel test flags",
                }
            )
    return {
        "id": "test_sharding",
        "title": "Test sharding / parallelization",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def check_change_scoped(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = any(_workflow_triggers_pr(doc.data) for doc in docs)
    if not applicable:
        return {
            "id": "change_scoped_execution",
            "title": "Change-scoped execution",
            "status": "n_a",
            "findings": [],
        }
    for doc in docs:
        if not _workflow_triggers_pr(doc.data):
            continue
        if not _has_change_scope(doc.data, doc):
            findings.append(
                {
                    "file": doc.path,
                    "job": "",
                    "detail": "pull_request workflow has no paths/paths-ignore or changed-files filter",
                }
            )
    return {
        "id": "change_scoped_execution",
        "title": "Change-scoped execution",
        "status": _status(not findings, True),
        "findings": findings,
    }


def _concurrency_group(block: object) -> str:
    """``concurrency`` is a group name, or a mapping with one."""
    group = block.get("group") if isinstance(block, dict) else block
    return group.strip() if isinstance(group, str) else ""


def check_concurrency_group(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = bool(docs)
    for doc in docs:
        if _concurrency_group(doc.data.get("concurrency")):
            continue
        findings.append({"file": doc.path, "job": "", "detail": "Missing concurrency.group"})
    return {
        "id": "concurrency_group",
        "title": "Concurrency group",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def check_cancel_in_progress(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = False
    for doc in docs:
        if not _workflow_triggers_pr(doc.data):
            continue
        applicable = True
        concurrency = doc.data.get("concurrency")
        if not isinstance(concurrency, dict):
            findings.append(
                {
                    "file": doc.path,
                    "job": "",
                    "detail": "pull_request workflow lacks concurrency.cancel-in-progress",
                }
            )
            continue
        cancel = concurrency.get("cancel-in-progress")
        if cancel is True or (
            isinstance(cancel, str) and "pull_request" in cancel.replace(" ", "").casefold()
        ):
            continue
        findings.append(
            {
                "file": doc.path,
                "job": "",
                "detail": "PR workflows should set concurrency.cancel-in-progress for in-flight runs",
            }
        )
    return {
        "id": "cancel_in_progress",
        "title": "Cancel in-progress PR runs",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def check_timeout_minutes(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = False
    for doc in docs:
        for job_name, job in _jobs(doc):
            applicable = True
            timeout = job.get("timeout-minutes")
            if isinstance(timeout, int) and timeout > 0:
                continue
            findings.append(
                {"file": doc.path, "job": job_name, "detail": "Job is missing an explicit timeout-minutes"}
            )
    return {
        "id": "job_timeouts",
        "title": "Job timeout-minutes",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def _permission_block(block: object) -> dict[str, str]:
    if block == "write-all":
        return {"all": "write"}
    if block == "read-all":
        return {"all": "read"}
    if isinstance(block, dict):
        return {str(key): str(value) for key, value in block.items()}
    return {}


def check_permissions(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = bool(docs)
    for doc in docs:
        top = _permission_block(doc.data.get("permissions"))
        if top.get("all") == "write" or doc.data.get("permissions") == "write-all":
            findings.append(
                {"file": doc.path, "job": "", "detail": "Workflow uses top-level write-all permissions"}
            )
        if top.get("id-token") == "write":
            findings.append(
                {
                    "file": doc.path,
                    "job": "",
                    "detail": "id-token: write is set at workflow scope; scope it to jobs that need OIDC",
                }
            )
        if doc.data.get("permissions") is None and any(
            job.get("permissions") is None for _, job in _jobs(doc)
        ):
            findings.append(
                {
                    "file": doc.path,
                    "job": "",
                    "detail": "No permissions block: jobs get the repository's default token permissions",
                }
            )
        broad_top = {scope for scope, level in top.items() if level == "write"} - {"all", "id-token"}
        if broad_top:
            if not all(isinstance(job.get("permissions"), (dict, str)) for _, job in _jobs(doc)):
                findings.append(
                    {
                        "file": doc.path,
                        "job": "",
                        "detail": "Broad workflow permissions should be replaced with job-scoped least privilege",
                    }
                )
        for job_name, job in _jobs(doc):
            perms = _permission_block(job.get("permissions"))
            if perms.get("all") == "write":
                findings.append(
                    {"file": doc.path, "job": job_name, "detail": "Job grants write-all permissions"}
                )
    return {
        "id": "least_privilege_permissions",
        "title": "Least-privilege permissions",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def check_action_pinning(docs: list[WorkflowDoc]) -> dict[str, Any]:
    pinned = unpinned = 0
    findings: list[Finding] = []
    for doc in docs:
        for job_name, job in _jobs(doc):
            # The job itself: a reusable workflow is called with ``uses`` on the job.
            for step in (job, *_steps(job)):
                uses = _uses_value(step)
                if not uses or not _third_party_uses(uses):
                    continue
                if _pinned(uses):
                    pinned += 1
                else:
                    unpinned += 1
                    findings.append(
                        {
                            "file": doc.path,
                            "job": job_name,
                            "detail": f"Unpinned action reference: {uses}",
                        }
                    )
    total = pinned + unpinned
    applicable = total > 0
    ratio = (pinned / total) if total else 1.0
    passing = ratio >= PIN_THRESHOLD
    return {
        "id": "pinned_actions",
        "title": "Pinned third-party actions",
        "status": _status(passing, applicable),
        "findings": findings,
        "pinned_ratio": round(ratio, 4),
        "pinned_count": pinned,
        "unpinned_count": unpinned,
    }


def _single_need(job: dict) -> str:
    needs = job.get("needs")
    if isinstance(needs, list) and len(needs) == 1:
        needs = needs[0]
    return needs if isinstance(needs, str) else ""


def check_performance_hints(docs: list[WorkflowDoc]) -> dict[str, Any]:
    findings: list[Finding] = []
    applicable = False
    for doc in docs:
        # Jobs without ``needs`` already run in parallel. A chain where every job waits
        # for the one before it cannot.
        jobs = _jobs(doc)
        if len(jobs) < 3:
            continue
        applicable = True
        waiting = [name for name, job in jobs if job.get("needs")]
        if len(waiting) == len(jobs) - 1 and all(_single_need(job) for _, job in jobs if job.get("needs")):
            needed = {_single_need(job) for _, job in jobs if job.get("needs")}
            if len(needed) == len(waiting):
                findings.append(
                    {
                        "file": doc.path,
                        "job": ", ".join(waiting[:5]),
                        "detail": "Every job waits for the previous one; confirm each needs: is intentional",
                    }
                )
    return {
        "id": "performance_hints",
        "title": "Local performance hints",
        "status": _status(not findings, applicable),
        "findings": findings,
    }


def score_checks(checks: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [check for check in checks if check["status"] != "n_a"]
    passed = sum(1 for check in scored if check["status"] == "pass")
    failed = len(scored) - passed
    percent = round(100 * passed / len(scored), 1) if scored else 100.0
    return {
        "passed": passed,
        "failed": failed,
        "not_applicable": sum(1 for check in checks if check["status"] == "n_a"),
        "total_scored": len(scored),
        "percent": percent,
    }


def parse_workflow_files(files: dict[str, str]) -> tuple[list[WorkflowDoc], list[str]]:
    """The workflows, and the files that are not valid ones."""
    docs: list[WorkflowDoc] = []
    unreadable: list[str] = []
    for path, text in sorted(files.items()):
        try:
            data = workflow(text)
        except Exception:
            unreadable.append(path)
            continue
        docs.append(WorkflowDoc(path=path, text=text, data=data))
    return docs, unreadable


def check_valid_workflows(files: dict[str, str], unreadable: list[str]) -> dict[str, Any]:
    return {
        "id": "valid_workflows",
        "title": "Valid workflow files",
        "status": _status(not unreadable, bool(files)),
        "findings": [
            {"file": path, "job": "", "detail": "Not a valid workflow; no other check covers this file"}
            for path in unreadable
        ],
    }


def run_deterministic_audit(files: dict[str, str]) -> dict[str, Any]:
    docs, unreadable = parse_workflow_files(files)
    checks = [
        check_valid_workflows(files, unreadable),
        check_dependency_caching(docs),
        check_build_cache(docs),
        check_shallow_checkout(docs),
        check_test_sharding(docs),
        check_change_scoped(docs),
        check_concurrency_group(docs),
        check_cancel_in_progress(docs),
        check_timeout_minutes(docs),
        check_permissions(docs),
        check_action_pinning(docs),
        check_performance_hints(docs),
    ]
    return {
        "files": sorted(files.keys()),
        "checks": checks,
        "score": score_checks(checks),
    }


def run_zizmor(files: dict[str, str], zizmor_config: str | None) -> tuple[bool, list[dict[str, Any]], str]:
    """Whether zizmor is installed, its findings, and why it gave none if it failed."""
    if shutil.which("zizmor") is None:
        return False, [], ""
    with tempfile.TemporaryDirectory(prefix="my-ci-zizmor-") as tmp:
        root = Path(tmp)
        workflow_dir = root / ".github" / "workflows"
        workflow_dir.mkdir(parents=True)
        for path, text in files.items():
            if not path.startswith(".github/workflows/"):
                continue
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        if zizmor_config:
            (root / ".github" / "zizmor.yml").write_text(zizmor_config, encoding="utf-8")
        command = ["zizmor", "--offline", "--format", "json", ".github/"]
        if zizmor_config:
            command = [
                "zizmor",
                "--offline",
                "--config",
                ".github/zizmor.yml",
                "--format",
                "json",
                ".github/",
            ]
        try:
            completed = subprocess.run(
                command,
                cwd=root,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return True, [], "zizmor did not finish"
        # 0 is clean; 11 to 14 are findings, by the highest severity. The rest are errors.
        if completed.returncode not in (0, 11, 12, 13, 14):
            return True, [], f"zizmor exited {completed.returncode}"
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError:
            payload = None
        if not isinstance(payload, list):
            return True, [], "zizmor returned no readable report"
        return True, [item for item in payload if isinstance(item, dict)], ""


def build_report(
    files: dict[str, str],
    *,
    ref: str,
    zizmor_config: str | None = None,
) -> dict[str, Any]:
    deterministic = run_deterministic_audit(files)
    zizmor_available, zizmor_findings, zizmor_error = run_zizmor(files, zizmor_config)
    return {
        **deterministic,
        "ref": ref,
        "audited_at": time.time(),
        "zizmor_available": zizmor_available,
        "zizmor_findings": zizmor_findings,
        "zizmor_error": zizmor_error,
    }


WORKFLOW_AUDIT_KEY = "workflow_audit:{repo}"


def load_cached(store, repo: str) -> dict[str, Any] | None:
    rows = store.rows("SELECT value FROM settings WHERE key=?", (WORKFLOW_AUDIT_KEY.format(repo=repo),))
    if not rows:
        return None
    try:
        payload = json.loads(rows[0]["value"])
    except (TypeError, ValueError, KeyError):
        return None
    return payload if isinstance(payload, dict) else None


def save_cached(store, repo: str, report: dict[str, Any]) -> None:
    store.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (WORKFLOW_AUDIT_KEY.format(repo=repo), json.dumps(report)),
    )

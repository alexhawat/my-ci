"""Diagnose a red routed pull request (spec §8): which class its failure is in, and so
which remedy fits.

:func:`classify` is pure. It decides from the pass's candidate read of the pull request,
the lane's other routed pull requests, the staging branch's tip and its checks, the
pull request's earlier lane attempts, and the check runs of its head with their workflow
runs. The classes are tested in the order of spec §8.1, and the first that holds wins.
"""

from dataclasses import dataclass

import httpx

from localci.auto_merge import PASSING, check_outcomes
from localci.github import GitHubError
from localci.runner import redact

# Conclusions that say a job did not get to finish, rather than that it failed.
# Only these are ever re-run: a plain failure is never retried by a lane.
INTERRUPTED = frozenset({"CANCELLED", "TIMED_OUT", "STARTUP_FAILURE"})
# An attempt with this outcome did nothing: GitHub failed transiently, so the remedy is
# tried again. Every other outcome counts towards "one re-run and one update per head".
RETRY = "retry"
# my-ci updates a pull request's branch at most this many times since the last head someone
# else pushed: each update makes a new head, so "one update per head" alone bounds nothing.
MAX_UPDATES = 3

# Bounds of the evidence for a fix (spec §8.3).
EVIDENCE_JOBS = 6
LOG_LINES = 200
LOG_BYTES = 20_000
LOGS_BYTES = 60_000
DIFF_BYTES = 200_000
LOG_CUT = "[earlier output cut]\n"
LOG_GONE = "log no longer available"


@dataclass(frozen=True)
class Diagnosis:
    # pending | conflict | base-wide | flaky | stale | own
    klass: str
    # The failing checks the lane requires, sorted, each once.
    checks: tuple[str, ...]
    # "" | fix | base-fix | rerun | update
    remedy: str
    # For ``flaky``: the distinct workflow runs to re-run, ascending.
    run_ids: tuple[int, ...] = ()
    # For ``base-wide``: whether the staging tip fails the check too, and otherwise on
    # how many of the lane's routed pull requests (this one included) it fails.
    on_staging: bool = False
    shared: int = 0


def failing(outcome: str) -> bool:
    return outcome not in PASSING and outcome != "PENDING"


def required(pr: dict, lane: dict) -> tuple[list[tuple[str, str, str]], bool]:
    """The pull request's checks the lane does not ignore, as ``(name, type, outcome)``
    with ``type`` GraphQL's ``__typename``, and whether GitHub listed them all."""
    ignore = set(lane["green"]["ignore_checks"])
    outcomes, complete = check_outcomes(pr)
    commits = (pr.get("commits") or {}).get("nodes") or []
    commit = (commits[0] or {}).get("commit") or {} if commits else {}
    contexts = (commit.get("statusCheckRollup") or {}).get("contexts") or {}
    nodes = [node for node in contexts.get("nodes") or [] if node]
    checks = [
        (name, node.get("__typename") or "", outcome)
        for (name, outcome), node in zip(outcomes, nodes, strict=True)
        if name not in ignore
    ]
    return checks, complete


def plainly_failing_names(pr: dict, lane: dict) -> set[str]:
    """The required checks that failed other than by being interrupted (``INTERRUPTED``):
    only these say anything about the code the pull request is built on."""
    return {
        name for name, _, outcome in required(pr, lane)[0] if failing(outcome) and outcome not in INTERRUPTED
    }


def attempted(history: list[dict], kind: str, head: str) -> bool:
    """Whether an attempt of ``kind`` was made for ``head`` (D4), whatever came of it
    except a transient failure that did nothing."""
    return any(
        item["kind"] == kind and item["head_before"] == head and item["outcome"] != RETRY for item in history
    )


def updates_since_push(history: list[dict], head: str) -> int:
    """How many branch updates my-ci sent for the pull request since the last head someone
    else pushed: the updates of ``head`` and of every head before it that a lane attempt
    made (``head_after``), back to the first head no attempt made. A transient failure
    (``retry``) sent nothing and does not count."""
    heads, current = {head}, head
    while True:
        made = next((item for item in history if (item.get("head_after") or "") == current), None)
        if made is None or made["head_before"] in heads:
            break
        current = made["head_before"]
        heads.add(current)
    return sum(
        item["kind"] == "update" and item["outcome"] != RETRY and item["head_before"] in heads
        for item in history
    )


def rerunnable(pr: dict, lane: dict, history: list[dict]) -> bool:
    """Whether the failure could be class ``flaky`` before its workflow runs are read: a
    check fails, every failing one is a check run that was interrupted, and no re-run was
    made for this head. A status context cannot be re-run."""
    failed = [(kind, outcome) for _, kind, outcome in required(pr, lane)[0] if failing(outcome)]
    return (
        bool(failed)
        and all(kind == "CheckRun" and outcome in INTERRUPTED for kind, outcome in failed)
        and not attempted(history, "rerun", pr.get("headRefOid") or "")
    )


def interrupted_runs(names: tuple[str, ...], runs: list[dict]) -> tuple[int, ...]:
    """The workflow runs of the interrupted check runs ``names``, ascending, or ``()``
    when one of them belongs to no workflow run (a third-party app's check)."""
    found: set[int] = set()
    for name in names:
        ids = {
            item["run_id"]
            for item in runs
            if item["name"] == name and item["type"] == "check" and item["outcome"] in INTERRUPTED
        }
        if not ids or None in ids:
            return ()
        found |= ids
    return tuple(sorted(found))


def shared_failure(
    pr: dict, names: tuple[str, ...], lane: dict, peers: list[dict], staging: dict
) -> Diagnosis | None:
    """Class ``base-wide``: a failing check also fails on the staging tip, or fails plainly
    on at least ``base_wide_threshold`` of the lane's routed pull requests, or on all of
    them when there are two or more but fewer than the threshold. A job that was cancelled,
    timed out or did not start on a pull request (a runner outage) does not count there."""
    on_tip = {name for name, outcome in staging["outcomes"] if failing(outcome)}
    if on_tip & set(names):
        return Diagnosis("base-wide", names, "base-fix", on_staging=True)
    routed, threshold = 1 + len(peers), lane["fix"]["base_wide_threshold"]
    failures = [plainly_failing_names(item, lane) for item in [pr, *peers]]
    counts = [sum(name in failed for failed in failures) for name in names]
    shared = max(
        (count for count in counts if count >= threshold or (2 <= routed < threshold and count == routed)),
        default=0,
    )
    return Diagnosis("base-wide", names, "base-fix", shared=shared) if shared else None


def classify(
    pr: dict,
    lane: dict,
    *,
    peers: list[dict],
    staging: dict,
    history: list[dict],
    runs: list[dict] | None = None,
) -> Diagnosis:
    """The class of a red routed pull request (spec §8.1) and its remedy.

    ``pr`` is its candidate node; ``lane`` the lane as ``repo_lanes`` returns it; ``peers``
    the candidate nodes of the lane's other open routed pull requests; ``staging`` the
    staging branch as ``GitHub.branch_checks`` returns it; ``history`` this pull request's
    ``lane_attempts`` rows; ``runs`` its head's checks as ``GitHub.check_runs`` returns
    them, or ``None`` when they were not read (then nothing is ``flaky``). Checks the lane
    ignores take part in nothing."""
    checks, complete = required(pr, lane)
    names = tuple(sorted({name for name, _, outcome in checks if failing(outcome)}))
    mergeable = pr.get("mergeable") or "UNKNOWN"
    head = pr.get("headRefOid") or ""
    if not complete or mergeable == "UNKNOWN" or any(outcome == "PENDING" for _, _, outcome in checks):
        return Diagnosis("pending", names, "")
    if mergeable == "CONFLICTING":
        return Diagnosis("conflict", names, "fix")
    base_wide = shared_failure(pr, names, lane, peers, staging)
    if base_wide:
        return base_wide
    if runs is not None and rerunnable(pr, lane, history):
        run_ids = interrupted_runs(names, runs)
        if run_ids:
            return Diagnosis("flaky", names, "rerun", run_ids)
    if pr.get("baseRefOid") != staging["oid"] and not attempted(history, "update", head):
        if updates_since_push(history, head) >= MAX_UPDATES:
            return Diagnosis("stale", names, "")
        return Diagnosis("stale", names, "update")
    return Diagnosis("own", names, "fix")


async def failure_evidence(
    github, repo: str, pr: dict, checks: list[dict], *, secrets: list[str], attempts: list[dict]
) -> dict:
    """What a fix starts from (spec §8.3): for the first six failing ``checks`` (as
    ``GitHub.check_runs`` returns them) the end of the job's log, the pull request's diff,
    and the earlier ``attempts`` on it. Bounded: the last 200 lines of each log, at most
    20 000 bytes of each and 60 000 bytes of all of them, keeping the end; at most 200 000
    bytes of the diff, keeping the start. Every text from GitHub passes ``runner.redact``
    with ``secrets`` (``runner.redaction_values`` of the repository's CI and review
    credentials) before it is cut, kept or returned. A cut is marked."""
    jobs, budget = [], LOGS_BYTES
    for check in checks[:EVIDENCE_JOBS]:
        log, text = await job_log(github, repo, check)
        if log is not None:
            tail = "\n".join(redact(log, secrets).splitlines()[-LOG_LINES:]).encode()
            keep = min(LOG_BYTES, budget)
            text = tail.decode()
            if len(tail) > keep:
                text = LOG_CUT + tail[len(tail) - keep :].decode(errors="ignore")
            budget -= len(text.removeprefix(LOG_CUT).encode())
        jobs.append(
            {
                "name": redact(check["name"], secrets),
                "conclusion": check["outcome"],
                "job_id": check["job_id"],
                "log": text,
            }
        )
    try:
        diff = redact(await github.pull_diff(repo, pr["number"]), secrets).encode()
    except GitHubError as exc:
        text = f"diff could not be read (HTTP {exc.status})"
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        text = f"diff could not be read ({type(exc).__name__})"
    else:
        text = diff.decode()
        if len(diff) > DIFF_BYTES:
            text = diff[:DIFF_BYTES].decode(errors="ignore") + f"\n[diff cut at {DIFF_BYTES} bytes]"
    return {
        "checks": jobs,
        "diff": text,
        "attempts": [
            {"kind": item["kind"], "outcome": item["outcome"], "summary": redact(item["summary"], secrets)}
            for item in attempts
        ],
    }


async def job_log(github, repo: str, check: dict) -> tuple[str | None, str]:
    """A failing check's whole job log as GitHub serves it, or ``None`` and a note saying
    why there is none."""
    if check["job_id"] is None:
        return None, "no log: not a GitHub Actions job"
    try:
        log = await github.job_log_tail(repo, check["job_id"])
    except GitHubError as exc:
        return None, f"log could not be read (HTTP {exc.status})"
    except (httpx.HTTPError, httpx.InvalidURL, OSError, RuntimeError) as exc:
        # ``InvalidURL`` (not an ``HTTPError``): a malformed address to read the log from.
        return None, f"log could not be read ({type(exc).__name__})"
    return log, LOG_GONE

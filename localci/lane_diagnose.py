"""Diagnose a red routed pull request (spec §8): which class its failure is in, and so
which remedy fits.

:func:`classify` is pure. It decides from the pass's candidate read of the pull request,
the lane's other routed pull requests, the staging branch's tip and its checks, the
pull request's earlier lane attempts, and the check runs of its head with their workflow
runs. The classes are tested in the order of spec §8.1, and the first that holds wins.
"""

from dataclasses import dataclass

from localci.auto_merge import PASSING, check_outcomes

# Conclusions that say a job did not get to finish, rather than that it failed.
# Only these are ever re-run: a plain failure is never retried by a lane.
INTERRUPTED = frozenset({"CANCELLED", "TIMED_OUT", "STARTUP_FAILURE"})
# An attempt with this outcome did nothing: GitHub failed transiently, so the remedy is
# tried again. Every other outcome counts towards "one re-run and one update per head".
RETRY = "retry"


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


def failing_names(pr: dict, lane: dict) -> set[str]:
    return {name for name, _, outcome in required(pr, lane)[0] if failing(outcome)}


def attempted(history: list[dict], kind: str, head: str) -> bool:
    """Whether an attempt of ``kind`` was made for ``head`` (D4), whatever came of it
    except a transient failure that did nothing."""
    return any(
        item["kind"] == kind and item["head_before"] == head and item["outcome"] != RETRY for item in history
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


def shared_failure(names: tuple[str, ...], lane: dict, peers: list[dict], staging: dict) -> Diagnosis | None:
    """Class ``base-wide``: a failing check also fails on the staging tip, or on at least
    ``base_wide_threshold`` of the lane's routed pull requests, or on all of them when
    there are two or more but fewer than the threshold."""
    on_tip = {name for name, outcome in staging["outcomes"] if failing(outcome)}
    if on_tip & set(names):
        return Diagnosis("base-wide", names, "base-fix", on_staging=True)
    routed, threshold = 1 + len(peers), lane["fix"]["base_wide_threshold"]
    failures = [failing_names(peer, lane) for peer in peers]
    counts = [1 + sum(name in failed for failed in failures) for name in names]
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
    base_wide = shared_failure(names, lane, peers, staging)
    if base_wide:
        return base_wide
    if runs is not None and rerunnable(pr, lane, history):
        run_ids = interrupted_runs(names, runs)
        if run_ids:
            return Diagnosis("flaky", names, "rerun", run_ids)
    if pr.get("baseRefOid") != staging["oid"] and not attempted(history, "update", head):
        return Diagnosis("stale", names, "update")
    return Diagnosis("own", names, "fix")

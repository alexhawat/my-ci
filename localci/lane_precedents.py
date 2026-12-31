"""Precedents for the lane fix agent: earlier failures of the same repository that look like
this one, and what fixed them.

The worker selects them; the fix container has no network and no database. Their text came
from CI output of other pull requests, so it goes only into one file of the evidence, inside
the envelope that calls it untrusted. No instruction, no reason and no decision about what
is pushed reads it.
"""

import json
from collections.abc import Callable, Collection
from types import SimpleNamespace
from typing import Any

from localci.failure_search import CUT, MAX_RESULTS, answer, reference_records, similar

PRECEDENTS = 3
EXCERPT_BYTES = 1200
SUMMARY_BYTES = 600
FILE_BYTES = 6000
# A text match counts from this bm25 score on (lower is better). It is the loosest one at which
# at most one in ten failures of the committed evaluation set that have no precedent gets one.
# bm25 weighs a word by how rare it is among all records, so every score grows with their
# number and the same floor lets more unrelated records through: failure_eval --replay shows
# what it does on a host's own history.
TEXT_FLOOR = -34.9

# A failure of a pull request that is no fork, with output to compare, that a new commit
# turned green. A lane also counts a pull request merged by hand as resolved; when my-ci saw
# that commit fail as well, it fixed nothing.
CANDIDATE = """f.outcome='resolved' AND f.same_repo=1 AND f.fix_kind IN ('agent-fix','push') AND f.anchors!=''
    AND NOT EXISTS(SELECT 1 FROM failure_records AS g WHERE g.repo=f.repo AND g.pr=f.pr
        AND g.head=f.fix_commit AND g.fix_kind!='rerun')"""


def candidates(
    store, reference: list[dict], *, pulls: Collection[int] = (), before: float | None = None
) -> list[dict]:
    """The records that could be a precedent of ``reference``, in rank order: none of the
    pull requests ``pulls`` being fixed, and with ``before`` only those fixed by then."""
    pulls = {record["pr"] for record in reference} | set(pulls)
    where, args = f"{CANDIDATE} AND f.pr NOT IN ({','.join('?' * len(pulls))})", tuple(pulls)
    if before is not None:
        where, args = f"{where} AND f.created<? AND f.resolved<=?", (*args, before, before)
    # Without output a failure is named by its check alone, which says nothing about it.
    reference = [record for record in reference if record["anchors"]]
    return similar(store, reference=reference, limit=MAX_RESULTS, only=(where, args))


def qualifies(match: str, score: float, floor: float = TEXT_FLOOR) -> bool:
    return match == "signature" or score <= floor


def _cut(text: str, limit: int, *, end: bool = False) -> str:
    data = text.encode()
    return (data[-limit:] if end else data[:limit]).decode(errors="ignore")


def render(body: dict[str, Any]) -> str:
    return json.dumps(body, ensure_ascii=False)


def select(
    store, redaction: Callable[[str], list[str]], attempt: str, *, pulls: Collection[int] = ()
) -> dict[str, Any] | None:
    """What the fix attempt gets, in its order and within its budget, redacted with the
    credentials stored now; ``None`` when the attempt left no failure record to compare."""
    reference = reference_records(store, attempt_id=attempt)
    if not reference:
        return None
    found = [
        record
        for record in candidates(store, reference, pulls=pulls)
        if qualifies(record["match"], record["score"])
    ]
    body = answer(SimpleNamespace(store=store, redaction=redaction), found[:PRECEDENTS])
    results = body["results"]
    for item in results:
        item["excerpt"] = _cut(item["excerpt"], EXCERPT_BYTES, end=True)
        item["fix"]["summary"] = _cut(item["fix"]["summary"], SUMMARY_BYTES)
    while results and len(render(body).encode()) > FILE_BYTES:
        results.pop()
        body["reason"] = CUT
    return body

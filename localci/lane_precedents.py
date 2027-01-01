"""Precedents for the lane fix agent: earlier failures of the same repository that look like
this one, and what fixed them.

The worker selects them; the fix container has no network and no database. Their text came
from CI output of other pull requests, so it goes only into one file of the evidence, inside
the envelope that calls it untrusted. No instruction, no reason and no decision about what
is pushed reads it.
"""

import json
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from localci.failure_search import CUT, MAX_RESULTS, answer, reference_records, similar, words

PRECEDENTS = 3
EXCERPT_BYTES = 1200
SUMMARY_BYTES = 600
FILE_BYTES = 6000
# A text match counts when the two failures share at least half of their words, each weighed by
# how few different failures hold it. bm25 only ranks: its scores grow with the number of records,
# so no fixed score separates the same failure from another one for long. See ``shares``.
LEAST_SHARE = 0.5
WORDS = 32  # Words of one failure that are compared, as many as the search looks for.
HOLDERS = 100  # The newest records holding a word that are read to tell how common it is.
# The line that GitHub Actions ends every failed step with. It says nothing about a failure.
CLOSING_LINE = re.compile(r"(?:<time> )?(?:##\[error\])?process completed with exit code <num>\.?")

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
    found = similar(store, reference=reference, limit=MAX_RESULTS, only=(where, args))
    return shares(store, reference, found)


def _terms(record: dict) -> list[str]:
    """The words that tell one failure from another: where it happened and its error lines,
    or none when those lines say no more than that the step failed."""
    lines = [line for line in record["anchors"].splitlines() if not CLOSING_LINE.fullmatch(line)]
    said = words("\n".join(lines))
    return list(dict.fromkeys([*words(record["scope"]), *said]))[:WORDS] if said else []


def shares(store, reference: list[dict], found: list[dict]) -> list[dict]:
    """``found`` with the ``share`` of each text match: how much of the words of the two
    failures they have in common, from 0 to 1, for the record of ``reference`` nearest to it.

    A word weighs one over the square root of the number of different failures (signatures)
    among the newest records that hold it. Records that hold none of the words therefore
    change nothing, however many they are; a tool's own words count for little; and a failure
    that keeps coming back does not make its own words common. The words of both sides count,
    so neither a short failure nor a long one is like everything else."""
    texts = {record["id"]: _terms(record) for record in found if record["match"] == "text"}
    asked = [set(_terms(record)) for record in reference]
    # Every value is one word of letters, digits and underscores, so it can close no quote.
    terms = sorted({word for group in (*asked, *texts.values()) for word in group}) if texts else []
    held = (
        store.rows(
            f"""WITH terms(word) AS (VALUES {",".join(["(?)"] * len(terms))})
            SELECT word,(SELECT COUNT(DISTINCT f.signature) FROM (
                SELECT rowid AS id FROM failure_records_fts WHERE failure_records_fts MATCH '"' || word || '"'
                ORDER BY rowid DESC LIMIT {HOLDERS}
            ) AS newest JOIN failure_records AS f ON f.id=newest.id) AS failures FROM terms""",
            tuple(terms),
        )
        if terms
        else []
    )
    weight = {row["word"]: max(row["failures"], 1) ** -0.5 for row in held}

    def share(one: set[str], other: set[str]) -> float:
        if not one or not other:
            return 0.0
        # Summed in one order, so that equal failures get equal numbers.
        common, every = (sum(weight[word] for word in sorted(group)) for group in (one & other, one | other))
        return 2 * common / (every + common)

    return [
        {
            **record,
            "share": max(share(one, set(texts[record["id"]])) for one in asked)
            if record["id"] in texts
            else None,
        }
        for record in found
    ]


def qualifies(match: str, share: float | None, least: float = LEAST_SHARE) -> bool:
    return match == "signature" or (share is not None and share >= least)


def _cut(text: str, limit: int, *, end: bool = False) -> str:
    data = text.encode()
    return (data[-limit:] if end else data[:limit]).decode(errors="ignore")


def render(body: dict[str, Any]) -> str:
    return json.dumps(body, ensure_ascii=False)


@dataclass(frozen=True)
class Selection:
    body: dict[str, Any]  # What the fix agent may get.
    # What was compared, in rank order, and what the rule made of it. Numbers only: this goes
    # into the attempt's ``result.json`` and holds no text of a record.
    compared: list[dict[str, Any]]


def select(
    store, redaction: Callable[[str], list[str]], attempt: str, *, pulls: Collection[int] = ()
) -> Selection | None:
    """What the fix attempt gets, in its order and within its budget, redacted with the
    credentials stored now; ``None`` when the attempt left no failure record to compare."""
    reference = reference_records(store, attempt_id=attempt)
    if not reference:
        return None
    found = candidates(store, reference, pulls=pulls)
    compared = [
        {
            "record_id": record["id"],
            "match": record["match"],
            "score": round(record["score"], 3),
            "share": record["share"] if record["share"] is None else round(record["share"], 3),
            "qualified": qualifies(record["match"], record["share"]),
        }
        for record in found
    ]
    good = [record for record, rule in zip(found, compared, strict=True) if rule["qualified"]]
    body = answer(SimpleNamespace(store=store, redaction=redaction), good[:PRECEDENTS])
    results = body["results"]
    for item in results:
        item["excerpt"] = _cut(item["excerpt"], EXCERPT_BYTES, end=True)
        item["fix"]["summary"] = _cut(item["fix"]["summary"], SUMMARY_BYTES)
    while results and len(render(body).encode()) > FILE_BYTES:
        results.pop()
        body["reason"] = CUT
    return Selection(body, compared)

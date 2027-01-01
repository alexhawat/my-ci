"""Measure whether the search finds the right precedent for a failure.

``python -m localci.failure_eval --set <path>`` replays a set of synthetic failures.
``--replay --out <sheet>`` writes the host's own fixed failures with what the search would
have found for each, for a person to label, and ``--score <sheet>`` scores the labels. The
host's database is only read, and nothing is written but the sheet. No model takes part.
"""

import argparse
import hashlib
import json
import math
import os
import sqlite3
import sys
import tempfile
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import quote

from localci import key_backups
from localci.failure_memory import attempt_record, run_records
from localci.failure_search import words
from localci.lane_precedents import CANDIDATE, LEAST_SHARE, PRECEDENTS, candidates, qualifies
from localci.runner import redact, redaction_values
from localci.store import Store

REPO = "example/shop"
QUERIES = 100


# ---------------------------------------------------------------- the measures


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def measure(rankings: list[dict]) -> dict[str, Any]:
    """The report on ``rankings``: per query its ``family``, the ids of its ``relevant``
    records and those of its ``results`` in order, after the rule that decides what a fix
    attempt may get. Recall is the share of a query's relevant records that are found."""
    answered = [item for item in rankings if item["relevant"]]
    empty = [item for item in rankings if not item["relevant"]]
    recall: dict[int, list[float]] = {1: [], 3: [], 5: []}
    families, gains, ranks = defaultdict(list), [], []
    misses = vocabulary = 0
    for item in answered:
        relevant, results = set(item["relevant"]), item["results"]
        for k, values in recall.items():
            values.append(len(relevant & set(results[:k])) / len(relevant))
        families[item["family"]].append(recall[3][-1])
        found = [place for place, rid in enumerate(results, 1) if rid in relevant]
        ranks.append(1 / found[0] if found else 0.0)
        ideal = sum(1 / math.log2(place + 1) for place in range(1, min(len(relevant), 10) + 1))
        gains.append(sum(1 / math.log2(place + 1) for place in found if place <= 10) / ideal)
        missed = relevant - set(results[:5])
        misses += len(missed)
        vocabulary += sum(item.get("shared", {}).get(rid, 2) < 2 for rid in missed)
    given = [(rid, item["relevant"]) for item in rankings for rid in item["results"][:PRECEDENTS]]
    false = sum(bool(item["results"]) for item in empty)
    return {
        "queries": len(rankings),
        "with_relevant": len(answered),
        "without_relevant": len(empty),
        **{f"recall_at_{k}": _mean(values) for k, values in recall.items()},
        "ndcg_at_10": _mean(gains),
        "mrr": _mean(ranks),
        "false_precedent_rate": false / len(empty) if empty else None,
        "false_precedents": false,
        "attached": len(given),
        "attached_irrelevant": sum(rid not in relevant for rid, relevant in given),
        "misses": misses,
        "vocabulary_misses": vocabulary,
        "recall_at_3_by_family": {name: _mean(values) for name, values in sorted(families.items())},
        "text_share": LEAST_SHARE,
    }


def _query_words(record: dict) -> set[str]:
    return set(words(f"{record['scope']}\n{record['anchors']}"))


def _shared(query: set[str], record: dict) -> int:
    """How many words of the query the search could have found the record by."""
    text = "\n".join(record[name] for name in ("scope", "anchors", "excerpt", "fix_summary"))
    return len(query & set(words(text)))


# ---------------------------------------------------------------- a committed set


def _built(row: dict) -> dict:
    """The record that capture makes of a failure in the set, and what fixed it."""
    name = hashlib.sha1(row["id"].encode()).hexdigest()
    head = row.get("head") or name
    if row["source"] == "run":
        workflow, job, step = row["names"]
        run = {
            "id": name[:32],
            "repo": REPO,
            "pr": row["pr"],
            "head": head,
            "state": "failure",
            "message": "",
            "finished": row["at"],
            "snapshot": json.dumps({"head": {"repo": {"full_name": REPO}}}),
        }
        check = {"name": step, "state": "failure", "diagnostics": row["text"].splitlines()}
        [made] = run_records(
            run, {"ci": {"jobs": [{"workflow": workflow, "name": job, "checks": [check]}]}}, []
        )
    else:
        attempt = {
            "id": name[:32],
            "repo": REPO,
            "number": row["pr"],
            "head_before": head,
            "klass": row["klass"],
            "checks": json.dumps(row["checks"]),
        }
        made = attempt_record(attempt, [], row["at"], (row["text"],))
    fix = row.get("fix")
    if not fix:
        return made
    commit = fix.get("commit") or hashlib.sha1(f"fix {row['id']}".encode()).hexdigest()
    return {
        **made,
        "outcome": "resolved",
        "fix_kind": fix["kind"],
        "fix_ref": commit,
        "fix_commit": commit if fix["kind"] != "rerun" else "",
        "fix_summary": fix["summary"],
        "resolved": row["resolved"],
    }


def rankings(rows: list[dict], least: float = LEAST_SHARE) -> list[dict]:
    """Every query of the set against the records that were there when it failed. The failure
    itself is recorded first, as a fix attempt does."""
    made, names = [], {}
    with tempfile.TemporaryDirectory(prefix="my-ci-eval-") as folder:
        store = Store(Path(folder) / "eval.db")
        try:
            for row in sorted(rows, key=lambda row: row["at"]):
                with store.connect() as db:
                    store.add_failure_records(db, [_built(row)])
                [record] = store.rows("SELECT * FROM failure_records ORDER BY id DESC LIMIT 1")
                names[record["id"]] = row["id"]
                if row["role"] != "query":
                    continue
                found = candidates(store, [record], before=row["at"])
                query = _query_words(record)
                relevant = [rid for rid, name in names.items() if name in row["relevant"]]
                marks = ",".join("?" * len(relevant))
                shared = {
                    names[other["id"]]: _shared(query, other)
                    for other in store.rows(
                        f"SELECT * FROM failure_records WHERE id IN ({marks})", tuple(relevant)
                    )
                }
                made.append(
                    {
                        **{name: row[name] for name in ("id", "family", "relevant")},
                        "results": [
                            names[item["id"]]
                            for item in found
                            if qualifies(item["match"], item["share"], least)
                        ],
                        "ranking": [(names[item["id"]], item["match"], item["score"]) for item in found],
                        "shared": shared,
                    }
                )
        finally:
            store.close()
    return made


def evaluate(rows: list[dict], least: float = LEAST_SHARE) -> dict[str, Any]:
    found = rankings(rows, least)
    ranked = [{**item, "results": [rid for rid, *_ in item["ranking"]]} for item in found]
    return {
        **measure(found),
        "text_share": least,
        # The search's own order, before weak text matches are left out.
        "recall_at_3_without_rule": measure(ranked)["recall_at_3"],
    }


# ---------------------------------------------------------------- the host's own history


class History:
    """The host's database and stored credentials, opened read-only."""

    def __init__(self, root: Path):
        self.uri = f"file:{quote(str(root / 'localci.db'))}?mode=ro"
        self.key = root / "encryption.key"
        self.token = Path(os.environ.get("LOCALCI_TOKEN_FILE", "/run/secrets/github-token"))

    def rows(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self.uri, uri=True, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, args)]

    def redaction(self, repo: str) -> list[str]:
        """What ``Controller.redaction`` gives, without opening the database for writing."""
        scopes: dict[str, dict[str, str]] = {"ci": {}, "review": {}}
        cipher = key_backups.cipher(key_backups.read_key(self.key))
        for row in self.rows("SELECT name,ciphertext FROM secrets WHERE repo=?", (repo,)):
            scope, _, name = row["name"].partition(":")
            if scope in scopes:
                scopes[scope][name] = cipher.decrypt(row["ciphertext"].encode()).decode()
        values = redaction_values(scopes["ci"], scopes["review"])
        return [*values, self.token.read_text().strip()] if self.token.is_file() else values


def _shown(record: dict, secrets: list[str]) -> dict[str, Any]:
    """What a person needs to tell whether two records are the same failure. Not the words of
    the search: they come from the stored error lines, which are lower-cased, so a credential
    that was added after capture is no longer recognised in them."""
    return {
        **{name: record[name] for name in ("pr", "head")},
        "scope": redact(record["scope"], secrets),
        "excerpt": redact(record["excerpt"], secrets),
    }


def replay(history: History, out: Path, limit: int = QUERIES) -> int:
    """Write the newest ``limit`` failures that could be a precedent, oldest first, each with
    the first ten records that were fixed before it. Returns how many were written."""
    # O_EXCL: labels are manual work and must not be replaced. The text is CI output.
    with os.fdopen(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as sheet:
        records = history.rows(
            f"SELECT f.* FROM failure_records AS f WHERE {CANDIDATE} ORDER BY f.created DESC,f.id DESC LIMIT ?",
            (limit,),
        )
        secrets: dict[str, list[str] | None] = {}
        for repo in {record["repo"] for record in records}:
            try:
                secrets[repo] = history.redaction(repo)
            except Exception as exc:
                secrets[repo] = None
                print(
                    f"{repo} left out: its credentials cannot be read ({type(exc).__name__})", file=sys.stderr
                )
        written = 0
        for record in reversed(records):
            values = secrets[record["repo"]]
            if values is None:
                continue
            query = _query_words(record)
            line = {
                "query": record["id"],
                "relevant": None,
                "repo": record["repo"],
                **_shown(record, values),
                "results": [
                    {
                        "record_id": item["id"],
                        "match": item["match"],
                        "score": item["score"],
                        "share": item["share"],
                        "shared_words": _shared(query, item),
                        **_shown(item, values),
                        "fix": {
                            "kind": item["fix_kind"],
                            "commit": item["fix_commit"],
                            "summary": redact(item["fix_summary"], values),
                        },
                    }
                    for item in candidates(history, [record], before=record["created"])
                ],
            }
            sheet.write(json.dumps(line, ensure_ascii=False) + "\n")
            written += 1
    return written


def score(sheet: Path, history: History) -> dict[str, Any]:
    """The report on a labelled sheet. A label may name a record the search did not find,
    which is then compared with the stored query."""

    def stored(rid: int, repo: str, what: str) -> dict:
        found = history.rows("SELECT * FROM failure_records WHERE id=? AND repo=?", (rid, repo))
        if not found:
            raise ValueError(f"record {rid}, {what}, does not exist")
        return found[0]

    rows = [json.loads(line) for line in sheet.read_text().splitlines() if line.strip()]
    if any("share" not in item for row in rows for item in row["results"]):
        raise ValueError("an earlier version wrote this sheet: write a new one with --replay and label it")
    labelled = [row for row in rows if row["relevant"] is not None]
    made = []
    for row in labelled:
        shared = {item["record_id"]: item["shared_words"] for item in row["results"]}
        if added := set(row["relevant"]) - set(shared):
            query = _query_words(stored(row["query"], row["repo"], "a query of the sheet"))
            for rid in added:
                label = stored(rid, row["repo"], f"a label of query {row['query']}")
                shared[rid] = _shared(query, label)
        made.append(
            {
                "id": row["query"],
                "family": row["scope"],
                "relevant": row["relevant"],
                "results": [
                    item["record_id"] for item in row["results"] if qualifies(item["match"], item["share"])
                ],
                "shared": shared,
            }
        )
    return {**measure(made), "unlabelled": len(rows) - len(labelled)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m localci.failure_eval", description=__doc__)
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--set", type=Path, metavar="PATH", help="measure a set of synthetic failures")
    what.add_argument("--replay", action="store_true", help="write this host's fixed failures to --out")
    what.add_argument("--score", type=Path, metavar="SHEET", help="measure a labelled sheet")
    parser.add_argument("--out", type=Path, metavar="SHEET", help="the new file --replay writes")
    parser.add_argument("--limit", type=int, default=QUERIES, help="how many failures --replay writes")
    args = parser.parse_args(argv)
    if args.replay != (args.out is not None):
        parser.error("--replay and --out go together")
    history = History(Path(os.environ.get("LOCALCI_DATA", "/data")))
    try:
        if args.replay:
            print(f"{replay(history, args.out, args.limit)} failures written to {args.out}", file=sys.stderr)
            return 0
        if args.score:
            report = score(args.score, history)
        else:
            report = evaluate([json.loads(line) for line in args.set.read_text().splitlines()])
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.error(f"{type(exc).__name__}: {exc}")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

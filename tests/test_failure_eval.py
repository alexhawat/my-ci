"""The evaluation of the precedent search: the committed synthetic set, the measures checked
against values worked out by hand, and the operator's replay over stored records."""

import hashlib
import importlib.util
import json
import math
import sqlite3
from collections import Counter
from pathlib import Path

import pytest
from failure_support import (
    DAY,
    NOW,
    REPO,
    SECRET,
    add_failure,
    make_controller,
    resolved,
    sha,
)

SETS = Path(__file__).parent / "fixtures" / "failure-memory"
SET = SETS / "eval-set.jsonl"
FIELDS = {
    "queries",
    "with_relevant",
    "without_relevant",
    "recall_at_1",
    "recall_at_3",
    "recall_at_5",
    "ndcg_at_10",
    "mrr",
    "false_precedent_rate",
    "false_precedents",
    "attached",
    "attached_irrelevant",
    "misses",
    "vocabulary_misses",
    "recall_at_3_by_family",
    "text_share",
    "recall_at_3_without_rule",
}


def evaluation():
    assert importlib.util.find_spec("localci.failure_eval"), "my-ci cannot evaluate its precedents"
    from localci import failure_eval

    return failure_eval


def lines(path: Path = SET) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def record(rid: str, at: float, text: str, **fields) -> dict:
    return {
        "id": rid,
        "role": "record",
        "family": "f",
        "source": "lane",
        "klass": "own",
        "checks": ["lint"],
        "at": at,
        "pr": int(at),
        "text": text,
        "fix": {"kind": "push", "summary": ""},
        "resolved": at + 1,
        **fields,
    }


def query(rid: str, at: float, text: str, relevant: list[str], **fields) -> dict:
    made = record(rid, at, text, role="query", relevant=relevant, **fields)
    return {name: value for name, value in made.items() if name not in ("fix", "resolved")}


# ---------------------------------------------------------------- the committed set


def test_set_meets_its_size_rules():
    rows = lines()
    ids = [row["id"] for row in rows]
    assert len(ids) == len(set(ids))
    records = {row["id"]: row for row in rows if row["role"] == "record"}
    queries = [row for row in rows if row["role"] == "query"]
    assert len(records) + len(queries) == len(rows)
    answered = [row for row in queries if row["relevant"]]
    relevant = {rid for row in answered for rid in row["relevant"]}
    assert len(answered) >= 40
    assert len({row["family"] for row in answered}) >= 12
    assert len(queries) - len(answered) >= 10
    assert len(records) - len(relevant) >= 60
    assert [row["at"] for row in rows] == sorted(row["at"] for row in rows)
    for row in answered:
        for found in (records[rid] for rid in row["relevant"]):
            assert found["family"] == row["family"]
            assert found["resolved"] < row["at"]
            assert found["fix"]["kind"] in ("push", "agent-fix")
    # Every relevant record there is, not a chosen few.
    for row in queries:
        same = [
            found["id"]
            for found in records.values()
            if found["family"] == row["family"] and found["at"] < row["at"] and found["id"] in relevant
        ]
        assert sorted(row["relevant"]) == sorted(same)


def test_half_of_the_families_moved_to_another_job():
    rows = lines()
    moved = set()
    for row in rows:
        if row["role"] == "query" and row["relevant"]:
            [first] = [other for other in rows if other["id"] == row["relevant"][0]]
            job = first["names"][1] if first["source"] == "run" else first["checks"][0]
            if job != row["checks"][0]:
                moved.add(row["family"])
    assert len(moved) * 2 >= len({row["family"] for row in rows if row.get("relevant")})


def test_near_misses_share_the_step_of_a_family():
    near = Counter(row["family"].split("/")[0] for row in lines() if row["family"].endswith("/near"))
    assert len(near) >= 12 and min(near.values()) >= 3


HELD_OUT = ["held-out-1.jsonl", "held-out-2.jsonl", "held-out-3.jsonl"]


@pytest.mark.parametrize("name", HELD_OUT)
def test_held_out_sets_share_no_failure_with_the_committed_one(name):
    def families(rows: list[dict]) -> set[str]:
        return {row["family"].split("/")[0] for row in rows} - {"new", "unrelated", "merged-red"}

    rows = lines(SETS / name)
    assert families(rows) and not families(rows) & families(lines())
    assert sum(row["role"] == "query" and not row["relevant"] for row in rows) >= 20
    assert sum(row["role"] == "query" and bool(row["relevant"]) for row in rows) >= 20


@pytest.mark.parametrize(
    ("name", "recall", "false"),
    [("eval-set.jsonl", 0.95, 0.1), *zip(HELD_OUT, (0.9, 0.85, 0.7), (0.1, 0.1, 0.15), strict=True)],
)
def test_the_false_precedent_rate_does_not_grow_with_the_store(name, recall, false):
    from failure_growth import GROWTH

    rows = lines(SETS / name)
    small = evaluation().evaluate(rows)
    assert small["recall_at_3"] >= recall and small["false_precedent_rate"] <= false
    for grow in GROWTH.values():
        large = evaluation().evaluate([*grow(2000, 1_779_000_000), *rows])
        assert large["false_precedents"] <= small["false_precedents"]
        assert large["recall_at_3"] >= recall


# ---------------------------------------------------------------- the measures


def test_metrics_on_a_hand_computed_ranking():
    toy = [
        {"id": "a", "family": "x", "relevant": [1], "results": [1, 9]},
        {"id": "b", "family": "x", "relevant": [2, 3], "results": [9, 2, 8, 3]},
        {"id": "c", "family": "y", "relevant": [4], "results": [9, 8, 7, 6, 5, 4]},
        {"id": "d", "family": "y", "relevant": [5], "results": []},
        {"id": "e", "family": "z", "relevant": [], "results": [9]},
    ]
    report = evaluation().measure(toy)
    assert report["queries"] == 5
    assert (report["with_relevant"], report["without_relevant"]) == (4, 1)
    assert report["recall_at_1"] == pytest.approx((1 + 0 + 0 + 0) / 4)
    assert report["recall_at_3"] == pytest.approx((1 + 1 / 2 + 0 + 0) / 4)
    assert report["recall_at_5"] == pytest.approx((1 + 1 + 0 + 0) / 4)
    assert report["mrr"] == pytest.approx((1 + 1 / 2 + 1 / 6 + 0) / 4)
    two = (1 / math.log2(3) + 1 / math.log2(5)) / (1 + 1 / math.log2(3))
    assert report["ndcg_at_10"] == pytest.approx((1 + two + 1 / math.log2(7) + 0) / 4)
    assert report["false_precedent_rate"] == 1.0
    # The first three results of each query are what an attempt would get: 2 + 3 + 3 + 0 + 1.
    assert (report["attached"], report["attached_irrelevant"]) == (9, 7)
    assert report["recall_at_3_by_family"] == {"x": 0.75, "y": 0.0}


def test_queries_without_relevant_records_count_only_toward_false_precedent_rate():
    answered = [{"id": "a", "family": "x", "relevant": [1], "results": [1]}]
    empty = [
        {"id": str(n), "family": "z", "relevant": [], "results": [7] if n == 0 else []} for n in range(4)
    ]
    alone, both = evaluation().measure(answered), evaluation().measure(answered + empty)
    for name in ("recall_at_1", "recall_at_3", "recall_at_5", "ndcg_at_10", "mrr"):
        assert alone[name] == both[name] == 1.0
    assert alone["false_precedent_rate"] is None
    assert both["false_precedent_rate"] == 0.25


def test_search_sees_only_records_older_than_the_query():
    error = "error: the total of the cart is wrong"
    rows = [
        record("before", 100, error),
        record("fixed-late", 200, error, resolved=900),
        query("q", 500, error, ["before"]),
        record("after", 600, error),
    ]
    [found] = evaluation().rankings(rows)
    assert found["results"] == ["before"]


def test_vocabulary_miss_count():
    rows = [
        record("same-words", 100, "error: cart total mismatch", checks=["unit"]),
        record("other-words", 200, "panic: goroutine deadlock", checks=["race"], klass="conflict"),
        # Both are found neither by signature nor, at a share nothing reaches, by text.
        query("q1", 300, "error: mismatch in cart total", ["same-words"]),
        query("q2", 400, "assert widget", ["other-words"]),
    ]
    report = evaluation().evaluate(rows, least=math.inf)
    assert (report["misses"], report["vocabulary_misses"]) == (2, 1)


# ---------------------------------------------------------------- the command


def test_report_is_one_json_object_with_all_fields(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_DATA", str(tmp_path / "untouched"))
    assert evaluation().main(["--set", str(SET)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert set(report) == FIELDS
    assert report["queries"] == sum(row["role"] == "query" for row in lines())
    assert not (tmp_path / "untouched").exists()


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A host with three resolved failures of one kind, one of another and an open one."""
    monkeypatch.setenv("LOCALCI_DATA", str(tmp_path))
    monkeypatch.setenv("LOCALCI_TOKEN_FILE", str(tmp_path / "no-token"))
    controller = make_controller(tmp_path, secrets={"KEY": SECRET})
    store = controller.store
    ids = [
        add_failure(
            store,
            f"{SECRET}\nE   AssertionError: expected 3 rows, got 2",
            pr=n,
            head=sha(str(n)),
            last_seen=NOW + n * DAY,
            **resolved(resolved=NOW + n * DAY + 60),
        )
        for n in (1, 2, 3)
    ]
    other = add_failure(
        store,
        "fatal: disk quota",
        names=("x.yml", "y", "z"),
        pr=4,
        head=sha("4"),
        last_seen=NOW + 4 * DAY,
        **resolved(resolved=NOW + 4 * DAY + 60),
    )
    add_failure(store, "E   KeyError: 'x'", pr=5, head=sha("5"), last_seen=NOW + 5 * DAY)
    controller.store.close()
    return tmp_path, ids, other


def test_replay_sheet_and_score_round_trip(host, capsys):
    root, (first, second, third), other = host
    sheet = root / "sheet.jsonl"
    assert evaluation().main(["--replay", "--out", str(sheet)]) == 0
    capsys.readouterr()
    rows = [json.loads(line) for line in sheet.read_text().splitlines()]
    assert [row["query"] for row in rows] == [first, second, third, other]
    assert [[item["record_id"] for item in row["results"]] for row in rows[:3]] == [
        [],
        [first],
        [second, first],
    ]
    assert all(row["relevant"] is None for row in rows)
    assert "expected 3 rows" in rows[1]["results"][0]["excerpt"]
    assert SECRET not in sheet.read_text()
    assert sheet.stat().st_mode & 0o077 == 0

    labels = [[], [first], [first], None]
    sheet.write_text(
        "".join(
            json.dumps({**row, "relevant": label}) + "\n" for row, label in zip(rows, labels, strict=True)
        )
    )
    assert evaluation().main(["--score", str(sheet)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert set(report) == FIELDS - {"recall_at_3_without_rule"} | {"unlabelled"}
    assert (report["queries"], report["unlabelled"]) == (3, 1)
    assert report["recall_at_1"] == 0.5 and report["recall_at_3"] == 1.0
    assert report["false_precedent_rate"] == 0.0


@pytest.mark.parametrize(
    ("value", "parts"),
    [
        ("FixtureOnlyMixedCaseKey", ["fixtureonlymixedcasekey"]),
        ("fixture-only/Pass phrase+NotReal", ["fixture", "phrase", "notreal"]),
    ],
    ids=["mixed case", "punctuation and spaces"],
)
def test_a_credential_added_after_capture_is_in_no_field_of_the_sheet(tmp_path, monkeypatch, value, parts):
    """The stored error lines are lower-cased, so they cannot be redacted any more."""
    monkeypatch.setenv("LOCALCI_DATA", str(tmp_path))
    monkeypatch.setenv("LOCALCI_TOKEN_FILE", str(tmp_path / "no-token"))
    controller = make_controller(tmp_path)
    for n in (1, 2):
        text = f"error: login with {value} was refused"
        fixed = resolved(resolved=NOW + n * DAY + 60, fix_summary=f"Replace {value}")
        names = ("ci.yml", "test", f"login {value}")
        seen = NOW + n * DAY
        add_failure(controller.store, text, names=names, pr=n, head=sha(str(n)), last_seen=seen, **fixed)
    controller.store.execute(
        "INSERT INTO secrets VALUES(?,?,?)",
        (REPO, "ci:LATER", controller.cipher.encrypt(value.encode()).decode()),
    )
    controller.store.close()
    sheet = tmp_path / "sheet.jsonl"
    assert evaluation().main(["--replay", "--out", str(sheet)]) == 0
    text = sheet.read_text()
    assert len(json.loads(text.splitlines()[1])["results"]) == 1
    assert "[redacted]" in text
    assert [part for part in parts if part in text.lower()] == []


def test_a_label_the_search_did_not_find_is_counted_from_the_stored_records(host, capsys):
    root, (first, second, _), other = host
    sheet = root / "sheet.jsonl"
    row = {"query": second, "repo": REPO, "scope": "s", "results": [], "relevant": [first, other]}
    sheet.write_text(json.dumps(row) + "\n")
    assert evaluation().main(["--score", str(sheet)]) == 0
    report = json.loads(capsys.readouterr().out)
    # The first has the query's own words, the other none of them.
    assert (report["misses"], report["vocabulary_misses"]) == (2, 1)


def test_a_sheet_of_an_earlier_version_is_an_error(host, capsys):
    """Its results have only a score, which says nothing on its own."""
    root, (first, second, _), _ = host
    sheet = root / "sheet.jsonl"
    old = {"record_id": first, "match": "text", "score": -40.0, "shared_words": 4}
    row = {"query": second, "repo": REPO, "scope": "s", "results": [old], "relevant": [first]}
    sheet.write_text(json.dumps(row) + "\n")
    with pytest.raises(SystemExit):
        evaluation().main(["--score", str(sheet)])
    assert "--replay" in capsys.readouterr().err


def test_a_query_that_is_no_longer_stored_is_an_error(host, capsys):
    root, (first, *_), _ = host
    sheet = root / "sheet.jsonl"
    row = {"query": 998, "repo": REPO, "scope": "s", "results": [], "relevant": [first]}
    sheet.write_text(json.dumps(row) + "\n")
    with pytest.raises(SystemExit):
        evaluation().main(["--score", str(sheet)])
    assert "998" in capsys.readouterr().err


def test_a_labelled_sheet_is_never_overwritten(host):
    root, *_ = host
    sheet = root / "sheet.jsonl"
    sheet.write_text("labels")
    with pytest.raises(SystemExit):
        evaluation().main(["--replay", "--out", str(sheet)])
    assert sheet.read_text() == "labels"


def test_a_label_that_is_no_record_is_an_error(host, capsys):
    root, (first, *_), _ = host
    sheet = root / "sheet.jsonl"
    sheet.write_text(
        json.dumps({"query": first, "repo": REPO, "scope": "s", "results": [], "relevant": [999]}) + "\n"
    )
    with pytest.raises(SystemExit):
        evaluation().main(["--score", str(sheet)])
    assert "999" in capsys.readouterr().err


def test_a_repository_with_unreadable_credentials_is_left_out(host, capsys):
    root, *_ = host
    with sqlite3.connect(root / "localci.db") as db:
        db.execute("UPDATE secrets SET ciphertext='broken' WHERE repo=?", (REPO,))
    sheet = root / "sheet.jsonl"
    assert evaluation().main(["--replay", "--out", str(sheet)]) == 0
    assert sheet.read_text() == ""


def test_harness_opens_no_write_connection(host, monkeypatch):
    root, *_ = host
    module = evaluation()
    database = root / "localci.db"
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    opened, connect = [], sqlite3.connect

    def spy(target, *args, **kwargs):
        opened.append(str(target))
        return connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    module.main(["--replay", "--out", str(root / "sheet.jsonl")])
    assert opened and all(target.startswith("file:") and "mode=ro" in target for target in opened)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    left = {path.name for path in root.iterdir()} - {"localci.db-wal", "localci.db-shm"}
    assert left == {"localci.db", "encryption.key", "sheet.jsonl"}

"""Search over the failure records: ranking, filters, hostile text, bounds and redaction."""

import json
import sqlite3

import pytest
from failure_support import (
    DAY,
    ERROR,
    NOW,
    REPO,
    SECRET,
    add_attempt,
    add_failure,
    add_record,
    add_run,
    drop_index,
    make_controller,
    resolved,
    search_module,
    sha,
)

pytestmark = pytest.mark.xfail(reason="pending: search")
RUN = "1" * 32
OTHER = "E   KeyError: 'invoice'"


@pytest.fixture
def controller(tmp_path):
    made = make_controller(tmp_path)
    yield made
    made.store.close()


def reference(store, text: str = ERROR, **fields) -> list[dict]:
    """The records of a run that just failed with ``text`` on pull request 1."""
    add_failure(store, text, **{"pr": 1, "head": sha("f"), "run_id": RUN, "last_seen": NOW + DAY, **fields})
    return search_module().reference_records(store, run_id=RUN)


def ids(rows: list[dict]) -> list[int]:
    return [row["id"] for row in rows]


# ---------------------------------------------------------------- ranking


def test_same_signature_ranks_before_any_text_match(controller):
    search, store = search_module(), controller.store
    text = add_failure(
        store, f"{ERROR}\n{ERROR} again", names=("ci.yml", "test", "unit"), head=sha("2"), **resolved()
    )
    same = add_failure(store, head=sha("3"), last_seen=NOW - 90 * DAY)
    found = search.similar(store, reference=reference(store))
    assert [(row["id"], row["match"]) for row in found] == [(same, "signature"), (text, "text")]
    assert found[0]["score"] == 0.0
    assert found[1]["score"] < 0


def test_resolved_before_unresolved_then_newest(controller):
    search, store = search_module(), controller.store
    old = add_failure(store, head=sha("2"), last_seen=NOW - 3 * DAY)
    new = add_failure(store, head=sha("3"), last_seen=NOW)
    fixed_old = add_failure(store, head=sha("4"), last_seen=NOW - 9 * DAY, **resolved())
    fixed_new = add_failure(store, head=sha("5"), last_seen=NOW - 8 * DAY, **resolved())
    assert ids(search.similar(store, reference=reference(store))) == [fixed_new, fixed_old, new, old]


def test_volatile_parts_do_not_change_the_first_result(controller):
    search, store = search_module(), controller.store
    before = (
        "2026-01-02T03:04:05Z /tmp/run-a1/test_rows.py line 12\n"
        "E   AssertionError: job 1a2b3c4d5e6f took 3.2s, expected 3 rows"
    )
    after = (
        "2026-05-06T07:08:09Z /tmp/run-zz/test_rows.py line 98\n"
        "E   AssertionError: job ffeeddccbbaa took 41s, expected 7 rows"
    )
    earlier = add_failure(store, before, head=sha("2"))
    for index in range(8):
        add_failure(store, f"E   AssertionError: totals {index} differ", head=f"{index:040x}")
    assert ids(search.similar(store, reference=reference(store, after)))[0] == earlier
    # Pasted as free text there is no signature, and the same failure is still first.
    found = search.similar(store, text=after)
    assert (
        found[0]["signature"]
        == search.similar(store, reference=reference(store, after, pr=2))[0]["signature"]
    )


@pytest.mark.parametrize(
    "filters",
    [
        {"repo": "o/other"},
        {"workflow": "nightly.yml"},
        {"workflow": ".github/workflows/nightly.yml"},
        {"signature": "wanted"},
        {"outcome": "resolved"},
        {"repo": "o/other", "workflow": "nightly.yml", "signature": "wanted", "outcome": "resolved"},
    ],
    ids=lambda filters: "+".join(filters),
)
def test_filters_repo_workflow_signature_outcome(controller, filters):
    search, store = search_module(), controller.store
    for index in range(4):
        add_failure(store, head=sha(str(index)))
    wanted = add_failure(
        store, repo="o/other", names=("nightly.yml", "test", "pytest"), head=sha("9"), **resolved()
    )
    if "signature" in filters:
        [row] = store.rows("SELECT signature FROM failure_records WHERE id=?", (wanted,))
        filters = {**filters, "signature": row["signature"]}
    assert ids(search.similar(store, text=ERROR, **filters)) == [wanted]


def test_unresolved_filter(controller):
    search, store = search_module(), controller.store
    add_failure(store, head=sha("2"), **resolved())
    still_open = add_failure(store, head=sha("3"))
    assert ids(search.similar(store, text=ERROR, outcome="unresolved")) == [still_open]


def test_reference_head_is_excluded(controller):
    search, store = search_module(), controller.store
    add_failure(store, OTHER, pr=1, head=sha("f"), source="lane")  # Same head, another source.
    other_head = add_failure(store, pr=1, head=sha("e"))
    assert ids(search.similar(store, reference=reference(store))) == [other_head]


def test_a_reference_stays_in_its_repository(controller):
    search, store = search_module(), controller.store
    add_failure(store, repo="o/other", head=sha("2"))
    failed = reference(store)
    assert search.similar(store, reference=failed) == []
    assert search.similar(store, reference=failed, repo="o/other") == []


def test_a_reference_without_a_record_finds_nothing(controller):
    search, store = search_module(), controller.store
    add_failure(store)
    assert search.similar(store, reference=[]) == []


# ---------------------------------------------------------------- what a run or an attempt refers to


def test_an_earlier_attempt_refers_to_the_record_its_retry_took_over(controller):
    """A retry that fails the same way moves the record's run id to the newer run."""
    search, store = search_module(), controller.store
    add_run(store, RUN, pr=1, head=sha("f"))
    add_run(store, "2" * 32, pr=1, head=sha("f"), attempt=2)
    record = add_failure(store, pr=1, head=sha("f"), run_id="2" * 32)
    assert ids(search.reference_records(store, run_id=RUN)) == [record]


def test_a_green_run_refers_to_no_failure_of_its_head(controller):
    search, store = search_module(), controller.store
    add_run(store, RUN, pr=1, head=sha("f"), state="success")
    add_failure(store, pr=1, head=sha("f"), run_id="2" * 32)
    assert search.reference_records(store, run_id=RUN) == []


def test_an_attempt_refers_to_the_record_of_its_head_and_class(controller):
    search, store = search_module(), controller.store
    add_attempt(store, "first", number=9, head=sha("f"))
    record = add_record(store, source="lane", pr=9, head=sha("f"), klass="own", attempt_id="second")
    add_record(store, source="lane", pr=9, head=sha("f"), klass="flaky", signature="1" * 16)
    assert ids(search.reference_records(store, attempt_id="first")) == [record]
    assert ids(search.reference_records(store, attempt_id="second")) == [record]


def test_unknown_run_and_attempt_are_not_an_empty_answer(controller):
    search = search_module()
    assert search.reference_records(controller.store, run_id=RUN) is None
    assert search.reference_records(controller.store, attempt_id="nothing") is None
    with pytest.raises(LookupError, match="Unknown run"):
        search.find(controller, run_id=RUN)
    with pytest.raises(LookupError, match="Unknown attempt"):
        search.find(controller, attempt_id="nothing")


def test_a_run_without_a_record_says_so(controller):
    search = search_module()
    add_run(controller.store, RUN)
    add_failure(controller.store, head=sha("2"))
    answer = search.find(controller, run_id=RUN)
    assert answer["results"] == []
    assert answer["reason"] == search.NOT_RECORDED


# ---------------------------------------------------------------- text from the caller


@pytest.mark.parametrize(
    "text",
    [
        '"',
        '""" OR "',
        "expected*",
        "NEAR(expected rows, 2)",
        "excerpt: expected",
        "{scope excerpt}: rows",
        "OR",
        "AND NOT",
        "-",
        "^expected",
        "rows') OR 1=1 --",
        "a + b",
        "\x00rows\ud800",
        "٣ ² ½",
    ],
)
def test_match_syntax_in_text_is_inert(controller, text):
    search, store = search_module(), controller.store
    add_failure(store)
    for query in (text, f"assertionerror {text}"):
        answer = search.find(controller, text=query)
        assert answer.get("reason", "") in ("", search.NO_WORDS), answer
    assert len(search.find(controller, text=f"assertionerror {text}")["results"]) == 1


def test_match_query_quotes_at_most_32_distinct_tokens():
    search = search_module()
    query = search.match_query('Expected "rows" OR rows NEAR(x)')
    assert query == '"expected" OR "rows" OR "or" OR "near" OR "x"'
    assert search.match_query("  - * ") == ""
    query = search.match_query(" ".join(f"word_{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(90)))
    assert query.count(" OR ") == 31
    # A placeholder of the normalizer stands for any value, so it would match everything.
    assert search.match_query("took 3.2s at 2026-01-02T03:04:05Z in /tmp/a/b") == '"took" OR "at" OR "in"'


def test_empty_text_uses_signature_and_filters_only(controller):
    search, store = search_module(), controller.store
    add_failure(store, OTHER, head=sha("2"))
    wanted = add_failure(store, head=sha("3"))
    [row] = store.rows("SELECT signature FROM failure_records WHERE id=?", (wanted,))
    [found] = search.similar(store, text=" ", signature=row["signature"])
    assert (found["id"], found["match"]) == (wanted, "signature")
    listed = search.similar(store, text="", workflow="ci.yml")
    assert [row["match"] for row in listed] == ["filter", "filter"]


def test_text_without_a_searchable_word_is_not_a_list_of_everything(controller):
    search = search_module()
    add_failure(controller.store)
    answer = search.find(controller, text="404")
    assert answer["results"] == []
    assert answer["reason"] == search.NO_WORDS


# ---------------------------------------------------------------- bounds


def test_limit_is_clamped_to_1_and_10(controller):
    search, store = search_module(), controller.store
    for index in range(12):
        add_failure(store, head=f"{index:040x}")
    failed = reference(store)
    assert len(search.similar(store, text=ERROR)) == 5
    for limit, expected in ((-3, 1), (0, 1), (1, 1), (10, 10), (99, 10), (10**30, 10)):
        assert len(search.similar(store, text=ERROR, limit=limit)) == expected, limit
        assert len(search.similar(store, reference=failed, limit=limit)) == expected, limit


@pytest.mark.parametrize("letter", ["x", "é", "€"])
def test_answer_fits_16000_bytes_by_dropping_from_the_end(controller, letter):
    search, store = search_module(), controller.store
    width = len(letter.encode())
    made = [
        add_failure(
            store,
            f"{ERROR}\n" + letter * ((1900 - len(ERROR)) // width),
            head=f"{index:040x}",
            last_seen=NOW - index,
            **resolved("agent-fix", fix_summary=letter * (600 // width)),
        )
        for index in range(10)
    ]
    [row] = store.rows("SELECT signature FROM failure_records WHERE id=?", (made[0],))
    answer = search.find(controller, signature=row["signature"], limit=10)
    # As the MCP tool sends it, the longer of the two encodings.
    assert len(json.dumps(answer)) <= 16_000
    kept = [item["record_id"] for item in answer["results"]]
    assert 0 < len(kept) < 10
    assert kept == made[: len(kept)]
    assert answer["reason"] == search.CUT


def test_excerpt_cut_to_1500_characters(controller):
    search = search_module()
    add_failure(controller.store, "head\n" + "y" * 1900 + "\nthe end", **resolved(fix_summary="z" * 900))
    [result] = search.find(controller, repo=REPO)["results"]
    assert len(result["excerpt"]) == 1500
    assert result["excerpt"].endswith("the end")  # The last lines say what failed.
    assert len(result["fix"]["summary"]) == 600


def test_a_lane_record_with_many_checks_still_fits(controller):
    search = search_module()
    checks = json.dumps(["é" * 200] * 50)
    add_record(controller.store, source="lane", klass="own", checks=checks, excerpt="é" * 1000)
    answer = search.find(controller, repo=REPO)
    assert len(answer["results"]) == 1
    assert len(json.dumps(answer)) <= 16_000


# ---------------------------------------------------------------- the answer


def test_answer_has_the_fixed_envelope_and_citations(controller):
    search, store = search_module(), controller.store
    add_run(store, RUN, head=sha("2"))
    store.execute(
        "INSERT INTO review_summaries(run_id,repo,pr,head,verdict,finding_count,created) VALUES(?,?,?,?,?,?,?)",
        (RUN, REPO, 7, sha("2"), "request_changes", 2, NOW),
    )
    fix = resolved("agent-fix", fix_ref="attempt-1", fix_summary="Sort the rows")
    record = add_failure(store, head=sha("2"), run_id=RUN, occurrences=3, created=NOW - DAY, **fix)
    answer = search.find(controller, text=ERROR)
    [result] = answer.pop("results")
    assert answer == {"untrusted": True, "notice": search.NOTICE, "index": "fts5"}
    assert result.pop("score") < 0
    assert len(result.pop("signature")) == 16
    assert result == {
        "record_id": record,
        "repo": REPO,
        "source": "run",
        "match": "text",
        "pr": 7,
        "head": sha("2"),
        "run_id": RUN,
        "run_retained": True,
        "attempt_id": "",
        "workflow": "ci.yml",
        "job": "test",
        "step": "pytest",
        "klass": "",
        "checks": [],
        "first_seen": NOW - DAY,
        "last_seen": NOW,
        "occurrences": 3,
        "excerpt": ERROR,
        "outcome": "resolved",
        "fix": {"kind": "agent-fix", "ref": "attempt-1", "commit": sha("9"), "summary": "Sort the rows"},
        "review": {"verdict": "request_changes", "finding_count": 2},
    }


def test_run_removed_by_prune_is_reported_as_gone(controller, monkeypatch):
    search, store = search_module(), controller.store
    add_run(store, RUN, head=sha("2"), finished=NOW - 20 * DAY)
    add_failure(store, head=sha("2"), run_id=RUN)
    assert search.find(controller, text=ERROR)["results"][0]["run_retained"] is True
    monkeypatch.setattr("localci.controller.time.time", lambda: NOW)
    store.execute("UPDATE runs SET published=1")
    controller.prune()
    assert not store.rows("SELECT 1 FROM runs")
    [result] = search.find(controller, text=ERROR)["results"]
    assert (result["run_id"], result["run_retained"]) == (RUN, False)
    # The record itself still answers for the run.
    assert "reason" not in search.find(controller, run_id=RUN)


def test_an_unresolved_record_has_no_fix_and_no_review(controller):
    search = search_module()
    add_failure(controller.store)
    [result] = search.find(controller, text=ERROR)["results"]
    assert (result["outcome"], result["fix"], result["review"]) == ("unresolved", None, None)


def test_credential_added_after_capture_is_redacted_on_read(controller):
    search, store = search_module(), controller.store
    add_failure(
        store,
        f"{ERROR} {SECRET}",
        names=(f"ci-{SECRET}", f"job {SECRET}", f"step {SECRET}"),
        **resolved("agent-fix", fix_summary=f"Remove {SECRET}"),
    )
    add_record(store, source="lane", klass="own", checks=json.dumps([f"lint {SECRET}"]), signature="2" * 16)
    assert SECRET in json.dumps(search.find(controller, repo=REPO))
    store.execute(
        "INSERT INTO secrets VALUES(?,?,?)",
        (REPO, "ci:LATE", controller.cipher.encrypt(SECRET.encode()).decode()),
    )
    answer = search.find(controller, repo=REPO)
    assert len(answer["results"]) == 2
    assert SECRET not in json.dumps(answer)
    assert "[redacted]" in answer["results"][0]["excerpt"]


def test_a_secret_is_redacted_before_the_excerpt_is_cut(tmp_path):
    search = search_module()
    controller = make_controller(tmp_path, secrets={"KEY": SECRET})
    half = len(SECRET) // 2
    add_failure(controller.store, f"start {SECRET}" + "y" * (1500 - half))  # The cut falls inside it.
    [result] = search.find(controller, repo=REPO)["results"]
    assert SECRET[-half:] not in result["excerpt"]
    controller.store.close()


def test_unreadable_credentials_omit_that_repository_with_reason(controller):
    search, store = search_module(), controller.store
    add_failure(store, head=sha("2"))
    readable = add_failure(store, repo="o/other", head=sha("3"))
    store.execute("INSERT INTO secrets VALUES(?,?,?)", (REPO, "ci:BROKEN", "not a ciphertext"))
    answer = search.find(controller, text=ERROR)
    assert [item["record_id"] for item in answer["results"]] == [readable]
    assert answer["reason"] == search.UNREADABLE


# ---------------------------------------------------------------- failure


def test_index_unavailable_returns_signature_tier_only_and_says_so(controller):
    search, store = search_module(), controller.store
    drop_index(store)
    same = add_failure(store, head=sha("2"))
    add_failure(store, f"{ERROR} again", names=("ci.yml", "test", "unit"), head=sha("3"))
    reference(store)
    answer = search.find(controller, run_id=RUN)
    assert [item["record_id"] for item in answer["results"]] == [same]
    assert answer["index"] == "unavailable"
    text = search.find(controller, text=ERROR)
    assert (text["index"], text["results"]) == ("unavailable", [])


def test_database_error_returns_empty_with_reason(controller):
    search, store = search_module(), controller.store
    add_failure(store)
    with store.connect() as db:
        db.execute("DROP TABLE failure_records_fts")
    answer = search.find(controller, text=ERROR)
    assert answer["untrusted"] is True
    assert answer["results"] == []
    assert answer["reason"] == search.UNAVAILABLE


def test_a_database_that_cannot_be_read_at_all_still_answers(controller, monkeypatch):
    search = search_module()

    def refuse(*args, **kwargs):
        raise sqlite3.OperationalError("fixture-only: disk I/O error")

    monkeypatch.setattr(controller.store, "rows", refuse)
    answer = search.find(controller, text=ERROR)
    assert (answer["results"], answer["reason"]) == ([], search.UNAVAILABLE)
    assert "fixture-only" not in json.dumps(answer)


def test_search_opens_no_write_connection(controller, monkeypatch):
    search, store = search_module(), controller.store
    add_failure(store, head=sha("2"))
    reference(store)
    connect, opened = store.connect, []

    def watched(*, write: bool = True):
        opened.append(write)
        return connect(write=write)

    monkeypatch.setattr(store, "connect", watched)
    assert search.find(controller, run_id=RUN)["results"]
    assert search.find(controller, text=ERROR)["results"]
    assert opened and not any(opened)

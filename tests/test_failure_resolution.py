"""What later turned a failure green, from stored rows only."""

import pytest

from tests.failure_support import (
    ERROR,
    NOW,
    REPO,
    SECRET,
    add_attempt,
    add_run,
    make_controller,
    memory,
    record,
    records,
    set_lane_pr,
    sha,
    step_events,
)

FAILING = step_events("test", "Unit tests", [ERROR])
FIX = ("outcome", "fix_kind", "fix_ref", "fix_commit", "fix_summary")


def fix_of(row: dict) -> tuple:
    return tuple(row[name] for name in FIX)


UNRESOLVED = ("unresolved", "", "", "", "")


class NoGitHub:
    """Capture and resolution read no GitHub: any use of the client fails the test."""

    def __init__(self, token_path):
        self.token_path = token_path

    def __getattr__(self, name):
        raise AssertionError(f"the sweep used GitHub ({name})")


@pytest.fixture
def swept(tmp_path):
    c = make_controller(tmp_path, secrets={"DEPLOY": SECRET})
    c.github = NoGitHub(tmp_path / "no-token")
    c.sweep = lambda now=NOW + 1000: memory().capture(c, now)
    yield c
    c.store.close()


# ---------------------------------------------------------------- runs


@pytest.mark.xfail(reason="pending: resolution")
def test_a_green_rerun_of_the_same_head_resolves_as_rerun(swept):
    add_run(swept.store, "red", events=FAILING)
    swept.sweep(NOW)
    assert fix_of(record(swept.store)) == UNRESOLVED
    add_run(swept.store, "green", state="success", attempt=2, finished=NOW + 100)
    swept.sweep()
    row = record(swept.store)
    assert fix_of(row) == ("resolved", "rerun", "green", "", "")
    assert row["resolved"] == NOW + 100


@pytest.mark.xfail(reason="pending: resolution")
def test_a_green_run_of_another_head_resolves_as_push(swept):
    add_run(swept.store, "red", events=FAILING)
    add_run(swept.store, "green", state="success", head=sha("c"), finished=NOW + 100)
    add_run(swept.store, "later", state="success", head=sha("d"), finished=NOW + 200)
    swept.sweep()
    assert fix_of(record(swept.store)) == ("resolved", "push", "green", sha("c"), "")


@pytest.mark.xfail(reason="pending: resolution")
def test_an_earlier_green_run_resolves_nothing(swept):
    add_run(swept.store, "green", state="success", head=sha("c"), finished=NOW - 100)
    add_run(swept.store, "red", events=FAILING)
    swept.sweep()
    assert fix_of(record(swept.store)) == UNRESOLVED


@pytest.mark.xfail(reason="pending: resolution")
def test_a_failure_that_comes_back_is_unresolved_again(swept):
    add_run(swept.store, "red", events=FAILING)
    add_run(swept.store, "green", state="success", attempt=2, finished=NOW + 100)
    swept.sweep()
    assert record(swept.store)["outcome"] == "resolved"
    add_run(swept.store, "again", attempt=3, finished=NOW + 200, events=FAILING)
    swept.sweep()
    row = record(swept.store)
    assert fix_of(row) == UNRESOLVED
    assert (row["occurrences"], row["resolved"]) == (2, None)


@pytest.mark.xfail(reason="pending: resolution")
def test_green_run_of_another_pull_request_resolves_nothing(swept):
    add_run(swept.store, "red", events=FAILING)
    add_run(swept.store, "green", state="success", pr=8, finished=NOW + 100)
    add_run(swept.store, "elsewhere", state="success", repo="o/other", finished=NOW + 100)
    swept.sweep()
    assert fix_of(record(swept.store)) == UNRESOLVED


# ---------------------------------------------------------------- lanes


@pytest.mark.parametrize("state", ["green", "merged"])
@pytest.mark.parametrize("kind", ["fix", "base-fix"])
@pytest.mark.xfail(reason="pending: resolution")
def test_a_head_a_fix_pushed_resolves_as_agent_fix(swept, state, kind):
    add_attempt(swept.store, "a1", kind=kind, head_after=sha("c"), summary="Sort the imports")
    set_lane_pr(swept.store, 9, "waiting", sha("c"))
    swept.sweep()
    assert fix_of(record(swept.store)) == UNRESOLVED
    set_lane_pr(swept.store, 9, state, sha("c"))
    swept.sweep()
    assert fix_of(record(swept.store)) == ("resolved", "agent-fix", "a1", sha("c"), "Sort the imports")


@pytest.mark.xfail(reason="pending: resolution")
def test_every_failure_of_the_pull_request_is_resolved_by_the_fix_that_went_green(swept):
    add_attempt(swept.store, "a1", head_after=sha("c"))
    add_attempt(swept.store, "a2", head=sha("c"), head_after=sha("d"), klass="own", finished=NOW + 50)
    set_lane_pr(swept.store, 9, "green", sha("d"))
    swept.sweep()
    assert [fix_of(r)[1:4] for r in records(swept.store)] == [("agent-fix", "a2", sha("d"))] * 2


@pytest.mark.xfail(reason="pending: resolution")
def test_the_fix_summary_is_redacted_and_cut_to_600_bytes(swept):
    add_attempt(swept.store, "a1", head_after=sha("c"), summary=f"\x1b[1mUse {SECRET} " + "é" * 600)
    set_lane_pr(swept.store, 9, "green", sha("c"))
    swept.sweep()
    summary = record(swept.store)["fix_summary"]
    assert summary.startswith("Use [redacted] é")
    assert 590 < len(summary.encode()) <= 600


@pytest.mark.xfail(reason="pending: resolution")
def test_green_at_its_own_head_after_a_rerun_resolves_as_rerun(swept):
    add_attempt(swept.store, "a1", kind="rerun", klass="flaky", outcome="rerun-requested")
    set_lane_pr(swept.store, 9, "green", sha("a"))
    swept.sweep()
    assert fix_of(record(swept.store)) == ("resolved", "rerun", "a1", "", "")


@pytest.mark.xfail(reason="pending: resolution")
def test_a_rerun_followed_by_another_attempt_on_the_head_fixed_nothing(swept):
    add_attempt(swept.store, "a1", kind="rerun", klass="flaky", outcome="rerun-requested")
    add_attempt(swept.store, "a2", outcome="error", finished=NOW + 60)
    set_lane_pr(swept.store, 9, "merged", sha("a"))
    swept.sweep()
    assert [fix_of(r) for r in records(swept.store)] == [UNRESOLVED] * 2


@pytest.mark.xfail(reason="pending: resolution")
def test_green_at_an_updates_head_resolves_as_update(swept):
    add_attempt(swept.store, "a1", kind="update", klass="stale", head_after=sha("c"), outcome="updated")
    set_lane_pr(swept.store, 9, "green", sha("c"))
    swept.sweep()
    assert fix_of(record(swept.store)) == ("resolved", "update", "a1", sha("c"), "")


@pytest.mark.xfail(reason="pending: resolution")
def test_green_at_a_head_no_attempt_made_resolves_as_push(swept):
    add_attempt(swept.store, "a1", outcome="no-change")
    set_lane_pr(swept.store, 9, "green", sha("c"))
    swept.sweep()
    assert fix_of(record(swept.store)) == ("resolved", "push", sha("c"), sha("c"), "")


@pytest.mark.xfail(reason="pending: resolution")
def test_agent_fix_wins_over_push_for_the_same_head(swept):
    # The attempt's end was never read, but the head it was about to push is recorded.
    add_attempt(swept.store, "a1", head_after=sha("c"), outcome="no-verdict", summary="")
    set_lane_pr(swept.store, 9, "green", sha("c"))
    swept.sweep()
    assert fix_of(record(swept.store))[1:4] == ("agent-fix", "a1", sha("c"))


@pytest.mark.xfail(reason="pending: resolution")
def test_a_red_head_a_fix_made_is_not_its_own_fix(swept):
    add_attempt(swept.store, "a1", head_after=sha("c"))
    add_attempt(swept.store, "a2", kind="fix", head=sha("c"), outcome="error", finished=NOW + 60)
    set_lane_pr(swept.store, 9, "green", sha("c"))
    swept.sweep()
    first, second = records(swept.store)
    assert first["fix_kind"] == "agent-fix"
    assert fix_of(second) == UNRESOLVED


@pytest.mark.xfail(reason="pending: resolution")
def test_a_staging_fix_is_followed_to_the_pull_request_it_opened(swept):
    fm = memory()
    add_attempt(
        swept.store, "a1", number=0, kind="base-fix", klass="base-wide", finished=None, outcome="running"
    )
    evidence = {"checks": [{"name": "lint", "log": "error: broken base"}]}
    fm.attach_lane_excerpt(swept.store, "a1", evidence, secrets=[], now=NOW)
    assert record(swept.store)["pr"] == 0
    swept.store.finish_lane_attempt("a1", "pushed", "Repair the base", sha("c"), 12, None)
    set_lane_pr(swept.store, 12, "green", sha("c"), kind="base-fix")
    swept.sweep()
    row = record(swept.store)
    assert (row["pr"], row["fix_kind"], row["fix_ref"]) == (12, "agent-fix", "a1")


@pytest.mark.xfail(reason="pending: resolution")
def test_unresolved_stays_unresolved_when_pull_request_closes(swept):
    add_attempt(swept.store, "a1", outcome="error")
    set_lane_pr(swept.store, 9, "released", sha("c"))
    add_run(swept.store, "red", events=FAILING)
    swept.store.replace_prs(REPO, [])
    swept.sweep()
    assert [fix_of(r) for r in records(swept.store)] == [UNRESOLVED] * 2


@pytest.mark.xfail(reason="pending: resolution")
def test_resolution_is_idempotent(swept):
    add_run(swept.store, "red", events=FAILING)
    add_run(swept.store, "green", state="success", attempt=2, finished=NOW + 100)
    add_attempt(swept.store, "a1", head_after=sha("c"))
    set_lane_pr(swept.store, 9, "green", sha("c"))
    swept.sweep()
    before = records(swept.store)
    assert {r["outcome"] for r in before} == {"resolved"}
    # A later green head does not rewrite what fixed it.
    set_lane_pr(swept.store, 9, "merged", sha("d"))
    add_run(swept.store, "later", state="success", head=sha("d"), finished=NOW + 300)
    swept.sweep(NOW + 5000)
    assert records(swept.store) == before

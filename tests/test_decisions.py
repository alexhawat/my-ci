import time

from localci.decisions import (
    agent_decisions_response,
    collect_decisions,
    github_waiting_age,
    mergecraft_blocking,
    mergecraft_inconclusive,
    rank_decisions,
    score_decision,
    stale_changes_requested,
)

HEAD = "a" * 40


def test_score_decision_prefers_blocking_then_severity_then_age():
    young = score_decision(merge_blocked=False, severity_rank=2, age_seconds=60)
    old = score_decision(merge_blocked=False, severity_rank=2, age_seconds=86400)
    blocked = score_decision(merge_blocked=True, severity_rank=0, age_seconds=60)
    assert blocked > old > young
    assert score_decision(merge_blocked=False, severity_rank=3, age_seconds=0) > young


def test_mergecraft_blocking_parses_threshold_message():
    step = {
        "name": "mergeCraft",
        "state": "failure",
        "message": "Review completed; 2 of 5 findings meet failure threshold: Major or Critical (CLI exit 11)",
        "review_failure_threshold": "major",
    }
    blocking, severity = mergecraft_blocking(step)
    assert blocking is True
    assert severity == 2


def test_stale_changes_requested_when_review_is_not_on_head():
    github = {
        "review_decision": "CHANGES_REQUESTED",
        "latest_reviews": [{"state": "CHANGES_REQUESTED", "commit": "b" * 40}],
    }
    assert stale_changes_requested(github, HEAD) is True
    github["latest_reviews"][0]["commit"] = HEAD
    assert stale_changes_requested(github, HEAD) is False


def test_stale_changes_requested_false_when_latest_reviews_missing():
    github = {"review_decision": "CHANGES_REQUESTED", "latest_reviews": []}
    assert stale_changes_requested(github, HEAD) is False


def test_collect_decisions_ranks_mergecraft_above_approval():
    now = time.time()
    run = {
        "id": "1" * 32,
        "repo": "o/r",
        "pr": 9,
        "head": HEAD,
        "state": "failure",
        "created": now - 100,
        "finished": now - 50,
        "retry_limit_reached": False,
        "steps": [
            {
                "name": "mergeCraft",
                "state": "failure",
                "message": "Review completed; 1 of 2 findings meet failure threshold: Major or Critical (CLI exit 11)",
                "review_failure_threshold": "major",
            }
        ],
    }
    items = collect_decisions(
        latest_runs=[run],
        pr_heads={("o/r", 9): HEAD},
        pr_titles={("o/r", 9): "Fix billing"},
        pr_merged=set(),
        pr_paused=set(),
        github_by_pr={
            ("o/r", 9): {
                "head": HEAD,
                "review_decision": "REVIEW_REQUIRED",
                "latest_reviews": [],
                "waiting_since": now - 10,
            }
        },
        now=now,
    )
    assert len(items) == 1
    assert items[0]["kind"] == "mergecraft_blocking"


def test_collect_decisions_includes_retry_exhausted():
    now = time.time()
    run = {
        "id": "2" * 32,
        "repo": "o/r",
        "pr": 3,
        "head": HEAD,
        "state": "failure",
        "created": now - 200,
        "finished": now - 10,
        "retry_limit_reached": True,
        "steps": [{"name": "ci.yml", "state": "failure"}],
    }
    items = collect_decisions(
        latest_runs=[run],
        pr_heads={("o/r", 3): HEAD},
        pr_titles={("o/r", 3): "Broken build"},
        pr_merged=set(),
        pr_paused=set(),
        github_by_pr={},
        now=now,
    )
    assert items[0]["kind"] == "retry_exhausted"


def test_mergecraft_inconclusive_excludes_blocking():
    step = {"state": "blocked", "message": "Review inconclusive"}
    assert mergecraft_inconclusive(step) is True
    blocking = {
        "state": "failure",
        "message": "Review completed; 1 of 2 findings meet failure threshold: Major or Critical (CLI exit 11)",
        "review_failure_threshold": "major",
    }
    assert mergecraft_inconclusive(blocking) is False


def test_github_waiting_age_uses_submitted_state_not_poll_time():
    now = 1000.0
    assert github_waiting_age({"waiting_since": 900.0}, now=now) == 100.0
    assert github_waiting_age({}, now=now) == 0.0


def test_collect_decisions_skips_draft_review_required():
    now = time.time()
    items = collect_decisions(
        latest_runs=[],
        pr_heads={("o/r", 5): HEAD},
        pr_titles={("o/r", 5): "WIP"},
        pr_merged=set(),
        pr_paused=set(),
        github_by_pr={
            ("o/r", 5): {
                "head": HEAD,
                "review_decision": "REVIEW_REQUIRED",
                "draft": True,
                "latest_reviews": [],
                "waiting_since": now - 999,
            }
        },
        now=now,
        pr_drafts={("o/r", 5)},
    )
    assert items == []


def test_agent_decisions_maps_kinds_and_omits_dashboard_only_rows():
    now = time.time()
    rows = agent_decisions_response(
        collect_decisions(
            latest_runs=[],
            pr_heads={},
            pr_titles={},
            pr_merged=set(),
            pr_paused=set(),
            github_by_pr={
                ("o/r", 4): {
                    "head": HEAD,
                    "review_decision": "REVIEW_REQUIRED",
                    "latest_reviews": [],
                    "waiting_since": now,
                }
            },
            now=now,
        )
    )
    assert rows == {"items": []}


def test_rank_decisions_is_stable():
    rows = rank_decisions(
        [
            {"score": 10.0, "repo": "z/z", "pr": 1},
            {"score": 20.0, "repo": "a/a", "pr": 2},
        ]
    )
    assert rows[0]["repo"] == "a/a"


def test_collect_decisions_github_kinds():
    now = time.time()
    other = "b" * 40
    items = collect_decisions(
        latest_runs=[],
        pr_heads={("o/r", 1): HEAD, ("o/r", 2): HEAD},
        pr_titles={("o/r", 1): "Mine", ("o/r", 2): "Stale"},
        pr_merged=set(),
        pr_paused=set(),
        github_by_pr={
            ("o/r", 1): {
                "head": HEAD,
                "review_decision": "REVIEW_REQUIRED",
                "waiting_since": now - 60,
                "latest_reviews": [],
            },
            ("o/r", 2): {
                "head": HEAD,
                "review_decision": "CHANGES_REQUESTED",
                "waiting_since": now - 120,
                "latest_reviews": [{"state": "CHANGES_REQUESTED", "commit": other}],
            },
        },
        now=now,
        operator_login="alice",
        pr_authors={("o/r", 1): "alice", ("o/r", 2): "alice"},
    )
    kinds = {row["pr"]: row["kind"] for row in items}
    assert kinds[1] == "approval_waiting"
    assert kinds[2] == "stale_changes_requested"


def test_collect_decisions_approval_waiting_only_for_operator_prs():
    now = time.time()
    items = collect_decisions(
        latest_runs=[],
        pr_heads={("o/r", 9): HEAD},
        pr_titles={("o/r", 9): "Other"},
        pr_merged=set(),
        pr_paused=set(),
        github_by_pr={
            ("o/r", 9): {
                "head": HEAD,
                "review_decision": "REVIEW_REQUIRED",
                "waiting_since": now - 5,
                "latest_reviews": [],
            }
        },
        now=now,
        operator_login="alice",
        pr_authors={("o/r", 9): "dependabot[bot]"},
    )
    assert items == []


def test_collect_decisions_bot_approval():
    now = time.time()
    run = {
        "id": "3" * 32,
        "repo": "o/r",
        "pr": 8,
        "head": HEAD,
        "state": "blocked",
        "end_reason": "awaiting_approval",
        "created": now - 30,
        "finished": now - 5,
        "retry_limit_reached": False,
        "steps": [],
    }
    items = collect_decisions(
        latest_runs=[run],
        pr_heads={("o/r", 8): HEAD},
        pr_titles={("o/r", 8): "Deps"},
        pr_merged=set(),
        pr_paused=set(),
        github_by_pr={},
        now=now,
    )
    assert len(items) == 1
    assert items[0]["kind"] == "bot_approval"


def test_collect_decisions_excludes_merged_paused_and_head_mismatch():
    now = time.time()
    run = {
        "id": "4" * 32,
        "repo": "o/r",
        "pr": 10,
        "head": "c" * 40,
        "state": "blocked",
        "end_reason": "awaiting_approval",
        "created": now,
        "finished": now,
        "retry_limit_reached": False,
        "steps": [],
    }
    assert (
        collect_decisions(
            latest_runs=[run],
            pr_heads={("o/r", 10): HEAD},
            pr_titles={("o/r", 10): "x"},
            pr_merged={("o/r", 10)},
            pr_paused=set(),
            github_by_pr={},
            now=now,
        )
        == []
    )
    assert (
        collect_decisions(
            latest_runs=[run],
            pr_heads={("o/r", 10): HEAD},
            pr_titles={("o/r", 10): "x"},
            pr_merged=set(),
            pr_paused={("o/r", 10)},
            github_by_pr={},
            now=now,
        )
        == []
    )


def test_collect_decisions_dedup_prefers_run_kind_over_github():
    now = time.time()
    run = {
        "id": "5" * 32,
        "repo": "o/r",
        "pr": 11,
        "head": HEAD,
        "state": "blocked",
        "end_reason": "awaiting_approval",
        "created": now,
        "finished": now,
        "retry_limit_reached": False,
        "steps": [],
    }
    items = collect_decisions(
        latest_runs=[run],
        pr_heads={("o/r", 11): HEAD},
        pr_titles={("o/r", 11): "Both"},
        pr_merged=set(),
        pr_paused=set(),
        github_by_pr={
            ("o/r", 11): {
                "head": HEAD,
                "review_decision": "REVIEW_REQUIRED",
                "waiting_since": now,
                "latest_reviews": [],
            }
        },
        now=now,
        operator_login="alice",
        pr_authors={("o/r", 11): "alice"},
    )
    assert len(items) == 1
    assert items[0]["kind"] == "bot_approval"

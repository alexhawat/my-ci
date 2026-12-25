"""Exercise the worker entry points with synthetic GitHub snapshots."""

import asyncio

import httpx
import pytest

from localci.auto_merge import AutoMerger
from tests import test_auto_merge as direct
from tests.lane_fakes import (
    FIRST_PROMOTION,
    REPO,
    LaneGitHub,
    check,
    deps_lane,
    make_store,
    promote_pass,
    repository,
    run_pass,
    seed,
    staged,
    state,
)
from tests.test_hourly_dependabot import hourly
from tests.test_lane_promote_gate import opened


@pytest.mark.parametrize("route", ["direct", "lane", "promotion"])
@pytest.mark.parametrize(
    ("status", "review", "allowed"),
    [
        ("CLEAN", None, True),
        ("HAS_HOOKS", "APPROVED", True),
        ("BLOCKED", None, False),  # Only an unrelated successful check has reported.
        ("UNKNOWN", None, False),
        ("missing", None, False),
        ("CLEAN", "missing", False),
        ("CLEAN", "UNKNOWN", False),
        ("CLEAN", "CHANGES_REQUESTED", False),
        ("CLEAN", "REVIEW_REQUIRED", False),
    ],
)
def test_admin_policy(tmp_path, caplog, route, status, review, allowed):
    repo = repository(viewerPermission="ADMIN")
    if route == "promotion":
        store, github, clock = opened(tmp_path, repo=repo, auto_merge=True)
        github.set_checks(FIRST_PROMOTION, [check()])
        pr = github.pr(REPO, FIRST_PROMOTION)
    elif route == "lane":
        store = make_store(tmp_path, lanes=[deps_lane()])
        seed(store, 1)
        pr = staged(1)
        github = LaneGitHub([pr], repo=repo)
    else:
        store = direct.make_store(tmp_path)
        pr = direct.node()
        github = direct.FakeGitHub([pr], repo=repo)
    for field, value in (("mergeStateStatus", status), ("reviewDecision", review)):
        if value == "missing":
            pr.pop(field, None)
        else:
            pr[field] = value
    caplog.clear()
    if route == "direct":
        asyncio.run(AutoMerger(store, github).run_once())
        assert github.merge.await_count == int(allowed)
        if not allowed:
            assert not github.deleted
    else:
        if route == "promotion":
            promote_pass(store, github, clock)
        else:
            run_pass(store, github)
        assert len(github.merges()) == int(allowed)
        if not allowed:
            assert not github.writes()
    assert "ADMIN" in caplog.text and "bypass" in caplog.text


@pytest.mark.parametrize("hourly_rule", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "baseRefName",
        "baseRefOid",
        "headRefOid",
        "checks",
        "reviewDecision",
        "labels",
        "gone",
        "error",
        "permission",
        "stable",
    ],
)
def test_last_read(tmp_path, hourly_rule, change):
    class Changed(LaneGitHub):
        async def lane_candidates(self, repo, *, max_pages=20):
            info, prs = await super().lane_candidates(repo, max_pages=max_pages)
            if len(self.candidate_reads) == 2:
                if change == "error":
                    raise httpx.ReadError("fixture-only secret")
                if change == "gone":
                    return info, []
                if change == "permission":
                    return {**info, "viewerPermission": "READ"}, prs
                if change == "checks":
                    return info, [staged(1, checks=[check(), check("lint", "FAILURE")])]
                if change == "headRefOid":
                    return info, [staged(1, sha="a" * 40)]
                if change != "stable":
                    value = {
                        "labels": {"nodes": [{"name": "hold"}]},
                        "reviewDecision": "REVIEW_REQUIRED",
                    }.get(change, "b" * 40)
                    return info, [{**prs[0], change: value}]
            return info, prs

    store = make_store(tmp_path, lanes=[hourly() if hourly_rule else deps_lane()])
    seed(store, 1)
    pr = staged(1, mergeStateStatus="CLEAN", reviewDecision=None)
    github = Changed([pr])
    run_pass(store, github)
    if change == "stable":
        [merge] = github.merges()
        assert merge[2]["sha"] == pr["headRefOid"]
    else:
        assert not github.writes()
        assert state(store, 1)[0] == "waiting"
        assert "fixture-only secret" not in state(store, 1)[1]
    assert len(github.candidate_reads) == 2


def test_promotion_rechecks_even_checks_ignored_by_routed_prs(tmp_path, monkeypatch):
    store, github, clock = opened(tmp_path, auto_merge=True)
    github.set_checks(FIRST_PROMOTION, [check()])
    read = github.lane_candidates
    github.candidate_reads.clear()

    async def changed(repo):
        if github.candidate_reads:
            github.set_checks(FIRST_PROMOTION, [check(), check("mergecraft review", "FAILURE")])
        return await read(repo)

    monkeypatch.setattr(github, "lane_candidates", changed)
    promote_pass(store, github, clock)
    assert len(github.candidate_reads) == 2
    assert not github.writes()
    assert state(store, FIRST_PROMOTION)[0] == "waiting"

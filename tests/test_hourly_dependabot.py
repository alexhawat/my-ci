"""Hourly direct repair uses the lane worker with synthetic GitHub and model responses."""

import json

import pytest

from localci.lanes import LaneConfig
from tests.lane_fakes import (
    REPO,
    LaneGitHub,
    check,
    deps_lane,
    make_store,
    review,
    reviews,
    rows,
    run_pass,
    staged,
)
from tests.test_lane_fix import Case


def hourly(**options):
    return deps_lane(
        hourly_dependabot=True,
        dependabot_auto_merge=True,
        create_branch=False,
        merge={"delete_branch": False},
        **options,
    )


def test_one_pass_per_hour_across_restarts_without_retargeting(tmp_path):
    store = make_store(tmp_path, lanes=[hourly()])
    prs = [staged(1, mergeStateStatus="CLEAN"), staged(2, mergeStateStatus="CLEAN")]
    github = LaneGitHub(prs)
    run_pass(store, github, wall_clock=lambda: 100)
    assert len(github.merges()) == 1
    reads = len(github.candidate_reads)
    run_pass(store, github, wall_clock=lambda: 3699)
    assert len(github.candidate_reads) == reads
    run_pass(store, github, wall_clock=lambda: 3700)
    assert len(github.merges()) == 2
    assert github.writes() == github.merges()


def test_no_other_authors_bases_forks_or_drafts(tmp_path):
    store = make_store(tmp_path, lanes=[hourly()])
    prs = [
        staged(1, typename="User"),
        staged(2, login="renovate"),
        staged(3, isDraft=True),
        staged(4, isCrossRepository=True),
        staged(5),
    ]
    prs[-1]["baseRefName"] = "main"
    github = LaneGitHub(prs)
    run_pass(store, github)
    assert not rows(store)
    assert not github.writes()


@pytest.mark.parametrize(
    "options",
    [
        {"checks": []},
        {"checks": [check(), check("extra", "NEUTRAL")]},
        {"checks": [check(), check("build", None, "IN_PROGRESS")]},
        {"reviewDecision": "CHANGES_REQUESTED"},
        {"mergeStateStatus": "BLOCKED"},
        {"total": 150},
        {"mergeStateStatus": None},
    ],
)
def test_requires_complete_green_checks_and_clean_merge(tmp_path, options):
    store = make_store(tmp_path, lanes=[hourly()])
    github = LaneGitHub([staged(1, **{"mergeStateStatus": "CLEAN", **options})])
    run_pass(store, github)
    assert not github.writes()
    assert rows(store)[1]["state"] == "waiting"


def test_merge_has_a_separate_opt_in(tmp_path):
    store = make_store(tmp_path, lanes=[{**hourly(), "dependabot_auto_merge": False}])
    github = LaneGitHub([staged(1, mergeStateStatus="CLEAN")])
    run_pass(store, github)
    assert not github.writes()
    assert rows(store)[1]["state"] == "green"


@pytest.mark.parametrize(
    "invalid",
    [
        {"green": {"ignore_checks": ["lint"]}},
        {"promote": {"enabled": True}},
        {"match": [{"labels": ["dependencies"]}]},
        {"fix": {"deny_paths": []}},
    ],
)
def test_hourly_rule_rejects_bypasses(invalid):
    with pytest.raises(ValueError):
        LaneConfig.model_validate({**hourly(), **invalid})


def test_single_failed_check_fixed_and_only_human_approved_green_commit_merged(tmp_path):
    case = Case(tmp_path)
    config = json.loads(case.store.repo(REPO)["config"])
    config["lanes"] = [hourly(fix={"enabled": True})]
    case.store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), REPO))
    case.store.execute("DELETE FROM lane_prs WHERE repo=?", (REPO,))
    case.github.set_checks(1, [check("lint", "FAILURE")])
    case.engine.wall_clock = lambda: 100
    case.run()
    [commit] = case.github.made_commits
    assert not case.github.merges()
    case.engine.wall_clock = lambda: 3700
    case.run()
    assert not case.github.merges()
    case.github.set_checks(1, [check("lint")])
    case.github.pr(REPO, 1)["mergeStateStatus"] = "CLEAN"
    reviews(case.github, commit)
    case.github.pages.return_value = []
    case.engine.wall_clock = lambda: 7300
    case.run()
    assert not case.github.merges()
    assert "human" in rows(case.store)[1]["reason"]
    case.github.pages.return_value = [review(commit)]
    case.engine.wall_clock = lambda: 10900
    case.run()
    [merge] = case.github.merges()
    assert merge[2]["sha"] == commit
    assert len(case.stub.calls) == 1


def test_rechecks_base_and_checks_before_merging(tmp_path):
    class Retargeted(LaneGitHub):
        async def lane_candidates(self, repo, *, max_pages=20):
            repository, prs = await super().lane_candidates(repo, max_pages=max_pages)
            if len(self.candidate_reads) == 2:
                prs = [{**prs[0], "baseRefName": "other"}]
            return repository, prs

    store = make_store(tmp_path, lanes=[hourly()])
    github = Retargeted([staged(1, mergeStateStatus="CLEAN")])
    run_pass(store, github)
    assert not github.writes()
    assert rows(store)[1]["state"] == "waiting"

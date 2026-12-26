"""A failure the staging branch causes is fixed once, by a pull request against the staging
branch (spec §8.4, §9; PRD R7; plan 0004 D7, W1.4).

Three routed pull requests fail the same check: one fix runs on the staging tip, its
result is pushed as a new ``lane-fix/<lane>-<8 hex>`` branch created at that tip, and one
pull request into the staging branch is opened and tracked with ``kind = base-fix``. The
router never routes it; no second base-fix starts while it is open; once it merges, the
routed pull requests are updated from the staging branch.
"""

import asyncio
import json
import time

from tests.lane_fakes import (
    BASE_MAIN,
    REFACTOR_STAGING,
    REFACTOR_TIP,
    REPO,
    STAGING,
    FixGitHub,
    blob_sha,
    check,
    deps_lane,
    head,
    make_engine,
    make_store,
    rows,
    seed,
    staged,
    tree_of_commit,
)
from tests.lane_fix_support import (
    StubEngine,
    attempts,
    control_json,
    make_fixer,
    make_origin,
    passes,
    seed_attempt,
    write,
)

FAILING = "checks failing: image-scan-slim failure"
RUNNING = "a fix of the staging branch dep_test is running"
NEW = b"import os\n\nVALUE = 2\n"
NO_CREDENTIALS = "no model credentials are stored for this repository's review scope"
DAILY = "the lane's fix budget of $10.00 for today (UTC) is spent; fixing resumes after midnight UTC"


class BaseCase:
    def __init__(self, tmp_path, *, edit=None, lane_fix=None, review=None, match=None, **stub):
        self.origin, shas = make_origin(tmp_path)
        self.tip = shas["base"]
        lane = deps_lane(fix={"enabled": True, **(lane_fix or {})})
        if match is not None:
            lane["match"] = match
        self.store = make_store(tmp_path, lanes=[lane])
        prs = [
            staged(n, checks=[check(), check("image-scan-slim", "FAILURE")], baseRefOid=self.tip)
            for n in (1, 2, 3)
        ]
        for pr in prs:
            seed(self.store, pr["number"], sha=pr["headRefOid"])
        self.github = FixGitHub(
            prs, branches={"main": BASE_MAIN, STAGING: self.tip, REFACTOR_STAGING: REFACTOR_TIP}
        )
        for pr in prs:
            self.github.workflow_runs[(pr["headRefOid"], "image-scan-slim")] = (
                80 + pr["number"],
                700 + pr["number"],
            )
            self.github.logs[700 + pr["number"]] = "image scan: CVE in base image\n"
        self.stub = StubEngine(
            write("src/app.py", NEW) if edit is None else edit,
            store=self.store,
            summary="Fix image scan\n",
            **stub,
        )
        self.fixer = make_fixer(tmp_path, self.stub, self.origin, review=review)
        self.engine = make_engine(self.store, self.github, fixer=self.fixer)

    def run(self, count=1):
        passes(self.engine, count)

    def restart(self):
        self.engine = make_engine(self.store, self.github, fixer=self.fixer)


def routed_reasons(store):
    return {n: (row["state"], row["reason"]) for n, row in rows(store).items() if row["kind"] == "routed"}


# ---------------------------------------------------------------- one fix for the lane


def test_three_base_wide_prs_get_one_fix_pr_into_the_staging_branch(tmp_path):
    case = BaseCase(tmp_path)
    case.run()
    [call] = case.stub.calls
    assert call["work_files"]["src/app.py"] == b"import os\n\nVALUE = 1\n"  # the staging tip
    [attempt] = attempts(case.store, kind="base-fix")
    branch = f"lane-fix/deps-{attempt['id'][:8]}"
    [new_tree] = case.github.made_trees
    [commit] = case.github.made_commits
    message = f"fix(deps): Fix image scan\n\nMy-CI-Lane-Attempt: {attempt['id']}"
    body = (
        "Fixes the check failing on the staging branch dep_test for #1, #2, #3.\n\n"
        f"Fix image scan\n\nMy-CI-Lane-Attempt: {attempt['id']}"
    )
    assert case.github.writes() == [
        ("POST", "repos/o/r/git/blobs", {"content": "aW1wb3J0IG9zCgpWQUxVRSA9IDIK", "encoding": "base64"}),
        (
            "POST",
            "repos/o/r/git/trees",
            {
                "base_tree": tree_of_commit(case.tip),
                "tree": [{"path": "src/app.py", "mode": "100644", "type": "blob", "sha": blob_sha(NEW)}],
            },
        ),
        ("POST", "repos/o/r/git/commits", {"message": message, "tree": new_tree, "parents": [case.tip]}),
        ("POST", "repos/o/r/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit}),
        (
            "POST",
            "repos/o/r/pulls",
            {"title": "fix(deps): Fix image scan", "head": branch, "base": STAGING, "body": body},
        ),
    ]
    requests = case.github.requests
    tip_read = max(
        i for i, r in enumerate(requests) if r == ("GET", f"repos/o/r/git/ref/heads/{STAGING}", None)
    )
    assert tip_read < requests.index(case.github.writes()[0])
    assert (
        attempt["number"],
        attempt["head_before"],
        attempt["head_after"],
        attempt["klass"],
        json.loads(attempt["checks"]),
        attempt["outcome"],
        attempt["finished"] is not None,
    ) == (100, case.tip, commit, "base-wide", ["image-scan-slim"], "pushed", True)
    fix_row = rows(case.store)[100]
    assert (
        fix_row["kind"],
        fix_row["lane"],
        fix_row["state"],
        fix_row["head"],
        fix_row["base"],
        fix_row["title"],
        fix_row["reason"],
    ) == (
        "base-fix",
        "deps",
        "waiting",
        commit,
        STAGING,
        "fix(deps): Fix image scan",
        "opened to fix the staging branch dep_test; checks are read at the next pass",
    )
    assert routed_reasons(case.store) == {n: ("red", f"{FAILING}; {RUNNING}") for n in (1, 2, 3)}
    assert attempts(case.store, kind="fix") == []
    assert all(rows(case.store)[n]["fix_attempts"] == 0 for n in (1, 2, 3))


def test_the_base_fix_task_names_the_staging_tip_and_the_prs_it_unblocks(tmp_path):
    case = BaseCase(tmp_path)
    case.run()
    [call] = case.stub.calls
    assert control_json(call, "task.json") == {
        "kind": "base-fix",
        "repo": REPO,
        "staging": STAGING,
        "head": case.tip,
        "class": "base-wide",
        "checks": ["image-scan-slim"],
        "pull_requests": [1, 2, 3],
    }
    assert call["env"] == {"OPENAI_API_KEY": "review-key-FAKE-not-a-real-key-0001"}


def test_a_second_pass_with_the_fix_pr_open_starts_nothing(tmp_path):
    # The lane would match my-ci's own login: the base-fix pull request is still never routed.
    case = BaseCase(tmp_path, match=[{"authors": ["dependabot[bot]"]}, {"authors": ["my-ci-bot"]}])
    case.run()
    before = list(case.github.writes())
    case.run()
    assert len(case.stub.calls) == 1
    assert case.github.writes() == before
    assert routed_reasons(case.store) == {
        n: ("red", f"{FAILING}; waiting for the staging-branch fix #100") for n in (1, 2, 3)
    }
    fix_row = rows(case.store)[100]
    assert (fix_row["kind"], fix_row["state"]) == ("base-fix", "waiting")


def test_a_restarted_worker_starts_no_second_base_fix_either(tmp_path):
    case = BaseCase(tmp_path)
    case.run()
    case.restart()
    case.run()
    assert len(case.stub.calls) == 1
    assert len([r for r in case.github.requests if r[:2] == ("POST", "repos/o/r/pulls")]) == 1


def test_no_second_base_fix_starts_while_one_is_running(tmp_path):
    block = asyncio.Event()
    case = BaseCase(tmp_path, block=block)

    async def go():
        await case.engine.run_once()
        assert case.stub.started is not None
        await asyncio.wait_for(case.stub.started.wait(), 30)
        await case.engine.run_once()
        block.set()
        await case.engine.drain()

    asyncio.run(go())
    assert len(case.stub.calls) == 1
    assert len(attempts(case.store, kind="base-fix")) == 1


def test_the_fix_pr_is_gated_and_merged_like_a_routed_pr(tmp_path):
    case = BaseCase(tmp_path)
    case.run(2)
    commit = rows(case.store)[100]["head"]
    from tests.lane_fakes import review, reviews

    case.github.set_checks(100, [check()])
    reviews(case.github, commit)
    case.github.pages.return_value = []
    case.run()
    assert not case.github.merges()
    case.github.pages.return_value = [review(commit)]
    case.run()
    merges = [r for r in case.github.requests if r[0] == "PUT" and r[1].endswith("/merge")]
    assert merges[0][:2] == ("PUT", "repos/o/r/pulls/100/merge")
    assert merges[0][2]["sha"] == commit
    assert rows(case.store)[100]["state"] == "merged"


def test_after_the_fix_merges_the_prs_are_classified_stale_and_updated(tmp_path):
    case = BaseCase(tmp_path)
    case.run(2)
    case.github.close(100, merged=True)
    case.github.branches[REPO][STAGING] = "d" * 40
    case.run()
    updates = sorted(r for r in case.github.writes() if r[1].endswith("/update-branch"))
    assert updates == [
        ("PUT", f"repos/o/r/pulls/{n}/update-branch", {"expected_head_sha": head(n)}) for n in (1, 2, 3)
    ]
    assert [rows(case.store)[n]["klass"] for n in (1, 2, 3)] == ["stale", "stale", "stale"]
    assert rows(case.store)[100]["state"] == "merged"
    assert len(case.stub.calls) == 1


# ---------------------------------------------------------------- bounded like other fixes


def test_a_refused_base_fix_opens_nothing_and_is_not_repeated_at_the_same_tip(tmp_path):
    case = BaseCase(
        tmp_path, edit=write(".github/workflows/ci.yml", b"on: push\n"), lane_fix={"max_attempts": 1}
    )
    case.run(2)
    assert len(case.stub.calls) == 1
    assert case.github.writes() == []
    [attempt] = attempts(case.store, kind="base-fix")
    assert (attempt["outcome"], attempt["summary"]) == (
        "refused",
        "refused .github/workflows/ci.yml: it is under the denied path .github/workflows/",
    )
    spent = "my-ci's fix of the staging branch dep_test was refused or changed nothing; fix the staging branch by hand"
    assert routed_reasons(case.store) == {n: ("red", f"{FAILING}; {spent}") for n in (1, 2, 3)}


def test_a_staging_tip_that_moved_during_the_fix_pushes_nothing(tmp_path):
    holder: dict = {}
    case = BaseCase(tmp_path, during=lambda: holder["github"].branches[REPO].__setitem__(STAGING, "c" * 40))
    holder["github"] = case.github
    case.run()
    [attempt] = attempts(case.store, kind="base-fix")
    assert (attempt["outcome"], attempt["summary"], attempt["head_after"]) == (
        "head-moved",
        "the staging branch dep_test moved before the push; nothing was pushed",
        "",
    )
    assert case.github.writes() == []


def test_a_base_fix_needs_review_credentials_too(tmp_path):
    case = BaseCase(tmp_path, review={})
    case.run()
    assert case.stub.calls == []
    assert routed_reasons(case.store) == {n: ("red", f"{FAILING}; {NO_CREDENTIALS}") for n in (1, 2, 3)}


def test_a_base_fix_counts_against_the_lanes_daily_budget(tmp_path):
    case = BaseCase(tmp_path)
    seed_attempt(case.store, number=9, cost=10.0, started=time.time() - 1, finished=time.time())
    case.run()
    assert case.stub.calls == []
    assert routed_reasons(case.store) == {n: ("red", f"{FAILING}; {DAILY}") for n in (1, 2, 3)}


def test_a_base_fix_attempt_is_charged_to_the_lane(tmp_path):
    case = BaseCase(tmp_path, cost=1.25)
    case.run()
    [attempt] = attempts(case.store, kind="base-fix")
    assert (attempt["lane"], attempt["cost_usd"]) == ("deps", 2.0)

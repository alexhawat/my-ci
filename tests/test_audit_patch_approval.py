"""Synthetic regressions for agent edits and the final automated merge decision."""

import asyncio

import pytest

from localci.auto_merge import AutoMerger
from localci.store import Store
from tests import test_auto_merge as auto
from tests import test_lane_promote_gate as promotion
from tests.lane_fakes import (
    REPO,
    STAGING_TIP,
    LaneGitHub,
    check,
    head,
    make_store,
    promote_pass,
    review,
    reviews,
    run_pass,
    seed,
    staged,
)
from tests.test_lane_patch_guard import delete, fix_lane, head_tree, refusal, write


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/test.yml",
        ".github/actions/custom/run.sh",
        "nested/action.yaml",
        ".mergecraft/config.yaml",
        "pkg/Makefile",
        "pkg/package.json",
        "pkg/conftest.py",
        "pkg/Dockerfile.dev",
        "compose.lightweight.yaml",
        "pkg/.dockerignore",
        "pkg/eslint.config.mjs",
        ".github/scripts/sdk_review.py",
        "ci/backup.yml",
        "pkg/pyproject.toml",
    ],
)
def test_mandatory_paths(path):
    lane = fix_lane(deny_paths=[])
    tree = head_tree({path: ("100644", b"special content")})
    assert refusal([write("src/app.py")], lane, tree) is None
    assert refusal([write(path)], lane, tree)
    assert refusal([delete(path), write("src/app.py")], lane, tree)
    assert refusal([write("src/app.py", b"special content")], lane, tree)


def legacy(store, number, sha):
    store.execute(
        """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,head_after,outcome,started)
    VALUES('attempt',?,?,'deps','fix','old',?,'pushed',1)""",
        (REPO, number, sha),
    )


def test_lane_requires_current_human_after_restart(tmp_path):
    store = make_store(tmp_path)
    seed(store, 1)
    legacy(store, 1, head(1))
    github = LaneGitHub([staged(1)])
    reviews(github, head(1))
    for evidence in (
        [],
        [review(head(2))],
        [review(head(1), kind="Bot")],
        [review(head(1)), review(head(1), "DISMISSED")],
    ):
        github.pages.return_value = evidence
        run_pass(store, github)
        assert not github.merges()
    store.execute("DELETE FROM lane_attempts")
    store = Store(tmp_path / "localci.db")
    run_pass(store, github)
    assert not github.merges()
    github.pages.return_value = [review(head(1))]
    run_pass(store, github)
    assert github.merges()


def test_default_branch_requires_fresh_approval(tmp_path):
    store = auto.make_store(tmp_path)
    legacy(store, 1, auto.HEAD)
    pr = auto.node(headRefOid=auto.OTHER)
    pr["commits"]["nodes"][0]["commit"]["oid"] = auto.OTHER
    github = auto.FakeGitHub([pr])
    reviews(github, auto.HEAD)
    merger = AutoMerger(store, github)
    asyncio.run(merger.run_once())
    github.merge.assert_not_awaited()
    github.pages.return_value = [review(auto.OTHER)]
    asyncio.run(merger.run_once())
    github.merge.assert_awaited_once()


def test_promotion_requires_its_own_approval(tmp_path):
    store, github, clock = promotion.opened(tmp_path, auto_merge=True)
    github.set_checks(promotion.N, [check()])
    legacy(store, 1, STAGING_TIP)
    reviews(github, head(1))
    promote_pass(store, github, clock)
    assert not github.merges()
    github.pages.return_value = [review(STAGING_TIP)]
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.merges()


@pytest.mark.parametrize("staging", [False, True])
def test_provenance_survives_lost_ref_response(tmp_path, staging):
    from localci.patch_approval import provenance
    from tests.test_lane_base_fix import BaseCase
    from tests.test_lane_fix import Case

    case = BaseCase(tmp_path) if staging else Case(tmp_path)
    seen = []

    async def lost_response(repo, branch, sha):
        seen.append((sha, provenance(case.store, repo)))
        raise RuntimeError("no response")

    if staging:
        case.github.create_branch = lost_response
    else:
        case.github.update_ref = lost_response
    case.run()
    (event,) = seen
    sha, known = event
    assert sha in known[0 if staging else 1]
    case.store.execute("DELETE FROM lane_attempts")
    assert provenance(Store(tmp_path / "localci.db"), REPO) == known


@pytest.mark.parametrize("permission", ["read", "triage", None])
def test_approval_requires_live_write_permission(tmp_path, permission):
    from unittest.mock import AsyncMock

    store = auto.make_store(tmp_path)
    legacy(store, 1, auto.HEAD)
    github = auto.FakeGitHub([auto.node()])
    github.pages = AsyncMock(return_value=[review(auto.HEAD)])
    github.request = AsyncMock(return_value={"permission": permission, "user": {"id": 9}})
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_not_awaited()


@pytest.mark.parametrize("lineage", ["direct", "squashed", "partial", "unrelated"])
def test_distinct_pull_provenance(tmp_path, lineage):
    from unittest.mock import AsyncMock

    store = auto.make_store(tmp_path)
    legacy(store, 2, auto.OTHER)
    github = auto.FakeGitHub([auto.node(baseRefOid=auto.BASE)])
    origin = {"direct": auto.OTHER, "squashed": "d" * 40}.get(lineage, head(3))
    github.compare = AsyncMock(
        return_value={
            "total_commits": 3 if lineage == "partial" else 2,
            "commits": [{"sha": origin}, {"sha": auto.HEAD}],
        }
    )
    reviews(github, auto.OTHER)
    merger = AutoMerger(store, github)
    asyncio.run(merger.run_once())
    if lineage == "unrelated":
        github.merge.assert_awaited_once()
        return
    github.merge.assert_not_awaited()
    github.pages.return_value = [review(auto.HEAD)]
    asyncio.run(merger.run_once())
    if lineage == "partial":
        github.merge.assert_not_awaited()
    else:
        github.merge.assert_awaited_once()


def test_malformed_second_review_page_cannot_grant_approval(tmp_path):
    from unittest.mock import AsyncMock

    from localci.github import GitHub

    store = auto.make_store(tmp_path)
    legacy(store, 1, auto.HEAD)
    github = auto.FakeGitHub([auto.node()])
    github.pages = GitHub.pages.__get__(github)
    github.request = AsyncMock(
        side_effect=[[review(auto.HEAD)] * 100, {}, {"permission": "write", "user": {"id": 9}}]
    )
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_not_awaited()
    assert github.request.await_count == 2


def test_staging_fix_rebinds_before_attempt_retention(tmp_path):
    from localci.patch_approval import provenance
    from tests.test_lane_base_fix import BaseCase

    case = BaseCase(tmp_path)
    case.run()
    case.store.execute("DELETE FROM lane_attempts")
    known = provenance(case.store, REPO)
    assert known[0] == known[100]


@pytest.mark.parametrize("path", ["tools/build.sh", "tests/conftest.py", "pkg/jest.setup.ts"])
def test_hooks_cannot_be_added_or_renamed_into_place(path):
    assert refusal([delete("src/app.py"), write(path)], fix_lane(deny_paths=[]))


def test_unexplained_legacy_fix_count_needs_approval(tmp_path):
    store = make_store(tmp_path)
    seed(store, 1, fix_attempts=1)
    github = LaneGitHub([staged(1)])
    reviews(github, head(2))
    run_pass(store, github)
    assert not github.merges()
    github.pages.return_value = [review(head(1))]
    run_pass(store, github)
    assert github.merges()

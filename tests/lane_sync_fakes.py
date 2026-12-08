"""Shared fixtures for the sync-by-pull-request tests (spec §10.5).

:class:`SyncGitHub` is :class:`tests.lane_fakes.PromoteGitHub` plus what bringing a staging
branch level needs from a fake: ``compare`` reports ``behind_by`` (the target's commits the
staging branch lacks, per branch in ``behind``), a promotion merged on GitHub leaves the
staging branch one commit behind, and a successful ``POST merges`` or the merge of a pull
request from a ``lane-sync/`` branch into the staging branch brings it level. Every request
is still recorded; anything the fakes do not know still fails the test.
"""

import copy
import json

from localci.github import GitHubError
from tests.lane_fakes import (
    FIRST_PROMOTION,
    PROMOTED,
    REPO,
    STAGING,
    PromoteGitHub,
    WallClock,
    make_store,
    merged_row,
    promote_lane,
    promote_pass,
    promotions,
)
from tests.lane_fakes import (
    HOUR as HOUR,
)
from tests.lane_fakes import (
    T0 as T0,
)

N = FIRST_PROMOTION
# The sync pull request: the next number the fake hands out after the promotion.
SYNC_PR = FIRST_PROMOTION + 1
# The pass that finds promotion #100 merged runs at T0 + 60: 2026-12-07 12:02 UTC.
SYNC_BRANCH = "lane-sync/dep_test-20261207-1202"
DIRECT = ("POST", "repos/o/r/merges", {"base": STAGING, "head": "main"})
RESUME = "; then resume the lane with Resume on the Lanes screen or POST /api/repos/o/r/lanes/deps/resume"


def ref_post(branch, sha):
    return ("POST", "repos/o/r/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})


def ref_delete(branch):
    return ("DELETE", f"repos/o/r/git/refs/heads/{branch}", None)


def merge_put(number=SYNC_PR, sha=PROMOTED, method="merge"):
    return ("PUT", f"repos/o/r/pulls/{number}/merge", {"sha": sha, "merge_method": method})


class SyncGitHub(PromoteGitHub):
    def __init__(self, prs=(), **kwargs):
        super().__init__(prs, **kwargs)
        # Commits of the target the named branch lacks, by branch name.
        self.behind: dict[str, int] = {}

    def merge_promotion(self, number: int):
        super().merge_promotion(number)
        self.behind[STAGING] = 1

    def sync_prs(self) -> list[dict]:
        return [pr for pr in self.prs[REPO] if pr["headRefName"].startswith("lane-sync/")]

    def sync_branches(self) -> list[str]:
        return sorted(b for b in self.branches[REPO] if b.startswith("lane-sync/"))

    def pulls_posts(self) -> list[tuple]:
        return [r for r in self.writes() if r[:2] == ("POST", "repos/o/r/pulls")]

    def refuse_direct_merge(self, status=422):
        self.fail("POST", "merges", GitHubError(status, "POST", "repos/o/r/merges"))

    async def promote_request(self, method, path, *, credential=None, **kwargs):
        rest_path = "/".join(path.split("?")[0].split("/")[3:])
        if method == "POST" and rest_path == "pulls":
            # A pull request from a fork's branch of the same name is no duplicate on GitHub.
            forks = [pr for pr in self.prs[REPO] if pr.get("isCrossRepository")]
            self.prs[REPO] = [pr for pr in self.prs[REPO] if pr not in forks]
            try:
                return await super().promote_request(method, path, credential=credential, **kwargs)
            finally:
                self.prs[REPO].extend(forks)
        result = await super().promote_request(method, path, credential=credential, **kwargs)
        if method == "GET" and rest_path.startswith("compare/") and isinstance(result, dict):
            head_ref = rest_path.removeprefix("compare/").partition("...")[2]
            result = {**result, "behind_by": self.behind.get(self.tip_name(head_ref), 0)}
        if method == "POST" and rest_path == "merges":
            self.behind[kwargs["json"]["base"]] = 0
        return result

    async def request(self, method, path, *, credential=None, **kwargs):
        rest_path = "/".join(path.split("?")[0].split("/")[3:])
        sync = None
        if method == "PUT" and rest_path.startswith("pulls/") and rest_path.endswith("/merge"):
            number = int(rest_path.split("/")[1])
            pr = next((p for p in self.prs[REPO] if p["number"] == number), None)
            if pr is not None and pr["headRefName"].startswith("lane-sync/"):
                sync = pr["baseRefName"]
        result = await super().request(method, path, credential=credential, **kwargs)
        if sync is not None:
            self.behind[sync] = 0
        return result

    def close_sync(self, number=SYNC_PR, *, merged=False):
        """Someone merged or closed the sync pull request on GitHub."""
        base = self.pr(REPO, number)["baseRefName"]
        self.close(number, merged=merged)
        if merged:
            self.behind[base] = 0


def sync_lane(*, green=None, merge=None, **promote) -> dict:
    """The deps lane with promotion on (merge method), routed pull requests squashed."""
    lane = promote_lane(**promote)
    if green is not None:
        lane["green"] = green
    if merge is not None:
        lane["merge"] = merge
    return lane


def promoted(tmp_path, *, prs=(), lane=None, **promote):
    """Promotion #100 is open (opened at T0 by an earlier pass); the clock is at T0 + 60."""
    store = make_store(tmp_path, lanes=[lane or sync_lane(**promote)])
    merged_row(store, 1, updated=T0 - HOUR)
    github = SyncGitHub(copy.deepcopy(list(prs)))
    clock = WallClock()
    promote_pass(store, github, clock)
    assert [p["number"] for p in promotions(store, "open")] == [N]
    github.requests.clear()
    clock.advance(60)
    return store, github, clock


def refused_then_merged(tmp_path, status=422, **kwargs):
    """``promoted``, then the operator merges the promotion and the staging branch's rules
    refuse the direct merge with ``status``."""
    store, github, clock = promoted(tmp_path, **kwargs)
    github.refuse_direct_merge(status)
    github.merge_promotion(N)
    return store, github, clock


def sync_open(tmp_path, **kwargs):
    """The sync pull request #101 is open, its checks still running; the clock moved on."""
    store, github, clock = refused_then_merged(tmp_path, **kwargs)
    promote_pass(store, github, clock)
    assert [pr["number"] for pr in github.sync_prs()] == [SYNC_PR]
    github.requests.clear()
    clock.advance(60)
    return store, github, clock


def work(store) -> dict:
    return store.lane_promotion_work(REPO)


def set_promote(store, **promote):
    """Change the deps lane's ``promote`` settings in the stored config, as Edit rules does."""
    saved = json.loads(store.repo(REPO)["config"])
    saved["lanes"][0]["promote"].update(promote)
    store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(saved), REPO))


def fork_pr(number, branch, base, *, sha, owner="evil"):
    """A pull request from a fork whose head branch has ``branch``'s name."""
    from tests.lane_fakes import staged

    pr = staged(number, login=owner, typename="User", baseRefName=base, headRefName=branch, sha=sha)
    pr["isCrossRepository"] = True
    pr["headRepository"] = {"nameWithOwner": f"{owner}/r"}
    pr["baseRefOid"] = "0" * 40
    return pr

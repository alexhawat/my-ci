"""Shared fixtures for the sync-by-pull-request tests (spec §10.5).

:class:`SyncGitHub` is :class:`tests.lane_fakes.PromoteGitHub` plus what bringing a staging
branch level needs from a fake: ``compare`` reports ``behind_by`` (the target's commits the
staging branch lacks, per branch in ``behind``), a promotion merged on GitHub leaves the
staging branch one commit behind, and a successful ``POST merges`` or the merge of a pull
request from a ``lane-sync/`` branch into the staging branch brings it level. Every request
is still recorded; anything the fakes do not know still fails the test.
"""

import copy
import hashlib
import json
from collections.abc import Callable

from localci.github import GitHubError
from tests.lane_fakes import (
    BASE_MAIN,
    FIRST_PROMOTION,
    PROMOTED,
    REFACTOR_TIP,
    REPO,
    STAGING,
    STAGING_TIP,
    SYNCED,
    PromoteGitHub,
    WallClock,
    make_store,
    merged_row,
    promote_lane,
    promote_pass,
    promotions,
    rest,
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
# The sync branch's head: the fake's merge of the target (at ``PROMOTED``) into it.
SYNC_HEAD = SYNCED
# Merging the target's commit into the sync branch, which starts at the staging tip.
SYNC_MERGE = ("POST", "repos/o/r/merges", {"base": SYNC_BRANCH, "head": PROMOTED})
RESUME = "; then resume the lane with Resume on the Lanes screen or POST /api/repos/o/r/lanes/deps/resume"


def ref_post(branch, sha):
    return ("POST", "repos/o/r/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})


def ref_delete(branch):
    return ("DELETE", f"repos/o/r/git/refs/heads/{branch}", None)


def merge_put(number=SYNC_PR, sha=SYNC_HEAD, method="merge"):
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
        if method == "GET" and rest_path.startswith("git/matching-refs/heads/"):
            # Every branch whose name starts with the prefix, in one answer.
            self.requests.append((method, path, kwargs.get("json")))
            # Paginated as GitHub does: ``per_page`` (30 by default, at most 100) and ``page``.
            prefix = rest_path.removeprefix("git/matching-refs/heads/")
            query = dict(part.split("=", 1) for part in path.partition("?")[2].split("&") if "=" in part)
            size, page = min(int(query.get("per_page", 30)), 100), int(query.get("page", 1))
            refs = [
                {"ref": f"refs/heads/{name}", "object": {"sha": sha, "type": "commit"}}
                for name, sha in sorted(self.branches[REPO].items())
                if name.startswith(prefix)
            ]
            return refs[(page - 1) * size : page * size]
        if method == "PATCH" and rest_path.startswith("pulls/") and (kwargs.get("json") or {}).get("state"):
            # ``PATCH pulls/{n} {state: closed}``: GitHub closes it, unmerged.
            self.requests.append((method, path, kwargs.get("json")))
            number = int(rest_path.split("/")[1])
            if kwargs["json"]["state"] != "closed" or not any(p["number"] == number for p in self.prs[REPO]):
                raise GitHubError(422, method, path)
            pr = self.pr(REPO, number)
            self.close(number)
            return {**rest(pr, merged=False), "state": "closed"}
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


def promoted(tmp_path, *, prs=(), lane=None, fake=None, **promote):
    """Promotion #100 is open (opened at T0 by an earlier pass); the clock is at T0 + 60.
    ``fake`` is the fake's class (:class:`SyncGitHub` by default)."""
    store = make_store(tmp_path, lanes=[lane or sync_lane(**promote)])
    merged_row(store, 1, updated=T0 - HOUR)
    github = (fake or SyncGitHub)(copy.deepcopy(list(prs)))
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


# ---------------------------------------------------------------- a commit graph


def commit_sha(seed: str) -> str:
    return hashlib.sha1(seed.encode()).hexdigest()


class GraphGitHub(SyncGitHub):
    """:class:`SyncGitHub` over a commit graph, for what depends on ancestry: every commit
    has parents and the set of changes its tree carries, and these requests are answered
    from the graph as GitHub answers them:

    - ``GET compare/{base}...{head}`` (names or commits): ``ahead_by`` and ``behind_by``
      count commits reachable from one side only; ``files`` lists what the head's tree has
      that the merge base's lacks, so merges of the target back in change no file.
    - ``POST merges`` (``head`` a branch or a commit): HTTP 204 and no change when the
      base branch already contains the head; HTTP 409 when the two sides carry changes
      listed together in ``conflicts``; else a new merge commit whose parents are the base
      tip and the head, the base branch moved to it, and the commit returned with its
      ``parents``.
    - ``GET git/commits/{sha}``: the commit's parents and tree.
    - ``POST pulls``: HTTP 422 when the head has nothing the base lacks (GitHub opens no
      empty pull request).
    - ``PUT pulls/{n}/merge`` with ``strict`` (the staging branch's rule that branches
      be up to date): HTTP 405 when the head does not contain the base's tip, which is
      how GitHub computes "behind". A merge makes a merge commit on the base.

    The promotion merged on GitHub (:meth:`merge_promotion`) is a merge commit on the
    target. ``after`` runs a callback once after the next matching request acted, to move
    a branch between two of my-ci's requests; ``push`` puts a commit someone made, with any
    parents and any tree, on a branch. :class:`SyncGitHub` is unchanged."""

    def __init__(self, prs=(), *, strict=True, **kwargs):
        super().__init__(prs, **kwargs)
        self.strict = strict
        # Pull requests GitHub refuses to merge for a reason other than being behind (a
        # missing approval, say): a plain HTTP 405.
        self.approval_required: set[int] = set()
        self.parents: dict[str, list[str]] = {}
        self.trees: dict[str, frozenset[str]] = {}
        self.made = 0
        # Changes that conflict when one side of a merge carries one and the other the other.
        self.conflicts: list[frozenset[str]] = []
        self.hooks: list[tuple[str, str, Callable[[], None]]] = []
        self.add(BASE_MAIN, [], {"README"})
        self.add(STAGING_TIP, [BASE_MAIN], {"README", "pr-1"})
        self.add(REFACTOR_TIP, [BASE_MAIN], {"README", "refactor"})

    def add(self, sha: str, parents: list[str], tree: set[str] | frozenset[str]):
        self.parents[sha], self.trees[sha] = list(parents), frozenset(tree)

    def known(self, sha: str) -> str:
        if sha not in self.parents:
            self.add(sha, [], {f"blob-{sha[:8]}"})  # a head the test made up: a root commit
        return sha

    def commit(self, parents: list[str], tree: set[str] | frozenset[str]) -> str:
        self.made += 1
        sha = commit_sha(f"commit-{self.made}")
        self.add(sha, parents, tree)
        return sha

    def land(self, branch: str, change: str) -> str:
        """A commit carrying ``change`` lands on ``branch`` (a routed or ordinary pull request)."""
        tip = self.known(self.branches[REPO][branch])
        sha = self.commit([tip], self.trees[tip] | {change})
        self.branches[REPO][branch] = sha
        return sha

    def push(self, branch: str, parents: list[str], tree: set[str] | frozenset[str]) -> str:
        """Someone pushes a commit they made with any ``parents`` and any ``tree`` (which
        need not be the merge of its parents) to ``branch``."""
        sha = self.commit([self.known(parent) for parent in parents], tree)
        self.branches[REPO][branch] = sha
        return sha

    def merge_into(self, branch: str, head_sha: str) -> str:
        """Someone merges ``head_sha`` into ``branch`` by hand (no conflict check)."""
        tip = self.known(self.branches[REPO][branch])
        sha = self.commit([tip, head_sha], self.trees[tip] | self.trees[self.known(head_sha)])
        self.branches[REPO][branch] = sha
        return sha

    def reach(self, sha: str) -> set[str]:
        seen: set[str] = set()
        stack = [sha]
        while stack:
            item = stack.pop()
            if item not in seen:
                seen.add(item)
                stack.extend(self.parents.get(item, []))
        return seen

    def contains(self, tip: str, sha: str) -> bool:
        return sha in self.reach(tip)

    def base_tree(self, one: str, other: str) -> frozenset[str]:
        common = self.reach(one) & self.reach(other)
        return frozenset().union(*(self.trees[sha] for sha in common)) if common else frozenset()

    def conflicting(self, one: str, other: str) -> bool:
        base = self.base_tree(one, other)
        ours, theirs = self.trees[one] - base, self.trees[other] - base
        return any(
            (a in ours and b in theirs) or (b in ours and a in theirs)
            for pair in self.conflicts
            for a, b in [sorted(pair)]
        )

    def behind_base(self, number: int) -> bool:
        """GitHub's "behind": the pull request's head does not contain its base's tip."""
        pr = self.pr(REPO, number)
        return not self.contains(pr["headRefOid"], self.branches[REPO][pr["baseRefName"]])

    def resolve(self, ref: str) -> str:
        branches = self.branches[REPO]
        if ref in branches:
            return self.known(branches[ref])
        return ref if ref in self.parents else ""

    def after(self, method: str, prefix: str, callback: Callable[[], None]):
        self.hooks.append((method, prefix, callback))

    def merge_promotion(self, number: int):
        pr = self.pr(REPO, number)
        self.close(number, merged=True)
        self.merge_into("main", self.known(pr["headRefOid"]))

    def close_sync(self, number=SYNC_PR, *, merged=False):
        pr = self.pr(REPO, number)
        self.close(number, merged=merged)
        if merged:
            self.merge_into(pr["baseRefName"], pr["headRefOid"])

    async def request(self, method, path, *, credential=None, **kwargs):
        result = await super().request(method, path, credential=credential, **kwargs)
        rest_path = "/".join(path.split("?")[0].split("/")[3:])
        hook = next((h for h in self.hooks if h[0] == method and rest_path.startswith(h[1])), None)
        if hook is not None:
            self.hooks.remove(hook)
            hook[2]()
        return result

    async def promote_request(self, method, path, *, credential=None, **kwargs):
        rest_path = "/".join(path.split("?")[0].split("/")[3:])
        body = kwargs.get("json")
        branches = self.branches[REPO]
        if method == "GET" and rest_path.startswith("compare/"):
            self.requests.append((method, path, body))
            base_ref, _, head_ref = rest_path.removeprefix("compare/").partition("...")
            base, head_ = self.resolve(base_ref), self.resolve(head_ref)
            if not base or not head_:
                raise GitHubError(404, method, path)
            ahead = len(self.reach(head_) - self.reach(base))
            behind = len(self.reach(base) - self.reach(head_))
            files = sorted(self.trees[head_] - self.base_tree(base, head_))
            return {
                "status": "diverged"
                if ahead and behind
                else "ahead"
                if ahead
                else "behind"
                if behind
                else "identical",
                "ahead_by": ahead,
                "behind_by": behind,
                "total_commits": ahead,
                "commits": [],
                "files": [{"filename": name, "status": "modified"} for name in files],
            }
        if method == "POST" and rest_path == "merges":
            self.requests.append((method, path, body))
            if body["base"] not in branches:
                raise GitHubError(404, method, path)
            tip, head_ = self.known(branches[body["base"]]), self.resolve(body["head"])
            if not head_:
                raise GitHubError(404, method, path)
            if self.contains(tip, head_):
                return None  # HTTP 204: nothing to merge
            if self.conflicting(tip, head_):
                raise GitHubError(409, method, path)
            sha = self.commit([tip, head_], self.trees[tip] | self.trees[head_])
            branches[body["base"]] = sha
            return {
                "sha": sha,
                "commit": {"message": f"Merge {body['head']} into {body['base']}"},
                "parents": [{"sha": tip}, {"sha": head_}],
            }
        if method == "GET" and rest_path.startswith("git/commits/"):
            self.requests.append((method, path, body))
            sha = rest_path.removeprefix("git/commits/")
            if sha not in self.parents:
                raise GitHubError(404, method, path)
            return {
                "sha": sha,
                "tree": {"sha": commit_sha(f"tree-{sorted(self.trees[sha])}")},
                "parents": [{"sha": parent} for parent in self.parents[sha]],
            }
        if method == "POST" and rest_path == "pulls":
            head_branch, base = body["head"], body["base"]
            if head_branch in branches and base in branches:
                if self.contains(self.known(branches[base]), self.known(branches[head_branch])):
                    self.requests.append((method, path, body))
                    raise GitHubError(422, method, path)  # "No commits between ..."
        if method == "PUT" and rest_path.startswith("pulls/") and rest_path.endswith("/merge"):
            self.requests.append((method, path, body))
            number = int(rest_path.split("/")[1])
            pr = self.pr(REPO, number)
            if body.get("sha") != pr["headRefOid"]:
                raise GitHubError(409, method, path)
            tip, head_ = self.known(branches[pr["baseRefName"]]), self.known(pr["headRefOid"])
            if number in self.approval_required:
                raise GitHubError(405, method, path)
            if self.strict and not self.contains(head_, tip):
                # "Head branch is not up to date with the base branch": not a 405 to retry.
                raise GitHubError(405, method, path, behind=True)
            if self.conflicting(tip, head_):
                raise GitHubError(405, method, path)
            sha = self.commit([tip, head_], self.trees[tip] | self.trees[head_])
            branches[pr["baseRefName"]] = sha
            self.prs[REPO].remove(pr)
            self.merge_requested.add(number)
            self.gone[number] = {**rest(pr, merged=True), "merge_commit_sha": sha}
            return {"sha": sha, "merged": True, "message": "Pull Request successfully merged"}
        return await super().promote_request(method, path, credential=credential, **kwargs)

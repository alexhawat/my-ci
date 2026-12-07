"""Shared fixtures for the tracker and merge tests (plan 0002).

:class:`LaneGitHub` extends the router's fake (``tests/test_lane_router.py``) with what
tracking and merging need: ``PUT pulls/{n}/merge`` (409 when the ``sha`` is not the head,
as GitHub answers), ``DELETE git/refs/heads/{branch}``, and REST reads of pull requests
that are no longer open. Every request is recorded; any other path fails the test.
Nothing reaches the network or reads a token file.
"""

import asyncio
import json

import httpx

from localci.github import GitHubError
from tests.test_lane_router import (
    REPO,
    STAGING,
    STAGING_TIP,
    FakeGitHub,
    add_repo,
    check,
    lane,
    node,
    repository,
)
from tests.test_lane_router import (
    make_engine as router_engine,
)

BASE_MAIN = "b" * 40
MERGE_SHA = "d" * 40
REFACTOR_STAGING = "ref_test"
REFACTOR_TIP = "f" * 40


def head(number: int) -> str:
    """A distinct head commit per pull request number (1 to 9)."""
    return str(number) * 40


def status(context="my-ci", state="SUCCESS"):
    return {"__typename": "StatusContext", "context": context, "state": state}


def staged(number, *, checks=None, total=None, sha=None, labels=(), **fields):
    """An open pull request already on the deps lane's staging branch, with its own head."""
    sha = sha or head(number)
    contexts = [check()] if checks is None else checks
    value = node(number, base=STAGING, labels=labels, **{"headRefOid": sha, **fields})
    if "commits" not in fields:
        value["commits"] = {
            "nodes": [
                {
                    "commit": {
                        "oid": sha,
                        "statusCheckRollup": {
                            "contexts": {
                                "totalCount": len(contexts) if total is None else total,
                                "nodes": contexts,
                            }
                        },
                    }
                }
            ]
        }
    return value


def refactor_pr(number, **fields):
    """An open pull request of the refactor lane (a user's, labelled), on its staging branch."""
    value = staged(number, labels=("refactor",), login="octo-cat", typename="User", **fields)
    value["baseRefName"] = REFACTOR_STAGING
    return value


def deps_lane(**fields) -> dict:
    return lane(match=[{"authors": ["dependabot[bot]"]}], **fields)


def refactor_lane(**fields) -> dict:
    return lane(id="refactor", staging_branch=REFACTOR_STAGING, match=[{"labels": ["refactor"]}], **fields)


class LaneGitHub(FakeGitHub):
    """The router's fake plus merges, branch deletion and closed pull requests."""

    def __init__(self, prs, **kwargs):
        branches = kwargs.pop(
            "branches", {"main": BASE_MAIN, STAGING: STAGING_TIP, REFACTOR_STAGING: REFACTOR_TIP}
        )
        super().__init__(prs, branches=branches, **kwargs)
        for pr in prs:
            self.branches[REPO].setdefault(pr["headRefName"], pr["headRefOid"])
        # REST answers for pull requests that are no longer open, by number.
        self.gone: dict[int, dict] = {}
        # Per pull request, exceptions the merge request raises before merging, in order.
        self.merge_errors: dict[int, list[Exception]] = {}
        # Merged on GitHub, but the answer to the merge request is lost.
        self.lost_answer: set[int] = set()
        # Accepted (HTTP 200) but left open, as a merge queue does.
        self.queued: set[int] = set()
        # Errors for the read of a pull request after its merge request.
        self.read_back_errors: dict[int, Exception] = {}
        self.merge_requested: set[int] = set()

    async def lane_candidates(self, repo, *, max_pages=20):
        # A copy of the list, as a real read is: merging below removes the pull request
        # from the open list without changing what this pass already read.
        repository_, prs = await super().lane_candidates(repo, max_pages=max_pages)
        return repository_, list(prs)

    auto_merge_candidates = lane_candidates

    def merges(self):
        return [r for r in self.requests if r[0] == "PUT"]

    def deletes(self):
        return [r for r in self.requests if r[0] == "DELETE"]

    def close(self, number, *, merged=False):
        pr = self.pr(REPO, number)
        self.prs[REPO].remove(pr)
        self.gone[number] = rest(pr, merged=merged)

    async def request(self, method, path, *, credential=None, **kwargs):
        parts = path.split("/")
        repo = "/".join(parts[1:3])
        rest_path = "/".join(parts[3:])
        body = kwargs.get("json")
        if method == "PUT" and rest_path.startswith("pulls/") and rest_path.endswith("/merge"):
            self.requests.append((method, path, body))
            number = int(rest_path.split("/")[1])
            errors = self.merge_errors.get(number) or []
            if errors:
                raise errors.pop(0)
            pr = self.pr(repo, number)
            if body.get("sha") != pr["headRefOid"]:
                raise GitHubError(409, method, path)
            self.merge_requested.add(number)
            if number in self.queued:
                return {"merged": True, "message": "queued"}
            self.prs[repo].remove(pr)
            self.gone[number] = rest(pr, merged=True)
            self.branches[repo][pr["baseRefName"]] = MERGE_SHA
            if number in self.lost_answer:
                raise httpx.ReadTimeout("no answer")
            return {"sha": MERGE_SHA, "merged": True, "message": "Pull Request successfully merged"}
        if method == "DELETE" and rest_path.startswith("git/refs/heads/"):
            self.requests.append((method, path, body))
            branch = rest_path.removeprefix("git/refs/heads/")
            if branch not in self.branches.get(repo, {}):
                raise GitHubError(422, method, path)
            del self.branches[repo][branch]
            return None
        if method == "GET" and rest_path.startswith("pulls/") and rest_path.count("/") == 1:
            number = int(rest_path.split("/")[1])
            if number in self.merge_requested and number in self.read_back_errors:
                self.requests.append((method, path, body))
                raise self.read_back_errors[number]
            if number in self.gone:
                self.requests.append((method, path, body))
                return self.gone[number]
        return await super().request(method, path, credential=credential, **kwargs)


def rest(pr: dict, *, merged: bool) -> dict:
    """The REST shape of a closed pull request."""
    return {
        "number": pr["number"],
        "state": "closed",
        "draft": pr["isDraft"],
        "merged": merged,
        "merge_commit_sha": MERGE_SHA if merged else None,
        "base": {"ref": pr["baseRefName"], "repo": {"full_name": REPO}},
        "head": {"ref": pr["headRefName"], "sha": pr["headRefOid"], "repo": {"full_name": REPO}},
    }


def make_store(tmp_path, *, lanes=None, enabled=False, watch_only=True, **config):
    from localci.store import Store

    store = Store(tmp_path / "localci.db")
    add_repo(store, REPO, enabled=enabled, watch_only=watch_only, lanes=lanes)
    if config:
        saved = json.loads(store.repo(REPO)["config"])
        store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps({**saved, **config}), REPO))
    return store


def seed(
    store, number, *, lane_id="deps", state="waiting", sha=None, base=STAGING, reason="", fix_attempts=0
):
    """A routed row as an earlier pass left it."""
    store.upsert_lane_pr(
        REPO,
        number,
        lane=lane_id,
        state=state,
        head=sha or head(number),
        base=base,
        reason=reason,
        title=f"Bump thing {number}",
        author="dependabot[bot]",
    )
    if fix_attempts:
        store.execute(
            "UPDATE lane_prs SET fix_attempts=? WHERE repo=? AND number=?", (fix_attempts, REPO, number)
        )


def make_engine(store, github, **kwargs):
    return router_engine(store, github, **kwargs)


def run_pass(store, github, **kwargs):
    asyncio.run(make_engine(store, github, **kwargs).run_once())


def track_pass(store, github):
    """One pass with the merge step stubbed out, so the states ``track`` sets stay visible."""
    from unittest.mock import AsyncMock

    engine = make_engine(store, github)
    engine.merge = AsyncMock()
    asyncio.run(engine.run_once())


def rows(store) -> dict[int, dict]:
    return {row["number"]: row for row in store.lane_prs(REPO)}


def state(store, number) -> tuple[str, str]:
    row = rows(store)[number]
    return row["state"], row["reason"]


def lane_result(store, lane_id="deps") -> dict:
    return store.lane_results()[REPO]["lanes"][lane_id]


__all__ = [
    "BASE_MAIN",
    "MERGE_SHA",
    "REFACTOR_STAGING",
    "REPO",
    "STAGING",
    "STAGING_TIP",
    "LaneGitHub",
    "check",
    "deps_lane",
    "head",
    "lane",
    "lane_result",
    "make_engine",
    "make_store",
    "node",
    "refactor_lane",
    "refactor_pr",
    "repository",
    "rest",
    "rows",
    "run_pass",
    "seed",
    "staged",
    "state",
    "status",
    "track_pass",
]

"""Shared fixtures for the tracker, merge, diagnosis and remedy tests (plans 0002, 0003).

:class:`LaneGitHub` extends the router's fake (``tests/test_lane_router.py``) with what
tracking and merging need: ``PUT pulls/{n}/merge`` (409 when the ``sha`` is not the head,
as GitHub answers), ``DELETE git/refs/heads/{branch}``, and REST reads of pull requests
that are no longer open. Every request is recorded; any other path fails the test.
Nothing reaches the network or reads a token file.

For the diagnoser (plan 0003) :class:`LaneGitHub` also answers the two lane-only reads,
``branch_checks`` (the staging branch tip's checks) and ``check_runs`` (a head's checks with
their job and workflow-run ids), as methods: they are recorded in their own lists, not in
``requests``, so ``writes()`` stays the list of mutations. :class:`RemedyGitHub` adds the
two agent-free remedies, ``POST actions/runs/{id}/rerun-failed-jobs`` and
``PUT pulls/{n}/update-branch``.

For the fixer (plan 0004) :class:`FixGitHub` adds the Git Data API (blobs, trees, commits,
non-forced ref updates), ``POST pulls``, and the two evidence reads ``job_log_tail`` and
``pull_diff`` as methods. It refuses a forced ref update outright.
"""

import asyncio
import base64
import copy
import hashlib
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
    repository,
)
from tests.test_lane_router import (
    make_engine as router_engine,
)
from tests.test_lane_router import node as router_node

BASE_MAIN = "b" * 40
MERGE_SHA = "d" * 40
REFACTOR_STAGING = "ref_test"
REFACTOR_TIP = "f" * 40


def head(number: int) -> str:
    """A distinct head commit per pull request number (1 to 9)."""
    return str(number) * 40


def status(context="my-ci", state="SUCCESS"):
    return {"__typename": "StatusContext", "context": context, "state": state}


def node(number=1, **fields):
    """The router's PR with a confirmed GitHub merge state for lane tracking."""
    fields.setdefault("mergeStateStatus", "CLEAN")
    fields.setdefault("reviewDecision", None)
    return router_node(number, **fields)


def staged(number, *, checks=None, total=None, sha=None, labels=(), **fields):
    """An open pull request already on the deps lane's staging branch, with its own head."""
    sha = sha or head(number)
    contexts = [check()] if checks is None else checks
    # A routed pull request's base commit is the staging branch's tip (plan 0003 reads it).
    fields.setdefault("baseRefOid", STAGING_TIP)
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
    based = "baseRefOid" in fields
    value = staged(number, labels=("refactor",), login="octo-cat", typename="User", **fields)
    value["baseRefName"] = REFACTOR_STAGING
    if not based:
        value["baseRefOid"] = REFACTOR_TIP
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
        # Plan 0003's lane-only reads. Failing checks on a branch tip, by branch name.
        self.staging_outcomes: dict[str, list[tuple[str, str]]] = {}
        # Job and workflow-run ids GitHub reports for a check run, by (head sha, check name).
        self.workflow_runs: dict[tuple[str, str], tuple[int | None, int | None]] = {}
        self.branch_check_reads: list[tuple[str, str]] = []
        self.check_run_reads: list[tuple[str, str]] = []
        # Exceptions the next reads raise, in order.
        self.branch_check_errors: list[Exception] = []
        self.check_run_errors: list[Exception] = []

    async def lane_candidates(self, repo, *, max_pages=20):
        # A copy of the list, as a real read is: merging below removes the pull request
        # from the open list without changing what this pass already read.
        repository_, prs = await super().lane_candidates(repo, max_pages=max_pages)
        return repository_, list(prs)

    auto_merge_candidates = lane_candidates

    async def branch_checks(self, repo, branch):
        """The staging tip and its checks: ``{"oid": sha, "outcomes": [(name, outcome)]}``."""
        self.branch_check_reads.append((repo, branch))
        if self.branch_check_errors:
            raise self.branch_check_errors.pop(0)
        return {"oid": self.branches[repo][branch], "outcomes": list(self.staging_outcomes.get(branch, []))}

    async def check_runs(self, repo, sha):
        """The checks on an open pull request's head ``sha``, with ids from ``workflow_runs``:
        ``[{"name", "type": "check" | "status", "outcome", "job_id", "run_id"}]``."""
        self.check_run_reads.append((repo, sha))
        if self.check_run_errors:
            raise self.check_run_errors.pop(0)
        # By commit, as GitHub reads it: a head someone has since replaced still has its checks.
        known = self.prs[repo] + getattr(self, "snapshots", [])
        pr = next((p for p in known if p["headRefOid"] == sha), None)
        if pr is None:
            return []
        result = []
        for item in pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]:
            if item["__typename"] == "CheckRun":
                outcome = (
                    (item.get("conclusion") or "PENDING") if item["status"] == "COMPLETED" else "PENDING"
                )
                run_id, job_id = self.workflow_runs.get((sha, item["name"]), (None, None))
                result.append(
                    {
                        "name": item["name"],
                        "type": "check",
                        "outcome": outcome,
                        "job_id": job_id,
                        "run_id": run_id,
                    }
                )
            else:
                result.append(
                    {
                        "name": item["context"],
                        "type": "status",
                        "outcome": item["state"],
                        "job_id": None,
                        "run_id": None,
                    }
                )
        return result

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


def new_head(number: int) -> str:
    """The head a branch update gives pull request ``number`` (distinct from ``head``)."""
    return f"{number}" + "0" * 39


def rollup(sha: str, contexts: list[dict]) -> dict:
    return {
        "nodes": [
            {
                "commit": {
                    "oid": sha,
                    "statusCheckRollup": {"contexts": {"totalCount": len(contexts), "nodes": contexts}},
                }
            }
        ]
    }


class RemedyGitHub(LaneGitHub):
    """:class:`LaneGitHub` plus the two remedies that need no agent (plan 0003).

    ``POST repos/{repo}/actions/runs/{id}/rerun-failed-jobs`` answers 201 and puts every
    check run of that workflow run (``workflow_runs``) back to ``IN_PROGRESS``.
    ``PUT repos/{repo}/pulls/{n}/update-branch`` answers 422 when ``expected_head_sha`` is not
    the head (as GitHub does), else 202: the pull request gets ``new_head(n)``, its base
    commit becomes the base branch's tip and its checks start again. With ``n`` in
    ``delayed_update`` the new head appears only at the next candidate read, as GitHub
    updates the branch asynchronously. ``before_write`` is called with each remedy request
    before it is answered, so a test can look at the store at that moment.
    """

    def __init__(self, prs, **kwargs):
        super().__init__(prs, **kwargs)
        self.rerun_errors: dict[int, list[Exception]] = {}
        self.update_errors: dict[int, list[Exception]] = {}
        self.delayed_update: set[int] = set()
        self.pending_updates: list[int] = []
        self.before_write = None
        # Heads someone pushes right after the candidate read, by pull request number.
        self.moves: dict[int, str] = {}
        # Exceptions the REST read of an open pull request raises, in order, by number.
        self.read_errors: dict[int, list[Exception]] = {}
        # Pull requests as an earlier candidate read saw them, before ``moves``.
        self.snapshots: list[dict] = []

    def remedies(self):
        return [r for r in self.requests if r[1].endswith(("/rerun-failed-jobs", "/update-branch"))]

    def set_checks(self, number: int, contexts: list[dict]):
        pr = self.pr(REPO, number)
        pr["commits"] = rollup(pr["headRefOid"], contexts)

    def apply_update(self, number: int):
        pr = self.pr(REPO, number)
        pr["headRefOid"] = new_head(number)
        pr["baseRefOid"] = self.branches[REPO][pr["baseRefName"]]
        pr["commits"] = rollup(new_head(number), [check(conclusion=None, status="IN_PROGRESS")])
        self.branches[REPO][pr["headRefName"]] = new_head(number)

    async def lane_candidates(self, repo, *, max_pages=20):
        while self.pending_updates:
            self.apply_update(self.pending_updates.pop(0))
        repository_, prs = await super().lane_candidates(repo, max_pages=max_pages)
        if not self.moves:
            return repository_, prs
        # The pass keeps what it read; the pull requests on GitHub move on.
        read = [copy.deepcopy(pr) for pr in prs]
        self.snapshots = read
        for number, sha in self.moves.items():
            self.pr(repo, number)["headRefOid"] = sha
        self.moves = {}
        return repository_, read

    auto_merge_candidates = lane_candidates

    async def request(self, method, path, *, credential=None, **kwargs):
        parts = path.split("/")
        repo = "/".join(parts[1:3])
        rest_path = "/".join(parts[3:])
        body = kwargs.get("json")
        if (
            method == "POST"
            and rest_path.startswith("actions/runs/")
            and rest_path.endswith("/rerun-failed-jobs")
        ):
            self.requests.append((method, path, body))
            if self.before_write:
                self.before_write(method, path, body)
            run_id = int(rest_path.split("/")[2])
            errors = self.rerun_errors.get(run_id) or []
            if errors:
                raise errors.pop(0)
            for (sha, name), (run, _job) in self.workflow_runs.items():
                if run != run_id:
                    continue
                for pr in self.prs[repo]:
                    if pr["headRefOid"] != sha:
                        continue
                    for item in pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]:
                        if item.get("__typename") == "CheckRun" and item["name"] == name:
                            item["status"], item["conclusion"] = "IN_PROGRESS", None
            return None
        if method == "GET" and rest_path.startswith("pulls/") and rest_path.count("/") == 1:
            errors = self.read_errors.get(int(rest_path.split("/")[1])) or []
            if errors:
                self.requests.append((method, path, body))
                raise errors.pop(0)
        if method == "PUT" and rest_path.startswith("pulls/") and rest_path.endswith("/update-branch"):
            self.requests.append((method, path, body))
            if self.before_write:
                self.before_write(method, path, body)
            number = int(rest_path.split("/")[1])
            errors = self.update_errors.get(number) or []
            if errors:
                raise errors.pop(0)
            pr = self.pr(repo, number)
            if (body or {}).get("expected_head_sha") != pr["headRefOid"]:
                raise GitHubError(422, method, path)
            if number in self.delayed_update:
                self.pending_updates.append(number)
            else:
                self.apply_update(number)
            return {
                "message": "Updating pull request branch.",
                "url": f"https://github.com/{repo}/pull/{number}",
            }
        return await super().request(method, path, credential=credential, **kwargs)


def blob_sha(data: bytes) -> str:
    """Git's id of a blob holding ``data`` (what GitHub answers for ``POST git/blobs``)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def tree_of_commit(sha: str) -> str:
    """The tree :class:`FixGitHub` reports for a commit it did not make."""
    return hashlib.sha1(f"tree of {sha}".encode()).hexdigest()


def made_sha(kind: str, body: dict) -> str:
    return hashlib.sha1(f"{kind}:{json.dumps(body, sort_keys=True)}".encode()).hexdigest()


class FixGitHub(RemedyGitHub):
    """:class:`RemedyGitHub` plus what the fixer writes and reads (plan 0004).

    ``POST git/blobs`` needs ``encoding: base64`` and answers the blob's git id;
    ``POST git/trees`` and ``POST git/commits`` answer ids derived from the body;
    ``GET git/commits/{sha}`` answers ``tree.sha`` (:func:`tree_of_commit` for commits made
    elsewhere) and the parents; ``PATCH git/refs/heads/{branch}`` must carry exactly
    ``{"sha", "force": False}`` (anything else fails the test), answers 422 when the new
    commit's parents do not include the branch's tip (not a fast forward, as GitHub does),
    and moves the branch and any open pull request whose head branch it is (its checks
    start again). ``POST pulls`` opens a pull request numbered from 100 by the my-ci login.
    ``job_log_tail`` / ``pull_diff`` are methods answering ``logs`` / ``diffs``.
    """

    LOGIN = "my-ci-bot"

    def __init__(self, prs, **kwargs):
        super().__init__(prs, **kwargs)
        self.blobs: dict[str, bytes] = {}
        self.made_trees: list[str] = []
        self.made_commits: dict[str, dict] = {}
        # Exceptions the next ref update / blob creation raise, in order.
        self.ref_errors: list[Exception] = []
        self.blob_errors: list[Exception] = []
        # Pull requests whose REST read reports a head in another repository.
        self.forks: set[int] = set()
        self.logs: dict[int, str] = {}
        self.diffs: dict[int, str] = {}
        self.log_reads: list[int] = []
        self.next_number = 100

    def git_writes(self):
        return [r for r in self.requests if r[0] != "GET" and "/git/" in r[1]]

    async def job_log_tail(self, repo, job_id, *, max_bytes=1_000_000):
        self.log_reads.append(job_id)
        return self.logs.get(job_id)

    async def pull_diff(self, repo, number, *, max_bytes=400_000):
        return self.diffs.get(number, "")

    async def request(self, method, path, *, credential=None, **kwargs):
        parts = path.split("/")
        repo = "/".join(parts[1:3])
        rest_path = "/".join(parts[3:])
        body = kwargs.get("json")
        if method == "GET" and rest_path.startswith("git/commits/"):
            self.requests.append((method, path, body))
            sha = rest_path.removeprefix("git/commits/")
            made = self.made_commits.get(sha)
            if made is not None:
                return {
                    "sha": sha,
                    "tree": {"sha": made["tree"]},
                    "parents": [{"sha": p} for p in made["parents"]],
                }
            return {"sha": sha, "tree": {"sha": tree_of_commit(sha)}, "parents": []}
        if method == "POST" and rest_path == "git/blobs":
            self.requests.append((method, path, body))
            if self.blob_errors:
                raise self.blob_errors.pop(0)
            assert set(body) == {"content", "encoding"} and body["encoding"] == "base64", body
            data = base64.b64decode(body["content"], validate=True)
            sha = blob_sha(data)
            self.blobs[sha] = data
            return {"sha": sha, "url": f"https://api.github.com/repos/{repo}/git/blobs/{sha}"}
        if method == "POST" and rest_path == "git/trees":
            self.requests.append((method, path, body))
            sha = made_sha("tree", body)
            self.made_trees.append(sha)
            return {"sha": sha, "tree": body["tree"]}
        if method == "POST" and rest_path == "git/commits":
            self.requests.append((method, path, body))
            sha = made_sha("commit", body)
            self.made_commits[sha] = body
            return {
                "sha": sha,
                "tree": {"sha": body["tree"]},
                "parents": [{"sha": p} for p in body["parents"]],
            }
        if method == "PATCH" and rest_path.startswith("git/refs/heads/"):
            self.requests.append((method, path, body))
            assert body is not None and set(body) == {"sha", "force"} and body["force"] is False, body
            if self.ref_errors:
                raise self.ref_errors.pop(0)
            branch = rest_path.removeprefix("git/refs/heads/")
            branches = self.branches[repo]
            if branch not in branches:
                raise GitHubError(422, method, path)
            parents = (self.made_commits.get(body["sha"]) or {}).get("parents") or []
            if branches[branch] not in parents:
                raise GitHubError(422, method, path)
            branches[branch] = body["sha"]
            for pr in self.prs[repo]:
                if pr["headRefName"] == branch:
                    pr["headRefOid"] = body["sha"]
                    pr["commits"] = rollup(body["sha"], [check(conclusion=None, status="IN_PROGRESS")])
            return {"ref": f"refs/heads/{branch}", "object": {"sha": body["sha"], "type": "commit"}}
        if method == "POST" and rest_path == "pulls":
            self.requests.append((method, path, body))
            number = self.next_number
            self.next_number += 1
            sha = self.branches[repo][body["head"]]
            pr = staged(
                number,
                sha=sha,
                checks=[check(conclusion=None, status="IN_PROGRESS")],
                login=self.LOGIN,
                typename="User",
                headRefName=body["head"],
                title=body["title"],
                baseRefOid=self.branches[repo][body["base"]],
            )
            pr["baseRefName"] = body["base"]
            self.prs[repo].append(pr)
            return {
                "number": number,
                "state": "open",
                "html_url": f"https://github.com/{repo}/pull/{number}",
                "head": {"ref": body["head"], "sha": sha, "repo": {"full_name": repo}},
                "base": {"ref": body["base"], "repo": {"full_name": repo}},
            }
        if method == "GET" and rest_path.startswith("pulls/") and rest_path.count("/") == 1:
            number = int(rest_path.split("/")[1])
            if number in self.forks:
                answer = await super().request(method, path, credential=credential, **kwargs)
                answer = copy.deepcopy(answer)
                answer["head"]["repo"] = {"full_name": "someone-else/r"}
                return answer
        return await super().request(method, path, credential=credential, **kwargs)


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


# ---------------------------------------------------------------- promotions (plan 0005)

# 2026-12-07 12:01 UTC: the wall-clock time the promotion tests start at.
T0 = 1796644860.0
HOUR = 3600.0
SNAPSHOT = "promote/dep_test-20261207-1201"
# The login my-ci's token belongs to in the fake: the author of the pull requests it opens.
MY_CI = "my-ci-bot"
# The default branch's tip after a promotion merged into it.
PROMOTED = "5" * 40
# The staging branch's tip after GitHub merged the default branch back into it.
SYNCED = "9" * 40
FIRST_PROMOTION = 100


class WallClock:
    """The injected wall clock (``time.time`` in production). Tests move it by hand."""

    def __init__(self, now: float = T0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class PromoteGitHub(LaneGitHub):
    """:class:`LaneGitHub` plus what a promotion needs: ``GET compare/{base}...{head}``,
    ``POST merges``, ``POST pulls``, and GitHub's side effects of deleting a branch (an
    open pull request whose head or base it was is closed). ``fail`` injects one error
    for the next matching request, raised before GitHub acts or, with ``after=True``,
    after it acted (a lost answer). Every request is still recorded; any other path still
    fails the test. :class:`LaneGitHub` itself is unchanged."""

    def __init__(self, prs=(), *, ahead=2, ref_exists_status=422, **kwargs):
        super().__init__(list(prs), **kwargs)
        # Commits the named branch has that any base lacks, by branch name.
        self.ahead: dict[str, int] = {STAGING: ahead}
        self.ref_exists_status = ref_exists_status
        self.failures: list[tuple[str, str, Exception, bool]] = []
        self.merges_status = 201
        self.next_number = FIRST_PROMOTION
        # Checks on the head of a pull request this fake opens.
        self.new_checks = [check(conclusion=None, status="IN_PROGRESS")]
        self.bodies: dict[int, str] = {}
        # A forced ref update GitHub answers 200 for but does not apply.
        self.ignore_ref_update = False
        # Branches whose commits ahead change no file (only merge history), by name.
        self.history_only: set[str] = set()

    def fail(self, method: str, prefix: str, exc: Exception, *, after: bool = False):
        """The next ``method`` request whose path after ``repos/o/r/`` starts with
        ``prefix`` raises ``exc``: before GitHub acts, or after it acted with ``after``."""
        self.failures.append((method, prefix, exc, after))

    def promote_branches(self) -> list[str]:
        return sorted(b for b in self.branches[REPO] if b.startswith("promote/"))

    def open_promotions(self) -> list[dict]:
        return [pr for pr in self.prs[REPO] if pr["headRefName"].startswith("promote/")]

    def set_checks(self, number: int, checks: list[dict], *, sha: str | None = None):
        pr = self.pr(REPO, number)
        if sha:
            pr["headRefOid"] = sha
        pr["commits"] = {
            "nodes": [
                {
                    "commit": {
                        "oid": pr["headRefOid"],
                        "statusCheckRollup": {"contexts": {"totalCount": len(checks), "nodes": checks}},
                    }
                }
            ]
        }

    def merge_promotion(self, number: int):
        """Someone merged the promotion pull request on GitHub: the default branch moved."""
        self.close(number, merged=True)
        self.branches[REPO]["main"] = PROMOTED

    def tip_name(self, ref: str) -> str:
        """A branch name for ``ref``, which may be a branch name or a branch's tip."""
        branches = self.branches[REPO]
        if ref in branches:
            return ref
        return next((name for name, sha in branches.items() if sha == ref), "")

    async def request(self, method, path, *, credential=None, **kwargs):
        rest_path = "/".join(path.split("?")[0].split("/")[3:])
        failure = next(
            (f for f in self.failures if f[0] == method and rest_path.startswith(f[1])),
            None,
        )
        if failure is not None:
            self.failures.remove(failure)
            if not failure[3]:
                self.requests.append((method, path, kwargs.get("json")))
                raise failure[2]
        result = await self.promote_request(method, path, credential=credential, **kwargs)
        if failure is not None:
            raise failure[2]
        return result

    async def promote_request(self, method, path, *, credential=None, **kwargs):
        clean = path.split("?")[0]
        parts = clean.split("/")
        repo = "/".join(parts[1:3])
        rest_path = "/".join(parts[3:])
        body = kwargs.get("json")
        branches = self.branches.get(repo, {})
        if method == "GET" and rest_path.startswith("compare/"):
            self.requests.append((method, path, body))
            base, _, head_ref = rest_path.removeprefix("compare/").partition("...")
            if not self.tip_name(base) or not self.tip_name(head_ref):
                raise GitHubError(404, method, path)
            ahead = self.ahead.get(self.tip_name(head_ref), 0)
            changed = ahead and self.tip_name(head_ref) not in self.history_only
            return {
                "status": "ahead" if ahead else "identical",
                "ahead_by": ahead,
                "behind_by": 0,
                "total_commits": ahead,
                "commits": [],
                "files": [{"filename": "requirements.txt", "status": "modified"}] if changed else [],
            }
        if method == "POST" and rest_path == "merges":
            self.requests.append((method, path, body))
            if body["base"] not in branches or not self.tip_name(body["head"]):
                raise GitHubError(404, method, path)
            self.ahead[body["base"]] = 0
            if self.merges_status == 204:
                return None
            branches[body["base"]] = SYNCED
            return {"sha": SYNCED, "commit": {"message": "Merge main into dep_test"}}
        if method == "POST" and rest_path == "pulls":
            self.requests.append((method, path, body))
            head_branch, base = body["head"], body["base"]
            if head_branch not in branches or base not in branches:
                raise GitHubError(422, method, path)
            if any(p["headRefName"] == head_branch and p["baseRefName"] == base for p in self.prs[repo]):
                raise GitHubError(422, method, path)
            number = self.next_number
            self.next_number += 1
            pr = staged(
                number,
                checks=list(self.new_checks),
                sha=branches[head_branch],
                login=MY_CI,
                typename="User",
                baseRefName=base,
                # Its base commit is the target's tip, not the staging tip ``staged`` defaults to.
                baseRefOid=branches[base],
                headRefName=head_branch,
                title=body["title"],
            )
            self.prs[repo].append(pr)
            self.bodies[number] = body.get("body") or ""
            return {
                "number": number,
                "state": "open",
                "draft": False,
                "title": body["title"],
                "user": {"login": MY_CI},
                "html_url": f"https://github.com/{repo}/pull/{number}",
                "base": {"ref": base, "repo": {"full_name": repo}},
                "head": {"ref": head_branch, "sha": branches[head_branch], "repo": {"full_name": repo}},
            }
        if method == "POST" and rest_path == "git/refs":
            branch = body["ref"].removeprefix("refs/heads/")
            if branch in branches:
                self.requests.append((method, path, body))
                raise GitHubError(self.ref_exists_status, method, path)
        if method == "PATCH" and rest_path.startswith("git/refs/heads/"):
            # A forced ref update: the branch moves, and no pull request is closed.
            self.requests.append((method, path, body))
            branch = rest_path.removeprefix("git/refs/heads/")
            if branch not in branches:
                raise GitHubError(422, method, path)
            if not self.ignore_ref_update:
                branches[branch] = body["sha"]
            return {"ref": f"refs/heads/{branch}", "object": {"sha": branches[branch], "type": "commit"}}
        if method == "GET" and rest_path == "pulls":
            # ``GET pulls?state=open&base=<branch>``: the open pull requests into that branch.
            self.requests.append((method, path, body))
            query = dict(part.split("=", 1) for part in path.partition("?")[2].split("&") if "=" in part)
            if query.get("page", "1") != "1":
                return []
            return [
                {**rest(pr, merged=False), "state": "open"}
                for pr in self.prs[repo]
                if query.get("state") == "open" and pr["baseRefName"] == query.get("base")
            ]
        if method == "DELETE" and rest_path.startswith("git/refs/heads/"):
            result = await super().request(method, path, credential=credential, **kwargs)
            branch = rest_path.removeprefix("git/refs/heads/")
            for pr in list(self.prs[repo]):
                # A fork's branch of the same name is another repository's: not closed.
                own_head = pr["headRefName"] == branch and not pr.get("isCrossRepository")
                if own_head or pr["baseRefName"] == branch:
                    self.close(pr["number"])  # GitHub closes it, unmerged.
            return result
        return await super().request(method, path, credential=credential, **kwargs)


def promote_lane(**promote) -> dict:
    """The deps lane with promotion on (every 6 hours, merge, operator merges)."""
    return deps_lane(promote={"enabled": True, **promote})


def merged_row(
    store, number, *, updated, lane_id="deps", kind="routed", title=None, author="dependabot[bot]"
):
    """A lane pull request merged into the staging branch at ``updated`` (wall clock)."""
    store.upsert_lane_pr(
        REPO,
        number,
        lane=lane_id,
        state="merged",
        kind=kind,
        head=head(number % 10 or 1),
        base=STAGING,
        reason=f"merged into {STAGING}",
        title=f"Bump thing {number}" if title is None else title,
        author=author,
    )
    store.execute(
        "UPDATE lane_prs SET updated=?, created=? WHERE repo=? AND number=?",
        (updated, updated - 60, REPO, number),
    )


def seed_promotion(
    store,
    *,
    created,
    state="merged",
    number=90,
    branch="promote/dep_test-20261207-0600",
    sha=STAGING_TIP,
    included=(),
    lane_id="deps",
    reason="",
):
    """A ``lane_promotions`` row as an earlier pass left it (spec §3)."""
    store.execute(
        "INSERT INTO lane_promotions(id,repo,lane,branch,number,head,state,included,reason,created,finished)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            f"seed-{number}",
            REPO,
            lane_id,
            branch,
            number,
            sha,
            state,
            json.dumps(list(included)),
            reason,
            created,
            None if state == "open" else created + 60,
        ),
    )


def promotions(store, state=None) -> list[dict]:
    rows_ = store.rows("SELECT * FROM lane_promotions WHERE repo=? ORDER BY created", (REPO,))
    return [row for row in rows_ if state is None or row["state"] == state]


def promote_pass(store, github, clock, **kwargs):
    """One pass of a new engine object, as after a worker restart, on the injected wall clock."""
    asyncio.run(make_engine(store, github, wall_clock=clock, **kwargs).run_once())


def saved_lane(store, lane_id="deps") -> dict:
    config = json.loads(store.repo(REPO)["config"])
    return next(item for item in config["lanes"] if item["id"] == lane_id)


__all__ = [
    "BASE_MAIN",
    "FixGitHub",
    "FIRST_PROMOTION",
    "HOUR",
    "MY_CI",
    "PROMOTED",
    "SNAPSHOT",
    "SYNCED",
    "T0",
    "PromoteGitHub",
    "WallClock",
    "merged_row",
    "promote_lane",
    "promote_pass",
    "promotions",
    "saved_lane",
    "seed_promotion",
    "MERGE_SHA",
    "REFACTOR_STAGING",
    "REPO",
    "STAGING",
    "STAGING_TIP",
    "LaneGitHub",
    "RemedyGitHub",
    "check",
    "blob_sha",
    "deps_lane",
    "head",
    "lane",
    "lane_result",
    "make_engine",
    "make_store",
    "new_head",
    "node",
    "refactor_lane",
    "refactor_pr",
    "repository",
    "rest",
    "rollup",
    "rows",
    "run_pass",
    "seed",
    "staged",
    "state",
    "status",
    "track_pass",
    "tree_of_commit",
]


def review(sha, state="APPROVED", kind="User"):
    return {"state": state, "commit_id": sha, "user": {"type": kind, "login": "reviewer", "id": 9}}


def reviews(github, sha):
    from unittest.mock import AsyncMock

    github.pages = AsyncMock(return_value=[review(sha)])
    original = github.request

    async def request(method, path, **kwargs):
        if path.endswith("/collaborators/reviewer/permission"):
            return {"permission": "write", "user": {"id": 9}}
        return await original(method, path, **kwargs)

    github.request = request

"""The lane engine's loop and route step (spec §5, §6; plan 0001 D2–D5).

The fake GitHub below subclasses :class:`localci.github.GitHub` and replaces only the
transport (``request``) and the candidate read, so the engine may use ``retarget``,
``create_branch`` and ``branch_tip`` or call ``request`` itself: either way every request
is recorded here and nothing reaches the network or reads a token file.
"""

import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest

from localci.github import AUTO_MERGE_QUERY, GitHub, GitHubError
from localci.store import Store

REPO = "o/r"
HEAD, BASE, STAGING_TIP, OTHER = "a" * 40, "b" * 40, "e" * 40, "c" * 40
STAGING = "dep_test"
PERMISSION = (
    "lanes do nothing: the GitHub login my-ci uses cannot write to {repo}. Lanes need write access to "
    "the repository: Contents and Pull requests: Read and write for a fine-grained token, or the repo "
    "scope for a classic token. Grant it to that login on the worker host; my-ci does not add "
    "credentials. GitHub reports {permission} access."
)


def check(name="CI / test", conclusion="SUCCESS", status="COMPLETED"):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}


PENDING_CHECK = check(conclusion=None, status="IN_PROGRESS")


def node(number=1, *, login="dependabot", typename="Bot", labels=(), base="main", **fields):
    value = {
        "number": number,
        "title": f"Bump thing {number}",
        "isDraft": False,
        "isCrossRepository": False,
        "headRepository": {"nameWithOwner": REPO},
        "author": {"login": login, "__typename": typename},
        "baseRefName": base,
        "baseRefOid": BASE,
        "headRefName": f"dependabot/pip/thing-{number}",
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "labels": {"nodes": [{"name": name} for name in labels]},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": HEAD,
                        # Still running: routing tests must not also merge (plan 0002).
                        "statusCheckRollup": {"contexts": {"totalCount": 1, "nodes": [PENDING_CHECK]}},
                    }
                }
            ]
        },
    }
    value.update(fields)
    return value


def repository(**fields):
    return {
        "viewerPermission": "WRITE",
        "mergeCommitAllowed": True,
        "squashMergeAllowed": True,
        "rebaseMergeAllowed": False,
        "defaultBranchRef": {"name": "main", "target": {"oid": BASE}},
        **fields,
    }


class FakeGitHub(GitHub):
    """GitHub as far as routing needs it: branches, pull request bases and the candidate read."""

    def __init__(self, prs, *, repo=None, branches=None, patch_error=None, ignore_patch=False):
        super().__init__(token_path=None)  # Never read: request and token are replaced.
        self.prs = {REPO: prs}
        self.repos = {REPO: repo or repository()}
        self.branches = {REPO: dict({"main": BASE, STAGING: STAGING_TIP} if branches is None else branches)}
        self.patch_error, self.ignore_patch = patch_error, ignore_patch
        self.requests: list[tuple[str, str, dict | None]] = []
        self.candidate_reads: list[str] = []
        self.failing: dict[str, Exception] = {}

    def add_repo(self, name, prs, **fields):
        self.prs[name] = prs
        self.repos[name] = repository(**fields)
        self.branches[name] = {"main": BASE, STAGING: STAGING_TIP}

    async def lane_candidates(self, repo, *, max_pages=20):
        self.candidate_reads.append(repo)
        if repo in self.failing:
            raise self.failing[repo]
        return self.repos[repo], self.prs[repo]

    auto_merge_candidates = lane_candidates

    def token(self) -> str:
        raise AssertionError("tests never read a token")

    def writes(self):
        return [r for r in self.requests if r[0] != "GET"]

    def pr(self, repo, number):
        return next(p for p in self.prs[repo] if p["number"] == number)

    async def request(self, method, path, *, credential=None, **kwargs):
        body = kwargs.get("json")
        self.requests.append((method, path, body))
        parts = path.split("/")
        repo = "/".join(parts[1:3])
        rest = "/".join(parts[3:])
        branches = self.branches.get(repo, {})
        if method == "GET" and rest.startswith("git/ref/heads/"):
            branch = rest.removeprefix("git/ref/heads/")
            if branch not in branches:
                raise GitHubError(404, method, path)
            return {"ref": f"refs/heads/{branch}", "object": {"sha": branches[branch], "type": "commit"}}
        if method == "POST" and rest == "git/refs":
            branch = body["ref"].removeprefix("refs/heads/")
            if branch in branches:
                raise GitHubError(422, method, path)
            branches[branch] = body["sha"]
            return {"ref": body["ref"], "object": {"sha": body["sha"], "type": "commit"}}
        if rest.startswith("pulls/") and rest.count("/") == 1:
            pr = self.pr(repo, int(rest.split("/")[1]))
            if method == "PATCH":
                if self.patch_error:
                    raise GitHubError(self.patch_error, method, path)
                if not self.ignore_patch:
                    pr["baseRefName"] = body["base"]
            return {
                "number": pr["number"],
                "state": "open",
                "draft": pr["isDraft"],
                "base": {"ref": pr["baseRefName"], "repo": {"full_name": repo}},
                "head": {"ref": pr["headRefName"], "sha": pr["headRefOid"], "repo": {"full_name": repo}},
            }
        raise AssertionError(f"unexpected request {method} {path}")


def lane(**fields) -> dict:
    return {
        "id": "deps",
        "enabled": True,
        "staging_branch": STAGING,
        "match": [{"authors": ["dependabot[bot]"]}, {"labels": ["refactor"]}],
        **fields,
    }


def add_repo(store, name, *, enabled=False, watch_only=True, lanes=None):
    store.discover(
        [
            {
                "full_name": name,
                "private": True,
                "html_url": f"https://github.com/{name}",
                "default_branch": "main",
            }
        ]
    )
    config = {"watch_only": watch_only, "lanes": [lane()] if lanes is None else lanes}
    store.execute(
        "UPDATE repos SET enabled=?,config=? WHERE name=?", (int(enabled), json.dumps(config), name)
    )


def make_store(tmp_path, **kwargs):
    store = Store(tmp_path / "localci.db")
    add_repo(store, REPO, **kwargs)
    return store


def make_engine(store, github, **kwargs):
    from localci.lane_engine import LaneEngine

    return LaneEngine(store, github, runner_factory=None, **kwargs)


def run_pass(store, github, **kwargs):
    asyncio.run(make_engine(store, github, **kwargs).run_once())


def result(store, repo=REPO):
    return store.lane_results()[repo]


def rows(store, repo=REPO):
    return store.lane_prs(repo)


# ---------------------------------------------------------------- the candidate read (D2)


def test_the_shared_query_reads_author_and_base_commit():
    compact = " ".join(AUTO_MERGE_QUERY.split())
    assert "author { login __typename }" in compact
    assert "baseRefOid" in compact


async def test_lane_candidates_is_the_auto_merge_read(tmp_path):
    github = GitHub(tmp_path / "token")
    page = {
        "repository": {
            **repository(),
            "pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": "c1"}, "nodes": [node(1)]},
        }
    }
    github.graphql = AsyncMock(return_value=page)
    repo, prs = await github.lane_candidates(REPO)
    assert [p["number"] for p in prs] == [1] and repo == repository()
    assert github.graphql.await_args.args[0] is AUTO_MERGE_QUERY
    github.graphql = AsyncMock(
        return_value={
            "repository": {
                **page["repository"],
                "pullRequests": {"pageInfo": {"hasNextPage": True, "endCursor": "c"}, "nodes": [node(1)]},
            }
        }
    )
    with pytest.raises(RuntimeError) as caught:
        await github.lane_candidates(REPO, max_pages=2)
    assert str(caught.value) == "More than 100 open pull requests; refusing a partial list"


async def test_retarget_patches_the_base_and_returns_what_github_reads_back(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(side_effect=[{"base": {"ref": "main"}}, {"base": {"ref": STAGING}}])
    assert await github.retarget(REPO, 7, STAGING) == STAGING
    assert [(c.args, c.kwargs) for c in github.request.await_args_list] == [
        (("PATCH", "repos/o/r/pulls/7"), {"json": {"base": STAGING}}),
        (("GET", "repos/o/r/pulls/7"), {}),
    ]
    github.request = AsyncMock(side_effect=GitHubError(422, "PATCH", "repos/o/r/pulls/7"))
    with pytest.raises(GitHubError) as caught:
        await github.retarget(REPO, 7, STAGING)
    assert (
        caught.value.status == 422
        and str(caught.value) == "GitHub returned HTTP 422 for PATCH repos/o/r/pulls/7"
    )


async def test_create_branch_posts_a_full_ref(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value={"ref": "refs/heads/dep_test", "object": {"sha": BASE}})
    await github.create_branch(REPO, STAGING, BASE)
    github.request.assert_awaited_once_with(
        "POST", "repos/o/r/git/refs", json={"ref": "refs/heads/dep_test", "sha": BASE}
    )


# ---------------------------------------------------------------- routing


@pytest.mark.parametrize(("enabled", "watch_only"), [(False, True), (True, False)])
def test_done_when_a_matching_pr_is_retargeted_once_and_recorded_waiting(tmp_path, enabled, watch_only):
    store = make_store(tmp_path, enabled=enabled, watch_only=watch_only)
    github = FakeGitHub([node(1), node(2, login="someone", typename="User")])
    run_pass(store, github)
    assert github.writes() == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]
    # Read back after the write.
    patch = github.requests.index(("PATCH", "repos/o/r/pulls/1", {"base": STAGING}))
    assert ("GET", "repos/o/r/pulls/1", None) in github.requests[patch + 1 :]
    (row,) = rows(store)
    assert {
        k: row[k] for k in ("repo", "number", "lane", "kind", "state", "head", "base", "title", "author")
    } == {
        "repo": REPO,
        "number": 1,
        "lane": "deps",
        "kind": "routed",
        "state": "waiting",
        "head": HEAD,
        "base": STAGING,
        "title": "Bump thing 1",
        "author": "dependabot[bot]",
    }
    value = result(store)
    assert value["error"] == "" and value["permission"] == ""
    assert value["lanes"]["deps"]["error"] == "" and value["lanes"]["deps"]["counts"] == {"waiting": 1}
    assert isinstance(value["checked"], float)
    # Lanes never enqueue a run.
    assert store.rows("SELECT id FROM runs") == []
    # A second pass finds the row and writes nothing.
    github.requests.clear()
    run_pass(store, github)
    assert github.writes() == []
    assert [r["state"] for r in rows(store)] == ["waiting"]


def test_a_pr_already_on_the_staging_branch_is_recorded_without_a_write(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1, base=STAGING)])
    run_pass(store, github)
    assert github.writes() == []
    (row,) = rows(store)
    assert row["state"] == "waiting" and row["base"] == STAGING and row["kind"] == "routed"


@pytest.mark.parametrize(
    "pr",
    [
        node(1, isDraft=True),
        node(1, isCrossRepository=True, headRepository={"nameWithOwner": "fork/r"}),
        node(1, headRepository={"nameWithOwner": "fork/r"}),
        node(1, headRepository=None),
        node(1, base="release"),
        node(1, login="someone", typename="User"),
        node(1, login="dependabot", typename="User"),
    ],
    ids=["draft", "fork", "head-elsewhere", "head-deleted", "third-base", "no-match", "user-named-like-bot"],
)
def test_ineligible_prs_get_no_write_and_no_row(tmp_path, pr):
    store = make_store(tmp_path)
    github = FakeGitHub([pr])
    run_pass(store, github)
    assert github.writes() == []
    assert rows(store) == []


def test_a_label_matcher_routes_any_author(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(3, login="octo-cat", typename="User", labels=("refactor",))])
    run_pass(store, github)
    assert github.writes() == [("PATCH", "repos/o/r/pulls/3", {"base": STAGING})]
    assert rows(store)[0]["author"] == "octo-cat"


def test_a_lane_with_an_explicit_target_routes_only_from_that_branch(tmp_path):
    store = make_store(tmp_path, lanes=[lane(target_branch="develop")])
    github = FakeGitHub(
        [node(1), node(2, base="develop")], branches={"main": BASE, "develop": OTHER, STAGING: STAGING_TIP}
    )
    run_pass(store, github)
    assert github.writes() == [("PATCH", "repos/o/r/pulls/2", {"base": STAGING})]
    assert [r["number"] for r in rows(store)] == [2]


def test_a_missing_staging_branch_is_created_once_at_the_target_tip(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1), node(2)], branches={"main": BASE})
    run_pass(store, github)
    assert github.writes() == [
        ("POST", "repos/o/r/git/refs", {"ref": "refs/heads/dep_test", "sha": BASE}),
        ("PATCH", "repos/o/r/pulls/1", {"base": STAGING}),
        ("PATCH", "repos/o/r/pulls/2", {"base": STAGING}),
    ]
    assert [r["state"] for r in rows(store)] == ["waiting", "waiting"]
    github.prs[REPO].append(node(3))
    github.requests.clear()
    run_pass(store, github)
    assert github.writes() == [("PATCH", "repos/o/r/pulls/3", {"base": STAGING})]


def test_a_missing_staging_branch_of_an_explicit_target_starts_at_that_targets_tip(tmp_path):
    store = make_store(tmp_path, lanes=[lane(target_branch="develop")])
    github = FakeGitHub([node(1, base="develop")], branches={"main": BASE, "develop": OTHER})
    run_pass(store, github)
    assert github.writes()[0] == ("POST", "repos/o/r/git/refs", {"ref": "refs/heads/dep_test", "sha": OTHER})


def test_without_create_branch_a_missing_staging_branch_is_an_error_and_nothing_is_written(tmp_path):
    store = make_store(tmp_path, lanes=[lane(create_branch=False)])
    github = FakeGitHub([node(1)], branches={"main": BASE})
    run_pass(store, github)
    assert github.writes() == []
    assert rows(store) == []
    assert result(store)["lanes"]["deps"]["error"] == "staging branch dep_test does not exist"


def test_no_staging_branch_is_created_when_nothing_matches(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1, login="someone", typename="User")], branches={"main": BASE})
    run_pass(store, github)
    assert github.writes() == []


@pytest.mark.parametrize("permission", ["READ", "TRIAGE", "NONE", None])
def test_without_write_permission_nothing_is_sent(tmp_path, caplog, permission):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], repo=repository(viewerPermission=permission), branches={"main": BASE})
    engine = make_engine(store, github)
    with caplog.at_level(logging.INFO, logger="localci.lane_engine"):
        asyncio.run(engine.run_once())
        asyncio.run(engine.run_once())
    assert github.writes() == []
    assert rows(store) == []
    message = PERMISSION.format(repo=REPO, permission=permission or "NONE")
    value = result(store)
    assert value["permission"] == message and value["error"] == message
    logged = [r for r in caplog.records if r.getMessage().endswith(message)]
    assert len(logged) == 1 and logged[0].levelno == logging.WARNING
    assert logged[0].event_tag == "lanes" and logged[0].event_repo == REPO


@pytest.mark.parametrize("status", [422, 403, 404])
def test_a_refused_retarget_records_the_reason_and_no_row(tmp_path, status):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], patch_error=status)
    run_pass(store, github)
    assert github.writes() == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]
    assert rows(store) == []
    assert result(store)["lanes"]["deps"]["decisions"] == [
        {"pr": 1, "reason": f"not routed: GitHub refused to retarget it to dep_test (HTTP {status})"}
    ]


def test_a_retarget_github_does_not_read_back_records_no_row(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], ignore_patch=True)
    run_pass(store, github)
    assert github.writes() == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]
    assert rows(store) == []
    assert result(store)["lanes"]["deps"]["decisions"] == [
        {"pr": 1, "reason": "not routed: GitHub still reports base main after the retarget"}
    ]


def test_one_refused_pr_does_not_stop_the_next(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1), node(2)])
    original = github.request

    async def request(method, path, **kwargs):
        if method == "PATCH" and path.endswith("/1"):
            github.requests.append((method, path, kwargs.get("json")))
            raise GitHubError(422, method, path)
        return await original(method, path, **kwargs)

    github.request = request
    run_pass(store, github)
    assert [r["number"] for r in rows(store)] == [2]


def test_a_routed_pr_that_stops_matching_is_released_and_never_retargeted_back(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(3, login="octo-cat", typename="User", labels=("refactor",))])
    run_pass(store, github)
    assert rows(store)[0]["state"] == "waiting"
    github.pr(REPO, 3)["labels"] = {"nodes": []}
    github.requests.clear()
    run_pass(store, github)
    assert github.writes() == []
    (row,) = rows(store)
    assert row["state"] == "released" and row["reason"] == "no longer matches the lane"
    # Released stays released, and the label coming back does not route it again.
    github.pr(REPO, 3)["labels"] = {"nodes": [{"name": "refactor"}]}
    run_pass(store, github)
    assert github.writes() == []
    assert rows(store)[0]["state"] == "released"


def test_a_routed_pr_whose_base_was_changed_away_is_released(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    run_pass(store, github)
    github.pr(REPO, 1)["baseRefName"] = "main"
    github.requests.clear()
    run_pass(store, github)
    assert github.writes() == []
    (row,) = rows(store)
    assert row["state"] == "released" and row["reason"] == "base changed to main"


@pytest.mark.parametrize("change", [{"paused": True}, {"enabled": False}], ids=["paused", "disabled"])
def test_a_paused_or_disabled_lane_does_nothing(tmp_path, change):
    store = make_store(tmp_path, lanes=[lane(**change)])
    github = FakeGitHub([node(1)], branches={"main": BASE})
    run_pass(store, github)
    assert github.candidate_reads == [] and github.requests == []
    assert rows(store) == []


def test_a_paused_lane_leaves_its_routed_prs_alone(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    run_pass(store, github)
    store.execute(
        "UPDATE repos SET config=? WHERE name=?",
        (json.dumps({"watch_only": True, "lanes": [lane(paused=True)]}), REPO),
    )
    github.pr(REPO, 1)["baseRefName"] = "main"
    github.requests.clear()
    run_pass(store, github)
    assert github.requests == []
    assert rows(store)[0]["state"] == "waiting"


def test_an_unreadable_lane_config_does_nothing(tmp_path):
    store = make_store(tmp_path, lanes=[lane(match=[{"title_regex": "^Bump"}])])
    github = FakeGitHub([node(1)])
    run_pass(store, github)
    assert github.candidate_reads == [] and github.requests == []


def test_a_repository_neither_run_nor_watched_is_skipped_with_a_message(tmp_path):
    store = make_store(tmp_path, enabled=False, watch_only=False)
    github = FakeGitHub([node(1)])
    run_pass(store, github)
    assert github.candidate_reads == [] and github.requests == []
    assert result(store)["error"] == "my-ci neither runs nor watches o/r; its lanes do nothing until it does"


def test_one_repository_raising_does_not_stop_the_next(tmp_path):
    store = Store(tmp_path / "localci.db")
    add_repo(store, "o/a")
    add_repo(store, "o/b")
    github = FakeGitHub([])
    github.add_repo("o/a", [node(1, headRepository={"nameWithOwner": "o/a"})])
    github.add_repo("o/b", [node(1, headRepository={"nameWithOwner": "o/b"})])
    github.failing["o/a"] = RuntimeError("GitHub GraphQL query failed")
    run_pass(store, github)
    assert result(store, "o/a")["error"] == "Could not check pull requests: GitHub GraphQL query failed"
    assert [r["state"] for r in rows(store, "o/b")] == ["waiting"]
    assert github.writes() == [("PATCH", "repos/o/b/pulls/1", {"base": STAGING})]


def test_an_unexpected_exception_is_named_by_type(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    github.failing[REPO] = KeyError("secret detail")
    run_pass(store, github)
    assert result(store)["error"] == "Could not check pull requests: KeyError"


# ---------------------------------------------------------------- loop


def test_the_interval_is_honoured(tmp_path):
    store = make_store(tmp_path)
    now = [1000.0]
    engine = make_engine(store, FakeGitHub([]), clock=lambda: now[0])
    engine.run_once = AsyncMock()

    async def ticks():
        results = []
        for at in (1000, 1030, 1059.9, 1060, 1100):
            now[0] = at
            results.append(await engine.tick())
        store.save_lane_settings({"interval_seconds": 120})
        for at in (1170, 1180):
            now[0] = at
            results.append(await engine.tick())
        return results

    assert asyncio.run(ticks()) == [True, False, False, True, False, False, True]
    assert engine.run_once.await_count == 3


def test_loop_survives_a_failed_pass(tmp_path):
    store = make_store(tmp_path)
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    engine = make_engine(store, FakeGitHub([]), sleep=sleep)
    engine.tick = AsyncMock(side_effect=[RuntimeError("boom"), False])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(engine.loop())
    assert sleeps == [1, 1] and engine.tick.await_count == 2


def test_the_engine_has_one_method_per_step(tmp_path):
    engine = make_engine(make_store(tmp_path), FakeGitHub([]))
    for step in ("route", "track", "act", "merge", "promote"):
        assert callable(getattr(engine, step)), step


def test_worker_runs_the_lane_loop(tmp_path, monkeypatch):
    from localci import lane_engine, worker

    started = []
    running = asyncio.Event()

    async def loop(self):
        started.append(self)
        running.set()
        await asyncio.Event().wait()

    async def idle(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(lane_engine.LaneEngine, "loop", loop)
    monkeypatch.setattr(worker.AutoMerger, "loop", idle)
    for name in ("monitor", "worker", "heartbeat", "index_legacy_logs"):
        monkeypatch.setattr(worker.Controller, name, idle)

    async def serve():
        stop = asyncio.Event()
        task = asyncio.create_task(worker.serve(tmp_path, stop))
        await asyncio.wait_for(running.wait(), 10)
        stop.set()
        await task

    asyncio.run(serve())
    assert len(started) == 1
    assert started[0].store is not None and started[0].github is not None


# ---------------------------------------------------------------- WV fixes


def configure(store, lanes, repo=REPO):
    store.execute(
        "UPDATE repos SET config=? WHERE name=?", (json.dumps({"watch_only": True, "lanes": lanes}), repo)
    )


@pytest.mark.parametrize("held_first", [True, False], ids=["held-lane-first", "held-lane-second"])
@pytest.mark.parametrize("change", [{"paused": True}, {"enabled": False}], ids=["paused", "disabled"])
def test_a_held_lane_beside_an_active_one_releases_nothing_and_claims_nothing(tmp_path, change, held_first):
    """M1: one paused or disabled lane and one active lane, with the same matcher, in one
    repository. Neither lane's routed pull request is released, and the held lane writes
    no row."""
    matcher = [{"authors": ["dependabot[bot]"]}]
    active = lane(id="deps", match=matcher)
    held = lane(id="held", staging_branch="held_test", match=matcher)
    store = make_store(tmp_path, lanes=[active, held])
    github = FakeGitHub(
        [node(1), node(2, base="held_test")],
        branches={"main": BASE, STAGING: STAGING_TIP, "held_test": OTHER},
    )
    run_pass(store, github)
    # #1 routed by the active lane; #2 recorded for the held lane while it was active.
    store.upsert_lane_pr(REPO, 2, lane="held", state="waiting", head=HEAD, base="held_test")
    held = {**held, **change}
    configure(store, [held, active] if held_first else [active, held])
    github.prs[REPO].append(node(3))
    github.requests.clear()
    run_pass(store, github)
    states = {r["number"]: (r["lane"], r["state"], r["reason"]) for r in rows(store)}
    # Tracked on the second pass (plan 0002): its only check is still running.
    assert states[1] == ("deps", "waiting", "no check has passed yet")
    assert states[2] == ("held", "waiting", "")
    assert all(lane_id != "held" or number == 2 for number, (lane_id, _, _) in states.items())
    if held_first and change == {"paused": True}:
        # A paused lane listed first still takes what it matches (first match wins), so
        # the lane below does not route the new pull request; nothing is written.
        assert github.writes() == [] and 3 not in states
    else:
        assert github.writes() == [("PATCH", "repos/o/r/pulls/3", {"base": STAGING})]
        assert states[3] == ("deps", "waiting", f"routed to {STAGING}; checks are read at the next pass")


def test_a_routed_pr_stays_with_its_lane_when_an_active_lane_above_also_matches(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], branches={"main": BASE, STAGING: STAGING_TIP, "first_test": OTHER})
    run_pass(store, github)
    configure(store, [lane(id="first", staging_branch="first_test"), lane()])
    github.requests.clear()
    run_pass(store, github)
    assert github.writes() == []
    assert [(r["lane"], r["state"]) for r in rows(store)] == [("deps", "waiting")]


def test_a_stored_config_that_is_not_an_object_does_not_stop_the_pass(tmp_path):
    """L2: repositories are checked by name; a JSON null config sorts first."""
    store = make_store(tmp_path)
    add_repo(store, "a/broken")
    store.execute("UPDATE repos SET config='null' WHERE name='a/broken'")
    github = FakeGitHub([node(1)])
    run_pass(store, github)
    assert github.candidate_reads == [REPO]
    assert [r["state"] for r in rows(store)] == ["waiting"]
    assert "a/broken" not in store.lane_results()


def test_the_shared_query_reads_no_workflow_run_ids():
    """L1: the plan that needs check-run and workflow-run ids adds them with its own
    token check; until then the shared auto-merge read does not ask for them."""
    compact = " ".join(AUTO_MERGE_QUERY.split())
    assert "databaseId" not in compact
    assert "workflowRun" not in compact


def patches(github):
    return [r for r in github.requests if r[0] == "PATCH"]


REFUSED = "not routed: GitHub refused to retarget it to dep_test (HTTP 422)"


def test_a_refused_retarget_is_not_sent_again_for_the_same_head(tmp_path):
    """L3: the refusal is remembered in the store by pull request and head, so a later
    pass, even by a restarted worker, sends nothing and still reports the reason."""
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], patch_error=422)
    run_pass(store, github)
    run_pass(store, github)  # A new engine: what the first pass learned is in the store.
    assert patches(github) == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]
    assert result(store)["lanes"]["deps"]["decisions"] == [{"pr": 1, "reason": REFUSED}]
    assert rows(store) == []


def test_a_retarget_github_does_not_read_back_is_not_sent_again_for_the_same_head(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], ignore_patch=True)
    run_pass(store, github)
    github.requests.clear()
    run_pass(store, github)
    assert github.requests == []
    assert result(store)["lanes"]["deps"]["decisions"] == [
        {"pr": 1, "reason": "not routed: GitHub still reports base main after the retarget"}
    ]


def test_a_refused_retarget_is_retried_for_a_new_head(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], patch_error=422)
    run_pass(store, github)
    github.pr(REPO, 1)["headRefOid"] = OTHER
    github.patch_error = None
    run_pass(store, github)
    assert len(patches(github)) == 2
    assert [(r["state"], r["head"]) for r in rows(store)] == [("waiting", OTHER)]
    assert result(store)["lanes"]["deps"]["decisions"] == []


def test_a_refused_retarget_is_retried_when_the_lane_changes(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], patch_error=422)
    run_pass(store, github)
    configure(store, [lane(match=[{"authors": ["dependabot[bot]"]}])])
    run_pass(store, github)
    assert len(patches(github)) == 2


def test_a_refused_retarget_is_retried_after_a_day(tmp_path, monkeypatch):
    from localci import lane_engine

    now = [1_000_000.0]
    monkeypatch.setattr(lane_engine.time, "time", lambda: now[0])
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], patch_error=422)
    run_pass(store, github)
    now[0] += lane_engine.RETRY_REFUSED_AFTER - 1
    run_pass(store, github)
    assert len(patches(github)) == 1
    now[0] += 2
    run_pass(store, github)
    assert len(patches(github)) == 2


def test_a_remembered_refusal_is_forgotten_once_the_pr_is_gone(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], patch_error=422)
    run_pass(store, github)
    github.prs[REPO] = []
    run_pass(store, github)
    github.prs[REPO] = [node(1)]
    run_pass(store, github)
    assert len(patches(github)) == 2


def reread(github, number, **changes):
    """Make the read just before the PATCH report the pull request changed."""
    original = github.request

    async def request(method, path, **kwargs):
        response = await original(method, path, **kwargs)
        if method == "GET" and path == f"repos/{REPO}/pulls/{number}" and not patches(github):
            for key, value in changes.items():
                if key == "base":
                    response["base"]["ref"] = value
                elif key == "head":
                    response["head"]["sha"] = value
                else:
                    response[key] = value
        return response

    github.request = request


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"base": "release"}, "not routed: its base changed to release before the retarget"),
        ({"draft": True}, "not routed: it became a draft before the retarget"),
        ({"state": "closed"}, "not routed: it was closed before the retarget"),
        ({"head": OTHER}, "not routed: its head moved before the retarget"),
    ],
    ids=["base", "draft", "closed", "head"],
)
def test_the_pr_is_read_again_just_before_the_retarget(tmp_path, changes, reason):
    """L4: the PATCH is sent only when the pull request still targets the lane's target,
    is open, is not a draft and has the head the decision was made for."""
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    reread(github, 1, **changes)
    run_pass(store, github)
    assert ("GET", "repos/o/r/pulls/1", None) in github.requests
    assert github.writes() == []
    assert rows(store) == []
    assert result(store)["lanes"]["deps"]["decisions"] == [{"pr": 1, "reason": reason}]
    # Not remembered as a refusal: the next pass decides again from a fresh read.
    github.request = FakeGitHub.request.__get__(github)
    run_pass(store, github)
    assert github.writes() == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]


def test_the_read_before_the_retarget_failing_sends_nothing(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    original = github.request

    async def request(method, path, **kwargs):
        if method == "GET" and path == "repos/o/r/pulls/1":
            github.requests.append((method, path, None))
            raise GitHubError(502, method, path)
        return await original(method, path, **kwargs)

    github.request = request
    run_pass(store, github)
    assert github.writes() == []
    assert result(store)["lanes"]["deps"]["decisions"] == [
        {"pr": 1, "reason": "not routed: reading it before the retarget failed (HTTP 502)"}
    ]


def test_a_read_back_that_fails_after_the_retarget_is_not_called_a_refusal(tmp_path):
    """Nit: the PATCH went through; only the read-back failed. The next pass finds the
    pull request on the staging branch and records it without a write."""
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    original = github.request

    async def request(method, path, **kwargs):
        if method == "GET" and path == "repos/o/r/pulls/1" and patches(github):
            github.requests.append((method, path, None))
            raise GitHubError(502, method, path)
        return await original(method, path, **kwargs)

    github.request = request
    run_pass(store, github)
    assert patches(github) == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]
    assert rows(store) == []
    assert result(store)["lanes"]["deps"]["decisions"] == [
        {
            "pr": 1,
            "reason": "not routed: GitHub took the retarget to dep_test but could not read it back (HTTP 502)",
        }
    ]
    github.request = original
    github.requests.clear()
    run_pass(store, github)
    assert github.writes() == []
    assert [(r["state"], r["base"]) for r in rows(store)] == [("waiting", STAGING)]


# ---------------------------------------------------------------- WV: behaviours not covered before


def test_a_staging_branch_named_like_the_default_branch_routes_nothing(tmp_path):
    store = make_store(tmp_path, lanes=[lane(staging_branch="main")])
    github = FakeGitHub([node(1)])
    run_pass(store, github)
    assert github.writes() == [] and rows(store) == []
    assert result(store)["lanes"]["deps"]["error"] == (
        "staging branch main is the target branch; the staging branch must differ from it"
    )


def test_no_default_branch_routes_nothing(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], repo=repository(defaultBranchRef=None))
    run_pass(store, github)
    assert github.writes() == [] and rows(store) == []
    assert result(store)["lanes"]["deps"]["error"] == "GitHub reported no default branch; nothing is routed"


@pytest.mark.parametrize("appears", [True, False], ids=["found-on-read-back", "not-found"])
def test_a_refused_branch_creation_is_decided_by_the_read_back(tmp_path, appears):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], branches={"main": BASE})
    original = github.request

    async def request(method, path, **kwargs):
        if method == "POST" and path == "repos/o/r/git/refs":
            github.requests.append((method, path, kwargs.get("json")))
            if appears:  # Someone else created it meanwhile.
                github.branches[REPO][STAGING] = STAGING_TIP
            raise GitHubError(422, method, path)
        return await original(method, path, **kwargs)

    github.request = request
    run_pass(store, github)
    post = ("POST", "repos/o/r/git/refs", {"ref": "refs/heads/dep_test", "sha": BASE})
    if appears:
        assert github.writes() == [post, ("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]
        assert [r["state"] for r in rows(store)] == ["waiting"]
        assert result(store)["lanes"]["deps"]["error"] == ""
    else:
        assert github.writes() == [post]
        assert rows(store) == []
        assert result(store)["lanes"]["deps"]["error"] == (
            "GitHub refused to create staging branch dep_test (HTTP 422)"
        )


def test_a_non_404_on_the_branch_check_fails_the_repository_closed(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    original = github.request

    async def request(method, path, **kwargs):
        if method == "GET" and path == "repos/o/r/git/ref/heads/dep_test":
            raise GitHubError(500, method, path)
        return await original(method, path, **kwargs)

    github.request = request
    run_pass(store, github)
    assert github.writes() == [] and rows(store) == []
    assert result(store)["error"] == (
        "Could not check pull requests: GitHub returned HTTP 500 for GET repos/o/r/git/ref/heads/dep_test"
    )


# ---------------------------------------------------------------- WV2: refusals versus transient failures


def answer_every_patch(github, error_for):
    """Every PATCH fails with ``error_for(method, path)``; everything else is the fake's."""
    original = github.request

    async def request(method, path, **kwargs):
        if method == "PATCH":
            github.requests.append((method, path, kwargs.get("json")))
            raise error_for(method, path)
        return await original(method, path, **kwargs)

    github.request = request


def transport_error(method, path):
    import httpx

    return httpx.ConnectError("connection reset")


@pytest.mark.parametrize(
    ("error_for", "sent"),
    [
        (lambda m, p: GitHubError(502, m, p), 2),
        (lambda m, p: GitHubError(429, m, p, retry_after=30.0), 2),
        (lambda m, p: GitHubError(429, m, p), 2),
        (lambda m, p: GitHubError(403, m, p, retry_after=60.0), 2),
        (lambda m, p: GitHubError(403, m, p, retry_after=0.0), 2),
        (transport_error, 2),
        (lambda m, p: GitHubError(422, m, p), 1),
        (lambda m, p: GitHubError(403, m, p), 1),
        (lambda m, p: GitHubError(404, m, p), 1),
    ],
    ids=[
        "502",
        "429-retry-after",
        "429",
        "403-rate-limited",
        "403-primary-limit-reset-now",
        "transport",
        "422",
        "403",
        "404",
    ],
)
def test_only_a_real_refusal_is_remembered_a_transient_failure_is_retried_next_pass(
    tmp_path, error_for, sent
):
    """M2: 422, and 403/404 that are not rate limits, are refusals and are not sent again
    for the same head. Server errors, rate limits and transport errors are retried on the
    next pass."""
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    answer_every_patch(github, error_for)
    run_pass(store, github)
    run_pass(store, github)
    assert patches(github) == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})] * sent
    assert rows(store) == []
    assert (store.lane_refusals(REPO) != {}) is (sent == 1)


@pytest.mark.parametrize("status", [502, 429])
def test_a_transient_patch_failure_records_the_reason_for_this_pass_and_routes_next_pass(tmp_path, status):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], patch_error=status)
    run_pass(store, github)
    assert result(store)["lanes"]["deps"]["decisions"] == [
        {
            "pr": 1,
            "reason": f"not routed: retargeting it to dep_test failed (HTTP {status}); the next pass tries again",
        }
    ]
    assert store.lane_refusals(REPO) == {}
    github.patch_error = None
    run_pass(store, github)
    assert len(patches(github)) == 2
    assert [(r["state"], r["base"]) for r in rows(store)] == [("waiting", STAGING)]
    assert result(store)["lanes"]["deps"]["decisions"] == []


@pytest.mark.parametrize("retry_after", [None, 30.0], ids=["429", "403-rate-limited"])
def test_a_rate_limited_read_back_is_not_remembered_as_a_refusal(tmp_path, retry_after):
    """The PATCH was answered but did not take, and the read-back hit a rate limit: the
    next pass reads and sends the retarget again."""
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], ignore_patch=True)
    original = github.request
    status = 429 if retry_after is None else 403

    async def request(method, path, **kwargs):
        if method == "GET" and path == "repos/o/r/pulls/1" and patches(github):
            github.requests.append((method, path, None))
            raise GitHubError(status, method, path, retry_after=retry_after)
        return await original(method, path, **kwargs)

    github.request = request
    run_pass(store, github)
    assert store.lane_refusals(REPO) == {}
    github.request = original
    run_pass(store, github)
    assert len(patches(github)) == 2


# ---------------------------------------------------------------- WV2: a corrupt refusal memory (L5)


@pytest.mark.parametrize(
    "value",
    ["{not json", '{"1": "x"}', '{"1": 5, "2": ["a"]}', "[1, 2]", '"x"', "null"],
    ids=["not-json", "string-entry", "non-dict-entries", "list", "string", "null"],
)
def test_a_corrupt_refusal_memory_does_not_stop_the_repositorys_lanes(tmp_path, value):
    store = make_store(tmp_path)
    store.execute("INSERT INTO settings VALUES(?,?)", (f"lane_refusals:{REPO}", value))
    assert store.lane_refusals(REPO) == {}
    github = FakeGitHub([node(1)])
    run_pass(store, github)
    assert "error" not in result(store) or not result(store)["error"]
    assert github.writes() == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]
    assert [(r["state"], r["base"]) for r in rows(store)] == [("waiting", STAGING)]


def test_a_refusal_memory_keeps_only_well_formed_entries_and_the_next_save_overwrites_it(tmp_path):
    store = make_store(tmp_path)
    store.execute(
        "INSERT INTO settings VALUES(?,?)",
        (f"lane_refusals:{REPO}", json.dumps({"1": "x", "2": {"head": HEAD}, "3": None})),
    )
    assert store.lane_refusals(REPO) == {"2": {"head": HEAD}}
    store.execute("UPDATE settings SET value=? WHERE key=?", ("{not json", f"lane_refusals:{REPO}"))
    github = FakeGitHub([node(1)], patch_error=422)
    run_pass(store, github)
    assert list(store.lane_refusals(REPO)) == ["1"]
    raw = store.rows("SELECT value FROM settings WHERE key=?", (f"lane_refusals:{REPO}",))
    assert list(json.loads(raw[0]["value"])) == ["1"]


# ---------------------------------------------------------------- WV2: an unreadable pre-read (nit)


@pytest.mark.parametrize("body", [None, [], "closed"], ids=["null", "list", "string"])
def test_an_unreadable_read_before_the_retarget_sends_nothing_and_says_so(tmp_path, body):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    original = github.request

    async def request(method, path, **kwargs):
        if method == "GET" and path == "repos/o/r/pulls/1":
            github.requests.append((method, path, None))
            return body
        return await original(method, path, **kwargs)

    github.request = request
    run_pass(store, github)
    assert github.writes() == []
    assert rows(store) == []
    assert result(store)["lanes"]["deps"]["decisions"] == [
        {"pr": 1, "reason": "not routed: reading it before the retarget returned no readable pull request"}
    ]
    assert store.lane_refusals(REPO) == {}


# ---------------------------------------------------------------- WV follow-up L5: a reason from the start


ROUTED = f"routed to {STAGING}; checks are read at the next pass"


def test_a_pr_routed_by_a_retarget_has_a_reason_in_words_at_once(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    run_pass(store, github)
    assert [(r["state"], r["reason"]) for r in rows(store)] == [("waiting", ROUTED)]


def test_a_pr_already_on_the_staging_branch_has_a_reason_in_words_at_once(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1, base=STAGING)])
    run_pass(store, github)
    assert github.writes() == []
    assert [(r["state"], r["reason"]) for r in rows(store)] == [("waiting", ROUTED)]

"""A run's base is the base branch's current tip, not GitHub's ``pull.base.sha``.

GitHub leaves ``base.sha`` where the base branch stood when the PR was opened or
retargeted. Testing against it merged PRs into a stale base and ran stale workflow files.
"""

import json
import time
from unittest.mock import AsyncMock

import pytest

from localci.agent_operations import retry_pull_request_run
from localci.controller import Controller
from localci.github import GitHub, GitHubError

REPO = "o/r"
RECORDED = "7" * 40  # What GitHub reports as pull.base.sha (stale).
TIP = "d" * 40  # Where the base branch is now.
NEWER = "e" * 40


def pr(number=1, head="a" * 40, base=RECORDED, ref="main"):
    return {
        "number": number,
        "title": f"PR {number}",
        "state": "open",
        "draft": False,
        "head": {"sha": head, "ref": "feature", "repo": {"full_name": REPO}},
        "base": {"sha": base, "ref": ref, "repo": {"full_name": REPO}},
        "user": {"login": "someone"},
    }


class FakeGitHub:
    """Routes the two endpoints the poll and publish paths use."""

    def __init__(self, prs, tips):
        self.prs, self.tips, self.paths = prs, tips, []

    async def request(self, method, path, **_):
        self.paths.append(path)
        prefix = f"repos/{REPO}/git/ref/heads/"
        if path.startswith(prefix):
            branch = path.removeprefix(prefix)
            if branch not in self.tips:
                raise GitHubError(404, method, path)
            return {"ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": self.tips[branch]}}
        number = int(path.rsplit("/", 1)[1])
        return next(p for p in self.prs if p["number"] == number)

    async def pages(self, path, **_):
        return self.prs


def controller_with(tmp_path, fake):
    c = Controller(tmp_path)
    c.store.discover([{"full_name": REPO, "private": True, "default_branch": "main"}])
    c.store.execute("UPDATE repos SET enabled=1,config=?", (json.dumps({"workflows": ["ci.yml"]}),))
    c.last_discovery = time.time()
    c.publish = AsyncMock()
    c.github.request = fake.request
    c.github.pages = fake.pages
    return c


def runs(c):
    return c.store.rows("SELECT id,pr,head,base,state,end_reason,snapshot FROM runs ORDER BY created,rowid")


async def test_resolve_bases_uses_the_branch_tip_once_per_branch(tmp_path):
    github = GitHub(tmp_path / "token")
    fake = FakeGitHub([], {"main": TIP, "release/1.x": NEWER})
    github.request = fake.request
    listed = [pr(1), pr(2), pr(3, ref="release/1.x"), {**pr(4), "base": {"sha": RECORDED}}]
    resolved = await github.resolve_bases(REPO, listed)
    assert [p["base"]["sha"] for p in resolved] == [TIP, TIP, NEWER, RECORDED]  # No ref: unchanged.
    assert fake.paths == [f"repos/{REPO}/git/ref/heads/main", f"repos/{REPO}/git/ref/heads/release/1.x"]
    assert listed[0]["base"]["sha"] == RECORDED  # The input is not mutated.


async def test_resolve_bases_quotes_branch_names_and_keeps_github_value_for_a_deleted_branch(tmp_path):
    github = GitHub(tmp_path / "token")
    fake = FakeGitHub([], {})
    github.request = fake.request
    [resolved] = await github.resolve_bases(REPO, [pr(ref="fix#1 ?x")])
    assert resolved["base"]["sha"] == RECORDED
    assert fake.paths == [f"repos/{REPO}/git/ref/heads/fix%231%20%3Fx"]


@pytest.mark.parametrize(
    "failure",
    [GitHubError(500, "GET", "ref"), GitHubError(403, "GET", "ref"), None],
)
async def test_resolve_bases_refuses_to_guess_when_the_tip_is_unknown(tmp_path, failure):
    github = GitHub(tmp_path / "token")
    # ``None``: GitHub answered without a commit (for example an array of prefix matches).
    github.request = AsyncMock(side_effect=failure, return_value=[{"object": {"sha": TIP}}])
    with pytest.raises(RuntimeError):
        await github.resolve_bases(REPO, [pr()])


async def test_poll_tests_against_the_current_base_tip(tmp_path):
    fake = FakeGitHub([pr()], {"main": TIP})
    c = controller_with(tmp_path, fake)
    await c.poll()
    [run] = runs(c)
    assert (run["head"], run["base"], run["state"]) == ("a" * 40, TIP, "queued")
    # The runner checks out run["base"] and builds the act event from the snapshot.
    assert json.loads(run["snapshot"])["base"]["sha"] == TIP
    [stored] = c.store.rows("SELECT data FROM prs WHERE repo=?", (REPO,))
    assert json.loads(stored["data"])["base"]["sha"] == TIP  # The dashboard's "current" check.
    await c.poll()
    assert len(runs(c)) == 1  # Same (head, tip): deduplicated.
    c.store.close()


async def test_base_branch_advance_supersedes_the_latest_run_and_queues_a_new_one(tmp_path):
    fake = FakeGitHub([pr(1), pr(2)], {"main": TIP})
    c = controller_with(tmp_path, fake)
    await c.poll()
    first, second = runs(c)
    c.store.finish(first["id"], "failure", "old ci.yml")  # Completed against the old tip.
    fake.tips["main"] = NEWER  # A PR merged into main; pull.base.sha does not move.
    await c.poll()
    rows = {(r["pr"], r["base"]): r for r in runs(c)}
    assert rows[(1, TIP)]["state"] == "failure"
    assert rows[(1, NEWER)]["state"] == "queued"
    # The queued run for the old tip is cancelled as stale, like a new head commit.
    assert (rows[(2, TIP)]["state"], rows[(2, TIP)]["end_reason"]) == ("cancelled", "pr_inactive")
    assert rows[(2, NEWER)]["state"] == "queued"
    c.store.close()


async def test_publish_compares_against_the_tip_not_pull_base_sha(tmp_path):
    fake = FakeGitHub([pr()], {"main": TIP})
    c = controller_with(tmp_path, fake)
    await c.poll()  # ``publish`` is stubbed here; the real one is called below.
    [run] = runs(c)
    c.store.finish(run["id"], "success", "passed")
    c.github.status = AsyncMock(return_value="GitHub commit status via gh login")
    c.github.comment = AsyncMock()
    await Controller.publish(c)
    # pull.base.sha (RECORDED) differs from the run's base, but the tip matches: publish.
    c.github.status.assert_awaited_once()
    assert c.store.rows("SELECT publish_error FROM runs")[0]["publish_error"] == ""

    fake.tips["main"] = NEWER
    rid = c.store.enqueue(REPO, {**pr(), "base": {**pr()["base"], "sha": TIP}}, {}, retry=True)
    c.store.finish(rid, "success", "passed")
    c.github.status.reset_mock()
    await Controller.publish(c)
    c.github.status.assert_not_awaited()  # The base moved on: superseded, not reported.
    error = c.store.rows("SELECT publish_error FROM runs WHERE id=?", (rid,))[0]["publish_error"]
    assert error.startswith("Superseded revision")
    c.store.close()


async def test_retry_runs_against_the_current_tip(tmp_path):
    fake = FakeGitHub([pr()], {"main": TIP})
    c = controller_with(tmp_path, fake)
    await c.poll()
    [run] = runs(c)
    c.store.finish(run["id"], "failure", "flaky")
    fake.tips["main"] = NEWER
    rid = await retry_pull_request_run(c, run["id"])
    assert c.store.rows("SELECT base FROM runs WHERE id=?", (rid,))[0]["base"] == NEWER
    c.store.close()

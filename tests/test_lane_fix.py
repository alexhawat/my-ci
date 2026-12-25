"""The fix branch of ``act``: one agent attempt on a red pull request, in a container that
holds no GitHub credential, pushed by the worker only through the guard (spec §9, §12;
plan 0004 D1–D6, D9, W1.2, W1.3).

The engine adapter is replaced by :class:`tests.lane_fix_support.StubEngine`, which edits
the work directory the worker prepared from a local git origin. The fixer runs in the
background: each pass is followed by ``LaneEngine.drain()``, which waits for the fix it
started. ``FixGitHub`` records every request; ``writes()`` is the list of mutations.
"""

import asyncio
import hashlib
import json
import time
from pathlib import Path

import pytest

from tests.lane_fakes import (
    REPO,
    STAGING_TIP,
    FixGitHub,
    blob_sha,
    check,
    deps_lane,
    make_engine,
    make_store,
    refactor_lane,
    rows,
    seed,
    staged,
    state,
    tree_of_commit,
)
from tests.lane_fix_support import (
    CI_VALUE,
    FAKE_TOKEN,
    REVIEW,
    REVIEW_VALUE,
    StubEngine,
    attempts,
    control_json,
    make_fixer,
    make_origin,
    passes,
    seed_attempt,
    write,
)

BRANCH = "dependabot/pip/thing-1"
LINT = "checks failing: lint failure"
NEW = b"import os\n\nVALUE = 2\n"
NO_FIX = "no automatic fix: fixing is off for this lane"
NO_CREDENTIALS = "no model credentials are stored for this repository's review scope"
DAILY = "the lane's fix budget of $10.00 for today (UTC) is spent; fixing resumes after midnight UTC"
WAIT_FIX = "a fix waits: another fix is running on this worker"
WAIT_QUEUE = "a fix waits: runs are queued for execution"


class Case:
    """One repository with the deps lane (fixing on), red pull requests whose heads are real
    commits of a local origin, the recording fake and a stub engine. ``prs`` builds the
    pull requests from the origin's commits (``base``, ``pr2``, ``pr3``)."""

    def __init__(self, tmp_path, *, edit=None, lane_fix=None, review=None, ci=None, prs=None, **stub):
        commits = {f"pr{n}": {f"src/pr{n}.py": f"N = {n}\n".encode()} for n in (2, 3)}
        self.origin, self.shas = make_origin(tmp_path, commits)
        self.sha = self.shas["base"]
        self.store = make_store(tmp_path, lanes=[deps_lane(fix={"enabled": True, **(lane_fix or {})})])
        prs = prs(self.shas) if prs is not None else [red(1, self.sha)]
        for pr in prs:
            seed(self.store, pr["number"], sha=pr["headRefOid"])
        self.github = FixGitHub(prs)
        for pr in prs:
            self.github.workflow_runs[(pr["headRefOid"], "lint")] = (77, 500 + pr["number"])
            self.github.logs[500 + pr["number"]] = (
                f"lint failed\nenv {CI_VALUE} {REVIEW_VALUE} {FAKE_TOKEN}\n"
            )
        self.reads: list = []
        self.stub = StubEngine(write("src/app.py", NEW) if edit is None else edit, store=self.store, **stub)
        self.fixer = make_fixer(tmp_path, self.stub, self.origin, review=review, ci=ci, reads=self.reads)
        self.engine = make_engine(self.store, self.github, fixer=self.fixer)
        self.root = tmp_path / "data"

    def restart(self):
        """A new worker on the same store."""
        self.engine = make_engine(self.store, self.github, fixer=self.fixer)

    def run(self, count=1):
        passes(self.engine, count)

    def attempt(self):
        [row] = attempts(self.store, kind="fix")
        return row


def red(number, sha, **fields):
    return staged(number, sha=sha, checks=[check(), check("lint", "FAILURE")], **fields)


def no_edit(work):
    return None


# ---------------------------------------------------------------- done when (plan)


def test_done_when_a_red_own_pr_gets_one_fix_commit_on_its_head(tmp_path):
    case = Case(tmp_path)
    case.run()
    attempt = case.attempt()
    [new_tree] = case.github.made_trees
    [commit] = case.github.made_commits
    message = f"fix(deps): Fix lint\n\nMy-CI-Lane-Attempt: {attempt['id']}"
    assert case.github.writes() == [
        ("POST", "repos/o/r/git/blobs", {"content": "aW1wb3J0IG9zCgpWQUxVRSA9IDIK", "encoding": "base64"}),
        (
            "POST",
            "repos/o/r/git/trees",
            {
                "base_tree": tree_of_commit(case.sha),
                "tree": [{"path": "src/app.py", "mode": "100644", "type": "blob", "sha": blob_sha(NEW)}],
            },
        ),
        ("POST", "repos/o/r/git/commits", {"message": message, "tree": new_tree, "parents": [case.sha]}),
        ("PATCH", f"repos/o/r/git/refs/heads/{BRANCH}", {"sha": commit, "force": False}),
    ]
    requests = case.github.requests
    reread = max(i for i, r in enumerate(requests) if r == ("GET", "repos/o/r/pulls/1", None))
    first_blob = requests.index(case.github.writes()[0])
    assert reread < first_blob
    assert requests[-1] == ("GET", f"repos/o/r/git/ref/heads/{BRANCH}", None)
    assert (
        attempt["kind"],
        attempt["head_before"],
        attempt["head_after"],
        attempt["klass"],
        json.loads(attempt["checks"]),
        attempt["outcome"],
        attempt["summary"],
        attempt["cost_usd"],
        attempt["finished"] is not None,
    ) == ("fix", case.sha, commit, "own", ["lint"], "pushed", "Fix lint", 2.0, True)
    row = rows(case.store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"], row["klass"]) == (
        "fixing",
        f"pushed a fix ({commit[:7]}); waiting for its checks",
        1,
        "own",
    )


def test_the_next_pass_takes_the_fixs_head_as_my_cis(tmp_path):
    case = Case(tmp_path)
    case.run(2)
    [commit] = case.github.made_commits
    row = rows(case.store)[1]
    assert (row["head"], row["fix_attempts"], row["state"]) == (commit, 1, "waiting")
    assert len(case.stub.calls) == 1


def test_done_when_a_fix_touching_a_workflow_is_refused_and_parked(tmp_path):
    case = Case(tmp_path, edit=write(".github/workflows/ci.yml", b"on: push\njobs: {}\n# off\n"))
    case.run()
    message = "refused .github/workflows/ci.yml: it is under the denied path .github/workflows/"
    assert case.github.writes() == []
    assert not any(r[1].endswith("/git/blobs") for r in case.github.requests)
    attempt = case.attempt()
    assert (
        attempt["outcome"],
        attempt["summary"],
        attempt["head_after"],
        attempt["finished"] is not None,
    ) == (
        "refused",
        message,
        "",
        True,
    )
    row = rows(case.store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("parked", f"fix refused: {message}", 1)


def test_a_fix_that_deletes_a_test_is_refused_and_parked(tmp_path):
    case = Case(tmp_path, edit=lambda work: (work / "tests" / "test_a.py").unlink())
    case.run()
    assert case.github.writes() == []
    assert state(case.store, 1) == (
        "parked",
        "fix refused: refused tests/test_a.py: it deletes or empties a test file",
    )


def test_a_parked_pr_is_not_fixed_again_until_someone_pushes(tmp_path):
    case = Case(tmp_path, edit=write(".github/workflows/ci.yml", b"x\n"))
    case.run(3)
    assert len(case.stub.calls) == 1
    assert rows(case.store)[1]["state"] == "parked"


def test_no_change_counts_and_leaves_the_pr_red(tmp_path):
    case = Case(tmp_path, edit=no_edit)
    case.run()
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"]) == ("no-change", "the agent changed no file")
    row = rows(case.store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("red", "the agent changed no file", 1)
    assert case.github.writes() == []


# ---------------------------------------------------------------- what the container gets (§9.1, §12)


def test_the_engine_gets_only_the_review_scope_credentials(tmp_path):
    case = Case(tmp_path)
    case.run()
    [call] = case.stub.calls
    assert call["env"] == REVIEW
    assert (REPO, "review") in case.reads


def test_no_github_token_or_ci_secret_reaches_the_container(tmp_path):
    case = Case(tmp_path)
    case.run()
    [call] = case.stub.calls
    seen = [*call["env"].values(), repr(call["limits"])]
    seen += [data.decode(errors="replace") for data in call["work_files"].values()]
    seen += [data.decode(errors="replace") for data in call["control_files"].values()]
    for text in seen:
        assert FAKE_TOKEN not in text
        assert CI_VALUE not in text
        assert str(case.origin) not in text
    for name, data in {**call["control_files"], **call["work_files"]}.items():
        assert REVIEW_VALUE.encode() not in data, name


def test_the_workspace_is_the_head_with_no_remote_and_no_agent_files(tmp_path):
    case = Case(tmp_path)
    case.run()
    [call] = case.stub.calls
    assert call["git_config"] is not None and "[remote" not in call["git_config"]
    assert "AGENTS.md" not in call["work_files"]
    assert not any(name.startswith(".claude/") for name in call["work_files"])
    assert call["work_files"]["src/app.py"] == b"import os\n\nVALUE = 1\n"


def test_the_task_and_the_redacted_evidence_are_files_in_control(tmp_path):
    case = Case(tmp_path)
    case.run()
    [call] = case.stub.calls
    assert control_json(call, "task.json") == {
        "kind": "fix",
        "repo": REPO,
        "number": 1,
        "head": case.sha,
        "staging": "dep_test",
        "class": "own",
        "checks": ["lint"],
        "title": "Bump thing 1",
    }
    evidence = control_json(call, "evidence/evidence.json")
    [job] = evidence["checks"]
    assert (job["name"], job["job_id"]) == ("lint", 501)
    assert job["log"] == "lint failed\nenv [redacted] [redacted] [redacted]"
    assert set(evidence) == {"checks", "diff", "attempts"}


def test_the_limits_name_the_wall_clock_the_lanes_dollar_limit_and_the_container(tmp_path):
    case = Case(tmp_path, lane_fix={"max_usd_per_attempt": 1.5})
    case.run()
    [call] = case.stub.calls
    limits = call["limits"]
    assert (limits.seconds, limits.usd, limits.container) == (
        1200,
        1.5,
        f"localci-lane-fix-{case.attempt()['id']}",
    )
    assert isinstance(limits.model, str) and limits.model


def test_the_attempt_is_written_and_charged_at_its_ceiling_before_the_engine_runs(tmp_path):
    case = Case(tmp_path)
    before = time.time()
    case.run()
    [call] = case.stub.calls
    [attempt] = call["attempts"]
    assert (attempt["kind"], attempt["outcome"], attempt["finished"], attempt["cost_usd"]) == (
        "fix",
        "running",
        None,
        2.0,
    )
    assert before <= attempt["started"] <= time.time()
    assert call["prs"][1]["state"] == "fixing"


def test_each_attempt_gets_a_fresh_work_directory_that_is_removed_afterwards(tmp_path):
    def plant(work):
        (work / ".git" / "PLANTED").write_text("left by attempt one\n")

    case = Case(tmp_path, edit=plant)
    case.run(2)
    first, second = case.stub.calls
    assert first["work"] != second["work"]
    assert ".git/PLANTED" not in second["work_files"]
    assert not first["work"].exists() and not second["work"].exists()


def test_the_attempt_directory_holds_a_redacted_bounded_agent_log(tmp_path):
    log = "x" * 70_000 + f"\nkey {REVIEW_VALUE} ci {CI_VALUE} gh {FAKE_TOKEN} END"
    case = Case(tmp_path, log=log)
    case.run()
    path = case.root / "lanes" / case.attempt()["id"] / "agent.log"
    data = path.read_bytes()
    assert len(data) <= 65_536
    assert data.endswith(b"key [redacted] ci [redacted] gh [redacted] END")
    assert REVIEW_VALUE.encode() not in data and CI_VALUE.encode() not in data


def test_only_summary_md_is_read_from_out(tmp_path):
    """Model output is data: a file in /out claiming other changes is ignored; what is
    pushed is what the worker found in the work directory."""

    def edit(work):
        (work / "src" / "app.py").write_bytes(NEW)

    case = Case(tmp_path, edit=edit)
    original = case.stub.run

    async def run(work, control, out, limits, *, env):
        (Path(out) / "changes.json").write_text(json.dumps([{"path": ".github/workflows/x.yml"}]))
        return await original(work, control, out, limits, env=env)

    case.stub.run = run  # type: ignore[method-assign]
    case.run()
    [tree_request] = [r for r in case.github.requests if r[1].endswith("/git/trees")]
    assert [entry["path"] for entry in tree_request[2]["tree"]] == ["src/app.py"]


@pytest.mark.parametrize(
    ("text", "summary"),
    [
        ("a" * 3000, "a" * 2048),
        ("fixed \x1b[31mlint\x1b[0m\x07 now\n", "fixed lint now"),
        (f"used {REVIEW_VALUE}\n", "used [redacted]"),
    ],
    ids=["cut", "controls", "redacted"],
)
def test_the_summary_is_cut_to_2_kb_sanitised_and_redacted(tmp_path, text, summary):
    from localci.lane_fix import read_summary

    out = tmp_path / "out"
    out.mkdir()
    (out / "summary.md").write_text(text)
    assert read_summary(out, [REVIEW_VALUE]) == summary


def test_a_summary_that_is_a_link_or_missing_is_empty(tmp_path):
    from localci.lane_fix import read_summary

    out = tmp_path / "out"
    out.mkdir()
    assert read_summary(out, []) == ""
    secret = tmp_path / "host.txt"
    secret.write_text("host secret\n")
    (out / "summary.md").symlink_to(secret)
    assert read_summary(out, []) == ""


def test_the_attempt_summary_comes_from_summary_md(tmp_path):
    case = Case(tmp_path, summary="Remove the unused import\n\nruff F401.\n")
    case.run()
    assert case.attempt()["summary"] == "Remove the unused import\n\nruff F401."


# ---------------------------------------------------------------- outcomes on every exit path


def test_a_timeout_records_error_and_leaves_the_pr_red(tmp_path):
    case = Case(tmp_path, error=TimeoutError())
    case.run()
    attempt = case.attempt()
    summary = "the fix agent did not finish within 20 minutes"
    assert (attempt["outcome"], attempt["summary"], attempt["finished"] is not None) == (
        "error",
        summary,
        True,
    )
    row = rows(case.store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("red", summary, 1)
    assert case.github.writes() == []


def test_an_engine_failure_records_error(tmp_path):
    case = Case(tmp_path, error=RuntimeError("docker went away"))
    case.run()
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"]) == ("error", "the fix agent failed (RuntimeError)")
    assert rows(case.store)[1]["fix_attempts"] == 1


def test_a_github_error_while_pushing_records_error(tmp_path):
    from localci.github import GitHubError

    case = Case(tmp_path)
    case.github.blob_errors.append(GitHubError(500, "POST", "repos/o/r/git/blobs"))
    case.run()
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"], attempt["head_after"]) == (
        "error",
        "pushing the fix failed (HTTP 500)",
        "",
    )
    assert rows(case.store)[1]["fix_attempts"] == 1


def test_a_head_pushed_while_the_agent_worked_is_head_moved_and_counted(tmp_path):
    holder: dict = {}
    case = Case(tmp_path, during=lambda: holder["github"].pr(REPO, 1).__setitem__("headRefOid", "c" * 40))
    holder["github"] = case.github
    case.run()
    attempt = case.attempt()
    summary = "its head moved before the push; nothing was pushed"
    assert (attempt["outcome"], attempt["summary"], attempt["head_after"]) == ("head-moved", summary, "")
    assert case.github.writes() == []
    row = rows(case.store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("red", summary, 1)


def test_422_on_the_ref_update_is_head_moved_and_nothing_else_is_written(tmp_path):
    from localci.github import GitHubError

    case = Case(tmp_path)
    case.github.ref_errors.append(GitHubError(422, "PATCH", f"repos/o/r/git/refs/heads/{BRANCH}"))
    case.run()
    attempt = case.attempt()
    assert attempt["outcome"] == "head-moved"
    assert attempt["head_after"] == ""
    assert [w[0] for w in case.github.writes()] == ["POST", "POST", "POST", "PATCH"]
    assert rows(case.store)[1]["fix_attempts"] == 1


def test_stopping_the_worker_during_a_fix_finishes_the_attempt(tmp_path):
    block = asyncio.Event()
    case = Case(tmp_path, block=block)

    async def go():
        task = asyncio.create_task(case.engine.loop())
        assert case.stub.started is not None
        await asyncio.wait_for(case.stub.started.wait(), 30)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"], attempt["finished"] is not None) == (
        "error",
        "the worker stopped before the fix finished",
        True,
    )
    row = rows(case.store)[1]
    assert (row["state"], row["fix_attempts"]) == ("red", 1)
    assert case.github.writes() == []


def test_an_attempt_left_by_a_crashed_worker_is_expired_counted_and_never_holds_fixing(tmp_path):
    case = Case(tmp_path, review={})
    case.store.execute("UPDATE lane_prs SET state='fixing',fix_attempts=1 WHERE number=1")
    seed_attempt(case.store, number=1, cost=2.0, started=time.time() - 5, outcome="running")
    case.restart()  # this worker started after the crash
    case.run()
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"], attempt["finished"] is not None, attempt["cost_usd"]) == (
        "no-verdict",
        "the worker that ran it stopped before it finished",
        True,
        2.0,
    )
    row = rows(case.store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("red", f"{LINT}; {NO_CREDENTIALS}", 2)
    assert case.stub.calls == []


# ---------------------------------------------------------------- budgets (§9.5, D6)


def test_the_third_attempt_is_allowed(tmp_path):
    case = Case(tmp_path)
    case.store.execute("UPDATE lane_prs SET fix_attempts=2 WHERE number=1")
    case.run()
    assert len(case.stub.calls) == 1
    assert rows(case.store)[1]["fix_attempts"] == 3


def test_a_fourth_attempt_parks_the_pr_with_the_count_in_words(tmp_path):
    case = Case(tmp_path)
    case.store.execute("UPDATE lane_prs SET fix_attempts=3 WHERE number=1")
    case.run()
    assert case.stub.calls == []
    assert attempts(case.store) == []
    assert state(case.store, 1) == ("parked", "3 fix attempts used (the lane allows 3)")


def test_the_lanes_max_attempts_applies(tmp_path):
    case = Case(tmp_path, lane_fix={"max_attempts": 1})
    case.store.execute("UPDATE lane_prs SET fix_attempts=1 WHERE number=1")
    case.run()
    assert state(case.store, 1) == ("parked", "1 fix attempts used (the lane allows 1)")


def test_the_daily_budget_spent_stops_fixing_without_parking(tmp_path):
    case = Case(tmp_path)
    seed_attempt(case.store, number=9, cost=10.0, started=time.time() - 1, finished=time.time())
    case.run()
    assert case.stub.calls == []
    assert attempts(case.store, number=1) == []
    row = rows(case.store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("red", f"{LINT}; {DAILY}", 0)


def test_yesterdays_spending_does_not_count(tmp_path):
    midnight = time.time() // 86400 * 86400
    case = Case(tmp_path)
    seed_attempt(case.store, number=9, cost=10.0, started=midnight - 60, finished=midnight - 30)
    case.run()
    assert len(case.stub.calls) == 1


def test_spending_just_under_the_daily_budget_still_allows_a_fix(tmp_path):
    case = Case(tmp_path)
    seed_attempt(case.store, number=9, cost=9.99, started=time.time() - 1, finished=time.time())
    case.run()
    assert len(case.stub.calls) == 1


def test_another_lanes_spending_does_not_count(tmp_path):
    case = Case(tmp_path)
    case.store.execute(
        "UPDATE repos SET config=? WHERE name=?",
        (
            json.dumps({"watch_only": True, "lanes": [deps_lane(fix={"enabled": True}), refactor_lane()]}),
            REPO,
        ),
    )
    seed_attempt(
        case.store, number=9, lane="refactor", cost=10.0, started=time.time() - 1, finished=time.time()
    )
    case.run()
    assert len(case.stub.calls) == 1


def test_the_daily_budget_survives_a_restart(tmp_path):
    case = Case(tmp_path, edit=no_edit, cost=0.5)
    seed_attempt(case.store, number=9, cost=8.0, started=time.time() - 1, finished=time.time())
    case.run()
    assert len(case.stub.calls) == 1  # 8.00 spent: allowed; this attempt is charged its 2.00 ceiling
    case.restart()
    case.run()
    assert len(case.stub.calls) == 1
    assert state(case.store, 1) == ("red", f"{LINT}; {DAILY}")


def test_an_unknown_cost_is_charged_at_the_attempts_ceiling(tmp_path):
    case = Case(tmp_path, cost=None)
    case.run()
    assert case.attempt()["cost_usd"] == 2.0


def test_a_reported_cost_never_lowers_the_charge(tmp_path):
    case = Case(tmp_path, cost=0.37)
    case.run()
    assert case.attempt()["cost_usd"] == 2.0


def test_an_attempt_stopped_at_its_dollar_limit_pushes_nothing_and_is_counted(tmp_path):
    case = Case(tmp_path, cost=2.0, budget=True)
    case.run()
    attempt = case.attempt()
    summary = "the fix agent reached the attempt's limit of $2.00; nothing was pushed"
    assert (attempt["outcome"], attempt["summary"], attempt["cost_usd"]) == ("budget", summary, 2.0)
    assert case.github.writes() == []
    row = rows(case.store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("red", summary, 1)


# ---------------------------------------------------------------- when no agent starts


def test_no_review_credentials_start_nothing_and_say_so(tmp_path):
    case = Case(tmp_path, review={})
    case.run()
    assert case.stub.calls == []
    assert attempts(case.store) == []
    assert state(case.store, 1) == ("red", f"{LINT}; {NO_CREDENTIALS}")


def test_fixing_switched_off_starts_no_container(tmp_path):
    case = Case(tmp_path, lane_fix={"enabled": False})
    case.run()
    assert case.stub.calls == []
    assert state(case.store, 1) == ("red", f"{LINT}; {NO_FIX}")
    assert case.github.writes() == []


def capped_history(store, sha):
    """Three branch updates by my-ci since the last foreign push (plan 0003's cap)."""
    for i in range(3):
        before = sha if i == 0 else f"{i}".rjust(40, "e")
        after = f"{i + 1}".rjust(40, "e")
        store.execute(
            """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,head_after,outcome,started,finished)
            VALUES(?,?,1,'deps','update',?,?,'updated',?,?)""",
            (f"u{i}", REPO, before, after, time.time() - 100 + i, time.time() - 90 + i),
        )


CAPPED = "3".rjust(40, "e")


@pytest.mark.parametrize(
    "prs",
    [
        lambda shas: [
            staged(1, sha=shas["base"], checks=[check("lint", "FAILURE"), check("e2e", None, "QUEUED")])
        ],
        lambda shas: [staged(1, sha=shas["base"], checks=[check(), check("e2e", "CANCELLED")])],
        lambda shas: [red(1, shas["base"], baseRefOid="b" * 40)],
        lambda shas: [red(1, CAPPED, baseRefOid="b" * 40)],
    ],
    ids=["pending", "flaky", "stale", "stale-after-three-updates"],
)
def test_classes_without_a_fix_never_start_an_agent(tmp_path, prs):
    case = Case(tmp_path, prs=prs)
    case.github.workflow_runs[(case.sha, "e2e")] = (78, 601)
    if case.github.pr(REPO, 1)["headRefOid"] == CAPPED:
        capped_history(case.store, case.sha)
    case.run()
    assert case.stub.calls == []
    assert attempts(case.store, kind="fix") == []


def test_a_conflicting_pr_gets_a_fix_with_the_conflict_as_its_task(tmp_path):
    case = Case(tmp_path, prs=lambda shas: [staged(1, sha=shas["base"], mergeable="CONFLICTING")])
    case.run()
    [call] = case.stub.calls
    assert control_json(call, "task.json")["class"] == "conflict"
    assert case.attempt()["klass"] == "conflict"


def test_one_fix_runs_at_a_time_per_worker(tmp_path):
    # Different checks: two pull requests failing the same one would be base-wide.
    case = Case(
        tmp_path,
        prs=lambda shas: [
            red(1, shas["base"]),
            staged(2, sha=shas["pr2"], checks=[check(), check("types", "FAILURE")]),
        ],
    )

    async def first_pass():
        await case.engine.run_once()
        waiting = state(case.store, 2)
        await case.engine.drain()
        return waiting

    assert asyncio.run(first_pass()) == ("red", f"checks failing: types failure; {WAIT_FIX}")
    assert [call["work_files"].get("src/pr2.py") for call in case.stub.calls] == [None]
    case.run()
    assert len(case.stub.calls) == 2
    assert case.stub.calls[1]["work_files"]["src/pr2.py"] == b"N = 2\n"


def test_a_fix_waits_while_runs_are_queued(tmp_path):
    case = Case(tmp_path)
    queued = case.store.enqueue(
        REPO,
        {
            "number": 7,
            "title": "Other",
            "state": "open",
            "draft": False,
            "head": {"sha": "7" * 40, "repo": {"full_name": REPO}},
            "base": {"sha": "b" * 40, "repo": {"full_name": REPO}},
            "user": {"login": "someone"},
        },
        {},
    )
    assert queued
    case.run()
    assert case.stub.calls == []
    assert state(case.store, 1) == ("red", f"{LINT}; {WAIT_QUEUE}")


# ---------------------------------------------------------------- what the fixer never does


def test_the_fixer_never_merges_enqueues_or_lifts_a_hold(tmp_path):
    case = Case(tmp_path)
    case.run(2)
    assert not any(r[0] == "PUT" for r in case.github.requests)
    assert case.store.rows("SELECT id FROM runs") == []
    assert case.store.rows("SELECT * FROM pr_execution") == []


def test_shared_candidate_query_includes_merge_and_review_state():
    from localci.github import AUTO_MERGE_QUERY

    assert "mergeStateStatus" in AUTO_MERGE_QUERY and "reviewDecision" in AUTO_MERGE_QUERY
    assert hashlib.sha256(AUTO_MERGE_QUERY.encode()).hexdigest() == (
        "2e3e00ac6b4c072279a197176c021a4b83b7dd25dd335f8ab2d3e7a3398156a6"
    )


def test_the_fix_module_never_reads_the_token_file():
    import inspect

    from localci import lane_fix

    source = inspect.getsource(lane_fix)
    assert "LOCALCI_TOKEN_FILE" not in source
    assert "token_path" not in source


# ---------------------------------------------------------------- the OpenCode adapter (W0.2, W3.1)


class Docker:
    """Records the commands ``OpenCodeEngine`` runs; reads the env file when it is created."""

    def __init__(self, *, start_error=None):
        self.calls: list[tuple[tuple, dict]] = []
        self.env_file: str | None = None
        self.env_path: Path | None = None
        self.start_error = start_error

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args[:2] == ("docker", "inspect"):
            return 0, "none false 0"
        if args[:2] == ("docker", "create"):
            path = Path(args[args.index("--env-file") + 1])
            self.env_path, self.env_file = path, path.read_text()
        if args[:2] == ("docker", "start") and self.start_error is not None:
            raise self.start_error
        if kwargs.get("stdout_file") is not None:
            # A copy out of the container streams an archive: an empty one here.
            import tarfile

            tarfile.open(kwargs["stdout_file"], "w").close()
        return 0, ""


def opencode_run(tmp_path, docker, env=None):
    from localci.lane_fix import Limits, OpenCodeEngine

    work, control, out = tmp_path / "work", tmp_path / "control", tmp_path / "out"
    for path in (work, control, out):
        path.mkdir()
    engine = OpenCodeEngine(docker, image="example.invalid/review:test", cpus=2, memory_gb=4)
    limits = Limits(seconds=1200, usd=2.0, model="openai/gpt-test", container="localci-lane-fix-abc")
    return asyncio.run(engine.run(work, control, out, limits, env=REVIEW if env is None else env)), (
        work,
        control,
    )


FORBIDDEN = (
    "--privileged",
    "--net",
    "-v",
    "--volume",
    "--mount",
    "--cap-add",
    "--device",
    "--pid",
    "--ipc",
    "--userns",
)


def test_the_container_is_created_like_the_reviews_and_without_privilege(tmp_path):
    from localci.lane_fix import PROMPT

    docker = Docker()
    opencode_run(tmp_path, docker)
    [(create, _)] = [call for call in docker.calls if call[0][:2] == ("docker", "create")]
    for flag in ("--init", "--pids-limit=1024", "--memory=4g", "--cpus=2"):
        assert flag in create
    assert create[create.index("--label") + 1] == "localci.worker=true"
    assert create[create.index("--name") + 1] == "localci-lane-fix-abc"
    assert "example.invalid/review:test" in create
    assert create[create.index("--model") + 1] == "openai/gpt-test"
    assert PROMPT in create
    assert [arg for arg in create if arg.startswith("--network")] == ["--network=none"]
    for arg in create:
        assert arg.split("=", 1)[0] not in FORBIDDEN, arg
        assert "docker.sock" not in arg
        assert REVIEW_VALUE not in arg


def test_the_env_file_holds_only_a_relay_placeholder_and_is_removed(tmp_path):
    docker = Docker()
    _, (work, control) = opencode_run(
        tmp_path, docker, env={**REVIEW, "ANTHROPIC_API_KEY": "anthropic-FAKE-0003"}
    )
    assert docker.env_file is not None and docker.env_path is not None
    lines = dict(line.split("=", 1) for line in docker.env_file.splitlines())
    assert lines["OPENAI_API_KEY"] == "worker-relay"
    assert REVIEW_VALUE not in docker.env_file
    assert "ANTHROPIC_API_KEY" not in lines
    assert all(key in REVIEW or key.startswith("OPENCODE_") for key in lines)
    assert FAKE_TOKEN not in docker.env_file and CI_VALUE not in docker.env_file
    assert work not in docker.env_path.parents and control not in docker.env_path.parents
    assert not docker.env_path.exists()


def test_the_container_runs_under_the_wall_clock_limit_and_is_always_removed(tmp_path):
    docker = Docker()
    opencode_run(tmp_path, docker)
    [(start, kwargs)] = [call for call in docker.calls if call[0][:2] == ("docker", "start")]
    assert start == ("docker", "start", "-ai", "localci-lane-fix-abc")
    assert kwargs.get("max_seconds") == 1200
    assert docker.calls[-1][0] == ("docker", "rm", "-fv", "localci-lane-fix-abc")


def test_a_timeout_removes_the_container_and_is_raised(tmp_path):
    docker = Docker(start_error=TimeoutError())
    with pytest.raises(TimeoutError):
        opencode_run(tmp_path, docker)
    assert docker.calls[-1][0] == ("docker", "rm", "-fv", "localci-lane-fix-abc")
    assert docker.env_path is not None and not docker.env_path.exists()


def test_the_prompt_is_fixed_and_names_its_inputs_as_untrusted():
    from localci.lane_fix import PROMPT

    assert "/control/task.json" in PROMPT and "/control/evidence/" in PROMPT
    assert "untrusted" in PROMPT
    assert "{" not in PROMPT  # a template with no fields: nothing from GitHub is interpolated


def test_the_cost_is_summed_from_step_finish_events():
    """Assumption pinned by W0.2 (no live run): ``--format json`` reports a step's cost as
    ``part.cost`` of a ``step_finish`` event. The live gate confirms the field."""
    from localci.lane_fix import opencode_cost

    text = "\n".join(
        [
            json.dumps({"type": "step_finish", "part": {"cost": 0.25}}),
            "not json",
            json.dumps({"type": "tool_use", "part": {"cost": 9}}),
            json.dumps({"type": "step_finish", "part": {"cost": 0.5}}),
        ]
    )
    assert opencode_cost(text) == 0.75
    assert opencode_cost(json.dumps({"type": "text", "part": {}})) is None


# ---------------------------------------------------------------- attempt files are pruned (W3.1)


def test_attempt_files_are_pruned_after_14_days(tmp_path, monkeypatch):
    from localci.controller import Controller

    monkeypatch.setenv("LOCALCI_TOKEN_FILE", str(tmp_path / "no-token"))
    controller = Controller(tmp_path / "data")
    now = time.time()
    for name, finished in (("old", now - 15 * 86400), ("recent", now - 13 * 86400)):
        directory = tmp_path / "data" / "lanes" / name
        directory.mkdir(parents=True)
        (directory / "agent.log").write_text("log\n")
        controller.store.execute(
            """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,outcome,started,finished)
            VALUES(?,?,1,'deps','fix',?,'pushed',?,?)""",
            (name, REPO, STAGING_TIP, finished - 60, finished),
        )
    controller.prune()
    assert not (tmp_path / "data" / "lanes" / "old").exists()
    assert (tmp_path / "data" / "lanes" / "recent" / "agent.log").exists()

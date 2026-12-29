import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from test_service import pr

from localci.github import GitHub
from localci.policy import (
    SKIP_CI_GLOBAL,
    changed_paths_from_diff,
    ci_workflow_skip_reason,
    paths_force_full_ci,
    take_ci_skip_policy,
)
from localci.reporting import comment_body, reports
from localci.results import aggregate
from localci.runner import Runner
from localci.store import Store


def test_take_ci_skip_policy_ignores_invalid_fragments():
    policy = take_ci_skip_policy(
        {
            "ci": {
                "skipWhenOnly": ["docs/**", 42],
                "workflows": {
                    ".github/workflows/ci.yml": {"paths": ["src/**"]},
                    "not a workflow": {"paths": ["x/**"]},
                    ".github/workflows/docs.yml": {"paths": "bad"},
                },
            }
        }
    )
    assert policy.global_globs == ()
    assert ".github/workflows/ci.yml" in policy.workflows
    assert policy.workflows[".github/workflows/ci.yml"].paths == ("src/**",)


@pytest.mark.parametrize(
    "diff,expected",
    [
        ("docs/a.md\0", ["docs/a.md"]),
        ("\0", []),
        ("bad\ufffd\0", None),
        ("no-nul", None),
    ],
)
def test_changed_paths_from_diff(diff, expected):
    assert changed_paths_from_diff(diff) == expected


@pytest.mark.parametrize(
    "paths,force,expected",
    [
        (["docs/a.md"], False, SKIP_CI_GLOBAL),
        (["docs/a.md", "src/b.py"], False, None),
        (None, False, None),
        (["docs/a.md"], True, None),
        ([".mergecraft/config.yaml"], False, None),
        ([".github/workflows/ci.yml"], False, None),
    ],
)
def test_global_ci_skip(paths, force, expected):
    policy = take_ci_skip_policy({"ci": {"skipWhenOnly": ["docs/**"]}})
    reason = ci_workflow_skip_reason(
        paths,
        policy,
        ".github/workflows/ci.yml",
        force_full=force,
        selected_workflow_paths=frozenset({".github/workflows/ci.yml"}),
    )
    assert reason == expected


def test_per_workflow_paths_rule():
    policy = take_ci_skip_policy(
        {
            "ci": {
                "workflows": {
                    ".github/workflows/ci.yml": {"paths": ["src/**", "tests/**"]},
                    ".github/workflows/docs.yml": {"skipWhenOnly": ["docs/**"]},
                }
            }
        }
    )
    assert (
        ci_workflow_skip_reason(
            ["docs/readme.md"],
            policy,
            ".github/workflows/ci.yml",
            force_full=False,
            selected_workflow_paths=frozenset({".github/workflows/ci.yml", ".github/workflows/docs.yml"}),
        )
        is not None
    )
    docs_reason = ci_workflow_skip_reason(
        ["docs/readme.md"],
        policy,
        ".github/workflows/docs.yml",
        force_full=False,
        selected_workflow_paths=frozenset({".github/workflows/ci.yml", ".github/workflows/docs.yml"}),
    )
    assert docs_reason and "skipWhenOnly" in docs_reason


def test_paths_force_full_ci_selected_workflow():
    assert paths_force_full_ci(["workflows/custom.yml"], frozenset({"workflows/custom.yml"}))


def test_ci_policy_skip_aggregate_message():
    step = {
        "name": "ci.yml",
        "state": "skipped",
        "message": SKIP_CI_GLOBAL,
        "skipped_by_policy": True,
    }
    steps = [{"name": "Checkout", "state": "success"}, step]
    assert aggregate(steps, "success", "All configured checks passed") == (
        "success",
        "Checks that ran passed; ci.yml skipped by policy",
    )


@pytest.mark.parametrize(
    "case,act_runs,ci_state",
    [
        ("docs-only", False, "skipped"),
        ("mixed", True, "success"),
        ("policy-edit", True, "success"),
        ("missing-diff", True, "success"),
    ],
)
async def test_runner_ci_path_skip(tmp_path, case, act_runs, ci_state):
    token = tmp_path / "token"
    token.write_text("fixture-token")
    store = Store(tmp_path / "data/db")

    async def git_command(directory, *args, check=True, output=None):
        command = await asyncio.create_subprocess_exec(
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            *args,
            cwd=directory,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await command.communicate()
        if check:
            assert command.returncode == 0, stderr
        if output:
            output.write_bytes(stdout)
        return command.returncode, stdout.decode(errors="replace")

    origin = tmp_path / "origin"
    origin.mkdir()
    await git_command(origin, "init", "-q")
    (origin / ".mergecraft").mkdir()
    (origin / ".mergecraft/config.yaml").write_text(
        "ci:\n  skipWhenOnly:\n    - docs/**\n  workflows:\n"
        "    .github/workflows/ci.yml:\n      paths:\n        - src/**\n"
        "    .github/workflows/docs.yml:\n      skipWhenOnly:\n        - docs/**\n"
    )
    (origin / ".github/workflows").mkdir(parents=True)
    (origin / ".github/workflows/ci.yml").write_text(
        "on: pull_request\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps: [{run: echo ok}]\n"
    )
    (origin / ".github/workflows/docs.yml").write_text(
        "on: pull_request\njobs:\n  docs:\n    runs-on: ubuntu-latest\n    steps: [{run: echo docs}]\n"
    )
    (origin / "docs").mkdir()
    (origin / "docs/guide.md").write_text("guide\n")
    (origin / "src").mkdir()
    (origin / "src/app.py").write_text("print('hi')\n")
    await git_command(origin, "add", "-A")
    await git_command(origin, "commit", "-qm", "base")
    base = (await git_command(origin, "rev-parse", "HEAD"))[1].strip()
    if case == "docs-only":
        (origin / "docs/guide.md").write_text("updated\n")
    elif case == "mixed":
        (origin / "docs/guide.md").write_text("updated\n")
        (origin / "src/app.py").write_text("print('change')\n")
    elif case == "policy-edit":
        (origin / ".mergecraft/config.yaml").write_text(
            (origin / ".mergecraft/config.yaml").read_text() + "# touch\n"
        )
    else:
        pass
    await git_command(origin, "add", "-A")
    commit_args = ["commit", "-qm", "pr"]
    if case == "missing-diff":
        commit_args.append("--allow-empty")
    await git_command(origin, *commit_args)
    head = (await git_command(origin, "rev-parse", "HEAD"))[1].strip()

    runner = Runner(store, GitHub(token), tmp_path / "data", lambda repo, scope: {})
    act_calls = []

    async def run_command(*args, **kwargs):
        if args[:2] == ("git", "clone"):
            args = (*args[:-2], str(origin), args[-1])
        if args[:2] == ("git", "diff") and "--name-only" in args:
            if case == "missing-diff":
                return 128, ""
        if args[0] == "git":
            return await git_command(kwargs.get("cwd"), *args[1:], check=kwargs.get("check", True))
        if "act" in args:
            act_calls.append(args)
            runner.completed_jobs = 1
            return 0, ""
        return 0, ""

    runner.command = run_command
    runner.cleanup = AsyncMock()
    snapshot = pr()
    snapshot["base"]["sha"] = base
    snapshot["head"]["sha"] = head
    rid = store.enqueue(
        "owner/repo",
        snapshot,
        {
            "review": False,
            "workflows": [".github/workflows/ci.yml", ".github/workflows/docs.yml"],
        },
    )
    await runner.execute(store.claim())
    run = store.rows("SELECT * FROM runs WHERE id=?", (rid,))[0]
    steps = {step["name"]: step for step in json.loads(run["steps"])}
    assert bool(act_calls) == act_runs
    if case == "docs-only":
        assert steps["ci.yml"]["state"] == "skipped" and steps["ci.yml"].get("skipped_by_policy")
        assert steps["docs.yml"]["state"] == "skipped" and steps["docs.yml"].get("skipped_by_policy")
        assert run["state"] == "success"
        assert "skipped by policy" in run["message"]
        ci_report = reports(run, runner.root, store, [])["ci"]
        assert any(c.get("skipped_by_policy") for c in ci_report["checks"])
        body = comment_body(run, "ci", ci_report, "https://private.test")
        assert "checks skipped by policy" in body.lower()
    elif case == "mixed":
        assert steps["ci.yml"]["state"] == "success"
        assert steps["docs.yml"]["state"] == "success"
    else:
        assert steps["ci.yml"]["state"] == "success"


def test_pr_force_full_ci_label():
    from localci.policy import CI_FORCE_FULL_LABEL, pr_force_full_ci

    assert pr_force_full_ci({"labels": [{"name": CI_FORCE_FULL_LABEL}]})
    assert not pr_force_full_ci({"labels": [{"name": "other"}]})


@pytest.mark.parametrize(
    "outcomes,expected",
    [
        ({"a.yml": 0}, {"a.yml": "success", "b.yml": "skipped", "c.yml": "success"}),
        ({"a.yml": 1}, {"a.yml": "failure", "b.yml": "skipped", "c.yml": "skipped"}),
    ],
)
async def test_policy_skip_keeps_the_required_order(tmp_path, outcomes, expected):
    """b.yml is skipped by policy: a.yml still runs first, and still holds back c.yml."""
    token = tmp_path / "token"
    token.write_text("fixture-token")
    store = Store(tmp_path / "data/db")
    runner = Runner(store, GitHub(token), tmp_path / "data", lambda repo, scope: {})
    ran = []

    async def command(*args, **kwargs):
        if args[:2] == ("git", "show"):
            if args[2].endswith(".mergecraft/config.yaml"):
                return 0, "ci:\n  workflows:\n    .github/workflows/b.yml:\n      paths: ['docs/**']\n"
            return 0, "on: pull_request\njobs: {t: {runs-on: ubuntu-latest, steps: [{run: echo ok}]}}\n"
        if args[:2] == ("git", "diff"):
            return 0, "src/app.py\0"
        if "act" in args:
            name = args[args.index("-W") + 1].rpartition("/")[2]
            ran.append(name)
            code = outcomes.get(name, 0)
            runner.completed_jobs = 0 if code else 1
            return code, ""
        return 0, ""

    runner.command = command
    runner.cleanup = AsyncMock()
    paths = [f".github/workflows/{name}.yml" for name in "abc"]
    config = {"review": False, "workflows": paths, "require_previous_workflow_success": True}
    store.enqueue("owner/repo", pr(), config)
    await runner.execute(store.claim())
    steps = {step["name"]: step for step in json.loads(store.rows("SELECT steps FROM runs")[0]["steps"])}
    assert {name: steps[name]["state"] for name in expected} == expected
    assert ran == [name for name in ("a.yml", "c.yml") if expected[name] != "skipped"]


def test_ci_rules_are_not_left_in_the_config_mergecraft_reads():
    config = {"ci": {"skipWhenOnly": ["docs/**"]}, "review": {"approve": True}}
    assert take_ci_skip_policy(config).global_globs == ("docs/**",)
    assert config == {"review": {"approve": True}}

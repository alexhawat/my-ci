"""Per-repository dependency cache layout, wiring, and dashboard APIs."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from localci.app import RepoConfig, create_app
from localci.dependency_cache import (
    cache_tier,
    docker_host_path,
    merge_container_options,
    purge_repo_cache,
    repo_cache_size,
    repo_slug,
    tier_root,
    validate_repo_name,
    wiring_for_run,
)
from localci.github import GitHub
from localci.runner import Runner
from localci.store import Store


def pr(number=1, head_repo="o/r"):
    return {
        "number": number,
        "state": "open",
        "draft": False,
        "head": {"sha": "a" * 40, "ref": "feature", "repo": {"full_name": head_repo}},
        "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": "o/r"}},
        "user": {"login": "dev"},
    }


def repo(name="o/r"):
    return {
        "full_name": name,
        "private": True,
        "html_url": f"https://github.com/{name}",
        "default_branch": "main",
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.discover([repo()])
    with TestClient(
        app, headers={"Tailscale-User-Login": "owner@example.com", "Origin": controller.base_url}
    ) as http:
        yield http, controller


def test_default_off_leaves_wiring_empty(tmp_path):
    assert wiring_for_run(tmp_path, "o/r", pr(), enabled=False) is None
    assert merge_container_options("--init", None) == "--init"


def test_opt_in_creates_isolated_paths_and_mount_wiring(tmp_path):
    wiring = wiring_for_run(tmp_path, "o/r", pr(), enabled=True)
    assert wiring is not None
    assert wiring.tier == "trusted"
    trusted = tier_root(tmp_path, "o/r", "trusted")
    assert (trusted / "uv").is_dir()
    other = wiring_for_run(tmp_path, "other/r", pr(head_repo="other/r"), enabled=True)
    assert other is not None
    assert repo_slug("o/r") != repo_slug("other/r")
    assert "-v" in wiring.worker_volumes
    assert "--cache-server-path" in wiring.act_args
    assert "UV_CACHE_DIR=/localci/cache/uv" in wiring.act_args
    assert "/localci/cache/uv:/localci/cache/uv" in wiring.container_options
    # ``-e`` options would replace act's RUNNER_* variables; act's own store stays private.
    assert "-e " not in wiring.container_options
    assert "actions" not in wiring.container_options
    # Job images run as their own users.
    assert (trusted / "uv").stat().st_mode & 0o777 == 0o777


async def test_volumes_use_the_path_the_docker_host_sees(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    marker = tmp_path / "dockerenv"
    monkeypatch.setattr("localci.dependency_cache._IN_CONTAINER", marker)
    mounts = [
        {"Destination": "/", "Source": "/wrong"},
        {"Destination": str(data), "Source": "/var/lib/docker/volumes/localci-data/_data"},
    ]
    answers = [(0, json.dumps(mounts)), (1, ""), (0, "[]"), (0, "not json")]

    async def command(*args, **kwargs):
        assert args[:2] == ("docker", "inspect")
        return answers.pop(0)

    assert await docker_host_path(command, data) == data  # Not in a container.
    marker.touch()
    host = await docker_host_path(command, data)
    assert host == Path("/var/lib/docker/volumes/localci-data/_data")
    wiring = wiring_for_run(data, "o/r", pr(), enabled=True, host_root=host)
    relative = Path("caches") / repo_slug("o/r") / "trusted/uv"
    assert f"{host / relative}:/localci/cache/uv" in wiring.worker_volumes
    assert (data / relative).is_dir()
    while answers:
        assert await docker_host_path(command, data) is None


def test_fork_pull_requests_use_untrusted_tier(tmp_path):
    wiring = wiring_for_run(tmp_path, "o/r", pr(head_repo="fork/r"), enabled=True)
    assert wiring is not None
    assert wiring.tier == "untrusted"
    assert cache_tier(pr(head_repo="fork/r"), "o/r") == "untrusted"


def test_repo_slug_rejects_path_traversal():
    with pytest.raises(ValueError):
        validate_repo_name("../evil/repo")
    with pytest.raises(ValueError):
        validate_repo_name("o/../r")
    with pytest.raises(ValueError):
        validate_repo_name("bad name/with space")


def test_purge_and_size_stay_within_repo_tree(tmp_path):
    wiring = wiring_for_run(tmp_path, "o/r", pr(), enabled=True)
    assert wiring is not None
    marker = tier_root(tmp_path, "o/r", "trusted") / "pip" / "wheel"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"x" * 100)
    assert repo_cache_size(tmp_path, "o/r") >= 100
    removed = purge_repo_cache(tmp_path, "o/r")
    assert removed >= 100
    assert repo_cache_size(tmp_path, "o/r") == 0
    with pytest.raises(ValueError):
        purge_repo_cache(tmp_path, "../escape")


def test_ambiguous_legacy_names_never_share_mounts_sizes_or_purges(tmp_path):
    first, second = "a/b__c", "a__b/c"
    legacy = tmp_path / "caches/a__b__c/trusted/pip/wheel"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"unknown owner")
    assert repo_cache_size(tmp_path, first) == repo_cache_size(tmp_path, second) == 0
    assert repo_slug(first) != repo_slug(second)
    volumes = []
    for name, payload in [(first, b"one"), (second, b"second")]:
        mounts = set()
        for head in [name, "fork/project"]:
            wiring = wiring_for_run(tmp_path, name, pr(head_repo=head), enabled=True)
            assert wiring is not None
            mounts.update(wiring.worker_volumes[1::2])
            (tier_root(tmp_path, name, wiring.tier) / "pip/wheel").write_bytes(payload)
        volumes.append(mounts)
        assert repo_cache_size(tmp_path, name) == 2 * len(payload)
    assert volumes[0].isdisjoint(volumes[1])
    assert purge_repo_cache(tmp_path, first) == 6
    assert repo_cache_size(tmp_path, first) == 0
    assert repo_cache_size(tmp_path, second) == 12
    assert legacy.read_bytes() == b"unknown owner"


def test_reject_linked_repository_and_mount_paths(tmp_path):
    wiring_for_run(tmp_path, "o/other", pr(head_repo="o/other"), enabled=True)
    other = tier_root(tmp_path, "o/other", "trusted")
    marker = other / "pip/wheel"
    marker.write_bytes(b"keep")
    alias = tmp_path / "caches" / repo_slug("o/r")
    alias.symlink_to(other.parent, target_is_directory=True)
    for operation in (repo_cache_size, purge_repo_cache):
        with pytest.raises(OSError):
            operation(tmp_path, "o/r")
    with pytest.raises(OSError):
        wiring_for_run(tmp_path, "o/r", pr(), enabled=True)
    alias.unlink()
    trusted = alias / "trusted"
    trusted.mkdir(parents=True)
    (trusted / "go").symlink_to(other / "go", target_is_directory=True)
    with pytest.raises(OSError):
        wiring_for_run(tmp_path, "o/r", pr(), enabled=True)
    # Links inside a cache are removed without counting or deleting their targets.
    (trusted / "link").symlink_to(marker)
    assert purge_repo_cache(tmp_path, "o/r") == 0
    assert marker.read_bytes() == b"keep"


def test_dashboard_dependency_cache_api(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"dependency_cache_enabled": True}).status_code == 200
    wiring = wiring_for_run(c.root, "o/r", pr(), enabled=True)
    assert wiring is not None
    status = http.get("/api/repos/o/r/dependency-cache")
    assert status.status_code == 200
    body = status.json()
    assert body["enabled"] is True and body["bytes"] >= 0
    cached = tier_root(c.root, "o/r", "trusted") / "uv" / "wheel"
    cached.write_bytes(b"x")
    assert http.delete("/api/repos/o/r/dependency-cache").status_code == 200
    # Only the worker may remove files that CI jobs wrote, and not under a running job.
    assert cached.exists()
    assert http.get("/api/repos/o/r/dependency-cache").json()["purge_pending"] is True
    rid = c.store.enqueue("o/r", pr(), {})
    c.store.execute("UPDATE runs SET state='running' WHERE id=?", (rid,))
    c.prune()
    assert cached.exists()
    c.store.finish(rid, "success", "done")
    c.prune()
    assert http.get("/api/repos/o/r/dependency-cache").json() == {
        "enabled": True,
        "bytes": 0,
        "purge_pending": False,
    }


def test_repo_config_model_defaults_dependency_cache_off():
    assert RepoConfig().dependency_cache_enabled is False


@pytest.mark.parametrize("enabled,located", [(True, True), (True, False), (False, True)])
async def test_runner_mounts_the_cache_only_when_it_is_on_and_found(tmp_path, monkeypatch, enabled, located):
    token = tmp_path / "token"
    token.write_text("fixture-token")
    data = tmp_path / "data"
    store = Store(data / "db")
    runner = Runner(store, GitHub(token), data, lambda repo, scope: {})
    calls = []

    async def host_path(command, root):
        return Path("/host") if located else None

    async def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("git", "show"):
            if args[2].endswith("config.yaml"):
                return 0, "{}"
            return 0, "on: pull_request\njobs: {t: {runs-on: ubuntu-latest, steps: [{run: echo ok}]}}\n"
        if "act" in args:
            runner.completed_jobs = 1
        return 0, ""

    monkeypatch.setattr("localci.runner.docker_host_path", host_path)
    runner.command = command
    runner.cleanup = AsyncMock()
    config = {"workflows": [".github/workflows/ci.yml"], "dependency_cache_enabled": enabled}
    store.enqueue("o/r", {**pr(), "title": "Test"}, config)
    await runner.execute(store.claim())
    assert store.rows("SELECT state FROM runs") == [{"state": "success"}]
    worker = next(args for args in calls if args[:3] == ("docker", "run", "-d"))
    act = next(args for args in calls if "act" in args)
    options = act[act.index("--container-options") + 1]
    used = enabled and located
    assert (f"/host/caches/{repo_slug('o/r')}/trusted/uv:/localci/cache/uv" in worker) == used
    assert ("UV_CACHE_DIR=/localci/cache/uv" in act) == used
    assert ("/localci/cache/uv" in options) == used

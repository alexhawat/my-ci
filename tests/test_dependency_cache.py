"""Per-repository dependency cache layout, wiring, and dashboard APIs."""

import pytest
from fastapi.testclient import TestClient

from localci.app import RepoConfig, create_app
from localci.dependency_cache import (
    cache_tier,
    merge_container_options,
    purge_repo_cache,
    repo_cache_size,
    repo_slug,
    tier_root,
    validate_repo_name,
    wiring_for_run,
)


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
    assert "UV_CACHE_DIR=/localci/cache/uv" in wiring.container_options
    assert "/localci/cache/uv:/localci/cache/uv" in wiring.container_options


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


def test_dashboard_dependency_cache_api(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"dependency_cache_enabled": True}).status_code == 200
    wiring = wiring_for_run(c.root, "o/r", pr(), enabled=True)
    assert wiring is not None
    status = http.get("/api/repos/o/r/dependency-cache")
    assert status.status_code == 200
    body = status.json()
    assert body["enabled"] is True and body["bytes"] >= 0
    purge = http.delete("/api/repos/o/r/dependency-cache")
    assert purge.status_code == 200
    assert purge.json()["bytes_removed"] >= 0


def test_repo_config_model_defaults_dependency_cache_off():
    assert RepoConfig().dependency_cache_enabled is False

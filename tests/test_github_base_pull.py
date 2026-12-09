"""``GitHub.open_pull_for_head`` (plan 0002, D8), through ``httpx.MockTransport``.

The test asserts the documented query of ``GET pulls`` and the helper's answer; no test
reaches github.com and the token is a fixture value.
"""

import httpx
import pytest

from localci.github import GitHub, GitHubError

BRANCH = "my-ci/reviewers-abcdef12"
PULLS = "https://api.github.com/repos/o/r/pulls"


def transport(monkeypatch, handler):
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(record)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return seen


def github_client(tmp_path):
    github = GitHub(tmp_path / "token")
    github.token = lambda: "fixture-only-token"  # type: ignore[method-assign]
    return github


async def test_open_pull_for_head_sends_the_documented_query(tmp_path, monkeypatch):
    pull = {"number": 7, "html_url": "https://github.com/o/r/pull/7"}
    seen = transport(monkeypatch, lambda request: httpx.Response(200, json=[pull]))
    result = await github_client(tmp_path).open_pull_for_head("o/r", BRANCH)
    assert result == pull
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/repos/o/r/pulls"
    assert request.url.params["state"] == "open"
    assert request.url.params["head"] == f"o:{BRANCH}"


async def test_open_pull_for_head_is_none_for_an_empty_list(tmp_path, monkeypatch):
    transport(monkeypatch, lambda request: httpx.Response(200, json=[]))
    assert await github_client(tmp_path).open_pull_for_head("o/r", BRANCH) is None


async def test_open_pull_for_head_raises_githubs_error_unchanged(tmp_path, monkeypatch):
    transport(monkeypatch, lambda request: httpx.Response(403))
    with pytest.raises(GitHubError) as caught:
        await github_client(tmp_path).open_pull_for_head("o/r", BRANCH)
    assert caught.value.status == 403
    assert caught.value.method == "GET"
    assert caught.value.path == "repos/o/r/pulls"

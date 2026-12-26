"""GitHub recovery through the real transport with synthetic HTTP responses."""

from unittest.mock import AsyncMock

import httpx
import pytest

from localci.auto_merge import AutoMerger
from localci.github import GitHub, GitHubError
from localci.lane_engine import refused
from localci.lane_promote import permanent
from tests import test_auto_merge as direct


@pytest.fixture
def feed(monkeypatch, tmp_path):
    token = tmp_path / "token"
    token.write_text("fixture-only-token")
    responses, requests, clients = [], [], []
    real = httpx.AsyncClient

    def send(request):
        requests.append(request)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def client(**kwargs):
        clients.append(real(transport=httpx.MockTransport(send), **kwargs))
        return clients[-1]

    monkeypatch.setattr(httpx, "AsyncClient", client)
    sleep = AsyncMock()
    monkeypatch.setattr("localci.github.asyncio.sleep", sleep)
    return GitHub(token), responses, requests, clients, sleep


@pytest.mark.parametrize("status", [403, 404])
async def test_permission_failure_is_final(feed, status):
    github, responses, requests, clients, sleep = feed
    responses.append(httpx.Response(status, json={"message": "Forbidden"}))
    with pytest.raises(GitHubError) as caught:
        await github.pull("o/r", 1)
    assert refused(caught.value) and permanent(caught.value)
    assert len(requests) == 1 and clients[0].is_closed
    sleep.assert_not_awaited()


def secondary():
    return httpx.Response(403, json={"message": "You have exceeded a secondary rate limit."})


async def test_secondary_then_success(feed):
    github, responses, requests, clients, sleep = feed
    responses.extend([secondary(), httpx.Response(200, json={"number": 1})])
    assert await github.pull("o/r", 1) == {"number": 1}
    assert len(requests) == 2 and len(clients) == 1 and clients[0].is_closed
    sleep.assert_awaited_once()


async def test_retry_after_is_a_floor_and_retries_are_bounded(feed):
    github, responses, requests, clients, sleep = feed
    responses.extend([httpx.Response(429, headers={"Retry-After": "3"}) for _ in range(3)])
    with pytest.raises(GitHubError) as caught:
        await github.pull("o/r", 1)
    assert caught.value.retry_after == 3 and not permanent(caught.value)
    assert len(requests) == 3 and clients[0].is_closed
    assert sleep.await_count == 2 and all(call.args[0] >= 3 for call in sleep.await_args_list)


@pytest.mark.parametrize("path", ["pulls/1", "merges", "pulls"])
async def test_secondary_write_is_deferred_to_fresh_pass(feed, path):
    github, responses, requests, _, _ = feed
    responses.append(secondary())
    with pytest.raises(GitHubError) as caught:
        await github.request("POST", f"repos/o/r/{path}")
    assert not refused(caught.value) and not permanent(caught.value)
    assert len(requests) == 1


async def test_conditional_cache_and_pool(feed):
    github, responses, requests, clients, _ = feed
    fresh = httpx.Response(200, json={"number": 1}, headers={"ETag": '"v1"'})
    responses.extend([fresh, httpx.Response(304), fresh, fresh])
    async with github.session():
        first = await github.pull("o/r", 1)
        first.clear()
        assert await github.pull("o/r", 1) == {"number": 1}
        await github.pull("o/r", 2)
        await github.request("GET", "repos/o/r/pulls/1", credential="fixture-only-other")
        assert len(clients) == 1 and not clients[0].is_closed
    assert clients[0].is_closed
    assert [r.headers.get("if-none-match") for r in requests] == [None, '"v1"', None, None]


async def test_merge_cooldown_is_scoped_to_head(feed):
    github, responses, requests, _, _ = feed
    responses.extend([httpx.Response(405)] + [httpx.Response(200, json={}) for _ in range(3)])
    for _ in range(2):
        with pytest.raises(GitHubError):
            await github.merge("o/r", 1, "a" * 40, "merge")
    await github.merge("o/r", 2, "a" * 40, "merge")
    await github.merge("o/s", 1, "a" * 40, "merge")
    await github.merge("o/r", 1, "b" * 40, "merge")
    assert len(requests) == 4


async def test_lost_merge_reply_is_read_back_once(feed, tmp_path):
    github, responses, requests, _, _ = feed
    store = direct.make_store(tmp_path)
    fake = direct.FakeGitHub([direct.node(1)])
    fake.merge = github.merge
    responses.append(httpx.ReadTimeout("lost"))
    await AutoMerger(store, fake).run_once()
    assert direct.result(store)["decisions"][0]["merged"]
    assert [r.method for r in requests] == ["PUT"]


@pytest.mark.parametrize("total", [200, 201])
async def test_complete_snapshot(feed, total):
    github, _, _, _, _ = feed
    pages = []
    for start in range(0, total, 50):
        info = {"hasNextPage": start + 50 < total, "endCursor": str(start + 50)}
        nodes = [{"number": i + 1} for i in range(start, min(total, start + 50))]
        pages.append({"repository": {"pullRequests": {"nodes": nodes, "pageInfo": info}}})
    github.graphql = AsyncMock(side_effect=pages)
    assert len((await github.pull_request_checks("o/r"))["prs"]) == total
    if total > 200:
        github.graphql = AsyncMock(side_effect=pages)
        with pytest.raises(RuntimeError, match="partial"):
            await github.pull_request_checks("o/r", max_pages=4)


async def test_long_reset_blocks_same_identity_without_sleeping(feed):
    github, responses, requests, _, sleep = feed
    responses.extend([httpx.Response(403, headers={"Retry-After": "600"}), httpx.Response(200, json={})])
    with pytest.raises(GitHubError) as caught:
        await github.pull("o/r", 1)
    assert caught.value.retry_after == 600
    with pytest.raises(GitHubError) as deferred:
        await github.pull("o/r", 2)
    assert deferred.value.status == 429
    await github.request("GET", "repos/o/r/pulls/2", credential="fixture-only-other")
    assert len(requests) == 2
    sleep.assert_not_awaited()


async def test_incomplete_cursor_blocks_snapshot(feed):
    github, _, _, _, _ = feed
    page = {"nodes": [], "pageInfo": {"hasNextPage": True}}
    github.graphql = AsyncMock(return_value={"repository": {"pullRequests": page}})
    with pytest.raises(RuntimeError, match="partial"):
        await github.pull_request_checks("o/r")


async def test_sleeping_read_defers_concurrent_write(feed):
    github, responses, requests, _, sleep = feed

    async def concurrent_write(delay):
        with pytest.raises(GitHubError) as caught:
            await github.merge("o/r", 1, "a" * 40, "merge")
        assert caught.value.status == 429

    sleep.side_effect = concurrent_write
    responses.extend([secondary(), httpx.Response(200, json={})])
    await github.pull("o/r", 1)
    assert [r.method for r in requests] == ["GET", "GET"]


async def test_cache_distinguishes_query_parameters(feed):
    github, responses, requests, _, _ = feed
    responses.extend([httpx.Response(200, json=[], headers={"ETag": '"v1"'}), httpx.Response(200, json=[])])
    for page in [1, 2]:
        await github.request("GET", "repos/o/r/pulls", params={"page": page})
    assert "if-none-match" not in requests[-1].headers


async def test_retryable_405_with_retry_after_keeps_reason_and_wait(feed):
    github, responses, requests, _, _ = feed
    message = "Base branch was modified. Review and try the merge again."
    responses.append(httpx.Response(405, json={"message": message}, headers={"Retry-After": "600"}))
    for _ in range(2):
        with pytest.raises(GitHubError) as caught:
            await github.merge("o/r", 1, "a" * 40, "merge")
        assert caught.value.retryable and 590 < caught.value.retry_after <= 600
    assert len(requests) == 1


@pytest.mark.parametrize(
    "resource",
    [
        "https://other.invalid/info",
        "//other.invalid/info",
        "repos/o/r/../other",
        "repos/o/r/%2e%2e/other",
        "repos/o/r#fragment",
    ],
)
async def test_transport_rejects_non_api_resources_before_sending(feed, resource):
    github, _, requests, _, _ = feed
    with pytest.raises(ValueError, match="Invalid GitHub API"):
        await github.request("GET", resource)
    assert not requests


async def test_transport_never_follows_redirects(feed):
    github, responses, requests, _, _ = feed
    responses.append(httpx.Response(302, headers={"Location": "https://other.invalid/"}))
    with pytest.raises(GitHubError, match="302"):
        await github.request("GET", "repos/o/r")
    assert [str(r.url) for r in requests] == ["https://api.github.com/repos/o/r"]


@pytest.mark.parametrize("wait", [False, True])
async def test_manual_retry_obeys_only_server_wait(feed, wait):
    github, responses, requests, _, _ = feed
    responses.extend(
        [
            httpx.Response(405, headers={"Retry-After": "60"} if wait else {}),
            httpx.Response(200, json={"merged": True}),
        ]
    )
    args = ("o/r", 1, "a" * 40, "squash")
    with pytest.raises(GitHubError):
        await github.merge(*args)
    if wait:
        with pytest.raises(GitHubError):
            await github.merge(*args, interactive=True)
        assert len(requests) == 1
    else:
        assert (await github.merge(*args, interactive=True))["merged"]
        assert len(requests) == 2

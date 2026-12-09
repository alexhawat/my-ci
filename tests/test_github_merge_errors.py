"""GitHub's own wording decides only whether a refused merge may be tried again; the
error never carries the server's text."""

import httpx
import pytest

from localci.github import GitHub, GitHubError


def answering(monkeypatch, status, body):
    real = httpx.AsyncClient

    def client(**kwargs):
        return real(
            transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body)), **kwargs
        )

    monkeypatch.setattr(httpx, "AsyncClient", client)


@pytest.mark.parametrize(
    ("message", "retryable"),
    [
        ("Base branch was modified. Review and try the merge again.", True),
        ("At least 1 approving review is required by reviewers with write access.", False),
        (None, False),
    ],
)
async def test_a_405_merge_is_retryable_only_when_github_says_to_try_again(
    tmp_path, monkeypatch, message, retryable
):
    token = tmp_path / "token"
    token.write_text("fixture-only-token")
    answering(monkeypatch, 405, {"message": message} if message else {})
    with pytest.raises(GitHubError) as caught:
        await GitHub(token).merge("o/r", 1, "a" * 40, "merge")
    assert caught.value.status == 405
    assert caught.value.retryable is retryable
    assert str(caught.value) == "GitHub returned HTTP 405 for PUT repos/o/r/pulls/1/merge"


@pytest.mark.parametrize(
    ("status", "message", "behind"),
    [
        (405, "Head branch is not up to date with the base branch", True),
        (405, "Pull request is not mergeable: the head branch is not up to date with the base branch.", True),
        (422, "HEAD BRANCH IS NOT UP TO DATE WITH THE BASE BRANCH", True),
        (405, "At least 1 approving review is required by reviewers with write access.", False),
        (405, "Base branch was modified. Review and try the merge again.", False),
        (409, "Head branch is not up to date with the base branch", False),
        (405, None, False),
    ],
)
async def test_a_refused_merge_is_read_as_behind_only_when_github_says_so(
    tmp_path, monkeypatch, status, message, behind
):
    token = tmp_path / "token"
    token.write_text("fixture-only-token")
    answering(monkeypatch, status, {"message": message} if message else {})
    with pytest.raises(GitHubError) as caught:
        await GitHub(token).merge("o/r", 1, "a" * 40, "merge")
    assert caught.value.behind is behind
    assert str(caught.value) == f"GitHub returned HTTP {status} for PUT repos/o/r/pulls/1/merge"

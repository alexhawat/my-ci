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

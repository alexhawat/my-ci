"""Pushing an accepted fix through the Git Data API (spec §9.4; plan 0004 D2, D3, W1.2).

``push_changes(github, repo, number, patch, *, head, staging, message) -> str`` re-reads the
pull request, then creates blobs, one tree on the head's tree, one commit whose only parent
is ``head``, and moves the pull request's own head branch with a non-forced ref update; it
reads the branch back and returns the new commit. Any change to the pull request before
the push, or GitHub's 422 on the ref update, raises ``HeadMoved`` with the reason, and
nothing is rewritten. The request lists below are exact and ordered.
"""

import base64
import inspect
from unittest.mock import AsyncMock

import pytest

from localci.github import GitHub, GitHubError
from tests.lane_fakes import (
    REPO,
    STAGING,
    FixGitHub,
    blob_sha,
    check,
    deps_lane,
    head,
    staged,
    tree_of_commit,
)
from tests.lane_fix_support import EXECUTABLE, FILES

BRANCH = "dependabot/pip/thing-1"
MESSAGE = "fix(deps): Fix lint\n\nMy-CI-Lane-Attempt: 0123456789abcdef0123456789abcdef"
NEW = b"import os\n\nVALUE = 2\n"


def fix_lane():
    from localci.lanes import repo_lanes

    [lane] = repo_lanes({"lanes": [deps_lane(fix={"enabled": True})]})
    return lane


def tree():
    return {
        path: ("100755" if path in EXECUTABLE else "100644", blob_sha(data)) for path, data in FILES.items()
    }


def accepted(*changes):
    from localci.lane_fix import accept

    return accept(list(changes), fix_lane(), tree())


def write(path, data=NEW, mode="100644"):
    from localci.lane_fix import Change

    return Change(path=path, action="write", mode=mode, data=data)


def delete(path, mode="100644"):
    from localci.lane_fix import Change

    return Change(path=path, action="delete", mode=mode, data=b"")


def red(number=1, **fields):
    return staged(number, checks=[check(), check("lint", "FAILURE")], **fields)


async def push(github, patch, *, number=1, sha=None):
    from localci.lane_fix import push_changes

    return await push_changes(
        github, REPO, number, patch, head=sha or head(number), staging=STAGING, message=MESSAGE
    )


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


# ---------------------------------------------------------------- the done-when sequence


async def test_one_written_file_is_pushed_as_one_commit_on_the_head():
    github = FixGitHub([red()])
    commit = await push(github, accepted(write("src/app.py")))
    [new_tree] = github.made_trees
    tree_body = {
        "base_tree": tree_of_commit(head(1)),
        "tree": [{"path": "src/app.py", "mode": "100644", "type": "blob", "sha": blob_sha(NEW)}],
    }
    commit_body = {"message": MESSAGE, "tree": new_tree, "parents": [head(1)]}
    assert github.requests == [
        ("GET", "repos/o/r/pulls/1", None),
        ("GET", f"repos/o/r/git/commits/{head(1)}", None),
        ("POST", "repos/o/r/git/blobs", {"content": b64(NEW), "encoding": "base64"}),
        ("POST", "repos/o/r/git/trees", tree_body),
        ("POST", "repos/o/r/git/commits", commit_body),
        ("PATCH", f"repos/o/r/git/refs/heads/{BRANCH}", {"sha": commit, "force": False}),
        ("GET", f"repos/o/r/git/ref/heads/{BRANCH}", None),
    ]
    assert github.made_commits[commit]["parents"] == [head(1)]
    assert github.branches[REPO][BRANCH] == commit
    assert github.pr(REPO, 1)["headRefOid"] == commit


async def test_a_deletion_uses_sha_null_and_needs_no_blob():
    github = FixGitHub([red()])
    await push(github, accepted(write("src/app.py"), delete("README.md")))
    blobs = [r for r in github.requests if r[1].endswith("/git/blobs")]
    assert blobs == [("POST", "repos/o/r/git/blobs", {"content": b64(NEW), "encoding": "base64"})]
    [tree_request] = [r for r in github.requests if r[1].endswith("/git/trees")]
    assert tree_request[2]["tree"] == [
        {"path": "src/app.py", "mode": "100644", "type": "blob", "sha": blob_sha(NEW)},
        {"path": "README.md", "mode": "100644", "type": "blob", "sha": None},
    ]


async def test_a_new_executable_file_keeps_its_mode():
    github = FixGitHub([red()])
    await push(github, accepted(write("tools/build.sh", b"#!/bin/sh\n", mode="100755")))
    [tree_request] = [r for r in github.requests if r[1].endswith("/git/trees")]
    assert tree_request[2]["tree"] == [
        {"path": "tools/build.sh", "mode": "100755", "type": "blob", "sha": blob_sha(b"#!/bin/sh\n")}
    ]


async def test_binary_safe_content_goes_as_base64():
    github = FixGitHub([red()])
    data = "naïve – ünïcode\n".encode()
    await push(github, accepted(write("src/app.py", data)))
    assert github.blobs[blob_sha(data)] == data


# ---------------------------------------------------------------- nothing but an accepted patch


async def test_push_changes_refuses_anything_the_guard_did_not_accept():
    from localci.lane_fix import push_changes

    github = FixGitHub([red()])
    with pytest.raises(TypeError) as caught:
        await push_changes(
            github,
            REPO,
            1,
            [write(".github/workflows/x.yml")],
            head=head(1),
            staging=STAGING,
            message=MESSAGE,
        )  # type: ignore[arg-type]
    assert str(caught.value) == "push_changes takes a patch lane_fix.accept returned"
    assert github.requests == []


# ---------------------------------------------------------------- the head moved


async def head_moved(github, patch, **kwargs):
    from localci.lane_fix import HeadMoved

    with pytest.raises(HeadMoved) as caught:
        await push(github, patch, **kwargs)
    return str(caught.value)


async def test_a_head_changed_between_guard_and_push_creates_no_blob():
    github = FixGitHub([red()])
    github.pr(REPO, 1)["headRefOid"] = "c" * 40
    assert await head_moved(github, accepted(write("src/app.py"))) == (
        "its head moved before the push; nothing was pushed"
    )
    assert github.requests == [("GET", "repos/o/r/pulls/1", None)]


async def test_a_pr_closed_meanwhile_is_head_moved():
    github = FixGitHub([red()])
    github.close(1)
    assert await head_moved(github, accepted(write("src/app.py"))) == (
        "it was closed before the push; nothing was pushed"
    )
    assert github.writes() == []


async def test_a_pr_retargeted_meanwhile_is_head_moved():
    github = FixGitHub([red()])
    github.pr(REPO, 1)["baseRefName"] = "main"
    assert await head_moved(github, accepted(write("src/app.py"))) == (
        "its base changed to main before the push; nothing was pushed"
    )
    assert github.writes() == []


async def test_a_pr_made_a_draft_meanwhile_is_head_moved():
    github = FixGitHub([red()])
    github.pr(REPO, 1)["isDraft"] = True
    assert await head_moved(github, accepted(write("src/app.py"))) == (
        "it became a draft before the push; nothing was pushed"
    )
    assert github.writes() == []


async def test_a_head_in_another_repository_is_never_pushed_to():
    github = FixGitHub([red()])
    github.forks.add(1)
    assert await head_moved(github, accepted(write("src/app.py"))) == (
        "its head branch is in another repository; nothing was pushed"
    )
    assert github.writes() == []


async def test_422_on_the_ref_update_is_head_moved_and_the_commit_stays_unreferenced():
    github = FixGitHub([red()])
    github.ref_errors.append(GitHubError(422, "PATCH", f"repos/o/r/git/refs/heads/{BRANCH}"))
    message = await head_moved(github, accepted(write("src/app.py")))
    assert message == (
        f"GitHub refused to move {BRANCH} as not a fast forward (HTTP 422); nothing was overwritten"
    )
    writes = github.writes()
    assert [(method, path) for method, path, _ in writes] == [
        ("POST", "repos/o/r/git/blobs"),
        ("POST", "repos/o/r/git/trees"),
        ("POST", "repos/o/r/git/commits"),
        ("PATCH", f"repos/o/r/git/refs/heads/{BRANCH}"),
    ]
    [orphan] = github.made_commits
    assert orphan not in github.branches[REPO].values()
    assert github.pr(REPO, 1)["headRefOid"] == head(1)


async def test_a_push_racing_the_ref_update_is_refused_by_github_as_not_a_fast_forward():
    """The branch moves after the re-read: the fake answers 422 as GitHub does."""
    github = FixGitHub([red()])
    original = github.request

    async def racing(method, path, **kwargs):
        if method == "POST" and path.endswith("/git/commits"):
            github.branches[REPO][BRANCH] = "c" * 40
        return await original(method, path, **kwargs)

    github.request = racing  # type: ignore[method-assign]
    message = await head_moved(github, accepted(write("src/app.py")))
    assert message.endswith("(HTTP 422); nothing was overwritten")
    assert github.branches[REPO][BRANCH] == "c" * 40


async def test_other_github_errors_pass_through_unchanged():
    github = FixGitHub([red()])
    error = GitHubError(500, "POST", "repos/o/r/git/blobs")
    github.blob_errors.append(error)
    from localci.lane_fix import push_changes

    with pytest.raises(GitHubError) as caught:
        await push_changes(
            github, REPO, 1, accepted(write("src/app.py")), head=head(1), staging=STAGING, message=MESSAGE
        )
    assert caught.value is error
    assert [r[1] for r in github.writes()] == ["repos/o/r/git/blobs"]


async def test_the_ref_update_never_forces(tmp_path):
    """The fake fails the test on any body but ``{"sha", "force": False}``; the method has no
    way to ask for force."""
    assert "force" not in inspect.signature(GitHub.update_ref).parameters
    github = FixGitHub([red()])
    await push(github, accepted(write("src/app.py")))
    patches = [r for r in github.requests if r[0] == "PATCH"]
    assert [body["force"] for _, _, body in patches] == [False]


# ---------------------------------------------------------------- commit message


@pytest.mark.parametrize(
    ("summary", "message"),
    [
        ("Fix lint", "fix(deps): Fix lint\n\nMy-CI-Lane-Attempt: abc123"),
        (
            "Fix lint\n\nThe import was unused.\n",
            "fix(deps): Fix lint\n\nThe import was unused.\n\nMy-CI-Lane-Attempt: abc123",
        ),
        ("", "fix(deps): repair the failing checks\n\nMy-CI-Lane-Attempt: abc123"),
        (
            "\n\n  Remove the import  \nmore words",
            "fix(deps): Remove the import\n\nmore words\n\nMy-CI-Lane-Attempt: abc123",
        ),
        ("x" * 100, "fix(deps): " + "x" * 72 + "\n\nMy-CI-Lane-Attempt: abc123"),
    ],
    ids=["title", "title-and-body", "empty", "leading-blank-lines", "long-title"],
)
def test_the_commit_message_names_the_lane_and_carries_the_attempt_trailer(summary, message):
    from localci.lane_fix import commit_message

    assert commit_message("deps", summary, "abc123") == message


# ---------------------------------------------------------------- the GitHub methods


def recording(tmp_path, answer):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value=answer)  # type: ignore[method-assign]
    return github


async def test_create_blob_sends_base64(tmp_path):
    github = recording(tmp_path, {"sha": "1" * 40, "url": "u"})
    assert await github.create_blob(REPO, b"\x00\xffdata") == "1" * 40
    github.request.assert_awaited_once_with(
        "POST", "repos/o/r/git/blobs", json={"content": b64(b"\x00\xffdata"), "encoding": "base64"}
    )


async def test_create_tree_starts_from_the_base_tree(tmp_path):
    github = recording(tmp_path, {"sha": "2" * 40})
    entries = [{"path": "a", "mode": "100644", "type": "blob", "sha": None}]
    assert await github.create_tree(REPO, "t" * 40, entries) == "2" * 40
    github.request.assert_awaited_once_with(
        "POST", "repos/o/r/git/trees", json={"base_tree": "t" * 40, "tree": entries}
    )


async def test_create_commit_names_its_parents(tmp_path):
    github = recording(tmp_path, {"sha": "3" * 40})
    assert await github.create_commit(REPO, "msg", "2" * 40, [head(1)]) == "3" * 40
    github.request.assert_awaited_once_with(
        "POST", "repos/o/r/git/commits", json={"message": "msg", "tree": "2" * 40, "parents": [head(1)]}
    )


async def test_update_ref_is_never_forced(tmp_path):
    github = recording(tmp_path, {"ref": f"refs/heads/{BRANCH}", "object": {"sha": "3" * 40}})
    await github.update_ref(REPO, BRANCH, "3" * 40)
    github.request.assert_awaited_once_with(
        "PATCH", f"repos/o/r/git/refs/heads/{BRANCH}", json={"sha": "3" * 40, "force": False}
    )


async def test_tree_of_reads_the_commits_tree(tmp_path):
    github = recording(tmp_path, {"sha": head(1), "tree": {"sha": "4" * 40}, "parents": []})
    assert await github.tree_of(REPO, head(1)) == "4" * 40
    github.request.assert_awaited_once_with("GET", f"repos/o/r/git/commits/{head(1)}")


async def test_tree_of_refuses_an_answer_without_a_tree(tmp_path):
    github = recording(tmp_path, {"sha": head(1)})
    with pytest.raises(RuntimeError) as caught:
        await github.tree_of(REPO, head(1))
    assert str(caught.value) == f"GitHub returned no tree for commit {head(1)[:7]} of {REPO}"


async def test_open_pull_posts_exactly_title_head_base_and_body(tmp_path):
    """The same shape as the promotion plan's ``open_pull``."""
    answer = {"number": 100, "head": {"ref": "lane-fix/deps-01234567"}, "base": {"ref": STAGING}}
    github = recording(tmp_path, answer)
    result = await github.open_pull(REPO, head="lane-fix/deps-01234567", base=STAGING, title="t", body="b")
    assert result == answer
    github.request.assert_awaited_once_with(
        "POST",
        "repos/o/r/pulls",
        json={"title": "t", "head": "lane-fix/deps-01234567", "base": STAGING, "body": "b"},
    )


async def test_the_git_data_calls_pass_githubs_errors_through(tmp_path):
    github = GitHub(tmp_path / "token")
    error = GitHubError(422, "PATCH", f"repos/o/r/git/refs/heads/{BRANCH}")
    github.request = AsyncMock(side_effect=error)  # type: ignore[method-assign]
    with pytest.raises(GitHubError) as caught:
        await github.update_ref(REPO, BRANCH, "3" * 40)
    assert caught.value is error
    assert str(caught.value) == f"GitHub returned HTTP 422 for PATCH repos/o/r/git/refs/heads/{BRANCH}"

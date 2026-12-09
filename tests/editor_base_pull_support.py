"""Fixtures for the base-config pull request (plan 0002).

``BasePullGitHub`` extends the lane fixer's recording fake with the two calls the route
needs that it lacks: the current file read at a ref and the head-filtered open pull
request lookup. Every call goes through ``request`` and is recorded in ``requests`` as
``(method, path, body)``, so the done-when order is asserted directly.

Everything is synthetic: ``o/r``, ``c``*40 and the ``BASE_TEXT`` installation of
``tests/editor_support.py``. No test reads a token file or reaches the network.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
from editor_support import BASE_TEXT, TIP, editor_harness

from localci.github import GitHubError
from tests.lane_fakes import FixGitHub

REPO = "o/r"
DEFAULT_BRANCH = "main"
BASE_PATH = ".mergecraft/config.yaml"

# A changed base text: one value differs, so the diff is small and deterministic.
CHANGED_TEXT = BASE_TEXT.replace("tokenBudget: 2000000", "tokenBudget: 3000000")
SUMMARY = ["Raise the review token budget", "Keep the verifier"]


def body(**overrides):
    """A valid real request; pass ``dryRun=True`` or any override."""
    return {
        "baseCommit": TIP,
        "configText": CHANGED_TEXT,
        "summary": SUMMARY,
        "dryRun": False,
        **overrides,
    }


class BasePullGitHub(FixGitHub):
    """``FixGitHub`` plus the file read and the open-pull lookup of this plan.

    ``failures`` is a list of ``(method, path fragment, status|"connect")``; the matching
    call is recorded, then refused. ``ref_conflict`` makes ``POST git/refs`` answer 422 as
    GitHub does for an existing ref: ``"same"`` leaves the ref at the new commit (reuse),
    ``"other"`` leaves it at another commit (pass the 422 through).
    """

    def __init__(self, *, tip=TIP, current=BASE_TEXT, unreadable_current=False, **kwargs):
        kwargs.setdefault("branches", {DEFAULT_BRANCH: tip})
        super().__init__([], **kwargs)
        self.tip = tip
        self.current = current
        self.unreadable_current = unreadable_current
        self.failures: list[tuple[str, str, int | str]] = []
        self.ref_conflict: str | None = None
        self.pull_for_head: dict | None = None
        self.pull_queries: list[dict] = []
        self.content_reads: list[str] = []

    async def request(self, method, path, *, credential=None, **kwargs):
        for failure in list(self.failures):
            failing_method, fragment, status = failure
            if method == failing_method and fragment in path:
                self.failures.remove(failure)
                self.requests.append((method, path, kwargs.get("json")))
                if status == "connect":
                    raise httpx.ConnectError("fixture connection failure")
                assert isinstance(status, int)
                raise GitHubError(status, method, path)
        params = kwargs.get("params") or {}
        rest = "/".join(path.split("/")[3:])
        if method == "GET" and rest == f"contents/{BASE_PATH}":
            self.requests.append((method, path, None))
            self.content_reads.append(params.get("ref", ""))
            if self.current is None:
                raise GitHubError(404, method, path)
            data = b"\xff\xfe" if self.unreadable_current else self.current.encode()
            return {"content": base64.b64encode(data).decode(), "encoding": "base64"}
        if method == "GET" and rest == "pulls":
            self.requests.append((method, path, None))
            self.pull_queries.append(dict(params))
            return [self.pull_for_head] if self.pull_for_head is not None else []
        if method == "POST" and rest == "git/refs" and self.ref_conflict:
            branch = kwargs["json"]["ref"].removeprefix("refs/heads/")
            self.branches[REPO][branch] = kwargs["json"]["sha"] if self.ref_conflict == "same" else "e" * 40
        return await super().request(method, path, credential=credential, **kwargs)

    def methods_and_paths(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _body in self.requests]


@contextmanager
def base_pull_harness(tmp_path, monkeypatch, *, mergecraft: bool = True, **fake_kwargs):
    """The editor harness with ``controller.github`` replaced by ``BasePullGitHub``."""
    with editor_harness(tmp_path, monkeypatch, mergecraft=mergecraft) as harness:
        github = BasePullGitHub(**fake_kwargs)
        harness.controller.github = github
        yield SimpleNamespace(
            http=harness.http,
            controller=harness.controller,
            github=github,
            base_url=harness.base_url,
        )

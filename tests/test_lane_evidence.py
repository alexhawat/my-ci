"""Evidence for a fix: bounded, redacted job-log tails, the diff and earlier attempts
(spec §8.3; plan 0003 D6, W1.3), and the two bounded GitHub reads it is built from (W3.1).

:func:`localci.lane_diagnose.failure_evidence` is tested against a small fake whose
``job_log_tail`` and ``pull_diff`` return whole texts, so every cap is the function's own.
The real ``GitHub.job_log_tail`` and ``GitHub.pull_diff`` are tested over an
``httpx.MockTransport``: nothing reaches the network, and the token is a test value.
"""

import asyncio
import base64
import json
import urllib.parse

import httpx
import pytest

from localci.github import GitHub, GitHubError
from tests.lane_fakes import REPO, head, staged

SECRET = "s3cr3t/Value+42=xyz&k"
TOKEN_LIKE = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
LOG_CUT = "[earlier output cut]\n"
DIFF_CUT = "\n[diff cut at 200000 bytes]"
GONE = "log no longer available"


class EvidenceGitHub:
    """The two fetchers ``failure_evidence`` uses, answering whole texts."""

    def __init__(self, logs=None, diff=""):
        self.logs: dict[int, object] = logs or {}
        self.diff = diff
        self.log_reads: list[tuple[str, int]] = []
        self.diff_reads: list[tuple[str, int]] = []

    async def job_log_tail(self, repo, job_id, **kwargs):
        self.log_reads.append((repo, job_id))
        value = self.logs.get(job_id)
        if isinstance(value, Exception):
            raise value
        return value

    async def pull_diff(self, repo, number, **kwargs):
        self.diff_reads.append((repo, number))
        return self.diff


def failing_check(name, job_id, outcome="FAILURE", run_id=77):
    return {"name": name, "type": "check", "outcome": outcome, "job_id": job_id, "run_id": run_id}


def lines(count, *, width=0, prefix="line"):
    return "".join(f"{prefix} {i}".ljust(width) + "\n" for i in range(count))


def evidence(github, checks, *, secrets=(), attempts=(), pr=None):
    from localci.lane_diagnose import failure_evidence

    return asyncio.run(
        failure_evidence(
            github,
            REPO,
            pr or staged(1),
            list(checks),
            secrets=list(secrets),
            attempts=list(attempts),
        )
    )


def content(log: str) -> str:
    return log.removeprefix(LOG_CUT)


# ---------------------------------------------------------------- shape


def test_the_evidence_lists_each_failing_job_the_diff_and_earlier_attempts():
    github = EvidenceGitHub(logs={501: "step 1\nboom\n"}, diff="diff --git a/x b/x\n")
    attempts = [
        {
            "kind": "rerun",
            "outcome": "rerun-requested",
            "summary": "re-running failed jobs (workflow run 77)",
            "head_before": head(1),
        },
        {
            "kind": "update",
            "outcome": "head-moved",
            "summary": "GitHub refused to update the branch (HTTP 422)",
            "head_before": head(1),
        },
    ]
    result = evidence(github, [failing_check("e2e", 501, "TIMED_OUT")], attempts=attempts)
    assert result == {
        "checks": [{"name": "e2e", "conclusion": "TIMED_OUT", "job_id": 501, "log": "step 1\nboom"}],
        "diff": "diff --git a/x b/x\n",
        "attempts": [
            {
                "kind": "rerun",
                "outcome": "rerun-requested",
                "summary": "re-running failed jobs (workflow run 77)",
            },
            {
                "kind": "update",
                "outcome": "head-moved",
                "summary": "GitHub refused to update the branch (HTTP 422)",
            },
        ],
    }
    assert github.log_reads == [(REPO, 501)] and github.diff_reads == [(REPO, 1)]
    json.dumps(result)  # Stored and handed over as JSON.


# ---------------------------------------------------------------- bounds


def test_each_job_keeps_the_last_200_lines():
    github = EvidenceGitHub(logs={501: lines(500)})
    [check] = evidence(github, [failing_check("e2e", 501)])["checks"]
    assert check["log"] == "\n".join(f"line {i}" for i in range(300, 500))


def test_a_job_tail_over_20_kb_keeps_its_last_20000_bytes_with_a_marker():
    source = lines(200, width=199)  # 200 lines of 200 bytes: 40 000 bytes.
    github = EvidenceGitHub(logs={501: source})
    [check] = evidence(github, [failing_check("e2e", 501)])["checks"]
    tail = "\n".join(source.splitlines()[-200:])
    assert check["log"].startswith(LOG_CUT)
    assert content(check["log"]) == tail.encode()[-20000:].decode()


def test_the_logs_of_all_jobs_together_stay_within_60_kb():
    source = lines(200, width=199)
    github = EvidenceGitHub(logs={500 + n: source for n in range(1, 7)})
    checks = evidence(github, [failing_check(f"job-{n}", 500 + n) for n in range(1, 7)])["checks"]
    sizes = [len(content(c["log"]).encode()) for c in checks]
    assert all(size <= 20000 for size in sizes)
    assert sum(sizes) <= 60000
    assert all(c["log"].startswith(LOG_CUT) for c in checks)
    tail = "\n".join(source.splitlines()[-200:])
    assert all(tail.endswith(content(c["log"])) for c in checks)
    assert sizes[0] == 20000


def test_a_short_log_is_not_marked():
    github = EvidenceGitHub(logs={501: "ok\nfailed\n"})
    [check] = evidence(github, [failing_check("e2e", 501)])["checks"]
    assert check["log"] == "ok\nfailed"


def test_at_most_six_jobs_are_read():
    github = EvidenceGitHub(logs={500 + n: f"log {n}\n" for n in range(1, 9)})
    checks = evidence(github, [failing_check(f"job-{n}", 500 + n) for n in range(1, 9)])["checks"]
    assert [c["name"] for c in checks] == [f"job-{n}" for n in range(1, 7)]
    assert github.log_reads == [(REPO, 500 + n) for n in range(1, 7)]


def test_a_diff_over_200_kb_is_cut_with_a_marker():
    diff = "+" + "x" * 299_999
    result = evidence(EvidenceGitHub(diff=diff), [])
    assert result["diff"] == diff[:200_000] + DIFF_CUT


def test_a_diff_of_exactly_200_kb_is_kept_whole():
    diff = "y" * 200_000
    assert evidence(EvidenceGitHub(diff=diff), [])["diff"] == diff


# ---------------------------------------------------------------- unavailable logs


def test_an_expired_log_is_noted_and_is_not_an_error():
    """``job_log_tail`` answers ``None`` for a log GitHub no longer has (404, 410)."""
    github = EvidenceGitHub(logs={501: None, 502: "still here\n"})
    checks = evidence(github, [failing_check("e2e", 501), failing_check("lint", 502)])["checks"]
    assert [(c["name"], c["log"]) for c in checks] == [("e2e", GONE), ("lint", "still here")]


def test_a_log_github_fails_to_serve_is_noted_with_its_status():
    github = EvidenceGitHub(logs={501: GitHubError(502, "GET", "repos/o/r/actions/jobs/501/logs")})
    [check] = evidence(github, [failing_check("e2e", 501)])["checks"]
    assert check["log"] == "log could not be read (HTTP 502)"


# ---------------------------------------------------------------- redaction (D6)


def test_stored_credentials_and_their_encodings_are_redacted_from_logs_diff_and_summaries():
    encoded = base64.b64encode(SECRET.encode()).decode()
    quoted = urllib.parse.quote(SECRET, safe="")
    log = f"export KEY={SECRET}\nauth: {encoded}\nurl: https://x.test/?k={quoted}\ntoken {TOKEN_LIKE}\n"
    github = EvidenceGitHub(logs={501: log}, diff=f"+API_KEY = '{SECRET}'\n+gh = '{TOKEN_LIKE}'\n")
    attempts = [{"kind": "rerun", "outcome": "error", "summary": f"saw {SECRET}", "head_before": head(1)}]
    result = evidence(github, [failing_check("e2e", 501)], secrets=[SECRET], attempts=attempts)
    stored = json.dumps(result)
    for form in (SECRET, encoded, quoted, TOKEN_LIKE):
        assert form not in stored, form
    assert result["checks"][0]["log"].count("[redacted]") == 4
    assert "[redacted]" in result["diff"] and "[redacted]" in result["attempts"][0]["summary"]


def test_redaction_happens_before_the_tail_is_cut():
    """A credential printed on the line the cut falls on must not survive as a fragment."""
    # The last 20000 bytes of the tail start five characters into the credential.
    log = "start\n" + SECRET + "Q" * (20000 - len(SECRET) + 5) + "\n"
    github = EvidenceGitHub(logs={501: log})
    [check] = evidence(github, [failing_check("e2e", 501)], secrets=[SECRET])["checks"]
    assert SECRET[5:] not in check["log"]


def test_a_check_name_from_github_is_redacted_too():
    github = EvidenceGitHub(logs={501: "x\n"})
    [check] = evidence(github, [failing_check(f"deploy {TOKEN_LIKE}", 501)])["checks"]
    assert TOKEN_LIKE not in check["name"]


# ---------------------------------------------------------------- the real fetchers (W3.1)


def transport(monkeypatch, handler):
    """Route every ``httpx.AsyncClient`` through ``handler`` and record the requests."""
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
    github.token = lambda: "test-token-value"  # type: ignore[method-assign]
    return github


STORAGE = "https://results-store.example.test/logs/501.txt?sig=abc&se=2026"
LOGS_URL = "https://api.github.com/repos/o/r/actions/jobs/501/logs"


async def test_job_log_tail_follows_the_one_redirect_without_the_token(tmp_path, monkeypatch):
    def handler(request):
        if request.url == LOGS_URL:
            return httpx.Response(302, headers={"Location": STORAGE})
        if str(request.url) == STORAGE:
            return httpx.Response(200, text="line 1\nline 2\n")
        raise AssertionError(f"unexpected {request.url}")

    seen = transport(monkeypatch, handler)
    assert await github_client(tmp_path).job_log_tail(REPO, 501) == "line 1\nline 2\n"
    assert [str(r.url) for r in seen] == [LOGS_URL, STORAGE]
    assert seen[0].headers.get("authorization") == "Bearer test-token-value"
    assert "authorization" not in seen[1].headers


@pytest.mark.parametrize("status_code", [404, 410])
async def test_job_log_tail_of_an_expired_log_is_none(tmp_path, monkeypatch, status_code):
    transport(monkeypatch, lambda request: httpx.Response(status_code))
    assert await github_client(tmp_path).job_log_tail(REPO, 501) is None


async def test_job_log_tail_raises_other_errors_as_github_errors(tmp_path, monkeypatch):
    transport(monkeypatch, lambda request: httpx.Response(500))
    with pytest.raises(GitHubError) as caught:
        await github_client(tmp_path).job_log_tail(REPO, 501)
    assert str(caught.value) == "GitHub returned HTTP 500 for GET repos/o/r/actions/jobs/501/logs"


async def test_job_log_tail_does_not_follow_a_second_redirect(tmp_path, monkeypatch):
    def handler(request):
        if request.url == LOGS_URL:
            return httpx.Response(302, headers={"Location": STORAGE})
        return httpx.Response(302, headers={"Location": "https://elsewhere.example.test/x"})

    seen = transport(monkeypatch, handler)
    assert await github_client(tmp_path).job_log_tail(REPO, 501) is None
    assert [str(r.url) for r in seen] == [LOGS_URL, STORAGE]


async def test_job_log_tail_keeps_only_the_end_of_a_large_log(tmp_path, monkeypatch):
    big = lines(100_000, prefix="row")  # about 1.2 MB

    def handler(request):
        if request.url == LOGS_URL:
            return httpx.Response(302, headers={"Location": STORAGE})
        return httpx.Response(200, text=big)

    transport(monkeypatch, handler)
    tail = await github_client(tmp_path).job_log_tail(REPO, 501, max_bytes=1000)
    assert tail and len(tail.encode()) <= 1000
    assert big.endswith(tail)


async def test_pull_diff_asks_for_the_diff_media_type_and_returns_text(tmp_path, monkeypatch):
    seen = transport(monkeypatch, lambda request: httpx.Response(200, text="diff --git a/x b/x\n"))
    assert await github_client(tmp_path).pull_diff(REPO, 7) == "diff --git a/x b/x\n"
    [request] = seen
    assert str(request.url) == "https://api.github.com/repos/o/r/pulls/7"
    assert request.headers["accept"] == "application/vnd.github.diff"
    assert request.headers["authorization"] == "Bearer test-token-value"


async def test_pull_diff_reads_at_most_max_bytes(tmp_path, monkeypatch):
    big = "+" + "z" * 999_999
    transport(monkeypatch, lambda request: httpx.Response(200, text=big))
    diff = await github_client(tmp_path).pull_diff(REPO, 7, max_bytes=1000)
    assert diff == big[:1000]


async def test_pull_diff_raises_githubs_error(tmp_path, monkeypatch):
    transport(monkeypatch, lambda request: httpx.Response(404))
    with pytest.raises(GitHubError) as caught:
        await github_client(tmp_path).pull_diff(REPO, 7)
    assert str(caught.value) == "GitHub returned HTTP 404 for GET repos/o/r/pulls/7"


# ---------------------------------------------------------------- a malformed redirect


def test_a_log_whose_redirect_address_is_malformed_is_noted_and_is_not_an_error():
    github = EvidenceGitHub(logs={501: httpx.InvalidURL("Invalid port: ':1'"), 502: "fine\n"})
    checks = evidence(github, [failing_check("e2e", 501), failing_check("lint", 502)])["checks"]
    assert [(c["name"], c["log"]) for c in checks] == [
        ("e2e", "log could not be read (InvalidURL)"),
        ("lint", "fine"),
    ]


def test_a_malformed_redirect_from_the_real_fetcher_is_noted(tmp_path, monkeypatch):
    """httpx itself reports a malformed ``Location`` of the API's answer as a protocol error."""

    def handler(request):
        if request.url == LOGS_URL:
            return httpx.Response(302, headers={"Location": "https://[::1"})
        if request.url == "https://api.github.com/repos/o/r/pulls/1":
            return httpx.Response(200, text="diff --git a/x b/x\n")
        raise AssertionError(f"unexpected {request.url}")

    transport(monkeypatch, handler)
    [check] = evidence(github_client(tmp_path), [failing_check("e2e", 501)])["checks"]
    assert check["log"] == "log could not be read (RemoteProtocolError)"

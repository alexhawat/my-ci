import asyncio
import base64
import hashlib
import json
import random
import re
import time
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

PR_CHECKS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    mergeCommitAllowed
    squashMergeAllowed
    rebaseMergeAllowed
    viewerDefaultMergeMethod
    pullRequests(states: OPEN, first: 50, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        updatedAt
        headRefOid
        baseRefOid
        isDraft
        mergeable
        mergeStateStatus
        reviewDecision
        latestReviews(first: 100) {
          nodes {
            state
            submittedAt
            commit { oid }
          }
        }
        commits(last: 1) {
          nodes {
            commit {
              oid
              statusCheckRollup {
                contexts(first: 100) {
                  totalCount
                  nodes {
                    __typename
                    ... on CheckRun {
                      name
                      status
                      conclusion
                      completedAt
                      detailsUrl
                      checkSuite { workflowRun { workflow { name } } }
                    }
                    ... on StatusContext { context state targetUrl }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


# What the auto-merge gate (localci.auto_merge) and the lanes (localci.lane_engine) read
# for each open PR. Each loop fetches its own pages, including fresh lane rechecks.
# Conditional GET caching does not apply to these GraphQL POSTs.
AUTO_MERGE_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    viewerPermission
    mergeCommitAllowed
    squashMergeAllowed
    rebaseMergeAllowed
    defaultBranchRef { name target { oid } }
    pullRequests(states: OPEN, first: 50, after: $cursor, orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        title
        author { login __typename }
        isDraft
        isCrossRepository
        headRepository { nameWithOwner }
        baseRefName
        baseRefOid
        headRefName
        headRefOid
        mergeable
        mergeStateStatus
        reviewDecision
        labels(first: 100) { nodes { name } }
        commits(last: 1) {
          nodes {
            commit {
              oid
              statusCheckRollup {
                contexts(first: 100) {
                  totalCount
                  nodes {
                    __typename
                    ... on CheckRun {
                      name
                      status
                      conclusion
                    }
                    ... on StatusContext { context state }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


# The lanes' own reads, kept out of AUTO_MERGE_QUERY: a token that cannot read workflow
# runs fails only these, for the one pull request or lane being diagnosed, never the
# candidate read auto-merge shares.
_LANE_ROLLUP = """
        statusCheckRollup {
          contexts(first: 100) {
            totalCount
            nodes {
              __typename
              ... on CheckRun {
                databaseId
                name
                status
                conclusion
                checkSuite { workflowRun { databaseId } }
              }
              ... on StatusContext { context state }
            }
          }
        }
"""

# A commit's checks with each check run's job id and workflow run id.
LANE_CHECKS_QUERY = (
    """
query($owner: String!, $name: String!, $oid: GitObjectID!) {
  repository(owner: $owner, name: $name) {
    object(oid: $oid) {
      ... on Commit {
        oid"""
    + _LANE_ROLLUP
    + """
      }
    }
  }
}
"""
)

# A branch's tip and its checks.
LANE_BRANCH_QUERY = (
    """
query($owner: String!, $name: String!, $ref: String!) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $ref) {
      target {
        ... on Commit {
          oid"""
    + _LANE_ROLLUP
    + """
        }
      }
    }
  }
}
"""
)


def _rollup_nodes(commit: dict, where: str) -> list[dict]:
    """The check and status nodes of a commit's rollup, refusing a partial list."""
    contexts = (commit.get("statusCheckRollup") or {}).get("contexts") or {}
    nodes = [node for node in contexts.get("nodes") or [] if node]
    if (contexts.get("totalCount") or 0) > len(nodes):
        raise RuntimeError(f"More than 100 checks on {where}; refusing a partial list")
    return nodes


def _rollup_outcome(node: dict) -> tuple[str, str]:
    """A rollup node's name and outcome, as ``auto_merge.check_outcomes`` reads them."""
    if node.get("__typename") == "CheckRun":
        name = node.get("name") or ""
        outcome = (node.get("conclusion") or "PENDING") if node.get("status") == "COMPLETED" else "PENDING"
    else:
        name, outcome = node.get("context") or "", node.get("state") or "PENDING"
    return name, str(outcome).upper()


async def _log_tail(response: httpx.Response, path: str, max_bytes: int) -> str | None:
    """The last ``max_bytes`` bytes of a streamed log, holding at most twice that."""
    if response.status_code in (404, 410):
        return None
    if response.status_code >= 400:
        raise GitHubError(response.status_code, "GET", path, retry_after(response.headers))
    data = bytearray()
    async for chunk in response.aiter_bytes():
        data += chunk
        if len(data) > 2 * max_bytes:
            del data[:-max_bytes]
    return bytes(data[-max_bytes:]).decode(errors="replace")


# The name of the commit status context and Check Run this service publishes.
CHECK_NAME = "my-ci"
# The name it published under before the rename. Still read, so that a result posted
# under it before the rename is renamed in place or retired instead of left beside the
# new one. Remove once no open PR's head commit carries a local-ci result: every PR
# opened before the rename has been pushed to, re-run or closed.
LEGACY_CHECK_NAME = "local-ci"
RETIRED_SUMMARY = f"Renamed to {CHECK_NAME}; see the {CHECK_NAME} result for this commit."


PR_PAUSE_LABEL = "my-ci:paused"
_PR_WORKFLOW_EVENTS = frozenset({"pull_request", "pull_request_target"})
_ACTIVE_WORKFLOW_STATES = ("in_progress", "queued", "requested", "waiting", "pending")


def _workflow_pr_association(run: dict, repo: str, number: int) -> bool | None:
    """True for an exclusive association, False for another PR, None when unclear."""
    associations = run.get("pull_requests")
    if not isinstance(associations, list) or not associations:
        return None
    if not all(isinstance(pr, dict) and type(pr.get("number")) is int for pr in associations):
        return None
    target = [pr for pr in associations if pr["number"] == number]
    if not target:
        return False
    if len(associations) != 1:
        return None
    base = target[0].get("base")
    base_repo = base.get("repo") if isinstance(base, dict) else None
    if not isinstance(base_repo, dict):
        return None
    full_name = base_repo.get("full_name")
    if isinstance(full_name, str):
        return full_name.casefold() == repo.casefold()
    base_id = base_repo.get("id")
    run_repo = run.get("repository")
    run_repo_id = run_repo.get("id") if isinstance(run_repo, dict) else None
    if type(base_id) is int and type(run_repo_id) is int:
        return base_id == run_repo_id
    return None


def _actions_failure(operation: str, exc: Exception) -> str:
    if isinstance(exc, GitHubError):
        return f"{operation} (GitHub HTTP {exc.status})."
    return f"{operation} ({type(exc).__name__})."


# How GitHub words a merge refusal (HTTP 405) that a later try can pass.
RETRY_MERGE = "Base branch was modified"
# How GitHub words a merge refused because the pull request's head lacks the base branch's
# latest commits (a rule that requires branches to be up to date before merging). Matched
# case-insensitively as part of the refusal's message, on HTTP 405 or 422 only. GitHub's
# REST reference does not give the text; public reports quote "Head branch is not up to
# date with the base branch" and "the head branch is not up to date with the base branch".
# When GitHub words it otherwise the refusal is not recognised, and the lanes pause naming
# the sync pull request instead of rebuilding it: the safe direction.
NOT_UP_TO_DATE = "not up to date with the base branch"


class GitHubError(RuntimeError):
    def __init__(
        self,
        status: int,
        method: str,
        path: str,
        retry_after: float | None = None,
        *,
        retryable: bool = False,
        behind: bool = False,
    ):
        self.status, self.method, self.path = status, method, path.split("?")[0]
        # Seconds GitHub asked the client to wait (rate limits), when it said so.
        self.retry_after = retry_after
        # GitHub's answer says the same request may succeed later (only a 405 merge so far).
        self.retryable = retryable
        # GitHub's answer says the merge was refused because the head is behind its base.
        self.behind = behind
        super().__init__(f"GitHub returned HTTP {status} for {method} {self.path}")


def error_message(response: httpx.Response) -> str:
    """GitHub's ``message`` in an error answer, or ``""``."""
    try:
        body = response.json()
    except ValueError:
        return ""
    message = body.get("message") if isinstance(body, dict) else None
    return message if isinstance(message, str) else ""


def retry_after(headers) -> float | None:
    """GitHub's requested wait: ``Retry-After`` (secondary limits) or the reset time of
    an exhausted primary limit. Bounded, so a bad header cannot park work for days."""
    try:
        if headers.get("retry-after"):
            wait = float(headers["retry-after"])
        elif headers.get("x-ratelimit-remaining") == "0" and headers.get("x-ratelimit-reset"):
            wait = float(headers["x-ratelimit-reset"]) - time.time()
        else:
            return None
    except ValueError:
        return None
    return min(max(wait, 0.0), 3600.0)


def app_jwt(app_id: str, private_key: str) -> str:
    key = serialization.load_pem_private_key(private_key.encode(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("GitHub App requires an RSA private key")

    def encode(value: bytes):
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

    now = int(time.time())
    header = encode(b'{"alg":"RS256","typ":"JWT"}')
    payload = encode(json.dumps({"iat": now - 60, "exp": now + 540, "iss": app_id}).encode())
    signing = f"{header}.{payload}"
    return signing + "." + encode(key.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256()))


def github_session(github):
    """Allow alternative transports that manage their own lifetime."""
    return github.session() if isinstance(github, GitHub) else nullcontext()


class GitHub:
    def __init__(self, token_path: Path, app_credentials=None):
        self.token_path = token_path
        self.app_credentials = app_credentials
        self._client: httpx.AsyncClient | None = None
        self._users = 0
        self._cache: dict[tuple[bytes, str], tuple[str, bytes]] = {}
        self._refusals: dict[tuple[str, int, str], tuple[float, float, bool, bool]] = {}
        self._limited: dict[bytes, float] = {}

    @asynccontextmanager
    async def session(self):
        """Share a lazy pool across nested and concurrent operations on this event loop."""
        self._users += 1
        try:
            yield
        finally:
            self._users -= 1
            if not self._users and self._client is not None:
                client, self._client = self._client, None
                await client.aclose()

    def token(self) -> str:
        token = self.token_path.read_text().strip()
        if not token:
            raise RuntimeError("GitHub login required: run the host login script")
        return token

    async def request(self, method: str, path: str, *, credential: str | None = None, **kwargs) -> Any:
        # Treat caller input as a relative API resource only. Check before HTTPX
        # normalizes dot segments, then verify the actual destination before sending.
        resource = unquote(path.partition("?")[0])
        if (
            not resource
            or resource.startswith("/")
            or ":" in resource.split("/", 1)[0]
            or "\\" in resource
            or "#" in path
            or any(part in (".", "..") for part in resource.split("/"))
            or any(ord(char) < 32 for char in resource)
        ):
            raise ValueError("Invalid GitHub API resource")
        token = credential or self.token()
        identity = hashlib.sha256(token.encode()).digest()
        remaining = self._limited.get(identity, 0) - time.monotonic()
        if remaining > 0:
            raise GitHubError(429, method, path, remaining)
        headers = {
            **kwargs.pop("headers", {}),
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        async with self.session():
            if self._client is None:
                self._client = httpx.AsyncClient(base_url="https://api.github.com/", timeout=40)
            client = self._client
            request = client.build_request(method, path, headers=headers, **kwargs)
            if (
                request.url.scheme != "https"
                or request.url.netloc != b"api.github.com"
                or request.url.userinfo
            ):
                raise ValueError("Invalid GitHub API origin")
            key = identity, str(request.url)
            cached = self._cache.get(key) if method == "GET" else None
            if cached:
                request.headers["If-None-Match"] = cached[0]
            # Only reads may replay here. Writes must return to the caller for
            # reconciliation and a new authorization, even on a lost response.
            read = method == "GET" or (
                method == "POST"
                and path == "graphql"
                and kwargs.get("json", {}).get("query", "").lstrip().startswith("query")
            )
            for attempt in range(3):
                response = await client.send(request, follow_redirects=False)
                status = response.status_code
                if status == 304:
                    if not cached:
                        raise RuntimeError("GitHub returned 304 without a cached response")
                    return json.loads(cached[1])
                if 200 <= status < 300:
                    result = response.json() if response.content else None
                    if method == "GET":
                        self._cache.pop(key, None)
                        etag = response.headers.get("etag")
                        if etag and 0 < len(response.content) <= 256_000:
                            if len(self._cache) >= 128:
                                self._cache.pop(next(iter(self._cache)))
                            self._cache[key] = etag, response.content
                    return result

                message = error_message(response)
                wait = retry_after(response.headers)
                if status == 429 or (
                    status == 403
                    and (
                        wait is not None
                        or response.headers.get("x-ratelimit-remaining") == "0"
                        or "rate limit" in message.casefold()
                        or "abuse detection" in message.casefold()
                    )
                ):
                    delay = (wait if wait is not None else 60 * 2**attempt) + random.uniform(0.1, 1)
                    now = time.monotonic()
                    self._limited = {k: v for k, v in self._limited.items() if v > now}
                    until = max(now + delay, self._limited.get(identity, 0))
                    self._limited[identity] = until
                    if read and attempt < 2 and until - now <= 125:
                        await asyncio.sleep(until - now)
                        # Another in-flight request may have extended the cooldown.
                        if self._limited.get(identity, 0) <= until:
                            self._limited.pop(identity, None)
                            continue
                    wait = wait if wait is not None else delay
                raise GitHubError(
                    status,
                    method,
                    path,
                    wait,
                    retryable=status == 405 and RETRY_MERGE in message,
                    behind=status in (405, 422) and NOT_UP_TO_DATE in message.casefold(),
                )

    async def pages(self, path: str, *, max_pages: int = 100, truncate: bool = False) -> list:
        """Fetch every page. A caller that acts on the complete list (stale-run
        cancellation, comment lookup) must never get a silently shortened one, so
        hitting the cap is an error unless the caller opts into truncation."""
        result = []
        separator = "&" if "?" in path else "?"
        async with github_session(self):
            for page in range(1, max_pages + 1):
                values = await self.request("GET", f"{path}{separator}per_page=100&page={page}")
                if not isinstance(values, list):
                    raise RuntimeError("GitHub returned an invalid page")
                result.extend(values)
                if len(values) < 100:
                    return result
        if truncate:
            return result
        # Exactly max_pages full pages is a complete list; only a further item is an overflow.
        if await self.request("GET", f"{path}{separator}per_page=1&page={max_pages * 100 + 1}") == []:
            return result
        raise RuntimeError(f"GitHub pagination exceeded {max_pages} pages; refusing a partial result")

    async def graphql(self, query: str, variables: dict) -> dict:
        result = await self.request("POST", "graphql", json={"query": query, "variables": variables})
        if not isinstance(result, dict) or result.get("errors") or not result.get("data"):
            # GraphQL reports failures with HTTP 200; never echo arbitrary server text.
            raise RuntimeError("GitHub GraphQL query failed")
        return result["data"]

    async def pull_request_checks(self, repo: str, *, max_pages: int = 100) -> dict:
        """GitHub's own view of a repository's open PRs: checks and statuses on each
        head commit, mergeability, and the merge methods the repository allows."""
        owner, name = repo.split("/", 1)
        prs, cursor, repository = [], None, {}
        async with self.session():
            for _ in range(max_pages):
                data = await self.graphql(PR_CHECKS_QUERY, {"owner": owner, "name": name, "cursor": cursor})
                repository = data.get("repository") or {}
                page = repository.get("pullRequests") or {}
                prs.extend(page.get("nodes") or [])
                info = page.get("pageInfo") or {}
                if not isinstance(page.get("nodes"), list) or not isinstance(info.get("hasNextPage"), bool):
                    raise RuntimeError("Invalid GitHub checks page; refusing a partial result")
                if not info["hasNextPage"]:
                    break
                if not info.get("endCursor") or cursor == info["endCursor"]:
                    raise RuntimeError("Invalid GitHub checks cursor; refusing a partial result")
                cursor = info["endCursor"]
            else:
                raise RuntimeError("GitHub checks pagination exceeded limit; refusing a partial result")
        methods = [
            method
            for method, key in (
                ("merge", "mergeCommitAllowed"),
                ("squash", "squashMergeAllowed"),
                ("rebase", "rebaseMergeAllowed"),
            )
            if repository.get(key)
        ]
        default = str(repository.get("viewerDefaultMergeMethod") or "").lower()
        if default in methods:
            methods.insert(0, methods.pop(methods.index(default)))
        return {"merge_methods": methods, "prs": {pr["number"]: pr for pr in prs if pr}}

    async def _set_pull_request_pause_label(self, repo: str, number: int, *, paused: bool) -> None:
        label = quote(PR_PAUSE_LABEL, safe="")
        issue_labels = f"repos/{repo}/issues/{number}/labels"
        if paused:
            try:
                definition = await self.request("GET", f"repos/{repo}/labels/{label}", timeout=10)
            except GitHubError as exc:
                if exc.status != 404:
                    raise
                raise ValueError(f"Create the {PR_PAUSE_LABEL} label on GitHub before pausing.") from None
            if not isinstance(definition, dict) or definition.get("name") != PR_PAUSE_LABEL:
                raise ValueError(f"Create the exact {PR_PAUSE_LABEL} label on GitHub before pausing.")
            labels = await self.request("POST", issue_labels, json={"labels": [PR_PAUSE_LABEL]}, timeout=10)
            if not any(
                label.get("name") == PR_PAUSE_LABEL for label in labels or [] if isinstance(label, dict)
            ):
                raise ValueError("GitHub did not confirm that the pause label was applied.")
            return
        try:
            await self.request("DELETE", f"{issue_labels}/{label}", timeout=10)
        except GitHubError as exc:
            if exc.status != 404:
                raise
            # A repeated resume may return 404. Verify that the PR is accessible and the label is absent.
            pr = await self.request("GET", f"repos/{repo}/pulls/{number}", timeout=10)
            labels = pr.get("labels") if isinstance(pr, dict) else None
            if not isinstance(labels, list) or any(
                label.get("name") == PR_PAUSE_LABEL for label in labels if isinstance(label, dict)
            ):
                raise

    async def _active_pr_workflow_runs(self, repo: str, status: str):
        """Yield available rows and surface incomplete listing at GitHub's search limit."""
        for page in range(1, 11):
            result = await self.request(
                "GET", f"repos/{repo}/actions/runs?status={status}&per_page=100&page={page}", timeout=10
            )
            if not isinstance(result, dict) or not isinstance(result.get("workflow_runs"), list):
                raise RuntimeError("Unexpected GitHub workflow list")
            rows = result["workflow_runs"]
            for run in rows:
                if isinstance(run, dict) and run.get("event") in _PR_WORKFLOW_EVENTS:
                    yield run
            if len(rows) < 100:
                return
        if result.get("total_count", 1001) > 1000:
            raise RuntimeError("GitHub workflow search limit reached")

    async def _cancel_pr_workflow(self, repo: str, run_id: int) -> bool:
        path = f"repos/{repo}/actions/runs/{run_id}"
        try:
            await self.request("POST", f"{path}/cancel", timeout=10)
        except GitHubError as exc:
            if exc.status != 409:
                raise
            latest = await self.request("GET", path, timeout=10)
            if isinstance(latest, dict) and latest.get("status") == "completed":
                return False
            raise
        return True

    async def set_pull_request_actions_paused(self, repo: str, number: int, *, paused: bool) -> dict:
        """Synchronize the reserved GitHub label and request cancellation for verified PR runs."""
        errors: list[str] = []
        label_synced = False
        cancellation_requests = 0
        unverified_runs = 0
        try:
            await self._set_pull_request_pause_label(repo, number, paused=paused)
            label_synced = True
        except ValueError as exc:
            errors.append(str(exc))
        except (RuntimeError, httpx.HTTPError, OSError) as exc:
            errors.append(_actions_failure("Could not synchronize the GitHub pause label", exc))

        if paused:
            runs: dict[int, dict] = {}
            for status in _ACTIVE_WORKFLOW_STATES:
                try:
                    async for run in self._active_pr_workflow_runs(repo, status):
                        run_id = run.get("id")
                        if (
                            type(run_id) is int
                            and run_id > 0
                            and run.get("status") in _ACTIVE_WORKFLOW_STATES
                        ):
                            runs.setdefault(run_id, run)
                except (RuntimeError, httpx.HTTPError, OSError) as exc:
                    errors.append(_actions_failure(f"Could not list all {status} GitHub workflow runs", exc))

            # Gather candidates first so our cancellations cannot shift unread search pages.
            for run_id, run in runs.items():
                association = _workflow_pr_association(run, repo, number)
                if association is None:
                    unverified_runs += 1
                if association is not True:
                    continue
                try:
                    cancellation_requests += await self._cancel_pr_workflow(repo, run_id)
                except (RuntimeError, httpx.HTTPError, OSError) as exc:
                    errors.append(_actions_failure(f"Could not cancel GitHub workflow run {run_id}", exc))

        return {
            "label_synced": label_synced,
            "cancellation_requests": cancellation_requests,
            "unverified_runs": unverified_runs,
            "errors": errors,
        }

    async def merge(self, repo: str, number: int, sha: str, method: str, *, interactive: bool = False):
        """Merge as the authenticated user. ``sha`` binds the merge to the head commit the
        operator saw: GitHub refuses with HTTP 409 when the PR has moved on."""
        key = repo, number, sha
        path = f"repos/{repo}/pulls/{number}/merge"
        # A human can correct missing checks or approvals without changing the
        # commit. Only the server's own Retry-After also binds manual retries.
        until, server_until, behind, retryable = self._refusals.get(key, (0, 0, False, False))
        remaining = (server_until if interactive else until) - time.monotonic()
        if remaining > 0:
            raise GitHubError(405, "PUT", path, remaining, behind=behind, retryable=retryable)
        try:
            result = await self.request("PUT", path, json={"sha": sha, "merge_method": method})
            self._refusals.pop(key, None)
            return result
        except GitHubError as exc:
            # Explicit retry requests go through the next fresh policy pass.
            # Preserve behind refusals so sync can finish rebuilding its branch.
            if exc.status == 405 and (not exc.retryable or exc.retry_after):
                now = time.monotonic()
                self._refusals = {k: v for k, v in self._refusals.items() if v[0] > now}
                delay = max(0 if exc.retryable else 300, exc.retry_after or 0)
                self._refusals[key] = (now + delay, now + (exc.retry_after or 0), exc.behind, exc.retryable)
            raise

    async def auto_merge_candidates(self, repo: str, *, max_pages: int = 20) -> tuple[dict, list[dict]]:
        """The repository (permission, merge methods, default branch and its tip) and every
        open PR with what the auto-merge gate needs. Never a partial list."""
        owner, name = repo.split("/", 1)
        prs, cursor, repository = [], None, {}
        for _ in range(max_pages):
            data = await self.graphql(AUTO_MERGE_QUERY, {"owner": owner, "name": name, "cursor": cursor})
            repository = data.get("repository") or {}
            page = repository.get("pullRequests") or {}
            prs.extend(pr for pr in page.get("nodes") or [] if pr)
            info = page.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return {k: v for k, v in repository.items() if k != "pullRequests"}, prs
            cursor = info.get("endCursor")
        raise RuntimeError(f"More than {max_pages * 50} open pull requests; refusing a partial list")

    # Share the query implementation only. Each call issues a separate request per page.
    lane_candidates = auto_merge_candidates

    async def retarget(self, repo: str, number: int, base: str) -> str:
        """Change a PR's base branch, then return the base GitHub reports afterwards:
        only that read-back says whether the change took."""
        await self.request("PATCH", f"repos/{repo}/pulls/{number}", json={"base": base})
        pr = await self.request("GET", f"repos/{repo}/pulls/{number}")
        reported = (pr.get("base") or {}).get("ref") if isinstance(pr, dict) else None
        return reported if isinstance(reported, str) else ""

    async def pull(self, repo: str, number: int) -> dict:
        """A pull request as the REST API reports it now."""
        pr = await self.request("GET", f"repos/{repo}/pulls/{number}")
        return pr if isinstance(pr, dict) else {}

    async def check_runs(self, repo: str, sha: str) -> list[dict]:
        """The checks and statuses on commit ``sha``, in GitHub's order, as
        ``{"name", "type": "check" | "status", "outcome", "job_id", "run_id"}``: a check
        run's job id and the id of the workflow run it belongs to (``None`` for a check
        run no workflow made). Never a partial list."""
        owner, name = repo.split("/", 1)
        data = await self.graphql(LANE_CHECKS_QUERY, {"owner": owner, "name": name, "oid": sha})
        commit = (data.get("repository") or {}).get("object")
        if not isinstance(commit, dict):
            raise RuntimeError(f"GitHub returned no commit {sha[:7]} of {repo}")
        result = []
        for node in _rollup_nodes(commit, sha[:7]):
            check_name, outcome = _rollup_outcome(node)
            if node.get("__typename") == "CheckRun":
                run = (node.get("checkSuite") or {}).get("workflowRun") or {}
                ids = {"job_id": node.get("databaseId"), "run_id": run.get("databaseId")}
                result.append({"name": check_name, "type": "check", "outcome": outcome, **ids})
            else:
                result.append(
                    {"name": check_name, "type": "status", "outcome": outcome, "job_id": None, "run_id": None}
                )
        return result

    async def branch_checks(self, repo: str, branch: str) -> dict:
        """A branch's tip and the outcome of each check and status on it:
        ``{"oid": sha, "outcomes": [(name, outcome)]}``. Never a partial list."""
        owner, name = repo.split("/", 1)
        data = await self.graphql(
            LANE_BRANCH_QUERY, {"owner": owner, "name": name, "ref": f"refs/heads/{branch}"}
        )
        commit = ((data.get("repository") or {}).get("ref") or {}).get("target") or {}
        oid = commit.get("oid")
        if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid):
            raise RuntimeError(f"GitHub returned no branch {branch} of {repo}")
        return {"oid": oid, "outcomes": [_rollup_outcome(node) for node in _rollup_nodes(commit, branch)]}

    async def rerun_failed_jobs(self, repo: str, run_id: int):
        """Re-run the failed and cancelled jobs of a workflow run (and the jobs they need)."""
        await self.request("POST", f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs")

    async def update_branch(self, repo: str, number: int, sha: str):
        """Merge the base branch into the pull request's head branch. ``sha`` binds it to
        the head it was decided for: GitHub refuses with HTTP 422 when the head moved. The
        answer (202) carries no new head; read the pull request back for it."""
        await self.request(
            "PUT", f"repos/{repo}/pulls/{number}/update-branch", json={"expected_head_sha": sha}
        )

    async def commit_parents(self, repo: str, sha: str) -> list[str]:
        """The parent commits of ``sha``, in order (the git data API: no diff, no files)."""
        commit = await self.request("GET", f"repos/{repo}/git/commits/{sha}")
        parents = commit.get("parents") if isinstance(commit, dict) else None
        return [str(item.get("sha") or "") for item in parents or [] if isinstance(item, dict)]

    async def job_log_tail(self, repo: str, job_id: int, *, max_bytes: int = 1_000_000) -> str | None:
        """The end of a job's log, at most ``max_bytes`` bytes, or ``None`` when GitHub no
        longer has it (HTTP 404 or 410). GitHub answers with a redirect to a short-lived
        https address: exactly that one is followed, without the token, and a further
        redirect is not followed (``None``)."""
        path = f"repos/{repo}/actions/jobs/{job_id}/logs"
        async with (
            httpx.AsyncClient(
                base_url="https://api.github.com/",
                headers={
                    "Authorization": f"Bearer {self.token()}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=40,
            ) as client,
            client.stream("GET", path) as response,
        ):
            if not response.is_redirect:
                return await _log_tail(response, path, max_bytes)
            location = response.headers.get("location") or ""
        if not location.startswith("https://"):
            raise RuntimeError("GitHub redirected a job log to an address that is not https")
        # The storage address carries its own short-lived signature; never the token.
        async with httpx.AsyncClient(timeout=40) as storage, storage.stream("GET", location) as response:
            if response.is_redirect:
                return None
            return await _log_tail(response, path, max_bytes)

    async def pull_diff(self, repo: str, number: int, *, max_bytes: int = 400_000) -> str:
        """The start of a pull request's diff against its base, at most ``max_bytes`` bytes."""
        path = f"repos/{repo}/pulls/{number}"
        async with (
            httpx.AsyncClient(
                base_url="https://api.github.com/",
                headers={
                    "Authorization": f"Bearer {self.token()}",
                    "Accept": "application/vnd.github.diff",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=40,
            ) as client,
            client.stream("GET", path) as response,
        ):
            if response.status_code >= 400:
                raise GitHubError(response.status_code, "GET", path, retry_after(response.headers))
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data += chunk[: max_bytes - len(data)]
                if len(data) >= max_bytes:
                    break
        return data.decode(errors="replace")

    async def create_branch(self, repo: str, branch: str, sha: str):
        await self.request("POST", f"repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha})

    async def delete_branch(self, repo: str, branch: str):
        await self.request("DELETE", f"repos/{repo}/git/refs/heads/{quote(branch, safe='/')}")

    async def discover(self):
        user, repos = await asyncio.gather(
            self.request("GET", "user"),
            self.pages("user/repos?affiliation=owner,collaborator,organization_member"),
        )
        return user["login"], [r for r in repos if not r["archived"] and r.get("permissions", {}).get("push")]

    async def branch_tip(self, repo: str, branch: str) -> str:
        """The commit a branch points at now (exact ref match, never a prefix match)."""
        result = await self.request("GET", f"repos/{repo}/git/ref/heads/{quote(branch, safe='/')}")
        sha = ((result or {}).get("object") or {}).get("sha", "") if isinstance(result, dict) else ""
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise RuntimeError(f"GitHub returned no commit for branch {branch!r} of {repo}")
        return sha

    async def resolve_bases(self, repo: str, prs: list[dict]) -> list[dict]:
        """Return the PRs with ``base.sha`` set to the current tip of each base branch.

        GitHub's ``pull.base.sha`` is where the base branch stood when the PR was opened,
        retargeted or last had its base recorded; it does not follow the branch. Testing
        against it merges into a stale base, reads stale workflow files and hides conflicts
        with the branch as it is now. Every place that names a run's revision (enqueue,
        stale-run cancellation, publish recheck, the dashboard's "current" flag) reads the
        PR through this, so a base-branch advance is a new revision like a new head commit.
        A base branch that no longer exists (404) keeps GitHub's value: GitHub closes or
        retargets such a PR, and the next poll sees that.
        """
        tips: dict[str, str | None] = {}
        resolved = []
        for pr in prs:
            branch = (pr.get("base") or {}).get("ref")
            if not branch:
                resolved.append(pr)
                continue
            if branch not in tips:
                try:
                    tips[branch] = await self.branch_tip(repo, branch)
                except GitHubError as exc:
                    if exc.status != 404:
                        raise
                    tips[branch] = None
            tip = tips[branch]
            resolved.append({**pr, "base": {**pr["base"], "sha": tip}} if tip else pr)
        return resolved

    async def content(self, repo: str, path: str, ref: str) -> str:
        result = await self.request("GET", f"repos/{repo}/contents/{path}", params={"ref": ref})
        return base64.b64decode(result["content"]).decode()

    async def status(self, run: dict, state: str, description: str, url: str):
        credentials = self.app_credentials() if self.app_credentials else {}
        if credentials:
            try:
                await self.check_run(run, state, description, url, credentials)
                await self.retire_legacy_status(run, url)
                return "GitHub App Check Run"
            except GitHubError as exc:
                if (
                    exc.status != 404
                    or exc.method != "GET"
                    or exc.path != f"repos/{run['repo']}/installation"
                ):
                    raise
                # No installation access: the existing gh login can publish a
                # normal commit status without changing App permissions.

        await self.request(
            "POST",
            f"repos/{run['repo']}/statuses/{run['head']}",
            json={
                "state": state,
                "context": CHECK_NAME,
                "description": description[:140],
                "target_url": url,
            },
        )
        await self.retire_legacy_status(run, url)
        return "GitHub commit status via gh login" + (
            " (App has no repository installation access)" if credentials else ""
        )

    async def retire_legacy_status(self, run: dict, url: str):
        """Overwrite a ``local-ci`` commit status left on this head before the rename.

        A commit status cannot be removed or made neutral, and GitHub shows the latest
        status of every context, so an old failure would otherwise stay next to the new
        result. It is replaced once with a success that says where the result went;
        nothing in GitHub requires the retired context.
        """
        combined = await self.request(
            "GET", f"repos/{run['repo']}/commits/{run['head']}/status", params={"per_page": 100}
        )
        legacy = next(
            (s for s in (combined or {}).get("statuses") or [] if s.get("context") == LEGACY_CHECK_NAME),
            None,
        )
        if legacy and (legacy.get("state"), legacy.get("description")) != ("success", RETIRED_SUMMARY):
            await self.request(
                "POST",
                f"repos/{run['repo']}/statuses/{run['head']}",
                json={
                    "state": "success",
                    "context": LEGACY_CHECK_NAME,
                    "description": RETIRED_SUMMARY,
                    "target_url": url,
                },
            )

    async def comment(self, run: dict, kind: str, body: str):
        if kind == "review":
            return await self.review(run, body)
        # One CI comment per run, owned by the authenticated reporting user.
        # A retry after an ambiguous POST finds the marker rather than duplicating it.
        user = await self.request("GET", "user")
        endpoint = f"repos/{run['repo']}/issues/{run['pr']}/comments"
        marker = f"<!-- localci:ci:v2:{run['id']} -->"
        comments = await self.pages(endpoint)
        existing = next(
            (
                c
                for c in comments
                if c.get("body", "").startswith(marker) and c.get("user", {}).get("id") == user["id"]
            ),
            None,
        )
        if existing:
            if existing["body"] != body:
                await self.request(
                    "PATCH", f"repos/{run['repo']}/issues/comments/{existing['id']}", json={"body": body}
                )
        else:
            await self.request("POST", endpoint, json={"body": body})

    async def review(self, run: dict, body: str):
        """One native COMMENT review per run, including ambiguous-POST recovery.

        Never approve or request changes on behalf of the authenticated user.
        Bind both the marker and GitHub review to the reviewed commit.
        """
        user = await self.request("GET", "user")
        endpoint = f"repos/{run['repo']}/pulls/{run['pr']}/reviews"
        marker = f"<!-- localci:review:v2:{run['id']} -->"
        body = marker + "\n" + body
        existing = next(
            (
                item
                for item in await self.pages(endpoint)
                if item.get("body", "").startswith(marker)
                and item.get("user", {}).get("id") == user["id"]
                and item.get("commit_id") == run["head"]
                and item.get("state") == "COMMENTED"
            ),
            None,
        )
        if existing:
            if existing["body"] != body:
                await self.request("PUT", f"{endpoint}/{existing['id']}", json={"body": body})
            review = existing
        else:
            review = await self.request(
                "POST", endpoint, json={"event": "COMMENT", "commit_id": run["head"], "body": body}
            )
        # Migrate an existing v1 discussion comment without creating a third
        # notification. New PRs receive only the CI comment and native review.
        if review.get("html_url"):
            marker = "<!-- localci:review:v1 -->"
            legacy_body = (
                f"{marker}\nmergeCraft now publishes native PR reviews.\n\n"
                f"[Full review for `{run['head']}`]({review['html_url']}) · run `{run['id']}`"
            )
            for item in await self.pages(f"repos/{run['repo']}/issues/{run['pr']}/comments"):
                if (
                    item.get("body", "").startswith(marker)
                    and item.get("user", {}).get("id") == user["id"]
                    and item["body"] != legacy_body
                ):
                    await self.request(
                        "PATCH",
                        f"repos/{run['repo']}/issues/comments/{item['id']}",
                        json={"body": legacy_body},
                    )
        return review

    async def check_run(self, run: dict, state: str, description: str, url: str, credentials: dict):
        jwt = app_jwt(credentials["app_id"], credentials["private_key"])
        installation = await self.request("GET", f"repos/{run['repo']}/installation", credential=jwt)
        issued = await self.request(
            "POST",
            f"app/installations/{installation['id']}/access_tokens",
            credential=jwt,
            json={"repositories": [run["repo"].split("/")[1]], "permissions": {"checks": "write"}},
        )
        token = issued["token"]
        try:
            # This App's latest runs on the head under the current and the retired name.
            existing = []
            for name in (CHECK_NAME, LEGACY_CHECK_NAME):
                listed = await self.request(
                    "GET",
                    f"repos/{run['repo']}/commits/{run['head']}/check-runs",
                    credential=token,
                    params={"check_name": name, "filter": "latest", "per_page": 100},
                )
                existing += [
                    (name, c)
                    for c in listed["check_runs"]
                    if str(c["app"]["id"]) == str(credentials["app_id"])
                ]
            # A run that started before the rename is found by its external ID under the
            # old name, and the PATCH below renames it in place rather than adding a second.
            match = next((c for _, c in existing if c.get("external_id") == run["id"]), None)
            steps = json.loads(run.get("steps", "[]"))
            payload = {
                "name": CHECK_NAME,
                "head_sha": run["head"],
                "external_id": run["id"],
                "details_url": url,
                "status": "in_progress" if state == "pending" else "completed",
                "output": {
                    "title": description[:250],
                    "summary": "\n".join(f"- **{s['name']}**: {s['state']} — {s['message']}" for s in steps)[
                        :60000
                    ]
                    or description,
                },
            }
            if state != "pending":
                payload["conclusion"] = {"success": "success", "failure": "failure"}.get(
                    state, "action_required"
                )
                if run["state"] == "cancelled":
                    payload["conclusion"] = "cancelled"
            endpoint = f"repos/{run['repo']}/check-runs"
            if match:
                payload.pop("head_sha")
                await self.request("PATCH", f"{endpoint}/{match['id']}", credential=token, json=payload)
            else:
                await self.request("POST", endpoint, credential=token, json=payload)
            # Another run's result under the old name would otherwise stay next to this
            # one. Neutral is GitHub's "does not count" conclusion; it is set only once.
            retired = {match["id"]} if match else set()
            for name, legacy in existing:
                if (
                    name != LEGACY_CHECK_NAME
                    or legacy["id"] in retired
                    or legacy.get("conclusion") == "neutral"
                ):
                    continue
                retired.add(legacy["id"])
                await self.request(
                    "PATCH",
                    f"{endpoint}/{legacy['id']}",
                    credential=token,
                    json={
                        "status": "completed",
                        "conclusion": "neutral",
                        "output": {"title": f"Renamed to {CHECK_NAME}", "summary": RETIRED_SUMMARY},
                    },
                )
        finally:
            # Short-lived and repository-scoped, and never shared with a worker.
            try:
                await self.request("DELETE", "installation/token", credential=token)
            except RuntimeError:
                pass

    # The Git Data API: what the lane fixer pushes, one object at a time, without git.

    async def create_blob(self, repo: str, data: bytes) -> str:
        """Store ``data`` as a blob (sent base64, so any bytes survive) and return its id."""
        result = await self.request(
            "POST",
            f"repos/{repo}/git/blobs",
            json={"content": base64.b64encode(data).decode(), "encoding": "base64"},
        )
        return _object_id(result, "blob", repo)

    async def create_tree(self, repo: str, base_tree: str, entries: list[dict]) -> str:
        """A tree that is ``base_tree`` with ``entries`` written over it (``sha: None``
        deletes a path); its id."""
        result = await self.request(
            "POST", f"repos/{repo}/git/trees", json={"base_tree": base_tree, "tree": entries}
        )
        return _object_id(result, "tree", repo)

    async def create_commit(self, repo: str, message: str, tree: str, parents: list[str]) -> str:
        """A commit of ``tree`` on ``parents``, authored as the token's login; its id. It
        is on no branch until a ref is moved to it."""
        result = await self.request(
            "POST", f"repos/{repo}/git/commits", json={"message": message, "tree": tree, "parents": parents}
        )
        return _object_id(result, "commit", repo)

    async def update_ref(self, repo: str, branch: str, sha: str):
        """Move ``branch`` to ``sha`` as a fast forward only. There is no way to force it:
        GitHub refuses (HTTP 422) when ``sha`` does not descend from the branch's tip."""
        await self.request(
            "PATCH",
            f"repos/{repo}/git/refs/heads/{quote(branch, safe='/')}",
            json={"sha": sha, "force": False},
        )

    async def tree_of(self, repo: str, sha: str) -> str:
        """The id of commit ``sha``'s tree."""
        commit = await self.request("GET", f"repos/{repo}/git/commits/{sha}")
        tree = (commit.get("tree") or {}).get("sha") if isinstance(commit, dict) else None
        if not isinstance(tree, str) or not tree:
            raise RuntimeError(f"GitHub returned no tree for commit {sha[:7]} of {repo}")
        return tree

    async def compare(self, repo: str, base: str, head: str) -> dict:
        """GitHub's three-dot comparison of two branches: ``ahead_by`` counts the commits
        ``head`` has that ``base`` lacks."""
        result = await self.request(
            "GET", f"repos/{repo}/compare/{quote(base, safe='/')}...{quote(head, safe='/')}"
        )
        return result if isinstance(result, dict) else {}

    async def open_pull(self, repo: str, *, head: str, base: str, title: str, body: str) -> dict:
        """Open a pull request from ``head`` to ``base`` in the same repository."""
        result = await self.request(
            "POST", f"repos/{repo}/pulls", json={"title": title, "head": head, "base": base, "body": body}
        )
        return result if isinstance(result, dict) else {}

    async def matching_branches(self, repo: str, prefix: str) -> list[str]:
        """The names of every branch starting with ``prefix``: every page, never a partial
        list (:meth:`pages` fails rather than stop short)."""
        refs = await self.pages(f"repos/{repo}/git/matching-refs/heads/{quote(prefix, safe='/')}")
        names = []
        for ref in refs:
            name = ref.get("ref") if isinstance(ref, dict) else None
            if isinstance(name, str) and name.startswith("refs/heads/"):
                names.append(name.removeprefix("refs/heads/"))
        return names

    async def close_pull(self, repo: str, number: int):
        """Close a pull request without merging it; its head branch stays."""
        await self.request("PATCH", f"repos/{repo}/pulls/{number}", json={"state": "closed"})

    async def merge_branches(self, repo: str, base: str, head: str) -> dict | None:
        """Merge ``head`` (a branch name or a commit) into the branch ``base`` on GitHub: the
        new merge commit, with its ``sha`` and ``parents``, which GitHub creates on ``base``.
        None (HTTP 204) when there was nothing to merge; HTTP 409 is a conflict."""
        return await self.request("POST", f"repos/{repo}/merges", json={"base": base, "head": head})

    async def force_update_ref(self, repo: str, branch: str, sha: str):
        """Point ``branch`` at ``sha`` with a forced ref update: the move need not be a fast
        forward, and GitHub cannot make it conditional on the branch's current tip. (Not
        :meth:`update_branch`, which merges a pull request's base into its head.)"""
        await self.request(
            "PATCH",
            f"repos/{repo}/git/refs/heads/{quote(branch, safe='/')}",
            json={"sha": sha, "force": True},
        )

    async def open_pulls_into(self, repo: str, base: str) -> list[int]:
        """The numbers of every open pull request whose base is ``base``; never a partial list."""
        pulls = await self.pages(f"repos/{repo}/pulls?state=open&base={quote(base, safe='')}")
        return [pr["number"] for pr in pulls if isinstance(pr, dict) and isinstance(pr.get("number"), int)]

    async def open_pull_for_head(self, repo: str, branch: str) -> dict | None:
        """The first open pull request whose head is ``branch`` in ``repo``, or ``None``.

        GitHub filters by ``head=<owner>:<branch>``; a head is never compared by a
        prefix, so ``my-ci/reviewers-abcdef12`` does not match another reviewer branch.
        """
        owner = repo.split("/", 1)[0]
        pulls = await self.request(
            "GET",
            f"repos/{repo}/pulls",
            params={"state": "open", "head": f"{owner}:{branch}"},
        )
        if not isinstance(pulls, list):
            raise RuntimeError(f"GitHub returned no pull request list for {branch!r} of {repo}")
        return pulls[0] if pulls and isinstance(pulls[0], dict) else None


def _object_id(result: Any, kind: str, repo: str) -> str:
    sha = result.get("sha") if isinstance(result, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError(f"GitHub returned no {kind} id for {repo}")
    return sha

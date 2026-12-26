"""Trusted fix provenance and the last gate before an automated PR merge."""

import asyncio
import re
import sqlite3
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from localci.store import Store

NEEDS_APPROVAL = "agent changes require a human with write access to approve this exact head"
UNKNOWN = "could not verify agent provenance and human approval"
SHA = re.compile("[0-9a-f]{40}")


def remember(store: "Store", repo: str, number: int, sha: str) -> None:
    """Write before publishing any ref. A lost GitHub response cannot lose this fact."""
    if not SHA.fullmatch(sha):
        raise RuntimeError("invalid agent commit")
    store.execute(
        "INSERT OR IGNORE INTO settings VALUES(?,?)",
        (f"agent_head:{repo.casefold()}:{number}:{sha}", "1"),
    )


def provenance(store: "Store", repo: str) -> dict[int, set[str]]:
    # Adopt historical attempts before relying on them. Settings outlive attempt
    # pruning, lane removal and edits to repository configuration.
    prefix = f"agent_head:{repo.casefold()}:"
    rows = store.rows(
        """SELECT number,head_after,0 AS fallback FROM lane_attempts WHERE repo=? COLLATE NOCASE
           AND kind IN ('fix','base-fix') AND (head_after!='' OR outcome='pushed')
           UNION ALL SELECT number,head,1 FROM lane_prs AS p WHERE repo=? COLLATE NOCASE
           AND (kind='base-fix' OR (fix_attempts>0 AND NOT EXISTS (
               SELECT 1 FROM lane_attempts AS a WHERE a.repo=p.repo AND a.number=p.number AND a.kind='fix'
           )))""",
        (repo, repo),
    )
    known: dict[int, set[str]] = {}
    for item in store.rows("SELECT key,value FROM settings WHERE substr(key,1,?)=?", (len(prefix), prefix)):
        number, sha = item["key"][len(prefix) :].split(":")
        if not SHA.fullmatch(sha) or item["value"] != "1":
            raise ValueError("invalid provenance")
        known.setdefault(int(number), set()).add(sha)
    for row in rows:
        number, sha = row["number"], row["head_after"]
        if row["fallback"] and number in known:
            continue
        if sha not in known.setdefault(number, set()):
            remember(store, repo, number, sha)
            known[number].add(sha)
    return known


async def requires_review(store: "Store", github, repo: str, pr: dict) -> bool:
    known = await asyncio.to_thread(provenance, store, repo)
    if not known:
        return False
    number, head = pr["number"], pr["headRefOid"]
    if not SHA.fullmatch(head):
        raise ValueError("invalid head")
    if number in known or any(head in commits for commits in known.values()):
        return True
    # Compare immutable endpoints, including for promotion snapshots and new
    # PRs opened on top of a fix. A partial GitHub comparison proves nothing.
    base = pr["baseRefOid"]
    if not SHA.fullmatch(base):
        raise ValueError("invalid base")
    comparison = await github.compare(repo, base, head)
    commits = [item["sha"] for item in comparison["commits"]]
    if (
        len(commits) != comparison["total_commits"]
        or not commits
        or commits[-1] != head
        or any(not SHA.fullmatch(sha) for sha in commits)
        or len(set(commits)) != len(commits)
    ):
        raise ValueError("incomplete comparison")
    changes = set(commits)
    if any(changes.intersection(shas) for shas in known.values()):
        return True
    # Squash and rebase replace commit IDs. Resolve the merged PR's actual
    # SHA, including a manual merge or a crash between merge and read-back.
    # A branch may have been published while the response opening its PR
    # was lost. Without an associated number we cannot rule out a squash.
    bound = {sha for source, shas in known.items() if source for sha in shas}
    if known.get(0, set()) - bound:
        raise ValueError("unresolved staging fix")
    for source in known:
        if not source:
            continue
        key = f"agent_merge:{repo.casefold()}:{source}"
        cached = await asyncio.to_thread(store.rows, "SELECT value FROM settings WHERE key=?", (key,))
        if cached:
            merged = cached[0]["value"]
        else:
            pull = await github.request("GET", f"repos/{repo}/pulls/{source}")
            if pull["merged"] is False:
                continue
            merged = pull["merge_commit_sha"]
            if pull["merged"] is not True or not SHA.fullmatch(merged):
                raise ValueError("unknown merge result")
            await asyncio.to_thread(
                store.execute, "INSERT OR IGNORE INTO settings VALUES(?,?)", (key, merged)
            )
        if not SHA.fullmatch(merged):
            raise ValueError("invalid merge result")
        if merged in changes:
            return True
    return False


async def approval_refusal(store: "Store", github, repo: str, pr: dict) -> str | None:
    try:
        if not await requires_review(store, github, repo, pr):
            return None
        number, head = pr["number"], pr["headRefOid"]
        # Also bind descendant heads to this PR before a possible squash.
        await asyncio.to_thread(remember, store, repo, number, head)
        reviews = await github.pages(f"repos/{repo}/pulls/{number}/reviews")
        # REST returns reviews chronologically. Comments do not supersede
        # decisions, but a dismissal or change request does.
        latest = {}
        for review in reviews:
            state = review["state"]
            if state in ("COMMENTED", "PENDING"):
                continue
            if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                return UNKNOWN
            user = review["user"]
            if type(user["id"]) is not int or user["id"] <= 0:
                return UNKNOWN
            latest[user["id"]] = review
        if any(review["state"] == "CHANGES_REQUESTED" for review in latest.values()):
            return NEEDS_APPROVAL
        for reviewer, review in latest.items():
            user = review["user"]
            if review["state"] != "APPROVED" or review["commit_id"] != head or user["type"] != "User":
                continue
            login = user["login"]
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", login):
                continue
            access = await github.request("GET", f"repos/{repo}/collaborators/{login}/permission")
            if (
                type(access["user"]["id"]) is int
                and access["user"]["id"] == reviewer
                and access["permission"] in ("write", "maintain", "admin")
            ):
                return None
        return NEEDS_APPROVAL
    except (RuntimeError, ValueError, TypeError, KeyError, OSError, httpx.HTTPError, sqlite3.Error):
        return UNKNOWN

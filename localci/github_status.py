"""Public GitHub incident feed, independent of the authenticated GitHub API."""

import asyncio
import json
import logging
import re
import time
from datetime import datetime

import httpx

FEED = "https://www.githubstatus.com/api/v2/incidents/unresolved.json"
INTERVAL = 300
log = logging.getLogger(__name__)


def snapshot(store):
    rows = store.rows("SELECT value FROM settings WHERE key='github_status'")
    data = json.loads(rows[0]["value"]) if rows else {"checked": 0, "incidents": []}
    return {**data, "stale": bool(data.get("error")) or time.time() - data["checked"] > INTERVAL * 2}


def incidents(payload):
    rows = payload["incidents"]
    if not isinstance(rows, list):
        raise ValueError("Invalid incident feed")
    return [
        {
            "id": item["id"],
            "name": item["name"],
            "status": item["status"],
            "impact": item["impact"],
            "started": datetime.fromisoformat(item.get("started_at") or item["created_at"]).timestamp(),
            "updated_at": item["updated_at"],
            "components": [part["name"] for part in item["components"]],
        }
        for item in rows
        if re.fullmatch(r"[a-z0-9]+", item["id"]) and not item.get("resolved_at")
    ]


async def refresh(store, client):
    try:
        response = await client.get(FEED)
        response.raise_for_status()
        data = {"checked": time.time(), "incidents": incidents(response.json())}
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        data = await asyncio.to_thread(snapshot, store)
        data["error"] = "Could not refresh GitHub Status"
    await asyncio.to_thread(
        store.execute,
        "INSERT INTO settings VALUES('github_status',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (json.dumps(data),),
    )


async def monitor(store):
    async with httpx.AsyncClient(timeout=8) as client:
        while True:
            try:
                await refresh(store, client)
            except Exception:
                log.exception("GitHub Status refresh failed")
            await asyncio.sleep(INTERVAL)


def related(status, components, evidence):
    if status["stale"] or not evidence:
        return []
    return [
        f"{evidence} · Possible impact from {item['name']}"
        for item in status["incidents"]
        if components.intersection(item["components"])
    ]


API_COMPONENTS = {"API Requests", "Pull Requests", "Git Operations"}


def pr_impact(status, github, sync_failed):
    if status["stale"]:
        return []
    notes = related(
        status, API_COMPONENTS, "Repository or PR checks could not refresh" if sync_failed else ""
    )
    if github and github["current"] and github["base_current"] and github["head_checks"] != "unverified":
        evidence = ""
        if github["actions_queued"]:
            evidence = "Hosted Actions checks are queued"
        elif not github["checks"] and not github["truncated"]:
            evidence = "No external checks reported on this head"
        notes.extend(related(status, {"Actions"}, evidence))
        failure = github["last_actions_failure"]
        if failure:
            finished = datetime.fromisoformat(failure).timestamp()
            for item in status["incidents"]:
                if "Actions" in item["components"] and finished >= item["started"]:
                    notes.append(f"A hosted check failed during {item['name']} · cause unconfirmed")
    return notes

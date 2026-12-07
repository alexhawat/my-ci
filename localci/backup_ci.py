"""Observe the primary hosted workflow before scheduling the local PR pipeline."""

import time

import httpx

from localci.github import GitHubError


async def hosted_state(github, repo, workflow, pr):
    """Match the selected workflow's latest run for this PR and head."""
    path = f"repos/{repo}/actions/workflows/{workflow}/runs"
    params = {"event": "pull_request", "head_sha": pr["head"]["sha"], "per_page": 100}
    candidates = []
    ambiguous = False
    for page in range(1, 11):
        try:
            result = await github.request("GET", path, params={**params, "page": page}, timeout=10)
        except GitHubError as exc:
            if 500 <= exc.status < 600:
                return "unavailable"
            return f"lookup error (HTTP {exc.status})"
        except httpx.TransportError:
            return "unavailable"
        runs = result.get("workflow_runs") if isinstance(result, dict) else None
        if not isinstance(runs, list):
            return "invalid Actions response"
        for run in runs:
            if run["head_sha"] != params["head_sha"] or run["event"] != "pull_request":
                continue
            refs = run["pull_requests"]
            if any(
                ref["number"] == pr["number"]
                and ref["base"]["sha"] == pr["base"]["sha"]
                and ref["base"]["ref"] == pr["base"]["ref"]
                for ref in refs
            ):
                candidates.append(run)
            elif not refs and run.get("head_branch") == pr["head"]["ref"]:
                ambiguous = True
        if len(runs) < 100 or page * 100 >= result["total_count"]:
            break
    else:
        return "incomplete Actions response"
    if not candidates:
        return "unconfirmed PR association" if ambiguous else "missing"
    latest = max(candidates, key=lambda run: run["id"])
    if latest["status"] in {"queued", "requested"}:
        return "queued"
    return latest["conclusion"] or latest["status"]


def observe(store, repo, pr, config, state, *, now=None):
    now = time.time() if now is None else now
    key = (repo, pr["number"], pr["head"]["sha"], pr["base"]["sha"], config["backup_workflow"])
    delay = config.get("backup_delay_minutes", 10)
    idle = state in {"missing", "queued", "unavailable"}
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT since,idle FROM backup_ci WHERE repo=? AND number=? AND head=? AND base=? AND workflow=?",
            key,
        ).fetchone()
        since = row["since"] if row and row["idle"] and idle else now
        ready = idle and now - since >= delay * 60
        message = f"Hosted {config['backup_workflow']}: {state}"
        if idle:
            message += (
                " · eligible for local backup" if ready else f" · waiting {delay} min before local backup"
            )
        db.execute("INSERT OR REPLACE INTO backup_ci VALUES(?,?,?,?,?,?,?,?)", (*key, since, idle, message))
    return ready

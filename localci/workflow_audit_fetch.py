"""Load repository workflow files for audits."""

from __future__ import annotations

import asyncio
import json

from fastapi import HTTPException

from localci.github import GitHubError


async def workflow_files_on_ref(github, store, name: str, ref: str) -> dict[str, str]:
    try:
        entries = await github.request("GET", f"repos/{name}/contents/.github/workflows", params={"ref": ref})
    except RuntimeError as exc:
        if "HTTP 404" not in str(exc):
            raise HTTPException(502, str(exc)) from None
        entries = []
    paths = [
        entry["path"]
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("type") == "file"
        and str(entry.get("name", "")).endswith((".yml", ".yaml"))
    ]
    files: dict[str, str] = {}
    for path in paths:
        try:
            files[path] = await github.content(name, path, ref)
        except (ValueError, KeyError, TypeError):
            files[path] = ""  # Reported as an invalid workflow.
        except GitHubError as exc:
            if exc.status == 404:
                continue
            raise HTTPException(502, str(exc)) from None
    return files


async def zizmor_config(github, name: str, ref: str) -> str | None:
    try:
        return await github.content(name, ".github/zizmor.yml", ref)
    except (ValueError, KeyError, TypeError):
        raise HTTPException(422, ".github/zizmor.yml must be a UTF-8 file") from None
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise HTTPException(502, str(exc)) from None


async def audit_repository(controller, name: str, *, ref: str | None = None) -> dict:
    def resolve_branch():
        record = controller.store.repo(name)
        return ref or json.loads(record["data"])["default_branch"]

    branch = await asyncio.to_thread(resolve_branch)
    github = controller.github
    files = await workflow_files_on_ref(github, controller.store, name, branch)
    if not files:
        raise HTTPException(404, f"No workflow files under .github/workflows on {branch}")
    config_text = await zizmor_config(github, name, branch)
    from localci.workflow_audit import build_report, save_cached

    # zizmor may take minutes; the event loop also serves the rest of the dashboard.
    report = await asyncio.to_thread(build_report, files, ref=branch, zizmor_config=config_text)
    await asyncio.to_thread(save_cached, controller.store, name, report)
    return report

"""Structured metadata attached only to application-owned service diagnostics."""

import re


def log_context(tag: str, *, run=None, repo: str = "", pr: int | None = None, merge: str = ""):
    """Build metadata from known service state, never from workflow output."""
    if run is not None:
        return {
            "event_tag": tag,
            "event_repo": run["repo"],
            "event_pr": run["pr"],
            "event_run": run["id"],
            "event_attempt": run.get("attempt"),
        }
    return {
        "event_tag": tag,
        "event_repo": repo,
        "event_pr": pr,
        "event_merge": merge
        if isinstance(merge, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", merge)
        else "",
    }

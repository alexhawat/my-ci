"""Preview whether my-ci would skip a review, from stored data only (plan 0007 D4).

The runner decides a skip inside the checkout from the pull-request snapshot and the
trusted base configuration. This module answers the same first three reasons from the
draft settings, the draft base text and the stored pull-request JSON, without a network
call or secret value. my-ci stores no diff path list, so a repository with skip globs is
answered ``skip-paths-undetermined`` rather than guessed; the runner's own skip sentences
are imported, not copied.
"""

from __future__ import annotations

import yaml

from localci.policy import (
    BOT_HOLD,
    DEPENDABOT_SKIP,
    bot_pr,
    dependabot_pr,
    take_review_skip_globs,
)
from localci.review_config import effective_review_config

REVIEW_OFF_MESSAGE = "mergeCraft review is off for this repository"
SKIP_PATHS_UNDETERMINED = "my-ci decides this when the run fetches the diff"


def _setting(settings, name: str) -> bool:
    if isinstance(settings, dict):
        return bool(settings.get(name))
    return bool(getattr(settings, name))


def _base_mapping(text: str | None) -> object:
    """The draft base text as a mapping; ``{}`` when there is no base file (as the editor API)."""
    if text is None:
        return {}
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    return {} if parsed is None else parsed


def skip_decision(settings, base_text: str | None, pull: dict) -> dict | None:
    """The skip reason my-ci would give for ``pull``, or ``None`` when it would review.

    Checked in the runner's order: review off, Dependabot, bot hold, then the trusted
    base's skip paths. The answer carries only ``code`` and ``message``; for skip globs
    the message names the globs and the sentence the page shows.
    """
    if not _setting(settings, "review"):
        return {"code": "review-off", "message": REVIEW_OFF_MESSAGE}
    if dependabot_pr(pull):
        return {"code": "dependabot", "message": DEPENDABOT_SKIP}
    if not _setting(settings, "run_bot_prs") and bot_pr(pull):
        return {"code": "bot-hold", "message": BOT_HOLD}
    base = _base_mapping(base_text)
    if not isinstance(base, dict):
        blocker = effective_review_config(base, pipeline=[], secret_names=set(), token_ceiling=None).blockers[
            0
        ]
        return {"code": blocker.code, "message": blocker.message}
    globs = take_review_skip_globs(base)
    if globs:
        listed = ", ".join(globs)
        return {
            "code": "skip-paths-undetermined",
            "message": (f"Review skipped only for these paths: {listed}; {SKIP_PATHS_UNDETERMINED}"),
        }
    return None

"""The models my-ci sends to the mergeCraft friend, and the review revision.

The keys and bounds are the friend spec §3.2 contract; the bounds are read from
``RepoConfig``'s own fields so the two halves of the contract cannot drift apart.
The review revision (spec §2) is computed from the eight review keys only, never
stored, and the audit's changed names come from one function,
:func:`changed_review_keys`.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator
from pydantic_core import PydanticUndefined

from localci.app import RepoConfig
from localci.review_config import reviewer_name
from localci.review_pipeline import pipeline_v2

# The eight stored keys a review run reads and a save may replace (spec §2).
REVIEW_KEYS: tuple[str, ...] = (
    "review",
    "review_failure_threshold",
    "ci_requires_review",
    "review_timeout",
    "review_token_ceiling",
    "publish_workflow_review",
    "run_bot_prs",
    "review_pipeline",
)


def _field_limit(name: str, attribute: str) -> Any:
    """One constraint of a ``RepoConfig`` field, so the friend model reuses it."""
    for item in RepoConfig.model_fields[name].metadata:
        value = getattr(item, attribute, None)
        if value is not None:
            return value
    return None


class MyCiSettings(BaseModel):
    """The stored review fields under the friend's camel-case keys (friend spec §3.2)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    review: bool
    failure_threshold: Literal["major", "minor", "trivial"] = Field(alias="failureThreshold")
    ci_requires_review: bool = Field(alias="ciRequiresReview")
    timeout_seconds: int = Field(
        alias="timeoutSeconds",
        ge=_field_limit("review_timeout", "ge"),
        le=_field_limit("review_timeout", "le"),
    )
    token_ceiling: int | None = Field(
        default=None,
        alias="tokenCeiling",
        strict=_field_limit("review_token_ceiling", "strict"),
        ge=_field_limit("review_token_ceiling", "ge"),
        le=_field_limit("review_token_ceiling", "le"),
    )
    publish_workflow_review: bool = Field(alias="publishWorkflowReview")
    run_bot_prs: bool = Field(alias="runBotPrs")


class MyCiPipeline(RootModel[list]):
    """A pipeline in either shape: at most 16 reviewers (friend spec §3.2, §9).

    The value is kept exactly as it was sent so a save stores the shape the client
    used (D3): shape 1 chains stay chains and shape 2 reviewers stay reviewers.
    :func:`localci.review_pipeline.pipeline_v2` validates both and is the one
    reader; the load route converts a stored either-shape pipeline to shape 2.
    """

    root: list = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def _valid(self) -> MyCiPipeline:
        try:
            pipeline_v2(self.root)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        return self


class ReviewRevisionChanged(Exception):
    """A save named a revision that is no longer the stored one.

    :class:`localci.editor_api` translates this into the ``409 stale`` answer with the
    current revision; ``persist_repo_config`` raises it before writing anything.
    """

    def __init__(self, current: str):
        super().__init__("The review settings changed since they were loaded")
        self.current = current


def _config_value(config: RepoConfig | dict, key: str) -> Any:
    """One stored value: from a ``RepoConfig``, a stored dict, or the field's default."""
    if isinstance(config, RepoConfig):
        return getattr(config, key)
    if key in config:
        return config[key]
    field = RepoConfig.model_fields[key]
    if field.default is not PydanticUndefined:
        return field.default
    # ``review_pipeline``'s default is a factory; it is the only one this module reads.
    return [] if key == "review_pipeline" else None


def settings_from_config(config: RepoConfig | dict) -> MyCiSettings:
    """The friend model of the stored review fields; a missing key takes its default."""
    return MyCiSettings(
        review=_config_value(config, "review"),
        failureThreshold=_config_value(config, "review_failure_threshold"),
        ciRequiresReview=_config_value(config, "ci_requires_review"),
        timeoutSeconds=_config_value(config, "review_timeout"),
        tokenCeiling=_config_value(config, "review_token_ceiling"),
        publishWorkflowReview=_config_value(config, "publish_workflow_review"),
        runBotPrs=_config_value(config, "run_bot_prs"),
    )


def pipeline_from_config(config: RepoConfig | dict) -> MyCiPipeline:
    """The editor's shape 2 answer for a stored pipeline in either shape (D3)."""
    stored = _config_value(config, "review_pipeline") or []
    return MyCiPipeline.model_validate(
        [reviewer.model_dump(by_alias=True) for reviewer in pipeline_v2(stored)]
    )


def review_keys(settings: MyCiSettings, pipeline: MyCiPipeline) -> dict:
    """The eight review keys, ready for ``RepoConfig`` (D6, D7)."""
    return {
        "review": settings.review,
        "review_failure_threshold": settings.failure_threshold,
        "ci_requires_review": settings.ci_requires_review,
        "review_timeout": settings.timeout_seconds,
        "review_token_ceiling": settings.token_ceiling,
        "publish_workflow_review": settings.publish_workflow_review,
        "run_bot_prs": settings.run_bot_prs,
        "review_pipeline": pipeline.model_dump(),
    }


def _review_values(config: RepoConfig | dict) -> dict:
    return {key: _config_value(config, key) for key in REVIEW_KEYS}


def review_revision(config: RepoConfig | dict) -> str:
    """The first 16 hex characters of the canonical JSON's sha256 (D6)."""
    canonical = json.dumps(_review_values(config), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _changed_reviewers(before: list, after: list) -> list[str]:
    names: list[str] = []
    for index in range(max(len(before), len(after))):
        old = before[index] if index < len(before) else None
        new = after[index] if index < len(after) else None
        if old != new:
            names.append(reviewer_name(index))
    return names


def changed_review_keys(before: RepoConfig | dict, after: RepoConfig | dict) -> list[str]:
    """The review keys a save changed, plus the derived reviewer names.

    Only key and reviewer names are returned: never a slot label, a model or a value,
    and ``review_key_updates`` never contributes (spec §2, D12).
    """
    old = _review_values(before)
    new = _review_values(after)
    changed: list[str] = []
    for key in REVIEW_KEYS:
        if old[key] == new[key]:
            continue
        changed.append(key)
        if key == "review_pipeline":
            changed.extend(_changed_reviewers(old[key], new[key]))
    return changed

"""Translate an operator's ordered reviewer chains to the offline mergeCraft roster."""

from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints


# The pinned local review image caps a dispatch at three attempts.
class ReviewSlot(BaseModel):
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    model: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*/[A-Za-z0-9][A-Za-z0-9._:/-]*$", max_length=180)
    credential: str = Field(pattern=r"^(?:[A-Z][A-Z0-9_]*_)?API_KEY$", max_length=101)


ReviewChain = Annotated[list[ReviewSlot], Field(min_length=1, max_length=3)]
BUILTIN_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "cursor": "CURSOR_API_KEY",
    "opencode": "OPENCODE_API_KEY",
    "opencode-go": "OPENCODE_GO_API_KEY",
}


def validate_pipeline(chains: list[ReviewChain]) -> list[ReviewChain]:
    for chain in chains:
        if len({(slot.model, slot.credential) for slot in chain}) != len(chain):
            raise ValueError("Choose a different model or API key for each position in a reviewer chain")
    return chains


def configure_pipeline(config: dict, chains: list, secrets: dict[str, str]) -> tuple[dict, dict]:
    """Keep trusted policies and auxiliary agents. An empty pipeline uses the base roster verbatim."""
    if not chains:
        return secrets, {}
    # Deferred: review_config reads BUILTIN_KEYS from this module.
    from localci.review_config import apply_review_pipeline

    applied = apply_review_pipeline(config, chains, set(secrets), secrets)
    if applied.blockers:
        raise ValueError(applied.blockers[0].message)
    config.update(applied.config)
    return applied.provider_env, applied.routes

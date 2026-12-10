"""Translate an operator's reviewers to the offline mergeCraft roster.

A stored pipeline has two shapes, told apart by element type (spec §9, D1):

* shape 1 is today's ``list[list[ReviewSlot]]``; a chain is one reviewer, and the
  reviewers run one after another;
* shape 2 is ``list[Reviewer]``: a reviewer names the one it runs after (or
  nothing, to run in parallel with the other first-level reviewers), and may
  carry a lens, a ``required`` flag and a timeout.

:func:`pipeline_v2` is the one reader of the stored value.  It fills shape 1's
defaults and validates both shapes against the bounds mergeCraft's roster uses,
so every pipeline my-ci stores is a valid roster (D2, D4).
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

#: The roster name pattern, as mergeCraft's ``agent_roster`` spells it.
AGENT_NAME_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"
#: The most reviewers one pipeline carries.
MAX_REVIEWERS = 16
#: The most models one reviewer chain carries.
MAX_CHAIN_SLOTS = 3
#: The secondary-reviewer timeout bounds, as mergeCraft's roster spells them.
TIMEOUT_MIN_S = 60
TIMEOUT_MAX_S = 900
#: The longest lens name a reviewer may carry.
MAX_LENS_CHARS = 80
#: The longest reviewer name, as the roster pattern spells it.
MAX_NAME_CHARS = 32


# The pinned local review image caps a dispatch at three attempts.
class ReviewSlot(BaseModel):
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    model: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*/[A-Za-z0-9][A-Za-z0-9._:/-]*$", max_length=180)
    credential: str = Field(pattern=r"^(?:[A-Z][A-Z0-9_]*_)?API_KEY$", max_length=101)


ReviewChain = Annotated[list[ReviewSlot], Field(min_length=1, max_length=MAX_CHAIN_SLOTS)]
BUILTIN_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "cursor": "CURSOR_API_KEY",
    "opencode": "OPENCODE_API_KEY",
    "opencode-go": "OPENCODE_GO_API_KEY",
}


class Reviewer(BaseModel):
    """One reviewer of a shape 2 pipeline (friend spec §9).

    The bounds are mergeCraft's roster's, so every stored pipeline is a valid
    roster: an optional agent name of at most 32 characters, one earlier reviewer
    to run after (or none), a lens or none, a ``required`` flag and a timeout of
    60-900 seconds or the default.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str | None = Field(default=None, pattern=AGENT_NAME_PATTERN, max_length=MAX_NAME_CHARS)
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    after: str | None = Field(default=None, max_length=MAX_NAME_CHARS)
    lens: str | None = Field(default=None, min_length=1, max_length=MAX_LENS_CHARS)
    required: bool = True
    timeout_seconds: int | None = Field(
        default=None, alias="timeoutSeconds", ge=TIMEOUT_MIN_S, le=TIMEOUT_MAX_S
    )
    chain: list[ReviewSlot] = Field(min_length=1, max_length=MAX_CHAIN_SLOTS)


def positions_differ(chain: list[ReviewSlot]) -> list[ReviewSlot]:
    """Refuse two positions of one chain that name the same model and credential."""
    if len({(slot.model, slot.credential) for slot in chain}) != len(chain):
        raise ValueError("Choose a different model or API key for each position in a reviewer chain")
    return chain


def validate_pipeline(chains: list[ReviewChain]) -> list[ReviewChain]:
    """Shape 1's rule: no two positions of a chain share a model and credential."""
    for chain in chains:
        positions_differ(chain)
    return chains


def positional_name(index: int) -> str:
    """How my-ci names the reviewer at *index* (friend spec §3.2)."""
    return "reviewer" if index == 0 else f"reviewer-{index + 1}"


def _reviewer_from_chain(index: int, chain: list[ReviewSlot]) -> Reviewer:
    """Read chain *index* of a shape 1 pipeline as the reviewer of shape 2 (D2)."""
    name = positional_name(index)
    return Reviewer(
        name=name,
        label=chain[0].label,
        after=positional_name(index - 1) if index else None,
        lens=None,
        required=True,
        timeoutSeconds=None,
        chain=chain,
    )


def _named_reviewers(reviewers: list[Reviewer]) -> list[str]:
    """Validate the shape 2 graph and return each reviewer's effective name."""
    names = [reviewer.name or positional_name(index) for index, reviewer in enumerate(reviewers)]
    if len(set(names)) != len(names):
        raise ValueError("reviewer names must be unique")
    seen: set[str] = set()
    for name, reviewer in zip(names, reviewers, strict=True):
        if reviewer.after is not None and reviewer.after not in seen:
            raise ValueError(f"after must name an earlier reviewer, got {reviewer.after!r}")
        positions_differ(reviewer.chain)
        seen.add(name)
    return names


def pipeline_v2(stored: object) -> list[Reviewer]:
    """Return *stored* as shape 2 reviewers, validating both shapes (D1-D4).

    An empty pipeline stays empty.  A list of lists is shape 1 and is read by the
    rule of D2.  A list of mappings is shape 2 and is only filled in.  A pipeline
    that mixes the two is refused, as are any bounds mergeCraft's roster refuses.
    """
    if stored is None:
        return []
    if not isinstance(stored, list):
        raise ValueError("a pipeline is a list of reviewers or a list of chains")
    if not stored:
        return []
    if len(stored) > MAX_REVIEWERS:
        raise ValueError(f"a pipeline carries at most {MAX_REVIEWERS} reviewers")
    lists = [item for item in stored if isinstance(item, list)]
    mappings = [item for item in stored if isinstance(item, dict)]
    if len(lists) == len(stored):
        adapter = TypeAdapter(ReviewChain)
        reviewers = []
        for index, item in enumerate(stored):
            chain = adapter.validate_python(item)
            positions_differ(chain)
            reviewers.append(_reviewer_from_chain(index, chain))
    elif len(mappings) == len(stored):
        reviewers = []
        for index, item in enumerate(stored):
            parsed = Reviewer.model_validate(item)
            reviewers.append(parsed.model_copy(update={"name": parsed.name or positional_name(index)}))
    else:
        raise ValueError("a pipeline is all reviewers or all chains, never both")
    _named_reviewers(reviewers)
    return reviewers


def validate_stored_pipeline(stored: object) -> object:
    """``RepoConfig``'s validator: check *stored* without changing the shape sent (D3)."""
    pipeline_v2(stored)
    return stored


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
    return applied.provider_env, applied.credentials

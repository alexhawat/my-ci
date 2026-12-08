"""Lane rules: which pull requests a lane takes, and what it may do with them.

A lane is a per-repository rule saved with the repository's settings. Its matchers pick
open pull requests by author and label (title and branch name only beside one of those:
the pull request's author writes them), and :class:`localci.lane_engine.LaneEngine`
retargets them to the lane's staging branch, judges them with :func:`lane_refusal` and
merges the green ones there. The ``fix`` and ``promote`` sections are stored and
validated here but not acted on yet.
"""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from localci.auto_merge import PASSING, check_outcomes, head_refusal, normalize_prefix

MAX_LANES = 4
RESERVED_PREFIXES = ("promote/", "lane-fix/", "lane-sync/")
LANE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
BRANCH_HELP = "Enter a valid git branch name"
# Characters git refuses anywhere in a ref name (git check-ref-format).
BRANCH_FORBIDDEN = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


def valid_branch(name: str) -> bool:
    """Whether ``git check-ref-format --branch`` accepts ``name``."""
    if not name or name == "@" or name.startswith("-") or name.endswith("."):
        return False
    if BRANCH_FORBIDDEN.search(name) or ".." in name or "@{" in name:
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/"))


def has_backreference(pattern: str) -> bool:
    """Whether a compiled-clean pattern refers back to a group (``\\1``, ``(?P=name)``).
    A backslash and three octal digits is a character, not a reference."""
    position, in_class = 0, False
    while position < len(pattern):
        char = pattern[position]
        if char == "\\":
            escaped = pattern[position + 1 : position + 4]
            if not in_class and escaped[:1] in set("123456789"):
                if not re.fullmatch(r"[0-7]{3}", escaped):
                    return True
            position += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
            # A ] straight after [ or [^ is a literal, not the end of the class.
            position += 1
            if pattern.startswith("^", position):
                position += 1
            if pattern.startswith("]", position):
                position += 1
            continue
        elif pattern.startswith("(?P=", position):
            return True
        position += 1
    return False


class LaneMatch(BaseModel):
    """One matcher: every field given must hold."""

    # Exact GitHub logins, compared casefolded; a bot is ``name[bot]``.
    authors: list[str] = Field(default_factory=list, max_length=20)
    # The pull request carries every one of them.
    labels: list[str] = Field(default_factory=list, max_length=5)
    title_regex: str = Field(default="", max_length=200)  # re.search on the title
    head_prefix: str = Field(default="", max_length=100)  # headRefName.startswith

    @field_validator("title_regex")
    @classmethod
    def pattern(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error:
            raise ValueError("title_regex is not a valid regular expression") from None
        if has_backreference(value):
            raise ValueError("title_regex may not use backreferences")
        return value

    @model_validator(mode="after")
    def origin(self):
        if not (self.authors or self.labels or self.title_regex or self.head_prefix):
            raise ValueError("A matcher needs at least one of authors, labels, title_regex or head_prefix")
        if not (self.authors or self.labels):
            # policy.dependabot_pr: only the author proves where a pull request came from.
            raise ValueError(
                "Title and branch name are written by the pull request's author; add an author or a label"
            )
        return self


class LaneGreen(BaseModel):
    # Check and status names a routed pull request does not need to pass.
    ignore_checks: list[str] = Field(default_factory=list, max_length=30)


class LaneMerge(BaseModel):
    method: Literal["merge", "squash", "rebase"] = "squash"
    delete_branch: bool = True


class LaneFix(BaseModel):
    enabled: bool = False
    max_attempts: int = Field(default=3, ge=1, le=5)  # fix attempts per pull request
    max_usd_per_attempt: float = Field(default=2.0, ge=0.1, le=5)
    daily_usd: float = Field(default=10.0, ge=0, le=100)  # per lane, UTC day
    deny_paths: list[str] = Field(default_factory=lambda: [".github/workflows/"])
    max_files: int = Field(default=30, ge=1, le=100)
    max_bytes: int = Field(default=200_000, ge=1, le=1_000_000)  # sum of new file contents
    base_wide_threshold: int = Field(default=3, ge=2, le=20)

    @field_validator("deny_paths")
    @classmethod
    def prefixes(cls, values: list[str]) -> list[str]:
        return [normalize_prefix(value) for value in values]


class LanePromote(BaseModel):
    enabled: bool = False
    every_hours: int = Field(default=6, ge=1, le=168)
    method: Literal["merge", "squash", "rebase"] = "merge"
    auto_merge: bool = False


class LaneConfig(BaseModel):
    id: str
    enabled: bool = False
    paused: bool = False
    staging_branch: str = Field(min_length=1, max_length=100)
    target_branch: str = Field(default="", max_length=100)  # empty: the default branch
    create_branch: bool = True
    match: list[LaneMatch] = Field(min_length=1, max_length=8)  # any one of them
    green: LaneGreen = Field(default_factory=LaneGreen)
    merge: LaneMerge = Field(default_factory=LaneMerge)
    fix: LaneFix = Field(default_factory=LaneFix)
    promote: LanePromote = Field(default_factory=LanePromote)

    @field_validator("id")
    @classmethod
    def lane_id(cls, value: str) -> str:
        if not LANE_ID.fullmatch(value):
            raise ValueError(
                "Lane ids are 1 to 31 lowercase letters, digits or hyphens, starting with a letter or digit"
            )
        return value

    @field_validator("staging_branch")
    @classmethod
    def staging(cls, value: str) -> str:
        if not valid_branch(value):
            raise ValueError(BRANCH_HELP)
        return value

    @field_validator("target_branch")
    @classmethod
    def target(cls, value: str) -> str:
        if value and not valid_branch(value):
            raise ValueError(BRANCH_HELP)
        return value

    @model_validator(mode="after")
    def branches(self):
        if self.staging_branch.startswith(RESERVED_PREFIXES):
            raise ValueError(
                "Staging branch names starting with promote/, lane-fix/ or lane-sync/ are reserved for my-ci"
            )
        # An empty target is the default branch, which only the engine knows; it refuses that case.
        if self.staging_branch == self.target_branch:
            raise ValueError("The staging branch must differ from the target branch")
        return self


class LaneSettings(BaseModel):
    """Global lane options; the rules themselves live in each repository's config."""

    interval_seconds: int = Field(default=60, ge=30, le=3600)


def validate_lanes(lanes: list[LaneConfig]) -> list[LaneConfig]:
    """Refuse two lanes of one repository with one id or one staging branch."""
    ids: set[str] = set()
    branches: set[str] = set()
    for lane in lanes:
        if lane.id in ids:
            raise ValueError(f"Two lanes use the id {lane.id}")
        if lane.staging_branch in branches:
            raise ValueError(f"Two lanes use the staging branch {lane.staging_branch}")
        ids.add(lane.id)
        branches.add(lane.staging_branch)
    return lanes


def repo_lanes(config: dict) -> list[dict]:
    """The saved lanes of a repository with defaults filled in. Unreadable lanes are no
    lanes: one bad entry refuses the whole list, never a part of it, and a stored config
    that is not an object has none."""
    if not isinstance(config, dict):
        return []
    value = config.get("lanes")
    if not isinstance(value, list) or len(value) > MAX_LANES:
        return []
    try:
        lanes = validate_lanes([LaneConfig.model_validate(lane) for lane in value])
    except ValueError:  # pydantic's ValidationError included
        return []
    return [lane.model_dump() for lane in lanes]


def author_login(pr: dict) -> str:
    """The author's login as lanes name it: GraphQL returns a bot's login without the
    ``[bot]`` suffix. Only a ``Bot`` can carry the suffix, so a user account named like
    one matches nothing."""
    author = pr.get("author") or {}
    login = author.get("login") or ""
    bot = author.get("__typename") == "Bot"
    if login.casefold().endswith("[bot]"):
        return login if bot else ""
    return f"{login}[bot]" if bot and login else login


def matches(pr: dict, match: dict) -> bool:
    if match["authors"]:
        login = author_login(pr).casefold()
        if not login or login not in {author.casefold() for author in match["authors"]}:
            return False
    labels = {(label or {}).get("name") for label in (pr.get("labels") or {}).get("nodes") or []}
    if not set(match["labels"]) <= labels:
        return False
    if match["title_regex"] and not re.search(match["title_regex"], pr.get("title") or ""):
        return False
    return (pr.get("headRefName") or "").startswith(match["head_prefix"])


def lane_for(pr: dict, lanes: list[dict]) -> dict | None:
    """The first enabled lane, in configured order, one of whose matchers holds for the
    pull request. Reads only its author, labels, title and head branch name."""
    return next(
        (lane for lane in lanes if lane["enabled"] and any(matches(pr, match) for match in lane["match"])),
        None,
    )


def lane_refusal(
    pr: dict,
    lane: dict,
    *,
    repo: str,
    repository: dict,
    local: str | None = None,
    require_my_ci: bool = False,
) -> str | None:
    """Why the lane must not merge this routed pull request into its staging branch, or
    None when it may: it must target the staging branch, then pass the gate auto-merge
    uses (:func:`localci.auto_merge.head_refusal`) with the lane's merge method and
    without the checks the lane ignores. ``local`` and ``require_my_ci`` are as for
    auto-merge, with the staging branch's tip as the base my-ci's run must be of."""
    staging = lane["staging_branch"]
    if pr.get("baseRefName") != staging:
        return f"targets {pr.get('baseRefName') or 'an unknown branch'}, not the staging branch {staging}"
    return head_refusal(
        pr,
        repo=repo,
        repository=repository,
        method=lane["merge"]["method"],
        ignore=frozenset(lane["green"]["ignore_checks"]),
        local=local,
        require_my_ci=require_my_ci,
    )


def lane_state(pr: dict, lane: dict, refusal: str | None) -> tuple[str, str]:
    """The state and reason of a routed pull request, from :func:`lane_refusal`'s answer.
    ``red`` only when a check the lane requires failed, or GitHub reports a conflict;
    anything still unknown (a draft, pending checks, an incomplete list) is ``waiting``."""
    if refusal is None:
        return "green", "ready to merge"
    if refusal == "GitHub reports it CONFLICTING":
        return "red", refusal
    if refusal.startswith("checks pending or failing: "):
        failing = failing_checks(pr, lane)
        if failing:
            return "red", "checks failing: " + ", ".join(failing)
    return "waiting", refusal


def failing_checks(pr: dict, lane: dict) -> list[str]:
    """The checks of the pull request's head that finished without passing, except those
    the lane ignores, as ``"<name> <outcome>"`` sorted."""
    ignore = set(lane["green"]["ignore_checks"])
    outcomes, _ = check_outcomes(pr)
    return sorted(
        {
            f"{name or '?'} {outcome.lower()}"
            for name, outcome in outcomes
            if name not in ignore and outcome not in PASSING and outcome != "PENDING"
        }
    )

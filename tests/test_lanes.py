"""Lane rules (spec §2) and matching (spec §6): models, validators, ``repo_lanes`` and ``lane_for``.

``localci.lanes`` is imported inside each test so that this module still collects, and the
rest of the suite still runs, before the module exists.
"""

import pytest
from pydantic import ValidationError

AUTHOR_ONLY = "Title and branch name are written by the pull request's author; add an author or a label"
EMPTY_MATCHER = "A matcher needs at least one of authors, labels, title_regex or head_prefix"
RESERVED = "Staging branch names starting with promote/, lane-fix/ or lane-sync/ are reserved for my-ci"
SAME_BRANCH = "The staging branch must differ from the target branch"
BAD_REGEX = "title_regex is not a valid regular expression"
BACKREFERENCE = "title_regex may not use backreferences"
BAD_ID = "Lane ids are 1 to 31 lowercase letters, digits or hyphens, starting with a letter or digit"
BAD_BRANCH = "Enter a valid git branch name"


def lane(**fields) -> dict:
    return {
        "id": "deps",
        "enabled": True,
        "staging_branch": "dep_test",
        "match": [{"authors": ["dependabot[bot]"]}],
        **fields,
    }


def refusal(model, data) -> str:
    """The single validation message pydantic reports, without its ``Value error, `` prefix."""
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    (error,) = caught.value.errors()
    return error["msg"].removeprefix("Value error, ")


def pr(
    *,
    login="dependabot",
    typename="Bot",
    labels=(),
    title="Bump x from 1 to 2",
    head="dependabot/pip/x-2",
) -> dict:
    return {
        "number": 1,
        "title": title,
        "headRefName": head,
        "author": None if login is None else {"login": login, "__typename": typename},
        "labels": {"nodes": [{"name": name} for name in labels]},
    }


# ---------------------------------------------------------------- models and defaults


def test_a_minimal_lane_takes_the_spec_defaults():
    from localci.lanes import LaneConfig

    value = LaneConfig.model_validate(lane(enabled=False)).model_dump()
    assert value == {
        "id": "deps",
        "enabled": False,
        "paused": False,
        "hourly_dependabot": False,
        "dependabot_auto_merge": False,
        "staging_branch": "dep_test",
        "target_branch": "",
        "create_branch": True,
        "match": [{"authors": ["dependabot[bot]"], "labels": [], "title_regex": "", "head_prefix": ""}],
        "green": {"ignore_checks": []},
        "merge": {"method": "squash", "delete_branch": True},
        "fix": {
            "enabled": False,
            "max_attempts": 3,
            "max_usd_per_attempt": 2.0,
            "daily_usd": 10.0,
            "deny_paths": [".github/workflows/"],
            "max_files": 30,
            "max_bytes": 200_000,
            "base_wide_threshold": 3,
            "precedents": "off",
        },
        "promote": {"enabled": False, "every_hours": 6, "method": "merge", "auto_merge": False},
    }


def test_the_reference_example_lane_is_accepted():
    from localci.lanes import LaneConfig

    value = LaneConfig.model_validate(
        {
            "id": "deps",
            "enabled": True,
            "staging_branch": "dep_test",
            "match": [{"authors": ["dependabot[bot]"]}, {"labels": ["refactor"]}],
            "green": {"ignore_checks": ["mergecraft review", "mergecraft-approval"]},
            "merge": {"method": "squash", "delete_branch": True},
            "fix": {"enabled": True, "max_attempts": 3},
            "promote": {"enabled": True, "every_hours": 6, "method": "merge"},
        }
    )
    assert value.match[1].labels == ["refactor"]
    assert value.green.ignore_checks == ["mergecraft review", "mergecraft-approval"]


# ---------------------------------------------------------------- matcher refusals


@pytest.mark.parametrize(
    "match",
    [
        {"title_regex": "^Bump "},
        {"head_prefix": "dependabot/"},
        {"title_regex": "^Bump ", "head_prefix": "dependabot/"},
    ],
)
def test_a_matcher_of_author_written_text_only_is_refused(match):
    from localci.lanes import LaneMatch

    assert refusal(LaneMatch, match) == AUTHOR_ONLY


@pytest.mark.parametrize(
    "match",
    [
        {"authors": ["dependabot[bot]"], "title_regex": "^Bump "},
        {"labels": ["refactor"], "head_prefix": "refactor/"},
    ],
)
def test_text_matchers_are_accepted_beside_an_author_or_label(match):
    from localci.lanes import LaneMatch

    assert LaneMatch.model_validate(match).model_dump()["title_regex"] == match.get("title_regex", "")


@pytest.mark.parametrize("match", [{}, {"authors": [], "labels": [], "title_regex": "", "head_prefix": ""}])
def test_an_empty_matcher_is_refused(match):
    from localci.lanes import LaneMatch

    assert refusal(LaneMatch, match) == EMPTY_MATCHER


def test_a_lane_without_matchers_is_refused():
    from localci.lanes import LaneConfig

    assert refusal(LaneConfig, lane(match=[])) == "List should have at least 1 item after validation, not 0"


@pytest.mark.parametrize("pattern", ["(", "[a-", "*x", "(?P<x>a"])
def test_an_invalid_title_regex_is_refused(pattern):
    from localci.lanes import LaneMatch

    assert refusal(LaneMatch, {"authors": ["a"], "title_regex": pattern}) == BAD_REGEX


@pytest.mark.parametrize("pattern", [r"(a)\1", r"(?P<x>a)(?P=x)", r"(a)(b)\2"])
def test_a_title_regex_with_backreferences_is_refused(pattern):
    from localci.lanes import LaneMatch

    assert refusal(LaneMatch, {"authors": ["a"], "title_regex": pattern}) == BACKREFERENCE


# ---------------------------------------------------------------- lane refusals


@pytest.mark.parametrize(
    "staging",
    ["promote/x", "promote/dep_test-20261207-0000", "lane-fix/deps-1", "lane-sync/dep_test-20261207-0000"],
)
def test_reserved_staging_prefixes_are_refused(staging):
    from localci.lanes import LaneConfig

    assert refusal(LaneConfig, lane(staging_branch=staging)) == RESERVED


def test_staging_equal_to_target_is_refused():
    from localci.lanes import LaneConfig

    assert refusal(LaneConfig, lane(staging_branch="main", target_branch="main")) == SAME_BRANCH


@pytest.mark.parametrize("value", ["", "Deps", "-deps", "deps_1", "deps.1", "d" * 32, "dé"])
def test_lane_id_format(value):
    from localci.lanes import LaneConfig

    assert refusal(LaneConfig, lane(id=value)) == BAD_ID


@pytest.mark.parametrize("value", ["d", "0", "deps-2", "d" * 31])
def test_valid_lane_ids(value):
    from localci.lanes import LaneConfig

    assert LaneConfig.model_validate(lane(id=value)).id == value


@pytest.mark.parametrize(
    "branch",
    [
        "dep test",
        "a..b",
        "x.lock",
        "a~b",
        "a^b",
        "a:b",
        "a?b",
        "a*b",
        "a[b",
        "/x",
        "x/",
        "x.",
        "a//b",
        "@",
        "a@{b",
        "a\\b",
        "-x",
        "a\x01b",
        ".x",
        "a/.b",
    ],
)
def test_staging_and_target_branches_follow_git_ref_rules(branch):
    from localci.lanes import LaneConfig

    assert refusal(LaneConfig, lane(staging_branch=branch)) == BAD_BRANCH
    assert refusal(LaneConfig, lane(target_branch=branch)) == BAD_BRANCH


@pytest.mark.parametrize("branch", ["dep_test", "staging/deps", "release-1.2", "a" * 100])
def test_valid_branch_names(branch):
    from localci.lanes import LaneConfig

    assert LaneConfig.model_validate(lane(staging_branch=branch)).staging_branch == branch


def test_staging_branch_length():
    from localci.lanes import LaneConfig

    assert refusal(LaneConfig, lane(staging_branch="a" * 101)) == "String should have at most 100 characters"


def test_squash_and_rebase_promotion_are_accepted():
    from localci.lanes import LaneConfig

    for method in ("merge", "squash", "rebase"):
        assert LaneConfig.model_validate(lane(promote={"method": method})).promote.method == method
    assert (
        refusal(LaneConfig, lane(promote={"method": "octopus"}))
        == "Input should be 'merge', 'squash' or 'rebase'"
    )
    assert (
        refusal(LaneConfig, lane(merge={"method": "octopus"}))
        == "Input should be 'merge', 'squash' or 'rebase'"
    )


def test_deny_paths_are_normalised_like_the_auto_merge_prefix():
    from localci.lanes import LaneFix

    assert LaneFix.model_validate({"deny_paths": ["./scripts", "/.github/workflows"]}).deny_paths == [
        "scripts/",
        ".github/workflows/",
    ]
    assert (
        refusal(LaneFix, {"deny_paths": ["../etc"]})
        == "Use a plain repository directory, such as execution_files/"
    )
    assert (
        refusal(LaneFix, {"deny_paths": ["a\\b"]})
        == "Use a repository path with forward slashes, such as execution_files/"
    )


# ---------------------------------------------------------------- numeric and length bounds


@pytest.mark.parametrize(
    ("model", "field", "low", "high"),
    [
        ("LaneFix", "max_attempts", 1, 5),
        ("LaneFix", "max_usd_per_attempt", 0.1, 5),
        ("LaneFix", "daily_usd", 0, 100),
        ("LaneFix", "max_files", 1, 100),
        ("LaneFix", "max_bytes", 1, 1_000_000),
        ("LaneFix", "base_wide_threshold", 2, 20),
        ("LanePromote", "every_hours", 1, 168),
    ],
)
def test_numeric_bounds(model, field, low, high):
    from localci import lanes

    cls = getattr(lanes, model)
    assert getattr(cls.model_validate({field: low}), field) == low
    assert getattr(cls.model_validate({field: high}), field) == high
    below = low - 1 if isinstance(low, int) else round(low - 0.01, 2)
    above = high + 1 if isinstance(high, int) else high + 0.01
    assert refusal(cls, {field: below}) == f"Input should be greater than or equal to {low}"
    assert refusal(cls, {field: above}) == f"Input should be less than or equal to {high}"


@pytest.mark.parametrize(
    ("model", "data", "message"),
    [
        (
            "LaneMatch",
            {"authors": [f"u{n}" for n in range(21)]},
            "List should have at most 20 items after validation, not 21",
        ),
        (
            "LaneMatch",
            {"labels": [f"l{n}" for n in range(6)]},
            "List should have at most 5 items after validation, not 6",
        ),
        (
            "LaneMatch",
            {"authors": ["a"], "title_regex": "x" * 201},
            "String should have at most 200 characters",
        ),
        (
            "LaneMatch",
            {"authors": ["a"], "head_prefix": "x" * 101},
            "String should have at most 100 characters",
        ),
        (
            "LaneGreen",
            {"ignore_checks": [f"c{n}" for n in range(31)]},
            "List should have at most 30 items after validation, not 31",
        ),
        (
            "LaneConfig",
            lane(match=[{"authors": [f"u{n}"]} for n in range(9)]),
            "List should have at most 8 items after validation, not 9",
        ),
    ],
)
def test_length_bounds(model, data, message):
    from localci import lanes

    assert refusal(getattr(lanes, model), data) == message


def test_length_bounds_at_the_limit_are_accepted():
    from localci.lanes import LaneConfig, LaneGreen, LaneMatch

    LaneMatch.model_validate({"authors": [f"u{n}" for n in range(20)], "labels": [f"l{n}" for n in range(5)]})
    LaneMatch.model_validate({"authors": ["a"], "title_regex": "x" * 200, "head_prefix": "x" * 100})
    LaneGreen.model_validate({"ignore_checks": [f"c{n}" for n in range(30)]})
    LaneConfig.model_validate(lane(match=[{"authors": [f"u{n}"]} for n in range(8)]))


# ---------------------------------------------------------------- lists of lanes


def test_two_lanes_with_one_id_are_refused():
    from localci.lanes import LaneConfig, validate_lanes

    lanes = [LaneConfig.model_validate(lane()), LaneConfig.model_validate(lane(staging_branch="other"))]
    with pytest.raises(ValueError) as caught:
        validate_lanes(lanes)
    assert str(caught.value) == "Two lanes use the id deps"


def test_two_lanes_with_one_staging_branch_are_refused():
    from localci.lanes import LaneConfig, validate_lanes

    lanes = [LaneConfig.model_validate(lane()), LaneConfig.model_validate(lane(id="refactors"))]
    with pytest.raises(ValueError) as caught:
        validate_lanes(lanes)
    assert str(caught.value) == "Two lanes use the staging branch dep_test"


def test_distinct_lanes_pass_through_unchanged():
    from localci.lanes import LaneConfig, validate_lanes

    lanes = [LaneConfig.model_validate(lane()), LaneConfig.model_validate(lane(id="b", staging_branch="b"))]
    assert validate_lanes(lanes) == lanes


@pytest.mark.parametrize(
    ("lanes", "message"),
    [
        ([lane(), lane(staging_branch="other")], "Two lanes use the id deps"),
        ([lane(), lane(id="refactors")], "Two lanes use the staging branch dep_test"),
        (
            [lane(id=f"l{n}", staging_branch=f"s{n}") for n in range(5)],
            "List should have at most 4 items after validation, not 5",
        ),
    ],
)
def test_repo_config_validates_its_lanes(lanes, message):
    from localci.app import RepoConfig

    assert refusal(RepoConfig, {"lanes": lanes}) == message


def test_repo_config_defaults_to_no_lanes_and_accepts_watch_only_with_lanes():
    from localci.app import RepoConfig

    assert RepoConfig().model_dump()["lanes"] == []
    config = RepoConfig.model_validate({"watch_only": True, "lanes": [lane()]})
    assert config.model_dump()["lanes"][0]["staging_branch"] == "dep_test"


# ---------------------------------------------------------------- repo_lanes


def test_repo_lanes_returns_validated_lanes_with_defaults():
    from localci.lanes import repo_lanes

    (value,) = repo_lanes({"lanes": [lane()]})
    assert value["id"] == "deps" and value["target_branch"] == "" and value["merge"]["method"] == "squash"
    assert value["match"] == [
        {"authors": ["dependabot[bot]"], "labels": [], "title_regex": "", "head_prefix": ""}
    ]


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"lanes": None},
        {"lanes": "deps"},
        {"lanes": {"id": "deps"}},
        {"lanes": [lane(id="Bad")]},
        {"lanes": [lane(), lane(match=[{"title_regex": "x"}], id="b", staging_branch="b")]},
        {"lanes": [lane(), lane(staging_branch="other")]},  # Duplicate ids.
        {"lanes": [lane(), lane(id="b")]},  # Duplicate staging branches.
        {"lanes": [lane(id=f"l{n}", staging_branch=f"s{n}") for n in range(5)]},
    ],
)
def test_repo_lanes_is_empty_for_an_unreadable_stored_value(config):
    from localci.lanes import repo_lanes

    assert repo_lanes(config) == []


# ---------------------------------------------------------------- lane_for


def lanes_of(*values: dict) -> list[dict]:
    from localci.lanes import repo_lanes

    result = repo_lanes({"lanes": list(values)})
    assert len(result) == len(values)
    return result


def matched(pr_value: dict, *values: dict) -> str | None:
    from localci.lanes import lane_for

    found = lane_for(pr_value, lanes_of(*values))
    return None if found is None else found["id"]


@pytest.mark.parametrize(
    ("login", "typename", "author", "expected"),
    [
        # GraphQL returns Bot logins without the [bot] suffix.
        ("dependabot", "Bot", "dependabot[bot]", "deps"),
        ("dependabot[bot]", "Bot", "dependabot[bot]", "deps"),
        ("Dependabot", "Bot", "DEPENDABOT[bot]", "deps"),
        # A user account cannot pass for the bot by its name.
        ("dependabot", "User", "dependabot[bot]", None),
        ("dependabot[bot]", "User", "dependabot[bot]", None),
        # The configured author names the bot's suffixed login, not the bare name.
        ("dependabot", "Bot", "dependabot", None),
        ("Octo-Cat", "User", "octo-cat", "deps"),
        ("octo-cat", "User", "Octo-Cat", "deps"),
        ("someone", "User", "octo-cat", None),
        (None, None, "octo-cat", None),  # Deleted account: GraphQL returns no author.
    ],
)
def test_authors_compare_casefolded_with_the_bot_suffix(login, typename, author, expected):
    assert matched(pr(login=login, typename=typename), lane(match=[{"authors": [author]}])) == expected


def test_all_fields_of_one_matcher_must_hold():
    rule = lane(
        match=[
            {
                "authors": ["dependabot[bot]"],
                "labels": ["dependencies", "python"],
                "title_regex": "^Bump ",
                "head_prefix": "dependabot/pip/",
            }
        ]
    )
    full = {"labels": ("dependencies", "python", "extra")}
    assert matched(pr(**full), rule) == "deps"
    assert matched(pr(labels=("dependencies",)), rule) is None  # Every listed label.
    assert matched(pr(**full, title="Update x"), rule) is None
    assert matched(pr(**full, head="dependabot/npm_and_yarn/x"), rule) is None
    assert matched(pr(**full, login="someone", typename="User"), rule) is None


def test_title_regex_searches_anywhere():
    rule = lane(match=[{"authors": ["dependabot[bot]"], "title_regex": "from [0-9]+"}])
    assert matched(pr(title="Bump x from 1 to 2"), rule) == "deps"
    assert matched(pr(title="Bump x"), rule) is None


def test_labels_alone_match():
    rule = lane(match=[{"labels": ["refactor"]}])
    assert matched(pr(login="someone", typename="User", labels=("refactor",)), rule) == "deps"
    assert matched(pr(login="someone", typename="User"), rule) is None


def test_any_matcher_of_a_lane_is_enough():
    rule = lane(match=[{"authors": ["dependabot[bot]"]}, {"labels": ["refactor"]}])
    assert matched(pr(), rule) == "deps"
    assert matched(pr(login="someone", typename="User", labels=("refactor",)), rule) == "deps"
    assert matched(pr(login="someone", typename="User"), rule) is None


def test_the_first_matching_lane_in_configured_order_wins():
    first = lane(id="first", staging_branch="s1", match=[{"labels": ["refactor"]}])
    second = lane(id="second", staging_branch="s2")
    both = pr(labels=("refactor",))
    assert matched(both, first, second) == "first"
    assert matched(both, second, first) == "second"
    assert matched(pr(), first, second) == "second"


def test_a_disabled_lane_never_matches():
    off = lane(id="off", staging_branch="s1", enabled=False)
    on = lane(id="on", staging_branch="s2")
    assert matched(pr(), off) is None
    assert matched(pr(), off, on) == "on"


def test_lane_for_returns_the_lane_it_was_given():
    from localci.lanes import lane_for

    lanes = lanes_of(lane())
    assert lane_for(pr(), lanes) is lanes[0]
    assert lane_for(pr(), []) is None


def test_lane_for_does_not_read_unrelated_fields():
    """Pure: it decides from author, labels, title and head branch name only."""
    value = pr()
    value.update(baseRefName="release", isDraft=True, isCrossRepository=True)
    assert matched(value, lane()) == "deps"


def test_lane_settings_bounds():
    from localci.lanes import LaneSettings

    assert LaneSettings().model_dump() == {"interval_seconds": 60}
    assert LaneSettings(interval_seconds=30).interval_seconds == 30
    assert LaneSettings(interval_seconds=3600).interval_seconds == 3600
    assert refusal(LaneSettings, {"interval_seconds": 29}) == "Input should be greater than or equal to 30"
    assert refusal(LaneSettings, {"interval_seconds": 3601}) == "Input should be less than or equal to 3600"


# ---------------------------------------------------------------- WV fixes (L2)


@pytest.mark.parametrize("config", [None, [], "lanes", 3, [{"lanes": [lane()]}]])
def test_repo_lanes_is_empty_for_a_stored_config_that_is_not_an_object(config):
    from localci.lanes import repo_lanes

    assert repo_lanes(config) == []  # type: ignore[arg-type]

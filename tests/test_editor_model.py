"""The editor's Pydantic models and the review revision (spec §2, §3, friend spec §3.2).

``localci.editor_model`` owns the two models my-ci sends to the friend app, both
conversions, ``review_revision`` and ``changed_review_keys``.  The bounds are the
``RepoConfig`` fields, not copies, and every test here passes from W3 on.
"""

import json
import re

import pytest
from pydantic import SecretStr, ValidationError

from localci.app import RepoConfig

SECRET = "synthetic-review-key"
SETTINGS_KEYS = [
    "review",
    "failureThreshold",
    "ciRequiresReview",
    "timeoutSeconds",
    "tokenCeiling",
    "publishWorkflowReview",
    "runBotPrs",
]
REVIEW_KEYS = [
    "review",
    "review_failure_threshold",
    "ci_requires_review",
    "review_timeout",
    "review_token_ceiling",
    "publish_workflow_review",
    "run_bot_prs",
    "review_pipeline",
]
REVIEW_DEFAULTS = {
    "review": False,
    "review_failure_threshold": "major",
    "ci_requires_review": False,
    "review_timeout": 3000,
    "review_token_ceiling": None,
    "publish_workflow_review": False,
    "run_bot_prs": False,
    "review_pipeline": [],
}


def slot(model="openai/gpt-5", credential="OPENAI_API_KEY", label="Primary"):
    return {"label": label, "model": model, "credential": credential}


def chain(*slots):
    return list(slots)


def reviewers(count, positions=1):
    """``count`` shape 2 reviewers, sequential with the default names and options."""
    chains_ = chains(count, positions=positions)
    return [
        {
            "name": "reviewer" if index == 0 else f"reviewer-{index + 1}",
            "label": chain_[0]["label"],
            "after": None if index == 0 else ("reviewer" if index == 1 else f"reviewer-{index}"),
            "lens": None,
            "required": True,
            "timeoutSeconds": None,
            "chain": chain_,
        }
        for index, chain_ in enumerate(chains_)
    ]


def chains(count, positions=1):
    """``count`` chains of ``positions`` slots, all distinct within a chain."""
    models = [("openai/gpt-5", "OPENAI_API_KEY"), ("anthropic/claude-sonnet-4", "ANTHROPIC_API_KEY")]
    backup = ("anthropic/claude-haiku-4", "CURSOR_API_KEY")
    available = [*models, backup, ("google/gemini-2", "GEMINI_API_KEY")]
    if positions > len(available):
        raise ValueError("fixture has distinct slots for at most four positions")
    return [chain(*[slot(*available[position]) for position in range(positions)]) for _ in range(count)]


def round_trip(config: RepoConfig) -> dict:
    from localci.editor_model import pipeline_from_config, review_keys, settings_from_config

    return review_keys(settings_from_config(config), pipeline_from_config(config))


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"review": False}, id="review-off"),
        pytest.param({"review": True}, id="review-on"),
        pytest.param({"review_failure_threshold": "major"}, id="threshold-major"),
        pytest.param({"review_failure_threshold": "trivial"}, id="threshold-trivial"),
        pytest.param({"ci_requires_review": False}, id="ci-prerequisite-off"),
        pytest.param({"review_timeout": 60}, id="timeout-low"),
        pytest.param({"review_timeout": 3000}, id="timeout-high"),
        pytest.param({"review_token_ceiling": 1}, id="ceiling-low"),
        pytest.param({"review_token_ceiling": 100_000_000}, id="ceiling-high"),
        pytest.param({"publish_workflow_review": False}, id="workflow-review-off"),
        pytest.param({"publish_workflow_review": True}, id="workflow-review-on"),
        pytest.param({"run_bot_prs": False}, id="bot-prs-off"),
        pytest.param({"run_bot_prs": True}, id="bot-prs-on"),
        pytest.param({"review_pipeline": reviewers(1)}, id="pipeline-one-chain"),
        pytest.param({"review_pipeline": reviewers(16, positions=3)}, id="pipeline-max-chains"),
    ],
)
def test_round_trip_reproduces_every_review_key(changes):
    config = RepoConfig(**changes)
    update = round_trip(config)
    assert sorted(update) == sorted(REVIEW_KEYS)
    restored = RepoConfig(**{**REVIEW_DEFAULTS, **update})
    for key in REVIEW_KEYS:
        assert restored.model_dump()[key] == config.model_dump()[key], key


def test_round_trip_keeps_a_null_ceiling():
    update = round_trip(RepoConfig(review=True, review_token_ceiling=None))
    assert update["review_token_ceiling"] is None


def test_settings_use_the_friends_camel_case_keys():
    from localci.editor_model import settings_from_config

    settings = settings_from_config(RepoConfig(review=True, review_timeout=1200))
    assert sorted(settings.model_dump(by_alias=True)) == sorted(SETTINGS_KEYS)
    assert settings.model_dump(by_alias=True)["timeoutSeconds"] == 1200


def test_settings_from_a_stored_config_take_repo_config_defaults():
    from localci.editor_model import settings_from_config

    settings = settings_from_config({"review": True})
    assert settings.model_dump(by_alias=True) == {
        "review": True,
        "failureThreshold": "major",
        "ciRequiresReview": False,
        "timeoutSeconds": 3000,
        "tokenCeiling": None,
        "publishWorkflowReview": False,
        "runBotPrs": False,
    }


def test_pipeline_model_is_a_bare_list():
    from localci.editor_model import MyCiPipeline, pipeline_from_config

    assert MyCiPipeline.model_validate(chains(2)).model_dump() == chains(2)
    empty = RepoConfig(review=True)
    assert pipeline_from_config(empty).model_dump() == []


def test_pipeline_accepts_the_empty_pipeline_the_load_route_answers():
    """Friend spec §3.2 defines the pipeline as "a list (at most 16) of chains": no minimum.

    An empty pipeline is how my-ci says the reviewers come from the base config, and the
    load route answers ``"pipeline": []`` for that state (``editor-contract/my-ci/repo.json``).
    """
    from localci.editor_model import MyCiPipeline

    pipeline = MyCiPipeline.model_validate([])
    assert pipeline.model_dump() == []


@pytest.mark.parametrize(
    "fields,message",
    [
        pytest.param({"timeoutSeconds": 59}, "greater than or equal to 60", id="timeout-below"),
        pytest.param({"timeoutSeconds": 3001}, "less than or equal to 3000", id="timeout-above"),
        pytest.param({"tokenCeiling": 0}, "greater than or equal to 1", id="ceiling-below"),
        pytest.param({"tokenCeiling": 100_000_001}, "less than or equal to 100000000", id="ceiling-above"),
        pytest.param({"failureThreshold": "critical"}, "Input should be", id="threshold-word"),
        pytest.param({"review": "maybe"}, "Input should be a valid boolean", id="review-not-bool"),
        pytest.param({"reviewTimeout": 3000}, "Extra inputs are not permitted", id="unknown-key"),
    ],
)
def test_settings_refuse_values_outside_repo_configs_bounds(fields, message):
    from localci.editor_model import MyCiSettings

    valid = {
        "review": True,
        "failureThreshold": "major",
        "ciRequiresReview": False,
        "timeoutSeconds": 3000,
        "tokenCeiling": None,
        "publishWorkflowReview": False,
        "runBotPrs": False,
    }
    with pytest.raises(ValidationError) as error:
        MyCiSettings(**{**valid, **fields})
    assert message in str(error.value)


@pytest.mark.parametrize(
    "pipeline,message",
    [
        pytest.param(chains(17), "too_long", id="seventeen-chains"),
        pytest.param(
            [chain(slot(), slot("openai/gpt-5", "OPENAI_API_KEY"), slot(), slot())],
            "too_long",
            id="four-slots",
        ),
        pytest.param([chain()], "too_short", id="empty-chain"),
        pytest.param(
            [chain(slot(), slot("openai/gpt-5", "OPENAI_API_KEY"))],
            "Choose a different model or API key for each position in a reviewer chain",
            id="duplicate-position",
        ),
    ],
)
def test_pipeline_refuses_chains_outside_the_contract(pipeline, message):
    from localci.editor_model import MyCiPipeline

    with pytest.raises(ValidationError) as error:
        MyCiPipeline.model_validate(pipeline)
    assert message in str(error.value)


def test_bounds_come_from_repo_config_not_a_copy():
    """The model's own limit is the ``RepoConfig`` field limit."""
    from localci.editor_model import MyCiSettings

    field = RepoConfig.model_fields["review_timeout"]
    limit = next(item.le for item in field.metadata if getattr(item, "le", None) is not None)
    assert MyCiSettings.model_json_schema()["properties"]["timeoutSeconds"]["maximum"] == limit


def full_config() -> dict:
    return {**REVIEW_DEFAULTS, "review": True, "review_timeout": 1200}


def revision(config) -> str:
    from localci.editor_model import review_revision

    return review_revision(config)


def test_review_revision_is_sha256_hex_short():
    value = revision(full_config())
    assert isinstance(value, str)
    assert re.fullmatch(r"[0-9a-f]{16}", value)


def test_review_revision_matches_a_recorded_vector():
    """The canonical JSON of D6, hashed: a fixed vector the extraction must hit."""
    assert revision({"review": True}) == "a4ff1559f95837bf"
    assert revision({"review": True, "review_timeout": 1200}) == revision_of(
        {
            "review": True,
            "review_failure_threshold": "major",
            "ci_requires_review": False,
            "review_timeout": 1200,
            "review_token_ceiling": None,
            "publish_workflow_review": False,
            "run_bot_prs": False,
            "review_pipeline": [],
        }
    )


def revision_of(config: dict) -> str:
    """The documented recipe, computed here so the test does not trust the module."""
    import hashlib

    return hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()[:16]


def test_review_revision_ignores_key_order():
    ordered = full_config()
    reordered = {key: ordered[key] for key in reversed(list(ordered))}
    assert revision(ordered) == revision(reordered)


@pytest.mark.parametrize(
    "key,value",
    [
        pytest.param("review", False, id="review"),
        pytest.param("review_failure_threshold", "minor", id="threshold"),
        pytest.param("ci_requires_review", True, id="ci-prerequisite"),
        pytest.param("review_timeout", 2400, id="timeout"),
        pytest.param("review_token_ceiling", 5000, id="ceiling"),
        pytest.param("publish_workflow_review", True, id="workflow-review"),
        pytest.param("run_bot_prs", True, id="bot-prs"),
        pytest.param("review_pipeline", chains(1), id="pipeline"),
    ],
)
def test_each_of_the_eight_review_keys_changes_the_revision(key, value):
    base = full_config()
    assert revision({**base, key: value}) != revision(base)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"enabled": True}, id="enabled"),
        pytest.param({"watch_only": True}, id="watch-only"),
        pytest.param({"timeout": 900}, id="run-timeout"),
        pytest.param({"workflows": [".github/workflows/ci.yml"]}, id="workflows"),
        pytest.param({"variables": {"TEAM": "a"}}, id="variables"),
        pytest.param({"github_auth": "gh"}, id="github-auth"),
        pytest.param({"review_key_updates": {"OPENAI_API_KEY": SecretStr(SECRET)}}, id="key-value"),
        pytest.param({"backup_workflow": "backup.yml"}, id="backup-workflow"),
    ],
)
def test_nothing_outside_the_review_keys_changes_the_revision(change):
    base = {**REVIEW_DEFAULTS, "review": True}
    assert revision({**base, **change}) == revision(base)


def test_a_missing_key_takes_its_repo_config_default():
    assert revision({"review": True}) == revision({**REVIEW_DEFAULTS, "review": True})
    assert revision(RepoConfig(review=True)) == revision({**REVIEW_DEFAULTS, "review": True})


def test_changed_review_keys_names_keys_and_reviewers_only():
    from localci.editor_model import changed_review_keys

    before = {**REVIEW_DEFAULTS, "review": True, "review_pipeline": chains(2)}
    after = {
        **before,
        "review_pipeline": [
            before["review_pipeline"][0],
            [slot("anthropic/claude-sonnet-4", "ANTHROPIC_API_KEY", label="Renamed label")],
        ],
    }
    changed = changed_review_keys(before, after)
    assert sorted(changed) == ["review_pipeline", "reviewer-2"]
    assert "Renamed label" not in changed
    assert "openai/gpt-5" not in changed


def test_changed_review_keys_is_empty_for_an_unchanged_config():
    from localci.editor_model import changed_review_keys

    base = {**REVIEW_DEFAULTS, "review": True, "review_pipeline": chains(2)}
    assert changed_review_keys(base, dict(base)) == []


def test_changed_review_keys_never_holds_a_key_value():
    from localci.editor_model import changed_review_keys

    before = {**REVIEW_DEFAULTS, "review": True, "review_key_updates": {}}
    after = {**before, "review_key_updates": {"OPENAI_API_KEY": SECRET}}
    changed = changed_review_keys(before, after)
    assert SECRET not in json.dumps(changed)
    assert changed == []


def test_changed_review_keys_names_a_plain_setting():
    from localci.editor_model import changed_review_keys

    before = {**REVIEW_DEFAULTS}
    after = {**before, "review_failure_threshold": "trivial"}
    assert changed_review_keys(before, after) == ["review_failure_threshold"]

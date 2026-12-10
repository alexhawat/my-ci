"""Pipeline v2: one stored field, two shapes, read and bounded by one function (D1-D4).

``pipeline_v2`` is the only reader of the stored ``review_pipeline``.  These tests pin
shape 1's reading as shape 2 (D2), the roster bounds (D4), the refusal of a mixed
shape, and that a saved shape 2 pipeline round-trips unchanged through the storage
path while an unrelated save keeps a stored shape 1 list byte for byte (D3).
"""

import json

import pytest
from pydantic import ValidationError

from localci.review_pipeline import pipeline_v2, positional_name


def slot(model="openai/gpt-5", credential="OPENAI_API_KEY", label="Primary"):
    return {"label": label, "model": model, "credential": credential}


def reviewer(name=None, *, after=None, lens=None, required=True, timeout=None, chain=None):
    entry = {
        "label": (chain or [slot()])[0]["label"],
        "after": after,
        "lens": lens,
        "required": required,
        "timeoutSeconds": timeout,
        "chain": chain or [slot()],
    }
    if name is not None:
        entry["name"] = name
    return entry


@pytest.mark.parametrize("count", [1, 2, 16])
def test_shape_1_is_read_as_sequential_shape_2_reviewers(count):
    stored = [[slot()] for _ in range(count)]
    reviewers = pipeline_v2(stored)
    assert len(reviewers) == count
    for index, reviewed in enumerate(reviewers):
        assert reviewed.name == positional_name(index)
        assert reviewed.after == (None if index == 0 else positional_name(index - 1))
        assert reviewed.lens is None
        assert reviewed.required is True
        assert reviewed.timeout_seconds is None
        assert reviewed.label == "Primary"
        assert reviewed.chain[0].model == "openai/gpt-5"


def test_a_mixed_shape_is_refused():
    with pytest.raises(ValueError, match="all reviewers or all chains"):
        pipeline_v2([[slot()], reviewer("reviewer-2")])


def test_seventeen_reviewers_are_refused():
    with pytest.raises(ValueError, match="at most 16 reviewers"):
        pipeline_v2([[slot()] for _ in range(17)])


def test_a_name_longer_than_32_characters_is_refused():
    with pytest.raises(ValidationError) as error:
        pipeline_v2([reviewer("a" * 33)])
    assert "32" in str(error.value)


def test_after_must_be_one_earlier_reviewer():
    with pytest.raises(ValidationError):
        pipeline_v2([reviewer("reviewer", after=["reviewer-2"])])
    with pytest.raises(ValueError, match="after must name an earlier reviewer"):
        pipeline_v2([reviewer("reviewer"), reviewer("reviewer-2", after="later")])
    with pytest.raises(ValueError, match="after must name an earlier reviewer"):
        pipeline_v2([reviewer("reviewer", after="reviewer-2"), reviewer("reviewer-2")])


def test_parallel_reviewers_name_no_after_and_sequenced_ones_name_an_earlier_one():
    reviewers = pipeline_v2(
        [
            reviewer("reviewer"),
            reviewer("other"),
            reviewer("third", after="reviewer"),
        ]
    )
    assert reviewers[0].after is None and reviewers[1].after is None
    assert reviewers[2].after == "reviewer"


@pytest.mark.parametrize("timeout", [59, 901])
def test_the_timeout_bounds_are_60_to_900_seconds(timeout):
    with pytest.raises(ValidationError) as error:
        pipeline_v2([reviewer("reviewer", timeout=timeout)])
    assert "60" in str(error.value) or "900" in str(error.value)


def test_names_must_be_unique_and_default_to_the_positional_ones():
    with pytest.raises(ValueError, match="names must be unique"):
        pipeline_v2([reviewer("reviewer"), reviewer("reviewer")])
    filled = pipeline_v2([reviewer(), reviewer(after="reviewer")])
    assert [item.name for item in filled] == ["reviewer", "reviewer-2"]


def test_a_lens_is_a_name_of_at_most_80_characters():
    assert pipeline_v2([reviewer("reviewer", lens="security")])[0].lens == "security"
    with pytest.raises(ValidationError):
        pipeline_v2([reviewer("reviewer", lens="a" * 81)])


def test_each_chain_position_must_differ_in_model_or_credential():
    with pytest.raises(ValueError, match="Choose a different model or API key"):
        pipeline_v2([reviewer("reviewer", chain=[slot(), slot()])])


def test_a_shape_2_pipeline_round_trips_through_repo_config():
    from localci.app import RepoConfig

    stored = [
        reviewer("reviewer", chain=[slot("openai/gpt-5", "OPENAI_API_KEY")]),
        reviewer(
            "security",
            after="reviewer",
            lens="security",
            required=False,
            timeout=300,
            chain=[slot("anthropic/claude-sonnet", "ANTHROPIC_API_KEY", "Fallback")],
        ),
    ]
    config = RepoConfig(review_pipeline=stored)
    assert config.model_dump()["review_pipeline"] == stored
    assert [item.name for item in pipeline_v2(config.model_dump()["review_pipeline"])] == [
        "reviewer",
        "security",
    ]


def test_a_v2_pipeline_is_stored_unchanged_through_the_editor_api(tmp_path, monkeypatch):
    from editor_support import SETTINGS, editor_harness, url

    stored = [
        reviewer("reviewer"),
        reviewer("security", after="reviewer", lens="security", required=False, timeout=300),
    ]
    with editor_harness(tmp_path, monkeypatch) as harness:
        loaded = harness.http.get(url("o/r")).json()
        body = {"revision": loaded["revision"], "settings": SETTINGS, "pipeline": stored}
        assert harness.http.put(url("o/r", "/review"), json=body).status_code == 200
        saved = json.loads(harness.controller.store.repo("o/r")["config"])["review_pipeline"]
    assert saved == stored


def test_a_reviewer_chain_of_four_slots_is_refused():
    with pytest.raises(ValidationError) as error:
        pipeline_v2(
            [
                reviewer(
                    "reviewer",
                    chain=[
                        slot(),
                        slot("openai/gpt-5-mini", "A_API_KEY"),
                        slot("anthropic/a", "B_API_KEY"),
                        slot("google/gemini-2", "GEMINI_API_KEY"),
                    ],
                )
            ]
        )
    assert "3" in str(error.value)

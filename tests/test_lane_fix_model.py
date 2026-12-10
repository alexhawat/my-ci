"""The lane fixer's model choice reads the stored pipeline through one reader (D1)."""

from localci.lane_agent import fix_model


def slot(model, credential):
    return {"label": "Primary", "model": model, "credential": credential}


def test_fix_model_reads_a_shape_1_pipeline():
    config = {"review_pipeline": [[slot("anthropic/claude-sonnet", "ANTHROPIC_API_KEY")]]}
    assert fix_model(config, {"ANTHROPIC_API_KEY": "fixture"}) == "anthropic/claude-sonnet"


def test_fix_model_reads_a_shape_2_pipeline():
    config = {
        "review_pipeline": [
            {
                "name": "reviewer",
                "label": "Primary",
                "after": None,
                "lens": None,
                "required": True,
                "timeoutSeconds": None,
                "chain": [slot("openai/gpt-5", "OPENAI_API_KEY")],
            }
        ]
    }
    assert fix_model(config, {"OPENAI_API_KEY": "fixture"}) == "openai/gpt-5"


def test_fix_model_ignores_a_key_that_is_not_the_model_providers_own():
    config = {"review_pipeline": [[slot("anthropic/claude-sonnet", "OTHER_API_KEY")]]}
    assert fix_model(config, {"OTHER_API_KEY": "fixture"}) == ""

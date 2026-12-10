"""The one function that decides what a review run uses (spec §4).

``localci.review_config`` replaces the code in ``review_pipeline.configure_pipeline``
and ``runner.apply_review_token_ceiling`` without changing what a run writes.  The
contract pinned here is:

* ``FORCED`` is the exact five (key, value, reason) rows the runner sets;
* ``effective_review_config`` never raises for a configuration problem and never
  mutates ``base``; it collects every blocker, in the order today's code raises;
* a blocker carries ``code``, ``message`` (today's ``ValueError`` text), ``agent``
  and ``slot``;
* ``origins.agents`` / ``origins.keys`` say who set each value;
* ``fixed`` names every value my-ci imposes, with a reason;
* ``provider_env`` exists only when secret values are supplied; ``routes`` is gone.

Every test here is red until W2 creates the module.
"""

import copy

import pytest

SECRET = "synthetic-review-key"


def base_config() -> dict:
    return {
        "agents": {
            "verifier": {"role": "verifier"},
            "security": {"role": "reviewer", "lens": "security"},
        },
        "providers": [{"label": "acme", "envIndex": 3}],
        "runBounds": {"tokenBudget": 2_000_000, "tokenBudgetTolerance": 0.1, "toolCallBudget": 123},
        "review": {"ignorePaths": ["private/**"], "roundBudgets": {"multipliers": [2.0], "carryOver": True}},
    }


def chain(*slots) -> list[dict]:
    return [{"label": label, "model": model, "credential": credential} for label, model, credential in slots]


def one_chain() -> list:
    return [chain(("Primary", "openai/gpt-5", "OPENAI_API_KEY"))]


def two_chains() -> list:
    return [
        chain(("Primary", "openai/gpt-5", "OPENAI_API_KEY")),
        chain(("Second", "acme/model-1", "TEAM_B_API_KEY")),
    ]


def effective(base, *, pipeline=(), secret_names=("OPENAI_API_KEY",), token_ceiling=None, secrets=None):
    from localci.review_config import effective_review_config

    return effective_review_config(
        base,
        pipeline=list(pipeline),
        secret_names=set(secret_names),
        token_ceiling=token_ceiling,
        secrets=secrets,
    )


def test_forced_is_the_five_documented_settings():
    from localci.review_config import FORCED

    assert [(key, value) for key, value, _reason in FORCED] == [
        ("push", "disabled"),
        ("shell", "disabled"),
        ("prApproveEnabled", False),
        ("autoMergeEnabled", False),
        ("trust", {"selfReview": "off", "agentSandbox": "never"}),
    ]
    for key, _value, reason in FORCED:
        assert isinstance(reason, str) and reason.strip(), f"{key} needs a sentence for the operator"
        assert "." in reason or " " in reason, f"{key} reason is a sentence, not a label"


def test_config_carries_the_forced_settings_and_the_pipeline():
    result = effective(
        base_config(), pipeline=two_chains(), secret_names={"OPENAI_API_KEY", "TEAM_B_API_KEY"}
    )
    config = result.config
    assert config["push"] == "disabled"
    assert config["shell"] == "disabled"
    assert config["prApproveEnabled"] is False
    assert config["autoMergeEnabled"] is False
    assert config["trust"] == {"selfReview": "off", "agentSandbox": "never"}
    assert config["models"] == ["openai/gpt-5"]
    assert config["modelPin"] is True
    # Two chains of one model each hold no backup slot, so the baseline runner
    # writes ``allowFallback: false`` (``review_pipeline.py:82`` at d5a547e:
    # ``any(len(chain) > 1 for chain in chains)``).
    assert config["allowFallback"] is False
    assert config["modelFallbacks"] == {"openai/gpt-5": []}
    assert config["agents"]["reviewer"]["modelChain"] == ["openai/gpt-5"]
    assert config["agents"]["reviewer-2"]["modelChain"] == ["acme/model-1"]
    assert config["agents"]["reviewer-2"]["after"] == "reviewer"
    assert config["review"]["ignorePaths"] == ["private/**"]
    assert config["runBounds"]["tokenBudget"] == 2_000_000
    assert list(result.blockers) == []


def test_allow_fallback_is_true_only_when_a_chain_has_a_backup():
    """Baseline ``configure_pipeline`` at d5a547e line 82.

    ``allowFallback=any(len(chain) > 1 for chain in chains)``: a second chain is a
    second reviewer, not a fallback, so more than one single-model chain keeps it
    ``False``; one backup slot anywhere makes it ``True``.
    Evidence: `.ignorelocal/evidence/0001-editor-api-wave-plan/w1-amend-allowfallback.txt`.
    """
    without_backup = effective(
        base_config(), pipeline=two_chains(), secret_names={"OPENAI_API_KEY", "TEAM_B_API_KEY"}
    )
    assert without_backup.config["allowFallback"] is False

    with_backup = effective(
        base_config(),
        pipeline=[
            chain(
                ("Primary", "openai/gpt-5", "OPENAI_API_KEY"),
                ("Fallback", "anthropic/claude-sonnet-4", "ANTHROPIC_API_KEY"),
            ),
            chain(("Second", "acme/model-1", "TEAM_B_API_KEY")),
        ],
        secret_names={"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "TEAM_B_API_KEY"},
    )
    assert with_backup.config["allowFallback"] is True
    assert list(with_backup.blockers) == []


def test_the_offline_prompt_is_never_in_the_config():
    """The runner appends it; the function hands back the config without it."""
    base = {"modeInstructions": {"Review": "Existing operator instruction."}}
    result = effective(base, pipeline=one_chain())
    assert result.config["modeInstructions"] == {"Review": "Existing operator instruction."}


def test_provider_env_needs_secret_values_and_routes_are_gone():
    without = effective(base_config(), pipeline=one_chain())
    assert without.provider_env is None
    assert not hasattr(without, "routes")
    assert list(without.blockers) == []

    with_values = effective(base_config(), pipeline=one_chain(), secrets={"OPENAI_API_KEY": SECRET})
    assert with_values.provider_env == {
        "LOCALCI_REVIEW_KEY_0_0": SECRET,
        "OPENAI_API_KEY": SECRET,
    }
    assert with_values.config["agents"]["reviewer"]["credentialEnv"] == ["LOCALCI_REVIEW_KEY_0_0"]


def test_registered_provider_route_targets_its_env_index():
    result = effective(
        base_config(),
        pipeline=[chain(("Team B", "acme/model-1", "TEAM_B_API_KEY"))],
        secret_names={"TEAM_B_API_KEY"},
        secrets={"TEAM_B_API_KEY": SECRET},
    )
    assert result.provider_env == {
        "LOCALCI_REVIEW_KEY_0_0": SECRET,
        "LLM_PROVIDER_3_API_KEY": SECRET,
    }
    assert result.config["agents"]["reviewer"]["credentialEnv"] == ["LOCALCI_REVIEW_KEY_0_0"]


def reviewer(name, *, after=None, lens=None, required=True, timeout=None, slots):
    return {
        "name": name,
        "label": slots[0][0],
        "after": after,
        "lens": lens,
        "required": required,
        "timeoutSeconds": timeout,
        "chain": chain(*slots),
    }


def v2(*reviewers):
    return list(reviewers)


def test_shape_1_is_read_as_shape_2_with_the_defaults_of_d2():
    result = effective(
        base_config(), pipeline=two_chains(), secret_names={"OPENAI_API_KEY", "TEAM_B_API_KEY"}
    )
    agents = result.config["agents"]
    assert agents["reviewer"]["modelChain"] == ["openai/gpt-5"]
    assert agents["reviewer"]["credentialEnv"] == ["LOCALCI_REVIEW_KEY_0_0"]
    assert "after" not in agents["reviewer"]
    assert agents["reviewer"]["required"] is True
    assert agents["reviewer-2"]["after"] == "reviewer"
    assert agents["reviewer-2"]["credentialEnv"] == ["LOCALCI_REVIEW_KEY_1_0"]
    assert "lens" not in agents["reviewer"]
    assert "timeoutS" not in agents["reviewer"]


def test_parallel_reviewers_share_no_after_and_sequenced_reviewers_name_the_earlier_one():
    result = effective(
        base_config(),
        pipeline=v2(
            reviewer("reviewer", slots=(("Primary", "openai/gpt-5", "OPENAI_API_KEY"),)),
            reviewer("second", slots=(("Second", "openai/gpt-5-mini", "SECOND_API_KEY"),)),
            reviewer(
                "third",
                after="reviewer",
                slots=(("Third", "openai/gpt-5-mini", "THIRD_API_KEY"),),
            ),
        ),
        secret_names={"OPENAI_API_KEY", "SECOND_API_KEY", "THIRD_API_KEY"},
        secrets={"OPENAI_API_KEY": SECRET, "SECOND_API_KEY": SECRET, "THIRD_API_KEY": SECRET},
    )
    agents = result.config["agents"]
    assert "after" not in agents["reviewer"]
    assert "after" not in agents["second"]
    assert agents["third"]["after"] == "reviewer"
    assert agents["reviewer"]["credentialEnv"] == ["LOCALCI_REVIEW_KEY_0_0"]
    assert agents["second"]["credentialEnv"] == ["LOCALCI_REVIEW_KEY_1_0"]
    assert agents["third"]["credentialEnv"] == ["LOCALCI_REVIEW_KEY_2_0"]


def test_lens_and_timeout_are_carried_to_the_binding():
    result = effective(
        base_config(),
        pipeline=v2(
            reviewer(
                "security-lens",
                lens="security",
                required=False,
                timeout=300,
                slots=(("Primary", "openai/gpt-5", "OPENAI_API_KEY"),),
            )
        ),
        secret_names={"OPENAI_API_KEY"},
        secrets={"OPENAI_API_KEY": SECRET},
    )
    binding = result.config["agents"]["security-lens"]
    assert binding["lens"] == "security"
    assert binding["timeoutS"] == 300
    assert binding["required"] is False


def test_one_not_required_reviewer_marks_the_roster_required():
    result = effective(
        base_config(),
        pipeline=v2(
            reviewer(
                "reviewer",
                required=False,
                slots=(("Primary", "openai/gpt-5", "OPENAI_API_KEY"),),
            )
        ),
        secret_names={"OPENAI_API_KEY"},
        secrets={"OPENAI_API_KEY": SECRET},
    )
    assert result.config["review"]["rosterRequired"] == "marked"
    assert result.origins.keys["review.rosterRequired"] == "my-ci"


def test_an_optional_reviewer_marks_the_roster_even_without_a_review_section():
    """The base may have no ``review`` block; mergeCraft's default is ``all``."""
    result = effective(
        {"agents": {"verifier": {"role": "verifier"}}},
        pipeline=v2(
            reviewer(
                "reviewer",
                required=False,
                slots=(("Primary", "openai/gpt-5", "OPENAI_API_KEY"),),
            )
        ),
        secret_names={"OPENAI_API_KEY"},
        secrets={"OPENAI_API_KEY": SECRET},
    )
    assert result.config["review"]["rosterRequired"] == "marked"
    assert result.origins.keys["review.rosterRequired"] == "my-ci"


def test_an_all_required_pipeline_leaves_roster_required_alone():
    base = base_config()
    base["review"]["rosterRequired"] = "all"
    result = effective(base, pipeline=two_chains(), secret_names={"OPENAI_API_KEY", "TEAM_B_API_KEY"})
    assert result.config["review"]["rosterRequired"] == "all"
    assert "review.rosterRequired" not in result.origins.keys


def test_credential_env_has_one_name_per_chain_entry_and_two_keys_for_one_model():
    result = effective(
        base_config(),
        pipeline=v2(
            reviewer(
                "reviewer",
                slots=(
                    ("First", "openai/gpt-5", "FIRST_API_KEY"),
                    ("Same model", "openai/gpt-5", "SECOND_API_KEY"),
                ),
            )
        ),
        secret_names={"FIRST_API_KEY", "SECOND_API_KEY"},
        secrets={"FIRST_API_KEY": SECRET, "SECOND_API_KEY": SECRET},
    )
    assert result.config["agents"]["reviewer"]["credentialEnv"] == [
        "LOCALCI_REVIEW_KEY_0_0",
        "LOCALCI_REVIEW_KEY_0_1",
    ]
    assert result.provider_env == {
        "LOCALCI_REVIEW_KEY_0_0": SECRET,
        "OPENAI_API_KEY": SECRET,
        "LOCALCI_REVIEW_KEY_0_1": SECRET,
    }


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            {
                "base": {"agents": {"reviewer": {"role": "reviewer", "lens": "security"}}},
                "pipeline": one_chain(),
                "expected": (
                    "agent-name-conflict",
                    "Trusted auxiliary agent reviewer conflicts with the local reviewer pipeline",
                    "reviewer",
                    None,
                ),
            },
            id="agent-name-conflict",
        ),
        pytest.param(
            {
                "base": {"providers": [{"label": "acme", "envIndex": 3, "authKind": "oauth"}]},
                "pipeline": [chain(("Team", "acme/model-1", "TEAM_API_KEY"))],
                "secret_names": {"TEAM_API_KEY"},
                "expected": (
                    "provider-not-api-key",
                    "acme requires a non-API-key credential in the trusted base configuration",
                    "reviewer",
                    0,
                ),
            },
            id="provider-not-api-key",
        ),
        pytest.param(
            {
                "base": {},
                "pipeline": [chain(("Unknown", "nowhere/model-1", "OPENAI_API_KEY"))],
                "expected": (
                    "provider-not-registered",
                    "Register provider nowhere in the trusted base mergeCraft configuration",
                    "reviewer",
                    0,
                ),
            },
            id="provider-not-registered",
        ),
        pytest.param(
            {
                "base": {},
                "pipeline": one_chain(),
                "secret_names": set(),
                "expected": ("missing-credential", "Missing review credential OPENAI_API_KEY", "reviewer", 0),
            },
            id="missing-credential-without-values",
        ),
        pytest.param(
            {
                "base": {},
                "pipeline": one_chain(),
                "secret_names": {"ANTHROPIC_API_KEY"},
                "secrets": {"ANTHROPIC_API_KEY": SECRET},
                "expected": ("missing-credential", "Missing review credential OPENAI_API_KEY", "reviewer", 0),
            },
            id="missing-credential-with-other-values",
        ),
        pytest.param(
            {
                "base": ["not", "a", "mapping"],
                "pipeline": (),
                "expected": (
                    "invalid-base-config",
                    "Base .mergecraft/config.yaml is invalid: the top level must be a mapping",
                    None,
                    None,
                ),
            },
            id="invalid-base-config-top-level",
        ),
        pytest.param(
            {
                "base": {"runBounds": [1]},
                "pipeline": (),
                "token_ceiling": 1000,
                "expected": (
                    "invalid-base-config",
                    "Base .mergecraft/config.yaml is invalid: `runBounds` must be a mapping",
                    None,
                    None,
                ),
            },
            id="invalid-base-config-run-bounds",
        ),
        pytest.param(
            {
                "base": {"review": "strict"},
                "pipeline": (),
                "token_ceiling": 1000,
                "expected": (
                    "invalid-base-config",
                    "Base .mergecraft/config.yaml is invalid: `review` must be a mapping",
                    None,
                    None,
                ),
            },
            id="invalid-base-config-review",
        ),
        pytest.param(
            {
                "base": {"review": {"roundBudgets": [2.0]}},
                "pipeline": (),
                "token_ceiling": 1000,
                "expected": (
                    "invalid-base-config",
                    "Base .mergecraft/config.yaml is invalid: `review.roundBudgets` must be a mapping",
                    None,
                    None,
                ),
            },
            id="invalid-base-config-round-budgets",
        ),
    ],
)
def test_each_blocker_code_carries_todays_sentence(case):
    result = effective(
        case["base"],
        pipeline=case.get("pipeline", ()),
        secret_names=case.get("secret_names", {"OPENAI_API_KEY"}),
        token_ceiling=case.get("token_ceiling"),
        secrets=case.get("secrets"),
    )
    assert [(b.code, b.message, b.agent, b.slot) for b in result.blockers] == [case["expected"]]


def test_a_section_is_only_checked_when_a_ceiling_is_set():
    """Today's ``apply_review_token_ceiling`` returns before reading the sections."""
    assert list(effective({"runBounds": [1]}, pipeline=(), token_ceiling=None).blockers) == []
    assert [b.code for b in effective({"runBounds": [1]}, pipeline=(), token_ceiling=1000).blockers] == [
        "invalid-base-config"
    ]


def test_every_blocker_is_collected_in_the_order_todays_code_raises():
    """``configure_pipeline`` walks chains, and each slot, in order.

    For one slot the provider is resolved before the credential is looked up, so a
    slot that fails both contributes both codes, provider first.
    """
    base = {"providers": [{"label": "acme", "envIndex": 3, "authKind": "oauth"}]}
    pipeline = [
        chain(("First", "acme/model-1", "OPENAI_API_KEY")),
        chain(("Second", "nowhere/model-2", "TEAM_B_API_KEY")),
    ]
    result = effective(base, pipeline=pipeline, secret_names=set())
    assert [(b.code, b.agent, b.slot) for b in result.blockers] == [
        ("provider-not-api-key", "reviewer", 0),
        ("missing-credential", "reviewer", 0),
        ("provider-not-registered", "reviewer-2", 0),
        ("missing-credential", "reviewer-2", 0),
    ]


def test_origins_name_who_set_each_agent_and_key():
    result = effective(
        base_config(),
        pipeline=two_chains(),
        secret_names={"OPENAI_API_KEY", "TEAM_B_API_KEY"},
        token_ceiling=5000,
    )
    assert result.origins.agents == {
        "verifier": "base",
        "security": "base",
        "reviewer": "my-ci",
        "reviewer-2": "my-ci",
    }
    assert result.origins.keys == {
        "push": "fixed",
        "shell": "fixed",
        "prApproveEnabled": "fixed",
        "autoMergeEnabled": "fixed",
        "trust": "fixed",
        "runBounds.tokenBudget": "my-ci",
        "runBounds.tokenBudgetTolerance": "my-ci",
        "review.roundBudgets.multipliers": "my-ci",
        "models": "my-ci",
        "modelPin": "my-ci",
        "allowFallback": "my-ci",
        "modelFallbacks": "my-ci",
    }


def test_origins_hold_only_the_five_forced_keys_without_a_ceiling_or_pipeline():
    result = effective(base_config(), pipeline=(), token_ceiling=None)
    assert result.origins.agents == {"verifier": "base", "security": "base"}
    assert result.origins.keys == {
        "push": "fixed",
        "shell": "fixed",
        "prApproveEnabled": "fixed",
        "autoMergeEnabled": "fixed",
        "trust": "fixed",
    }


def test_ceiling_overrides_the_budget_keys_and_keeps_their_neighbours():
    result = effective(base_config(), pipeline=one_chain(), token_ceiling=5000)
    assert result.config["runBounds"] == {
        "tokenBudget": 5000,
        "tokenBudgetTolerance": 0,
        "toolCallBudget": 123,
    }
    assert result.config["review"]["roundBudgets"] == {"multipliers": [1.0], "carryOver": True}
    assert list(result.blockers) == []


def test_ceiling_fills_sections_the_base_left_out():
    result = effective({"runBounds": None}, pipeline=(), token_ceiling=1000)
    assert result.config["runBounds"] == {"tokenBudget": 1000, "tokenBudgetTolerance": 0}
    assert result.config["review"] == {"roundBudgets": {"multipliers": [1.0]}}


FIXED = [
    ("push", "disabled", "my-ci reviews never push to the reviewed branch."),
    ("shell", "disabled", "my-ci reviews never start a shell in the reviewed checkout."),
    ("prApproveEnabled", False, "my-ci never approves or requests changes on your behalf."),
    ("autoMergeEnabled", False, "my-ci never merges a pull request from a review."),
    (
        "trust",
        {"selfReview": "off", "agentSandbox": "never"},
        "A review trusts only the trusted base configuration and the operator's settings.",
    ),
    (
        "MERGECRAFT_COST_BUDGET_USD",
        "5",
        "A review run stops after five US dollars of model spend.",
    ),
    (
        "MERGECRAFT_RUN_TIMEOUT_S",
        None,
        "A review run stops at the operator's review timeout.",
    ),
    (
        "modeInstructions.Review",
        None,
        "my-ci appends its offline review context to the base instructions.",
    ),
]


def test_fixed_lists_every_value_my_ci_imposes_with_a_reason():
    result = effective(base_config(), pipeline=one_chain())
    assert [(entry.key, entry.value, entry.reason) for entry in result.fixed] == FIXED


def test_skip_globs_are_reported_and_removed_from_the_config():
    base = base_config()
    base["review"]["skipWhenOnly"] = ["execution_files/**", "docs/plans/**"]
    result = effective(base, pipeline=())
    assert "skipWhenOnly" not in result.config["review"]
    assert result.config["review"]["ignorePaths"] == ["private/**"]
    entries = {entry.key: entry for entry in result.fixed}
    assert list(entries["skip-paths"].value) == ["execution_files/**", "docs/plans/**"]
    assert (
        entries["skip-paths"].reason == "The trusted base configuration skips review for these changed paths."
    )
    assert list(result.blockers) == []


def test_no_skip_paths_entry_when_the_base_has_none():
    result = effective(base_config(), pipeline=())
    assert "skip-paths" not in {entry.key for entry in result.fixed}


def test_base_is_not_mutated():
    base = base_config()
    base["review"]["skipWhenOnly"] = ["execution_files/**"]
    before = copy.deepcopy(base)
    effective(base, pipeline=one_chain(), token_ceiling=5000, secrets={"OPENAI_API_KEY": SECRET})
    assert base == before


def test_a_base_that_is_not_a_mapping_is_a_blocker_not_an_attribute_error():
    result = effective(["not", "a", "mapping"], pipeline=one_chain(), secret_names=set())
    assert {b.code for b in result.blockers} == {"invalid-base-config"}
    assert result.blockers[0].message == (
        "Base .mergecraft/config.yaml is invalid: the top level must be a mapping"
    )
    assert result.config == {}


def test_review_environment_matches_the_runners_env_file_order():
    from localci.review_config import review_environment

    provider_env = {"LOCALCI_REVIEW_KEY_0_0": SECRET, "OPENAI_API_KEY": SECRET}
    env = review_environment(provider_env, 3000, None)
    assert list(env) == [
        "LOCALCI_REVIEW_KEY_0_0",
        "OPENAI_API_KEY",
        "LOCALCI_PROFILE_PATH",
        "MERGECRAFT_NONINTERACTIVE",
        "MERGECRAFT_ENV",
        "MERGECRAFT_CONFIG",
        "MERGECRAFT_RUN_TIMEOUT_S",
        "MERGECRAFT_COST_BUDGET_USD",
    ]
    assert env["MERGECRAFT_RUN_TIMEOUT_S"] == "3000"
    assert env["MERGECRAFT_COST_BUDGET_USD"] == "5"
    assert env["LOCALCI_PROFILE_PATH"] == "/tmp/mergecraft-profile.jsonl"
    assert env["MERGECRAFT_CONFIG"] == "/control/review-config.yaml"
    assert "MERGECRAFT_TOKEN_BUDGET" not in env
    assert provider_env == {"LOCALCI_REVIEW_KEY_0_0": SECRET, "OPENAI_API_KEY": SECRET}


def test_review_environment_adds_the_operator_ceiling():
    from localci.review_config import review_environment

    env = review_environment({"OPENAI_API_KEY": SECRET}, 1200, 5000)
    assert env["MERGECRAFT_RUN_TIMEOUT_S"] == "1200"
    assert env["MERGECRAFT_TOKEN_BUDGET"] == "5000"
    assert list(env)[-1] == "MERGECRAFT_TOKEN_BUDGET"

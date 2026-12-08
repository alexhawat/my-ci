"""The one function that decides what a review run uses (spec §4).

The runner and the editor API both call :func:`effective_review_config`; nothing else
builds a review configuration.  The logic moved here from
``review_pipeline.configure_pipeline`` and ``runner.apply_review_token_ceiling``
without changing what a run writes.  Only the failure path changed shape: a problem
is a :class:`Blocker` with today's operator sentence instead of a raised
``ValueError``, so the editor API can show every reason while a run still stops at
the first one.
"""

import copy
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from localci.policy import take_review_skip_globs
from localci.review_pipeline import BUILTIN_KEYS

# (key, value, reason shown to the operator): the settings a run may never take from
# the trusted base configuration or from a pull request.
FORCED: tuple[tuple[str, object, str], ...] = (
    ("push", "disabled", "my-ci reviews never push to the reviewed branch."),
    ("shell", "disabled", "my-ci reviews never start a shell in the reviewed checkout."),
    ("prApproveEnabled", False, "my-ci never approves or requests changes on your behalf."),
    ("autoMergeEnabled", False, "my-ci never merges a pull request from a review."),
    (
        "trust",
        {"selfReview": "off", "agentSandbox": "never"},
        "A review trusts only the trusted base configuration and the operator's settings.",
    ),
)

# Values a run receives through its environment and its instructions, not through a
# config key.  The value is ``None`` where the run's own setting supplies it.
_ENV_FIXED: tuple[tuple[str, object, str], ...] = (
    ("MERGECRAFT_COST_BUDGET_USD", "5", "A review run stops after five US dollars of model spend."),
    ("MERGECRAFT_RUN_TIMEOUT_S", None, "A review run stops at the operator's review timeout."),
    (
        "modeInstructions.Review",
        None,
        "my-ci appends its offline review context to the base instructions.",
    ),
)

_SKIP_PATHS_KEY = "skip-paths"
_SKIP_PATHS_REASON = "The trusted base configuration skips review for these changed paths."

_TOP_LEVEL_INVALID = "Base .mergecraft/config.yaml is invalid: the top level must be a mapping"

# The config keys the pipeline writes are reported with ``my-ci`` as their origin.
_MODEL_KEYS = ("models", "modelPin", "allowFallback", "modelFallbacks")
# The keys are reported by path, as the operator sees them in the base file.
_CEILING_KEYS = ("runBounds.tokenBudget", "runBounds.tokenBudgetTolerance", "review.roundBudgets.multipliers")


@dataclass(frozen=True)
class Blocker:
    """One reason a configuration cannot be used, with the operator's sentence."""

    code: str
    message: str
    agent: str | None = None
    slot: int | None = None


@dataclass(frozen=True)
class FixedEntry:
    """One value my-ci imposes, with the sentence shown next to it."""

    key: str
    value: object
    reason: str


@dataclass(frozen=True)
class Origins:
    """Where each agent and each effective key comes from: ``base``, ``my-ci`` or ``fixed``."""

    agents: dict[str, str]
    keys: dict[str, str]


@dataclass
class EffectiveReview:
    """What a review run would use, and why (friend spec §3.2 ``Effective``)."""

    config: dict
    origins: Origins
    fixed: list[FixedEntry]
    blockers: list[Blocker]
    # Only when the caller supplies the secret values; the editor API never does.
    provider_env: dict[str, str] | None = None
    routes: dict[str, list[dict[str, str]]] | None = None


@dataclass(frozen=True)
class ReviewPipeline:
    """What the operator's reviewer chains add to one review configuration."""

    config: dict  # the keys the pipeline owns, for the caller to apply
    provider_env: dict[str, str]
    routes: dict[str, list[dict[str, str]]]
    created: list[str]  # the reviewers my-ci created, in chain order
    blockers: list[Blocker]


def effective_review_config(
    base: object,
    *,
    pipeline: list,
    secret_names: Collection[str],
    token_ceiling: int | None,
    secrets: Mapping[str, str] | None = None,
) -> EffectiveReview:
    """What a review run would use for ``base``, ``pipeline`` and the operator's settings.

    Never raises for a configuration problem: every reason a run cannot use the
    configuration is a :class:`Blocker` with today's operator sentence, in the order
    the older code raised them (chain by chain, the provider before the credential,
    then the sections a token ceiling reads).  ``base`` is not mutated.

    ``provider_env`` and ``routes`` are built only when the secret values are given:
    the runner passes them, the editor API asks about stored names instead.  A base
    that is not a mapping cannot be used at all, so it reports one blocker and no
    resolved values.
    """

    chains = list(pipeline)
    config: dict = copy.deepcopy(base) if isinstance(base, dict) else {}
    fixed = [FixedEntry(key, value, reason) for key, value, reason in FORCED]
    skip_globs = take_review_skip_globs(config)
    if skip_globs:
        fixed.append(FixedEntry(_SKIP_PATHS_KEY, list(skip_globs), _SKIP_PATHS_REASON))
    fixed.extend(FixedEntry(key, value, reason) for key, value, reason in _ENV_FIXED)
    origins_keys = {key: "fixed" for key, _value, _reason in FORCED}
    unresolved = None if secrets is None else {}
    if not isinstance(base, dict):
        return EffectiveReview(
            config={},
            origins=Origins(agents={}, keys=origins_keys),
            fixed=fixed,
            blockers=[Blocker("invalid-base-config", _TOP_LEVEL_INVALID)],
            provider_env=unresolved,
            routes=None if secrets is None else {},
        )

    blockers: list[Blocker] = []
    created: list[str] = []
    # An empty pipeline hands the run every stored review secret, as it always has.
    provider_env: dict[str, str] | None = None if secrets is None else dict(secrets)
    routes: dict[str, list[dict[str, str]]] | None = None if secrets is None else {}
    if chains:
        applied = apply_review_pipeline(config, chains, set(secret_names), secrets)
        config.update(applied.config)
        blockers.extend(applied.blockers)
        created = applied.created
        origins_keys.update({key: "my-ci" for key in _MODEL_KEYS})
        if secrets is not None:
            provider_env, routes = applied.provider_env, applied.routes
    if token_ceiling is not None:
        origins_keys.update({key: "my-ci" for key in _CEILING_KEYS})
    blockers.extend(apply_token_ceiling(config, token_ceiling))
    config.update({key: copy.deepcopy(value) for key, value, _reason in FORCED})
    agents = config.get("agents")
    origins_agents = {
        name: "my-ci" if name in created else "base" for name in (agents if isinstance(agents, dict) else {})
    }
    return EffectiveReview(
        config=config,
        origins=Origins(agents=origins_agents, keys=origins_keys),
        fixed=fixed,
        blockers=blockers,
        provider_env=provider_env,
        routes=routes,
    )


def reviewer_name(index: int) -> str:
    """How a local pipeline names the reviewer of chain ``index`` (friend spec §3.2).

    The config builder and the audit trail both derive their names here, so the roster a
    save writes and the ``changed`` names it records cannot drift apart.
    """
    return "reviewer" if index == 0 else f"reviewer-{index + 1}"


def apply_review_pipeline(
    config: dict, chains: list, secret_names: Collection[str], secrets: Mapping[str, str] | None
) -> ReviewPipeline:
    """Apply the operator's reviewer chains to the trusted base configuration.

    Collects every blocker instead of raising: chain by chain, and within a slot the
    provider before the credential, so the first one is the sentence today's
    ``configure_pipeline`` raises.  With ``secrets=None`` no value is needed: a
    credential name that is not in ``secret_names`` is reported and skipped.
    """
    blockers: list[Blocker] = []
    providers = _providers(config)
    agents_value = config.get("agents")
    agents: dict = agents_value if isinstance(agents_value, dict) else {}
    # A local pipeline owns the lens-less reviewers. Keep verifiers, lenses and their policies.
    roster = {
        name: binding
        for name, binding in agents.items()
        if not isinstance(binding, dict)
        or binding.get("lens")
        or (binding.get("role") or name).lower() != "reviewer"
    }
    provider_env: dict[str, str] = {}
    routes: dict[str, list[dict[str, str]]] = {}
    created: list[str] = []
    previous: str | None = None
    for index, chain in enumerate(chains):
        models = [slot["model"] for slot in chain]
        name = reviewer_name(index)
        if name in roster:
            blockers.append(
                Blocker(
                    "agent-name-conflict",
                    f"Trusted auxiliary agent {name} conflicts with the local reviewer pipeline",
                    agent=name,
                )
            )
            continue
        binding = {**agents.get(name, {}), "role": "reviewer", "modelChain": models, "required": True}
        binding.pop("model", None)
        binding.pop("after", None)
        if previous:
            binding["after"] = previous
        roster[name] = binding
        created.append(name)
        previous = name
        routes[name] = []
        for position, slot in enumerate(chain):
            target = _provider_target(providers, slot["model"], name, position, blockers)
            source = slot["credential"]
            if secrets is None:
                if source not in secret_names:
                    blockers.append(
                        Blocker(
                            "missing-credential",
                            f"Missing review credential {source}",
                            agent=name,
                            slot=position,
                        )
                    )
                continue
            value = secrets.get(source)
            if source not in secret_names or value is None:
                blockers.append(
                    Blocker(
                        "missing-credential",
                        f"Missing review credential {source}",
                        agent=name,
                        slot=position,
                    )
                )
                continue
            if target is None:
                continue
            private_name = f"LOCALCI_REVIEW_KEY_{index}_{position}"
            provider_env[private_name] = value
            provider_env.setdefault(target, value)  # Native provider availability checks precede dispatch.
            routes[name].append({"model": slot["model"], "target": target, "source": private_name})
    first = [slot["model"] for slot in chains[0]]
    return ReviewPipeline(
        config={
            "agents": roster,
            "models": first,
            "modelPin": len(first) == 1,
            # Baseline rule: only a backup slot in a chain is a fallback model.
            "allowFallback": any(len(chain) > 1 for chain in chains),
            "modelFallbacks": {first[0]: []},
        },
        provider_env=provider_env,
        routes=routes,
        created=created,
        blockers=blockers,
    )


def apply_token_ceiling(config: object, token_ceiling: int | None) -> list[Blocker]:
    """Cap the trusted base config at the operator's token ceiling, in place.

    Other keys of ``runBounds``, ``review`` and ``review.roundBudgets`` are kept.  A
    section that is not a mapping comes back as a blocker instead of a ``ValueError``;
    with no ceiling the sections are not read at all, as before.
    """
    if not isinstance(config, dict):
        return [Blocker("invalid-base-config", _TOP_LEVEL_INVALID)]
    if token_ceiling is None:
        return []
    blockers: list[Blocker] = []
    run_bounds = _section(config, "runBounds", "runBounds", blockers)
    review = _section(config, "review", "review", blockers)
    round_budgets = _section(review, "roundBudgets", "review.roundBudgets", blockers)
    if blockers:
        return blockers
    config["runBounds"] = {**run_bounds, "tokenBudget": token_ceiling, "tokenBudgetTolerance": 0}
    config["review"] = {**review, "roundBudgets": {**round_budgets, "multipliers": [1.0]}}
    return []


def review_environment(
    provider_env: Mapping[str, str], timeout: int, token_ceiling: int | None
) -> dict[str, str]:
    """The review container's environment, in the order the env file keeps.

    The provider values come first, as the pipeline built them, then the run's own
    settings, then the operator's token ceiling.  The runner serialises this with
    ``docker_env_file`` and sets the file's mode; nothing here writes a file.
    """
    env = dict(provider_env)
    env.update(
        {
            "LOCALCI_PROFILE_PATH": "/tmp/mergecraft-profile.jsonl",
            "MERGECRAFT_NONINTERACTIVE": "1",
            "MERGECRAFT_ENV": "/dev/null",
            "MERGECRAFT_CONFIG": "/control/review-config.yaml",
            "MERGECRAFT_RUN_TIMEOUT_S": str(timeout),
            "MERGECRAFT_COST_BUDGET_USD": "5",
        }
    )
    if token_ceiling is not None:
        env["MERGECRAFT_TOKEN_BUDGET"] = str(token_ceiling)
    return env


def _section(parent: dict, key: str, path: str, blockers: list[Blocker]) -> dict:
    value = parent.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        blockers.append(
            Blocker(
                "invalid-base-config",
                f"Base .mergecraft/config.yaml is invalid: `{path}` must be a mapping",
            )
        )
        return {}
    return value


def _providers(config: dict) -> dict[str, dict]:
    """The trusted base configuration's registered providers, by label.

    A malformed entry is left out rather than raised on: the slot that names it then
    reads as ``provider-not-registered``, a blocker the operator can act on.
    """
    entries = config.get("providers")
    if not isinstance(entries, list):
        return {}
    providers: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label")
        if isinstance(label, str) and isinstance(entry.get("envIndex"), int | str):
            providers[label] = entry
    return providers


def _provider_target(
    providers: dict[str, dict], model: str, agent: str, slot: int, blockers: list[Blocker]
) -> str | None:
    """The environment variable the model's provider reads its API key from."""
    provider = model.split("/", 1)[0]
    entry = providers.get(provider)
    if entry is not None:
        if entry.get("authKind", "api_key") != "api_key":
            blockers.append(
                Blocker(
                    "provider-not-api-key",
                    f"{provider} requires a non-API-key credential in the trusted base configuration",
                    agent=agent,
                    slot=slot,
                )
            )
            return None
        return f"LLM_PROVIDER_{entry['envIndex']}_API_KEY"
    if provider in BUILTIN_KEYS:
        return BUILTIN_KEYS[provider]
    blockers.append(
        Blocker(
            "provider-not-registered",
            f"Register provider {provider} in the trusted base mergeCraft configuration",
            agent=agent,
            slot=slot,
        )
    )
    return None

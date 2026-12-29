import copy
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

import yaml


class Blocked(RuntimeError):
    pass


def _valid_path_globs(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(
        isinstance(pattern, str)
        and "\0" not in pattern
        and all(part not in {"", ".", ".."} for part in pattern.split("/"))
        for pattern in value
    ):
        return None
    return tuple(value)


def take_review_skip_globs(config: object) -> tuple[str, ...]:
    """Consume the Local CI setting before passing the remaining policy to mergeCraft."""
    if not isinstance(config, dict) or not isinstance(review := config.get("review"), dict):
        return ()
    globs = _valid_path_globs(review.pop("skipWhenOnly", None))
    return globs or ()


def changed_paths_from_diff(diff: str) -> list[str] | None:
    """Paths in a PR diff, or ``None`` when the list is unavailable."""
    if not diff.endswith("\0") or "\ufffd" in diff:
        return None
    return [path for path in diff[:-1].split("\0") if path]


def paths_match_skip_globs(paths: list[str], globs: tuple[str, ...]) -> bool:
    return all(any(fnmatchcase(path, pattern) for pattern in globs) for path in paths)


def diff_matches_review_skip(diff: str, globs: tuple[str, ...]) -> bool:
    """Require a complete, readable, nonempty NUL-delimited list of Git paths."""
    paths = changed_paths_from_diff(diff)
    return bool(paths) and paths_match_skip_globs(paths, globs)


@dataclass(frozen=True)
class CiWorkflowSkipRule:
    skip_when_only: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class CiSkipPolicy:
    global_globs: tuple[str, ...] = ()
    workflows: dict[str, CiWorkflowSkipRule] = field(default_factory=dict)

    def workflow_rule(self, workflow_path: str) -> CiWorkflowSkipRule | None:
        return self.workflows.get(workflow_path)


def pr_force_full_ci(pr: dict) -> bool:
    labels = pr.get("labels")
    if not isinstance(labels, list):
        return False
    return any(isinstance(label, dict) and label.get("name") == CI_FORCE_FULL_LABEL for label in labels)


def take_ci_skip_policy(config: object) -> CiSkipPolicy:
    """Consume the trusted base's CI path-skip rules; invalid fragments are ignored.

    ``ci`` is my-ci's own section: mergeCraft refuses a config that still has it.
    """
    if not isinstance(config, dict) or not isinstance(ci := config.pop("ci", None), dict):
        return CiSkipPolicy()
    global_globs = _valid_path_globs(ci.get("skipWhenOnly"))
    workflows: dict[str, CiWorkflowSkipRule] = {}
    raw = ci.get("workflows")
    if isinstance(raw, dict):
        for path, entry in raw.items():
            if not valid_workflow_path(path) or not isinstance(entry, dict):
                continue
            skip_when_only = _valid_path_globs(entry.get("skipWhenOnly")) or ()
            paths = _valid_path_globs(entry.get("paths")) or ()
            if skip_when_only or paths:
                workflows[path] = CiWorkflowSkipRule(skip_when_only=skip_when_only, paths=paths)
    return CiSkipPolicy(global_globs=global_globs or (), workflows=workflows)


def paths_force_full_ci(paths: list[str], selected_workflow_paths: frozenset[str]) -> bool:
    """Policy or selected workflow YAML changed: never skip CI on this diff."""
    for path in paths:
        if path == ".mergecraft/config.yaml" or path.startswith(".mergecraft/"):
            return True
        if path.startswith(".github/workflows/"):
            return True
        if path in selected_workflow_paths:
            return True
    return False


def ci_workflow_skip_reason(
    paths: list[str] | None,
    policy: CiSkipPolicy,
    workflow_path: str,
    *,
    force_full: bool,
    selected_workflow_paths: frozenset[str],
) -> str | None:
    """When the workflow should skip, return a stable reason; otherwise ``None``.

    ``None`` also means run the workflow when the path list is unavailable (full-run fallback).
    """
    if force_full or paths is None:
        return None
    if not paths:
        return None
    if paths_force_full_ci(paths, selected_workflow_paths):
        return None
    rule = policy.workflow_rule(workflow_path)
    if policy.global_globs and paths_match_skip_globs(paths, policy.global_globs):
        return SKIP_CI_GLOBAL
    if rule:
        if rule.skip_when_only and paths_match_skip_globs(paths, rule.skip_when_only):
            return SKIP_CI_WORKFLOW.format(path=workflow_path, rule="skipWhenOnly")
        if rule.paths and not any(paths_match_skip_globs([path], rule.paths) for path in paths):
            return SKIP_CI_WORKFLOW.format(path=workflow_path, rule="paths")
    return None


# Where a selected workflow comes from. A repository path names a YAML file anywhere in
# the repository, read from each PR's trusted base commit (.github/workflows/ is the
# usual place, not the only one). A ``local:`` name is a workflow the operator uploaded
# or pasted: it exists only here, so it never resolves against repository content.
LOCAL_WORKFLOW_PREFIX = "local:"
_REPOSITORY_WORKFLOW = re.compile(r"(?:[A-Za-z0-9_.-]+/){0,20}[A-Za-z0-9_.-]+\.ya?ml")
_LOCAL_WORKFLOW = re.compile(re.escape(LOCAL_WORKFLOW_PREFIX) + r"[A-Za-z0-9_.-]{1,100}\.ya?ml")
WORKFLOW_PATH_HELP = (
    "Expected a YAML path in the repository, such as .github/workflows/ci.yml, or local:name.yml"
)


def is_local_workflow(path: str) -> bool:
    return path.startswith(LOCAL_WORKFLOW_PREFIX)


def valid_workflow_path(path: str) -> bool:
    if len(path) > 300:
        return False
    if is_local_workflow(path):
        return _LOCAL_WORKFLOW.fullmatch(path) is not None
    # No "." or ".." segment: the path stays inside the repository.
    return _REPOSITORY_WORKFLOW.fullmatch(path) is not None and not any(
        part in {".", ".."} for part in path.split("/")
    )


def workflow_files(paths: list[str]) -> dict[str, str]:
    """The file (and check) name each selected workflow runs under, unique within a run.

    A file in .github/workflows/ keeps its own name, as it always has. Any other source
    uses its file name too, with ``-2``, ``-3``... added when another selected workflow
    already has that name. Deterministic, so reports can name the checks a run expects.
    """
    names: dict[str, str] = {}
    used = {
        path.rsplit("/", 1)[-1]
        for path in paths
        if path.startswith(".github/workflows/") and path.count("/") == 2
    }
    for path in paths:
        if path.startswith(".github/workflows/") and path.count("/") == 2:
            names[path] = path.rsplit("/", 1)[-1]
            continue
        name = path.removeprefix(LOCAL_WORKFLOW_PREFIX).rsplit("/", 1)[-1]
        stem, dot, suffix = name.rpartition(".")
        candidate, number = name, 2
        while candidate in used:
            candidate, number = f"{stem}-{number}{dot}{suffix}", number + 1
        used.add(candidate)
        names[path] = candidate
    return names


class WorkflowLoader(yaml.SafeLoader):
    pass


WorkflowLoader.yaml_implicit_resolvers = {
    key: [(tag, pattern) for tag, pattern in values if tag != "tag:yaml.org,2002:bool"]
    for key, values in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
WorkflowLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$", re.I), list("tTfF")
)


def workflow(text: str) -> dict:
    # YAML 1.2 booleans: preserve 'on' while keeping true/false typed correctly.
    data = yaml.load(text, Loader=WorkflowLoader)
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
        raise Blocked("Invalid workflow: expected a jobs mapping")
    return data


def is_review_action(uses: object) -> bool:
    return isinstance(uses, str) and "mergecraft" in uses.lower()


def uses_review_action(data: dict) -> bool:
    for job in data["jobs"].values():
        steps = job.get("steps") if isinstance(job, dict) else None
        if isinstance(steps, list) and any(
            isinstance(step, dict) and is_review_action(step.get("uses")) for step in steps
        ):
            return True
    return False


def is_pr_workflow(data: dict) -> bool:
    events = data.get("on") or {}
    return events == "pull_request" or (isinstance(events, (list, dict)) and "pull_request" in events)


# The secrets context, not a property such as needs.scan.outputs.secrets-found or
# inputs.secrets.TOKEN: never preceded by ".", a word character or "-".
_CONTEXT = r"(?<![.\w-])secrets"
_SECRET_NAME = re.compile(_CONTEXT + r"\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)(?![\w-])", re.I)
_SECRET_INDEX = re.compile(_CONTEXT + r"\s*\[\s*(?:'([^'\]]+)'|\"([^\"\]]+)\")\s*\]", re.I)
# Access that cannot be resolved statically: toJSON(secrets), secrets.*, secrets[<expr>].
_SECRET_DYNAMIC = re.compile(
    r"toJSON\s*\(\s*secrets\s*\)|"
    + _CONTEXT
    + r"\s*\.\s*\*|"
    + _CONTEXT
    + r"\s*\[(?!\s*(?:'[^'\]]+'|\"[^\"\]]+\")\s*\])",
    re.I,
)
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
# A context indexed by a string literal that must survive _code: secrets['NAME'] names
# a secret and github['token'] is github.token.
_INDEXED_CONTEXT = re.compile(r"(?<![.\w-])(?:secrets|github)\s*\[\s*\Z", re.I)
_INDEX_AFTER = re.compile(r"\s*\]")
# Longest text before a literal that _INDEXED_CONTEXT needs to see, blanks included.
_INDEX_CONTEXT_WINDOW = 256


def _embedded_expressions(text: str) -> list[str]:
    """The inside of every ``${{ }}`` in ``text``.

    The closing braces are searched outside single-quoted string literals:
    ``format('{{ {0} }}', secrets.X)`` contains ``}}`` without ending there.
    An unterminated expression extends to the end of the text.
    """
    found, position = [], 0
    while (start := text.find("${{", position)) >= 0:
        index = start + 3
        while index < len(text):
            if text[index] == "'":
                literal = _STRING_LITERAL.match(text, index)
                index = literal.end() if literal else len(text)
            elif text.startswith("}}", index):
                break
            else:
                index += 1
        found.append(text[start + 3 : index])
        position = index + 2
    return found


def _code(expression: str) -> str:
    """The expression with string literals emptied, so words inside text such as
    ``'rotate secrets'`` are not read as references. A literal used as the index
    of ``secrets[...]`` or ``github[...]`` is kept: it names the secret or property.

    Linear: only a bounded stretch before each literal is inspected (an index
    padded with more blanks than that is emptied, which reads as dynamic access,
    the safe direction for secrets).
    """

    def replace(match: re.Match) -> str:
        start = match.start()
        before = expression[max(0, start - _INDEX_CONTEXT_WINDOW) : start]
        if _INDEXED_CONTEXT.search(before) and _INDEX_AFTER.match(expression, match.end()):
            return match.group()
        return "''"

    return _STRING_LITERAL.sub(replace, expression)


_BARE_SECRETS = re.compile(_CONTEXT + r"(?![\w-])(?!\s*[.\[])", re.I)
_GITHUB_TOKEN = re.compile(r"(?<![.\w-])github\s*(?:\.\s*token(?![\w-])|\[\s*['\"]token['\"]\s*\])", re.I)


def _expressions(document, conditional: bool = False):
    """Text GitHub Actions evaluates as an expression: the inside of every ``${{ }}``,
    plus whole ``if:`` values, which are expressions without the braces.

    Shell and program text in ``run:`` is not an expression; ``app.secrets['x']``
    in a script is the program's own variable, not a workflow secret.
    """
    if isinstance(document, str):
        yield from map(_code, _embedded_expressions(document))
        if conditional and "${{" not in document:
            yield _code(document)
    elif isinstance(document, dict):
        for key, value in document.items():
            yield from _expressions(key)
            yield from _expressions(value, conditional=key == "if")
    elif isinstance(document, (list, tuple)):
        for value in document:
            yield from _expressions(value)


def secret_references(document) -> tuple[set[str], bool]:
    """Secret names a workflow fragment references, and whether any access is dynamic.

    Supports ``secrets.NAME`` and ``secrets['NAME']``/``secrets["NAME"]``. Dynamic
    access (``toJSON(secrets)``, ``secrets.*``, ``secrets[<expression>]`` or a bare
    ``secrets`` inside ``${{ }}``) means "may read every configured secret".
    """
    names: set[str] = set()
    dynamic = False
    for expression in _expressions(document):
        names.update(_SECRET_NAME.findall(expression))
        names.update(a or b for a, b in _SECRET_INDEX.findall(expression))
        if _SECRET_DYNAMIC.search(expression) or _BARE_SECRETS.search(expression):
            dynamic = True
    return names, dynamic


def github_token_referenced(document) -> bool:
    """``github.token`` (act derives it from the GITHUB_TOKEN secret) or the secret itself."""
    names, dynamic = secret_references(document)
    return (
        dynamic
        or bool({n.upper() for n in names} & {"GITHUB_TOKEN", "GH_TOKEN"})
        or any(_GITHUB_TOKEN.search(expression) for expression in _expressions(document))
    )


LOCAL_RUNNERS = ("ubuntu-latest", "ubuntu-24.04")
EXTERNAL_RUNNERS = ("ubuntu-22.04", "ubuntu-20.04")


# Refresh with docker buildx imagetools inspect <tag>. Review the publisher and
# Linux amd64/arm64 manifests, then update the index digest and launch snapshots together.
RUNTIME_IMAGES = {
    "ubuntu-22.04": "ghcr.io/catthehacker/ubuntu:act-22.04@sha256:0e32bd8aad68cf9eb9685d7ee2827e593c1e484290d3fa78b4fdf1909083698c",
    "ubuntu-20.04": "ghcr.io/catthehacker/ubuntu:act-20.04@sha256:48f10e978f6cc7b4034a6958fe03de2dad322502d4792033457586ba08cbea12",
    "gitleaks-8.30.1": "docker.io/zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f",
}


def runtime_image(key: str, context: str) -> str:
    image = RUNTIME_IMAGES.get(key, "")
    if not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image):
        raise Blocked(f"{context}: no reviewed image digest for {key}")
    return image


def _validate_runner(jid: str, job: dict) -> None:
    strategy = job.get("strategy", {})
    if not isinstance(strategy, dict):
        raise Blocked(f"{jid}: expected a strategy mapping")
    matrix = strategy.get("matrix", {})
    if not isinstance(matrix, dict):
        raise Blocked(f"{jid}: expected a static matrix mapping")
    for axis, values in matrix.items():
        if not isinstance(axis, str) or not isinstance(values, list) or not values:
            raise Blocked(f"{jid}: expected a nonempty static list for matrix axis {axis}")
        if axis in ("include", "exclude") and not all(isinstance(v, dict) for v in values):
            raise Blocked(f"{jid}: expected mappings in matrix {axis}")

    runner = job.get("runs-on")
    if isinstance(runner, list) and len(runner) == 1:
        runner = job["runs-on"] = runner[0]
    if not isinstance(runner, str):
        raise Blocked(f"{jid}: unsupported runner, expected one Ubuntu label")

    labels = [runner]
    if match := re.fullmatch(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}", runner):
        axis = match[1]
        labels = list(matrix.get(axis, []))
        for entry in matrix.get("include", []):
            if axis in entry or axis not in matrix:
                labels.append(entry.get(axis))
    if not labels or any(label not in (*LOCAL_RUNNERS, *EXTERNAL_RUNNERS) for label in labels):
        raise Blocked(f"{jid}: unsupported runner {runner}")
    # act receives both external platform mappings on every invocation.
    for label in EXTERNAL_RUNNERS:
        runtime_image(label, jid)


def plan(text: str, available_secrets: set[str], variables: dict[str, str]) -> tuple[dict, list[str]]:
    """Reject unsupported execution instead of silently dropping mandatory checks."""
    try:
        data = workflow(text)
    except yaml.YAMLError as exc:
        raise Blocked("Invalid workflow: malformed YAML") from exc
    if not is_pr_workflow(data):
        raise Blocked("Only pull_request CI workflows are supported; deployment workflows are excluded")
    result = copy.deepcopy(data)
    notes = []
    for jid, job in result["jobs"].items():
        if not isinstance(jid, str) or not isinstance(job, dict):
            raise Blocked(f"{jid}: expected a named job mapping")
        condition = str(job.get("if", ""))
        var_condition = re.fullmatch(r"\s*(?:\$\{\{\s*)?vars\.(\w+)\s*==\s*'true'\s*(?:\}\})?\s*", condition)
        if var_condition and variables.get(var_condition[1]) != "true":
            notes.append(f"{jid}: disabled by local vars.{var_condition[1]}")
            continue
        if "uses" in job:
            raise Blocked(f"{jid}: reusable workflow requires a local adapter")
        if job.get("environment"):
            raise Blocked(f"{jid}: deployment environments require GitHub approval semantics")
        _validate_runner(jid, job)
        permissions = job.get("permissions", data.get("permissions", {}))
        if isinstance(permissions, dict) and permissions.get("id-token") == "write":
            raise Blocked(f"{jid}: GitHub OIDC is unavailable locally")
        steps = job.get("steps", [])
        if not isinstance(steps, list):
            raise Blocked(f"{jid}: expected a list of steps")
        for step in steps:
            if not isinstance(step, dict) or not isinstance(step.get("uses", ""), str):
                raise Blocked(f"{jid}: expected a step mapping with a string action reference")
            uses = step.get("uses", "")
            if is_review_action(uses):
                raise Blocked(
                    "Use the separate mergeCraft review toggle instead of its GitHub Action workflow"
                )
            if uses.startswith("github/codeql-action/"):
                raise Blocked("CodeQL requires a separately configured local adapter and applicable license")
            if uses.startswith("actions/checkout@"):
                checkout = step.get("with", {})
                if not isinstance(checkout, dict):
                    raise Blocked(f"{jid}: expected a checkout input mapping")
                if any(
                    checkout.get(k)
                    for k in ("repository", "ref", "path", "submodules", "lfs", "sparse-checkout")
                ):
                    raise Blocked(f"{jid}: custom checkout settings need a local adapter")
            if uses.startswith("gitleaks/gitleaks-action@"):
                # Its wrapper fetches GitHub metadata and may require an org license.
                # Run the same pinned open-source scanner against local full history.
                env = step.get("env", {})
                if not isinstance(env, dict):
                    raise Blocked(f"{jid}: expected a Gitleaks environment mapping")
                version = env.get("GITLEAKS_VERSION", "8.30.1")
                if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
                    raise Blocked(f"{jid}: Gitleaks requires an explicit numeric version")
                image = runtime_image(f"gitleaks-{version}", jid)
                step.clear()
                step.update(
                    {
                        "name": "Gitleaks (local full-history adapter)",
                        "run": f'docker run --rm -v "$PWD:/repo:ro" {image} git /repo --redact --no-banner',
                    }
                )
                notes.append(f"{jid}: Gitleaks v{version} scans full history locally; no GitHub API token")
        scope = {"workflow_env": data.get("env"), "job": job}
        # Dynamic access (toJSON(secrets), secrets[expr]) adds no statically known
        # requirement; explicitly named secrets are still required.
        required, _ = secret_references(scope)
        configured = {name.upper() for name in available_secrets}
        missing = {name for name in required if name.upper() not in configured}
        if missing:
            raise Blocked(f"{jid}: local secrets required: {', '.join(sorted(missing))}")
        if (
            any(_GITHUB_TOKEN.search(expression) for expression in _expressions(scope))
            and "GITHUB_TOKEN" not in configured
        ):
            raise Blocked(f"{jid}: enable GitHub authentication in repository settings for github.token")
        if job.get("runs-on") in LOCAL_RUNNERS and not job.get("container"):
            setup = {
                "name": "Prepare local runner workspace",
                "run": 'sudo chown -R "$(id -u):$(id -g)" "$GITHUB_WORKSPACE" /var/run/act\nsudo chgrp "$(id -g)" /var/run/docker.sock\nsudo chmod g+rw /var/run/docker.sock',
            }
            steps = job.get("steps", [])
            # act's local checkout copies tracked files; fix their ownership immediately afterwards.
            index = next(
                (i + 1 for i, s in enumerate(steps) if s.get("uses", "").startswith("actions/checkout@")), 0
            )
            steps.insert(index, setup)
    return result, notes


def eligible(pr: dict, repo: str) -> bool:
    return (
        not pr["draft"] and pr["state"] == "open" and (pr["head"].get("repo") or {}).get("full_name") == repo
    )


# Per-repository dependency caches (``localci.dependency_cache``) use the same
# same-repository vs fork distinction: only eligible PRs write the trusted tier;
# fork heads use a separate untrusted tier so PR code cannot poison shared caches.


def review_state(code: int) -> tuple[str, str]:
    return {
        0: ("success", "Review passed"),
        10: ("success", "Review completed with non-blocking findings"),
        11: ("failure", "Blocking review findings"),
        12: ("failure", "Review failed"),
        20: ("blocked", "Review inconclusive"),
        30: ("blocked", "Review configuration required"),
        40: ("error", "Review provider/infrastructure failure"),
        50: ("error", "Review timed out"),
    }.get(code, ("error", f"Review exited {code}"))


def bot_pr(pr: dict) -> bool:
    """Bot-authored PRs (dependency updaters and similar) carry third-party content."""
    user = pr.get("user") or {}
    return user.get("type") == "Bot" or user.get("login", "").casefold().endswith("[bot]")


BOT_HOLD = "Bot-authored PR awaiting operator approval; review the change, then run it from the dashboard"
DEPENDABOT_SKIP = "Dependabot PR: mergeCraft review is disabled"
SKIP_PATHS_SKIP = "Review skipped by trusted base policy (review.skipWhenOnly)"
SKIP_CI_GLOBAL = "CI skipped by trusted base policy (ci.skipWhenOnly)"
SKIP_CI_WORKFLOW = "CI workflow skipped by trusted base policy ({path}; {rule})"
CI_FORCE_FULL_LABEL = "my-ci:full-ci"


def dependabot_pr(pr: dict) -> bool:
    """Branch names are collaborator-controlled; only the PR author proves origin."""
    return (pr.get("user") or {}).get("login", "").casefold() == "dependabot[bot]"

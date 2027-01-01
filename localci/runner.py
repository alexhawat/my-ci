import asyncio
import base64
import contextlib
import functools
import hashlib
import ipaddress
import json
import logging
import os
import posixpath
import re
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.parse
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

import yaml

from localci import ci_report
from localci.agent_sandbox import MAX_FRAME, NETWORK_POLICY
from localci.dependency_cache import docker_host_path, guard_cache, merge_container_options, wiring_for_run
from localci.git_mirror import checkout_from_mirror, checkout_from_network, git_mirrors_enabled
from localci.github import GitHub
from localci.job_storage import IMAGES, bounded_image, job_storage, mount_job_memory
from localci.nested_docker import FAULT_MESSAGE, PROBE, FaultEvidence, has_fault
from localci.policy import (
    DEPENDABOT_SKIP,
    EXTERNAL_RUNNERS,
    LOCAL_RUNNERS,
    SKIP_PATHS_SKIP,
    Blocked,
    CiSkipPolicy,
    changed_paths_from_diff,
    ci_workflow_skip_reason,
    dependabot_pr,
    github_token_referenced,
    is_local_workflow,
    paths_match_skip_globs,
    plan,
    pr_force_full_ci,
    runtime_image,
    secret_references,
    take_ci_skip_policy,
    take_review_skip_globs,
    workflow_files,
)
from localci.review_config import (
    NO_REVIEW_CREDENTIAL,
    apply_token_ceiling,
    effective_review_config,
    review_environment,
)
from localci.review_evidence import (
    classify_review,
    configuration_diagnostic,
    primary_findings,
    terminal_event,
)
from localci.run_limits import ArchiveTooLarge, ArtifactBudget, has_memory, has_space, write_archive
from localci.runtime_users import INSPECT, ISOLATED, ReviewRelay, pack_review
from localci.runtime_users_init import share_outputs
from localci.storage_budget import Lease, Policy
from localci.store import NESTED_DOCKER_FAULT, PR_PAUSED, PR_PAUSED_MESSAGE, Store
from localci.telemetry import sample_resources


def apply_review_token_ceiling(review_config, token_ceiling: int | None) -> None:
    """Cap the trusted base review config at the operator's token ceiling.

    Other keys of `runBounds`, `review` and `review.roundBudgets` are kept. A
    section that is not a mapping raises ValueError with a message for the operator.
    """
    blockers = apply_token_ceiling(review_config, token_ceiling)
    if blockers:
        raise ValueError(blockers[0].message)


class Cancelled(RuntimeError):
    pass


class NestedDockerFault(RuntimeError):
    """The CI worker's nested Docker is broken; the run's failures say nothing about the code."""


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Fragments derived from a secret (its stripped form, individual lines, base64 windows)
# are redacted only when reasonably long, so short pieces cannot wreck unrelated log text.
MIN_SECRET_FRAGMENT = 8
# Single lines of a multi-line secret (a kubeconfig, a JSON key file) are often ordinary
# text such as "clusters:"; only lines long enough to be distinctive become patterns.
MIN_SECRET_LINE = 12
_PEM_ARMOR = re.compile(r"-----(?:BEGIN|END) [A-Z0-9 ]+-----")
OUTPUT_LINE_LIMIT = 100_000
OUTPUT_DRAIN_SECONDS = 10
OVERSIZED_LINE = "[oversized output line omitted]\n"
CAPTURE_LIMIT = 2_000_000  # Bytes of captured stdout (workflow files, review.patch).
STANDARD_JOB_ARCHIVE = Path("/opt/localci/runner-image.tar")
LIGHTWEIGHT_JOB_ARCHIVE = Path("/opt/localci/lightweight-runner-image.tar")
HELD_BYTES = 16_384  # Trailing base64 lines a log batch may keep back for the next one.


def strip_controls(text: str) -> str:
    return _CONTROL.sub("", _ANSI.sub("", text))


_URLSAFE = str.maketrans("+/", "-_")


def _base64_forms(secret: bytes) -> set[str]:
    """Base64 of the secret on its own and embedded in a longer value.

    ``user:SECRET`` or ``SECRET\n`` encode the secret at a different byte offset
    and with different padding. Encoding it at each of the three alignments and
    keeping only the characters that depend on the secret alone gives a core that
    appears in every such encoding. Both the standard and URL-safe alphabets.
    """
    forms = {base64.b64encode(secret).decode()}
    for offset in range(3):
        encoded = base64.b64encode(b"\0" * offset + secret).decode()
        start = -(-offset * 8 // 6)  # First character made only of secret bits.
        end = (offset + len(secret)) * 8 // 6  # Characters complete without later bytes.
        forms.add(encoded[start:end])
    forms |= {form.translate(_URLSAFE) for form in forms}
    return {form for form in forms if len(form) >= MIN_SECRET_FRAGMENT}


_BASE64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/_-"
# Encoded secrets are also found piecewise: every BASE64_WINDOW-character substring
# of an encoding is indexed, and text is probed every BASE64_STEP characters (plus
# at both ends of each token). Any stretch of at least BASE64_WINDOW + BASE64_STEP - 1
# encoded characters is therefore found wherever it is, and a stretch of at least
# BASE64_WINDOW characters at the start or end of a token. 12 base64 characters are
# 72 secret bits, so ordinary output does not match by chance.
BASE64_WINDOW = 12
BASE64_STEP = 4
_GUARANTEED = BASE64_WINDOW + BASE64_STEP - 1
# A maximal run of base64 characters (standard and URL-safe) long enough to hold a window.
_BASE64_TOKEN = re.compile(rf"(?<![A-Za-z0-9+/_-])([A-Za-z0-9+/_-]{{{BASE64_WINDOW},}})(={{0,2}})")


@functools.lru_cache(maxsize=16)
def _base64_index(secrets: tuple[str, ...]) -> tuple[frozenset[str], tuple[str, ...]]:
    """Every BASE64_WINDOW-character window of every base64 form of the secrets, and
    the cores too short to be found reliably by windows (searched for whole)."""
    windows: set[str] = set()
    short: set[str] = set()
    for secret in secrets:
        if not secret.strip():
            continue
        for form in _base64_forms(secret.encode()):
            core = form.rstrip("=")
            if len(core) < _GUARANTEED:
                short.add(core)
            windows.update(core[i : i + BASE64_WINDOW] for i in range(len(core) - BASE64_WINDOW + 1))
    return frozenset(windows), tuple(core for core in short if len(core) >= MIN_SECRET_FRAGMENT)


def _probe(token: str, windows: frozenset[str]) -> bool:
    """Whether ``token`` holds a window: every BASE64_STEP characters and at both ends."""
    size = BASE64_WINDOW
    last = len(token) - size
    if last < 0:
        return False
    if token[:size] in windows or token[last:] in windows:
        return True
    for position in range(BASE64_STEP, last, BASE64_STEP):
        if token[position : position + size] in windows:
            return True
    return False


def _base64_tail(line: str) -> tuple[int, int, int]:
    """The base64 token (padding and trailing blanks excluded) that ends ``line``:
    start, end and length. Plain string scans from the end: linear even for a very
    long line, which a regular expression retried at every position would not be."""
    end = len(line.rstrip(" \t\r").rstrip("="))
    start = len(line[:end].rstrip(_BASE64_ALPHABET))
    return start, end, end - start


def _plausible_base64_line(line: str) -> bool:
    """Only hold a whole base64 payload, not any ordinary line ending in a word."""
    start, _, length = _base64_tail(line)
    if length < BASE64_WINDOW:
        return False
    payload = line[:start].strip()
    return not payload or payload == "|" or (payload.startswith("[") and payload.endswith("|"))


def _joined_spans(joined: str, offsets: list[int], windows: frozenset[str], short: tuple[str, ...]):
    """Spans of ``joined`` covered by an encoded secret that crosses a line boundary.

    An encoding inside a single token is the token scan's job; here only windows
    around each boundary between tokens are probed: the last window of the token
    before it, the first window after it and the two in between on the same
    BASE64_STEP grid. Every stretch of BASE64_WINDOW + BASE64_STEP - 1 encoded
    characters that crosses a boundary holds one of them. A hit is extended one
    character at a time while every window is indexed, so the span reaches the
    true ends of the encoding, including pieces too small to be found alone.
    """
    size = BASE64_WINDOW
    last = len(joined) - size
    probes = sorted(
        position
        for boundary in offsets[1:]
        for position in range(boundary - size, boundary + 1, BASE64_STEP)
        if 0 <= position <= last
    )
    spans = []
    covered = 0  # Positions before this are already inside a span.
    for position in probes:
        if position < covered or joined[position : position + size] not in windows:
            continue
        first = position
        while first > covered and joined[first - 1 : first - 1 + size] in windows:
            first -= 1
        final = position
        while final < last and joined[final + 1 : final + 1 + size] in windows:
            final += 1
        spans.append((first, final + size))
        covered = final + 1
    for core in short:
        found = joined.find(core)
        while found >= 0:
            spans.append((found, found + len(core)))
            found = joined.find(core, found + 1)
    return spans


def _redact_wrapped_base64(text: str, windows: frozenset[str], short: tuple[str, ...]) -> str:
    """Redact encoded secrets that a tool wrapped across consecutive output lines.

    ``base64`` breaks long output into lines (76 columns; PEM 64; ``fold -w N``),
    so no single line holds the whole encoding. Consecutive lines that end in a
    base64 token are joined (a final 1-3 character token, as the last line of a
    wrapped block often is, closes the run) and every token that overlaps an
    encoded secret in the joined text is redacted, so the edges of the encoding on
    neighbouring lines go too. A line prefix (act's ``[job]   | ``) is kept.
    """
    if "\n" not in text:
        return text
    lines = text.split("\n")
    run: list[tuple[int, int, int]] = []  # line index, token start, token end

    def flush():
        if len(run) > 1:
            joined = "".join(lines[index][start:end] for index, start, end in run)
            offsets, offset = [], 0
            for _, start, end in run:
                offsets.append(offset)
                offset += end - start
            spans = sorted(_joined_spans(joined, offsets, windows, short))
            current = 0  # Spans ending at or before a token cannot touch later tokens.
            for (index, start, end), first in zip(run if spans else (), offsets, strict=False):
                after = first + end - start
                while current < len(spans) and spans[current][1] <= first:
                    current += 1
                if current < len(spans) and spans[current][0] < after:
                    line = lines[index]
                    lines[index] = line[:start] + "[redacted]" + line[end:].lstrip("=")
        run.clear()

    for index, line in enumerate(lines):
        start, end, size = _base64_tail(line)
        if size >= 4:
            run.append((index, start, end))
        elif size and run:
            run.append((index, start, end))  # A short last line closes the run.
            flush()
        else:
            flush()
    flush()
    return "\n".join(lines)


def _redact_base64(text: str, secrets: tuple[str, ...]) -> str:
    """Redact base64 encodings of secrets, including partial and wrapped ones.

    First wrapped blocks (see ``_redact_wrapped_base64``), then every remaining
    base64 token that holds a window of an encoding, wherever it is on its line:
    this alone covers a block interleaved with other output, split across two
    calls (log batches are flushed every 0.25 s or 64 KiB) or wrapped at any
    width of at least BASE64_WINDOW + BASE64_STEP - 1 columns.

    Residual exposure: a piece of an encoding cut off from the rest by an
    interleaved line, a batch boundary or a prefix glued to the token with
    base64 characters survives if it is shorter than 15 base64 characters
    (BASE64_WINDOW + BASE64_STEP - 1, at most 10 secret bytes), or shorter than
    12 characters (at most 8 bytes) when it is at the start or end of its token.
    Secrets whose encoding is shorter than 15 characters (about 10 bytes) are only
    found whole, on one line or across a wrapped block.
    """
    windows, short = _base64_index(secrets)
    if not windows and not short:
        return text
    text = _redact_wrapped_base64(text, windows, short)
    if not windows:
        return text
    return _BASE64_TOKEN.sub(
        lambda match: "[redacted]" if _probe(match[1], windows) else match[0],
        text,
    )


def _distinctive(fragment: str) -> bool:
    """A short line that looks like a credential, not like ordinary text."""
    return (
        not any(c.isspace() for c in fragment)
        and any(c.isdigit() for c in fragment)
        and any(c.isalpha() for c in fragment)
    )


@functools.lru_cache(maxsize=16)
def _secret_forms(secrets: tuple[str, ...]) -> tuple[str, ...]:
    forms: set[str] = set()
    for secret in secrets:
        if not secret.strip():
            continue  # A blank value would replace every space or newline in the log.
        forms |= _base64_forms(secret.encode())
        # These encodings are never shorter than the value itself.
        forms |= {
            secret,
            json.dumps(secret)[1:-1],
            json.dumps(secret, ensure_ascii=False)[1:-1],
            urllib.parse.quote(secret, safe=""),
        }
        # Logs are line-oriented and stripped of control characters: also cover
        # the normalised value and each line of a multi-line secret.
        normalised = strip_controls(secret)
        if len(normalised) >= MIN_SECRET_FRAGMENT:
            forms.add(normalised)
        for line in re.split(r"\r\n|\r|\n", secret):
            for fragment in (line.strip(), strip_controls(line).strip()):
                if _PEM_ARMOR.fullmatch(fragment):
                    continue
                # A password line printed on its own, but not "clusters:" or "name: a".
                if len(fragment) >= MIN_SECRET_LINE or (
                    len(fragment) >= MIN_SECRET_FRAGMENT and _distinctive(fragment)
                ):
                    forms.add(fragment)
    forms.discard("")
    return tuple(sorted(forms, key=len, reverse=True))


def redaction_values(ci: dict[str, str], review: dict[str, str]) -> list[str]:
    """Indexed review-provider names are public metadata. Their credentials remain secret."""
    return [*ci.values(), *(v for k, v in review.items() if not re.fullmatch(r"LLM_PROVIDER_[0-9]+", k))]


def redact(text: str, secrets: list[str]) -> str:
    key = tuple(secrets)
    for form in _secret_forms(key):
        text = text.replace(form, "[redacted]")
    text = _redact_base64(text, key)
    return re.sub(r"(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)", "[redacted]", text)


def sanitize(text: str, secrets: list[str]) -> str:
    """Redact, strip escapes/control characters, then redact again.

    The first pass catches secrets that themselves contain stripped characters;
    the second catches secrets split by escapes that stripping rejoined. When
    stripping changed nothing, the second pass would see the first pass's own
    output again and is skipped.
    """
    first = redact(text, secrets)
    stripped = strip_controls(first)
    return first if stripped == first else redact(stripped, secrets)


AGENT_FILES = {
    "agents.md",
    "agents.override.md",
    "claude.md",
    "claude.local.md",
    "gemini.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    "opencode.json",
    "opencode.jsonc",
    ".mcp.json",
}
AGENT_PREFIXES = (".aider",)
# Generic names that are agent rule files at the top of a repository but ordinary
# documentation deeper in the tree (docs/agent.md, docs/CONTEXT.md).
ROOT_AGENT_FILES = {"agent.md", "context.md"}
AGENT_DIRS = {
    ".cursor",
    ".claude",
    ".opencode",
    ".mergecraft",
    ".agents",
    ".clinerules",
    ".windsurf",
    ".gemini",
    ".roo",
    ".kiro",
    ".junie",
}
# Entries that are agent configuration only inside a particular directory.
SCOPED_AGENT_ENTRIES = {
    ".github": {"copilot-instructions.md", "instructions", "prompts", "chatmodes", "agents"},
    ".vscode": {"mcp.json"},
}


_DOTENV_KEY = re.compile(r"[A-Za-z0-9_.]+")  # What godotenv accepts as a name (ASCII subset).
_DOTENV_BLANK = " \t\v\f\r\x85\xa0"  # godotenv's isSpace: trimmed around unquoted values.


def _dotenv_value(value: str, unused: str) -> str:
    """One value for act's ``--secret-file``/``--var-file``, read by joho/godotenv v1.5.1.

    Single-quoted values are taken literally, but the closing quote must not follow
    a backslash. Double-quoted values get backslash escapes (``\\n``, ``\\r``, and a
    backslash before any other character drops it) and then ``$NAME`` expansion,
    which ``\\$`` prevents; a value must not end in ``"`` either, since quote
    characters at both ends are trimmed: an empty expansion of a name that is not
    in the file is appended to keep it. Unquoted values are trimmed, lose a
    `` #comment`` and get ``$`` expansion: used only for a value ending in a
    backslash, which neither quoted form can hold.
    """
    if not any(c in value for c in "'\n\r") and not value.endswith("\\"):
        return f"'{value}'"
    if not value.endswith("\\"):
        escaped = "".join(
            {"\\": "\\\\", '"': '\\"', "$": "\\$", "\n": "\\n", "\r": "\\r"}.get(c, c) for c in value
        )
        return f'"{escaped}' + ("${" + unused + "}" if value.endswith('"') else "") + '"'
    unquoted_safe = (
        not any(c in value for c in "\n\r")
        and value[:1] not in ("'", '"', *_DOTENV_BLANK)
        and value[-1:] not in _DOTENV_BLANK
        and not any(value[i] == "#" and value[i - 1] in _DOTENV_BLANK for i in range(1, len(value)))
    )
    if unquoted_safe:
        return value.replace("$", "\\$")
    raise RuntimeError("A variable or secret value ending in a backslash cannot be passed to act unchanged")


def dotenv_file(values: dict[str, str]) -> str:
    """The ``KEY=value`` file act reads with godotenv, every value preserved exactly.

    The only encoder for act's secret and variable files: unquoted ``KEY=value``
    would lose `` #...`` and surrounding blanks and expand ``$VAR``; JSON
    double-quoting additionally mangles ``\\uXXXX`` escapes. Non-ASCII is written
    as UTF-8.
    """
    unused = "LOCALCI_EMPTY"
    while unused in values:
        unused += "_"
    lines = []
    for key, value in values.items():
        if not _DOTENV_KEY.fullmatch(key):
            raise RuntimeError(f"Name {key!r} is not usable in act's secret or variable files")
        lines.append(f"{key}={_dotenv_value(str(value), unused)}\n")
    return "".join(lines)


def docker_env_file(values: dict[str, str]) -> str:
    """A ``docker --env-file``: everything after ``=`` is literal (no quotes, comments
    or expansion) and a line is one variable, so values cannot hold line breaks."""
    lines = []
    for key, value in values.items():
        if not key or any(c in key for c in "= \t\r\n\0") or key.startswith("#"):
            raise RuntimeError(f"Name {key!r} is not usable in the review environment")
        if any(c in value for c in "\r\n\0"):
            raise RuntimeError(
                f"Value of {key} contains a line break or NUL and cannot be passed to the review"
            )
        lines.append(f"{key}={value}\n")
    return "".join(lines)


# Run with ``sh -c`` in the CI worker (docker:dind, busybox): remove every container on
# the nested daemon and verify none is left. No ``xargs -r``, which busybox builds may
# lack: an empty list must not run ``docker rm`` (it would fail without arguments).
NESTED_CLEANUP = (
    'ids=$(docker ps -aq) && { [ -z "$ids" ] || docker rm -f $ids >/dev/null; } && [ -z "$(docker ps -aq)" ]'
)


WORKER_RUNTIMES = {"privileged": ["--privileged"], "sysbox-runc": ["--runtime=sysbox-runc"]}


def worker_runtime() -> str:
    """The CI worker's container runtime, from LOCALCI_WORKER_RUNTIME.

    ``privileged`` (the default) runs Docker-in-Docker with ``--privileged``.
    ``sysbox-runc`` runs it as a Sysbox system container, which the host must have
    installed and registered as a Docker runtime. ``docker cp`` cannot write into a
    Sysbox container's filesystem, so files are streamed with tar in that mode.
    """
    value = os.environ.get("LOCALCI_WORKER_RUNTIME", "").strip() or "privileged"
    if value not in WORKER_RUNTIMES:
        raise RuntimeError(
            f"LOCALCI_WORKER_RUNTIME must be one of {', '.join(WORKER_RUNTIMES)}; got {value!r}"
        )
    return value


def nested_network_arguments() -> list[str]:
    """dockerd address options for the nested daemon, from LOCALCI_NESTED_BIP and
    LOCALCI_NESTED_ADDRESS_POOL; neither is passed when unset.

    By default the nested daemon gives its docker0 Docker's default bridge address.
    On a host whose daemon sends container DNS to a resolver on the host's own
    docker0 (``"dns"`` in daemon.json set to that address), the nested docker0 then
    holds the resolver's address: the worker's lookups reach its own bridge, where
    nothing answers, and every image pull fails with "server misbehaving". Setting
    ranges that are unused on the host avoids that.
    """
    bip = os.environ.get("LOCALCI_NESTED_BIP", "").strip()
    pool = os.environ.get("LOCALCI_NESTED_ADDRESS_POOL", "").strip()
    args = []
    try:
        interface = ipaddress.ip_interface(bip) if bip else None
        network = ipaddress.ip_network(pool) if pool else None
    except ValueError:
        raise RuntimeError(
            "LOCALCI_NESTED_BIP must be an IPv4 address with prefix and LOCALCI_NESTED_ADDRESS_POOL an IPv4 "
            f"network; got {bip!r} and {pool!r}"
        ) from None
    if interface is not None:
        if interface.version != 4:
            raise RuntimeError(f"LOCALCI_NESTED_BIP must be an IPv4 address with prefix; got {bip!r}")
        args.append(f"--bip={bip}")
    if network is not None:
        if network.version != 4 or network.prefixlen > 24:
            raise RuntimeError(
                f"LOCALCI_NESTED_ADDRESS_POOL must be an IPv4 network of /24 or larger; got {pool!r}"
            )
        args.append(f"--default-address-pool=base={pool},size=24")
    if interface is not None and network is not None and interface.network.overlaps(network):
        raise RuntimeError("LOCALCI_NESTED_BIP must not overlap LOCALCI_NESTED_ADDRESS_POOL")
    return args


def nested_dns_arguments() -> list[str]:
    """dockerd ``--dns`` options for the nested daemon, from LOCALCI_NESTED_DNS.

    On its per-run network the worker resolves through Docker's embedded DNS at a
    loopback address, which containers on the nested daemon's own bridge cannot
    reach; that daemon then falls back to public resolvers. Hosts that need
    internal names inside ``docker build``/``docker run`` steps list their
    resolvers here (comma-separated IP addresses).
    """
    servers = [s.strip() for s in os.environ.get("LOCALCI_NESTED_DNS", "").split(",") if s.strip()]
    for server in servers:
        try:
            if "%" in server:  # dockerd rejects zoned addresses and would not start.
                raise ValueError(server)
            ipaddress.ip_address(server)
        except ValueError:
            raise RuntimeError(
                f"LOCALCI_NESTED_DNS must be comma-separated IP addresses without a zone; got {server!r}"
            ) from None
    return [f"--dns={server}" for server in servers]


def remove_agent_configuration(root: Path) -> list[str]:
    """Delete PR-authored agent instructions/configuration at any depth, case-insensitively.

    Never follows symlinks: a matching link is unlinked itself, and linked
    directories are not descended into. A link named like a directory that holds
    agent configuration (``.github``, ``.vscode``, ``.claude``...) is unlinked too:
    its scoped entries (``copilot-instructions.md``, ``mcp.json``) would otherwise
    stay readable through it, under a target whose own name does not match.
    ``.git`` is skipped.
    """
    removed = []
    for directory, dirs, files in os.walk(root, topdown=True, followlinks=False):
        parent = Path(directory)
        kept = []
        for name in [*dirs, *files]:
            lowered = name.casefold()
            if name == ".git" and parent == root:
                continue
            match = (
                lowered in AGENT_FILES
                or lowered in AGENT_DIRS
                or lowered.startswith(AGENT_PREFIXES)
                or (parent == root and lowered in ROOT_AGENT_FILES)
                or lowered in SCOPED_AGENT_ENTRIES.get(parent.name.casefold(), ())
            )
            target = parent / name
            if not match and lowered in SCOPED_AGENT_ENTRIES:
                match = target.is_symlink()  # The link only; its target is never touched.
            if not match:
                if name in dirs:
                    kept.append(name)
                continue
            if target.is_symlink() or not target.is_dir():
                target.unlink()
            else:
                shutil.rmtree(target)
            removed.append(str(target.relative_to(root)))
        dirs[:] = [d for d in dirs if d in kept]
    return removed


def offline_review_prompt(head: str, base: str) -> str:
    return (
        "Local CI execution context (authoritative for source/scope acquisition): "
        "this is an offline diff review. This context supersedes repository guidance "
        "about GitHub PR API calls, checkout_pr or GitHub Actions scope acquisition. "
        "Retain all domain-specific review criteria and verification requirements. "
        "Scope is already established from /control/review.patch; there is no GitHub "
        "PR API in this container. "
        f"HEAD is {head}; base is {base}. "
        "Do not rediscover the PR, branch or merge-base. Use the supplied full "
        "diff and read every changed file before the terminal verdict. "
        "Plan related reads together and issue independent reads in the same model turn. "
        "Read every changed hunk with its surrounding functions, types and relevant callers; "
        "expand context whenever necessary to verify a finding. Reuse already-read ranges "
        "instead of repeatedly loading entire large files. The full source remains available. "
        "Do not skip scope, analyzers, verification or unresolved coverage to save tokens. "
        "For git grep put all options "
        "before the pattern, revision and -- paths. Unsupported commands must "
        "not be retried unchanged. Reuse precomputed analyzer results. "
        "Retain all required verification and report coverage gaps honestly. "
        "Finish with a concise written review explaining scope, evidence, "
        "findings and remaining uncertainty."
    )


def duration(seconds: float) -> str:
    seconds = round(seconds)
    if seconds % 60:
        return f"{seconds} seconds"
    return "1 minute" if seconds == 60 else f"{seconds // 60} minutes"


def discard_credentials(work: Path):
    # Remove small secret inputs before walking a potentially large checkout.
    try:
        (work / "review-env").unlink(missing_ok=True)
    except OSError:
        logging.getLogger(__name__).warning("Could not unlink review environment before bulk cleanup")
    shutil.rmtree(work / "ci-secrets", ignore_errors=True)


LOG_LIMIT = 8_000_000
LOG_MARKER = "[log truncated]"


async def _archive_io(function, *args):
    # The caller owns a temporary path. Join any in-flight work before unlink.
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class Runner:
    def __init__(self, store: Store, github: GitHub, root: Path, secret_reader):
        self.store, self.github, self.root, self.secret_reader = store, github, root, secret_reader
        self.log_path = root / "unused"
        self.lease: Lease | None = None
        self.run: dict = {}
        self.sensitive: list[str] = []
        self.time_limit = 7200
        self.deadline = 0.0
        self.completed_jobs = 0
        self.fault_evidence = FaultEvidence()
        self._lane = ContextVar("runner_lane", default="setup")
        self._phases: dict[str, str] = {}
        self._write_lock = threading.RLock()
        self.phase = "Setup"
        self.event_count = 0
        self.artifacts = ArtifactBudget()
        self.log_truncated = False
        self.review_events: dict[str, dict] = {}

    @property
    def phase(self):
        return self._phases.get(self._lane.get(), "Setup")

    @phase.setter
    def phase(self, value):
        self._phases[self._lane.get()] = value

    def log(self, text: str):
        with self._write_lock:
            self._log(text)

    def _log(self, text: str):
        # Capture only bounded terminal protocol fields, even after log retention caps.
        if self._lane.get() == "review":
            for line in text.splitlines():
                event = terminal_event(line)
                if event:
                    if event["event"] == "verdict":
                        self.review_events.pop("run_finished", None)
                    self.review_events[event["event"]] = event
        if self._lane.get() != "review":
            for line in text.splitlines():
                parsed = re.match(r"^\[([^]]+)\] ?(.*)", line)
                if parsed:
                    self.fault_evidence.feed(parsed[1], parsed[2])
                    if ci_report.job_result(parsed[1], parsed[2]) == "success":
                        self.completed_jobs += 1
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        if self.log_truncated:
            return
        clean = sanitize(text, self.sensitive)
        events = []
        with self.log_path.open("ab") as f:
            remaining = LOG_LIMIT - f.tell()
            for line in clean.splitlines():
                timestamp = time.time()
                stamp = datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="milliseconds")
                record = f"{stamp} {line}\n".encode()
                marker = f"{stamp} {LOG_MARKER}\n".encode()
                if len(record) + len(marker) > remaining:
                    if remaining >= len(marker):
                        f.write(marker)
                        if self.run.get("id"):
                            events.append((self.run["id"], timestamp, self.phase, "", "warning", LOG_MARKER))
                    self.log_truncated = True
                    break
                f.write(record)
                remaining -= len(record)
                if self.run.get("id") and self.event_count < 50000:
                    # Consume act's single separator only. Extra indentation identifies
                    # step output and must reach the shared result recognizer intact.
                    parsed = re.match(r"^\[([^]]+)\] ?(.*)", line)
                    job = parsed[1] if parsed else ""
                    raw_message = parsed[2] if parsed else line
                    result = ci_report.job_result(job, raw_message) if self._lane.get() != "review" else None
                    message = raw_message.lstrip()
                    if (
                        not result
                        and raw_message != message
                        and re.fullmatch(r"\s*🏁  Job (?:succeeded|failed)\s*", raw_message)
                    ):
                        # Keep forged result-looking output distinguishable in the index.
                        message = raw_message
                    level = (
                        "error"
                        if result == "failure"
                        or re.search(
                            r"^\s*(?:errors?|fatal|failed|failure)\b|❌|\b(?:command not found|permission denied)\b",
                            message,
                            re.I,
                        )
                        else "success"
                        if result == "success"
                        else "warning"
                        if re.search(r"^\s*warn(?:ing)?\b|⚠", message, re.I)
                        else "info"
                    )
                    events.append((self.run["id"], timestamp, self.phase, job, level, message))
                    self.event_count += 1
        self.store.append_events(events)

    def check_cancel(self):
        rows = self.store.rows("SELECT cancel,end_reason FROM runs WHERE id=?", (self.run["id"],))
        if rows and rows[0]["cancel"]:
            raise Cancelled(
                PR_PAUSED_MESSAGE
                if rows[0]["end_reason"] == PR_PAUSED
                else "Cancelled by operator or superseded PR revision"
            )

    def check_deadline(self, step: str | None = None):
        if time.monotonic() > self.deadline:
            raise TimeoutError(
                f"run reached its timeout of {duration(self.time_limit)} during {step or self.phase}"
            )

    def cancelled(self):
        self.check_cancel()
        self.check_deadline()

    async def command(
        self,
        *args: str,
        cwd: Path | None = None,
        env: dict | None = None,
        capture: bool = False,
        check: bool = True,
        max_seconds: int | None = 3600,
        honor_cancel: bool = True,
        output: Path | None = None,
        quiet: bool = False,
        stdin_file: Path | None = None,
        stdout_file: Path | None = None,
        stdout_limit: int | None = None,
        relay: ReviewRelay | None = None,
    ) -> tuple[int, str]:
        """Run a command; ``honor_cancel=False`` is for bounded cleanup that must run anyway.

        The command is killed after ``max_seconds``, and also at the run's deadline when it
        honors cancellation. ``max_seconds=None`` leaves only the deadline, for work that may
        use the whole run.

        Uncaptured, stdout and stderr go to the run log together, in order. With
        ``capture`` stdout is returned as text instead (undecodable bytes replaced);
        with ``output`` its exact bytes are written to that file (review.patch) and
        "" is returned. Captured stdout is never logged and at most 2 MB. A captured
        command's stderr still goes to the run log, sanitized like any output, so
        warnings stay visible without corrupting the captured data; ``quiet``
        discards it instead, for probes whose failure is expected and already
        reported by the caller (an optional file that is absent, a daemon that is
        not ready yet).

        ``stdin_file`` feeds a file to the command's stdin; ``stdout_file`` writes its
        stdout to a file with an optional byte limit, with stderr logged as for a
        captured command. Both are for tar streams into and out of a Sysbox worker.
        """
        if honor_cancel:
            await asyncio.to_thread(self.cancelled)
        captured = capture or output is not None
        if not captured and stdout_file is None and relay is None:
            stderr = asyncio.subprocess.STDOUT
        else:
            stderr = asyncio.subprocess.DEVNULL if quiet else asyncio.subprocess.PIPE
        with contextlib.ExitStack() as files:
            stdin = files.enter_context(stdin_file.open("rb")) if stdin_file else None
            stdout = (
                files.enter_context(stdout_file.open("wb"))
                if stdout_file and stdout_limit is None
                else asyncio.subprocess.PIPE
            )
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE if relay else stdin,
                limit=MAX_FRAME if relay else 65536,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
        data = bytearray()

        async def collect(stream: asyncio.StreamReader):
            # Byte-exact: workflow files and review.patch must not be altered, so long
            # lines are kept and nothing is decoded here; only the total size is bounded.
            while chunk := await stream.read(65536):
                data.extend(chunk)
                if len(data) > CAPTURE_LIMIT:
                    raise RuntimeError("Command output exceeded limit")

        async def log_lines(stream: asyncio.StreamReader):
            pending = b""
            # True while skipping the rest of a line already known to exceed the limit.
            oversized = False
            lines: list[str] = []
            buffered = 0
            last_flush = time.monotonic()

            async def flush(hold: bool = False):
                nonlocal buffered, last_flush
                # Bound commit frequency during verbose scanners without delaying
                # sparse live output. The raw log and structured index stay aligned.
                # A batch flushed while output continues keeps back its trailing lines
                # that end in base64 (bounded): a wrapped encoding is then redacted
                # with its neighbouring lines in one batch instead of in two.
                keep, kept = 0, 0
                while hold and keep < len(lines) and kept + len(lines[-1 - keep]) <= HELD_BYTES:
                    if not _plausible_base64_line(lines[-1 - keep].rstrip("\n")):
                        break
                    kept += len(lines[-1 - keep])
                    keep += 1
                ready = len(lines) - keep
                if ready:
                    await asyncio.to_thread(self.log, "".join(lines[:ready]))
                    del lines[:ready]
                    buffered = kept
                last_flush = time.monotonic()

            def emit(text: str):
                nonlocal buffered
                lines.append(text)
                buffered += len(text)

            while True:
                try:
                    chunk = await asyncio.wait_for(stream.read(65536), timeout=0.25)
                except TimeoutError:
                    await flush()
                    continue
                if not chunk:
                    break
                start = 0
                while True:
                    end = chunk.find(b"\n", start)
                    piece = chunk[start:] if end < 0 else chunk[start:end]
                    if not oversized and len(pending) + len(piece) > OUTPUT_LINE_LIMIT:
                        # Drop the entire line, including its tail, so no secret fragment survives.
                        oversized, pending = True, b""
                        emit(OVERSIZED_LINE)
                    if end < 0:
                        if not oversized:
                            pending += piece  # bounded by the line limit
                        break
                    if oversized:
                        oversized = False
                    else:
                        emit((pending + piece).decode(errors="replace") + "\n")
                    pending = b""
                    start = end + 1
                if buffered >= 65536 or time.monotonic() - last_flush >= 0.25:
                    await flush(hold=True)
            if pending and not oversized:
                emit(pending.decode(errors="replace"))
            await flush()

        async def spool(stream: asyncio.StreamReader, path: Path, remaining: int):
            path.write_bytes(b"")
            while chunk := await stream.read(65536):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ArchiveTooLarge("CI artifact archive byte limit exceeded")
                await _archive_io(write_archive, path, chunk)

        readers = []
        if relay:
            assert proc.stdout and proc.stdin and proc.stderr
            readers.append(asyncio.create_task(relay.serve(proc.stdout, proc.stdin)))
            readers.append(asyncio.create_task(log_lines(proc.stderr)))
        elif proc.stdout and stdout_file and stdout_limit is not None:
            readers.append(asyncio.create_task(spool(proc.stdout, stdout_file, stdout_limit)))
        elif proc.stdout:
            readers.append(asyncio.create_task(collect(proc.stdout) if captured else log_lines(proc.stdout)))
        if (captured or stdout_file is not None) and proc.stderr:
            readers.append(asyncio.create_task(log_lines(proc.stderr)))
        start = time.monotonic()
        try:
            while proc.returncode is None:
                if honor_cancel:
                    await asyncio.to_thread(self.cancelled)
                if max_seconds is None:
                    self.check_deadline()
                elif time.monotonic() - start > max_seconds:
                    raise TimeoutError(
                        f"{args[0]} timed out after {duration(max_seconds)} during {self.phase}"
                    )
                for reader in readers:
                    if reader.done() and reader.exception():
                        raise reader.exception()  # type: ignore[misc]
                await asyncio.sleep(0.4)
            # A Git helper can inherit the pipes and outlive Git. Keep the readers
            # alive while stopping leftover helpers so buffered output and the
            # actual exit status still reach the checkout and merge checks.
            drain_seconds = OUTPUT_DRAIN_SECONDS
            if self.phase == "Checkout" and args[0] == "git" and readers:
                _, pending = await asyncio.wait(readers, timeout=drain_seconds)
                if pending:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, 9)
                    drain_seconds = 2
            try:
                await asyncio.wait_for(asyncio.gather(*readers), timeout=drain_seconds)
            except TimeoutError as exc:
                if str(exc):
                    raise
                raise TimeoutError(f"Timed out draining {args[0]} output during {self.phase}") from exc
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, 9)
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

            # A failed reader may have left a paused, full pipe. Drain after
            # stopping readers so subprocess shutdown cannot wait on it.
            async def drain(stream):
                while await stream.read(65536):
                    pass

            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(2):
                    await asyncio.gather(*(drain(pipe) for pipe in (proc.stdout, proc.stderr) if pipe))
                    await proc.wait()
            raise

        code = proc.returncode or 0
        if code and check:
            raise RuntimeError(f"{args[0]} exited {code}; see run log")
        if output is not None:
            output.write_bytes(bytes(data))
            return code, ""
        return code, data.decode(errors="replace")

    async def copy_to_worker(self, name: str, source: Path, dest: str, sysbox: bool, max_seconds: int = 3600):
        """Copy a file or directory to ``dest`` in the CI worker, as ``docker cp`` would."""
        if not sysbox:
            await self.command("docker", "cp", str(source), f"{name}:{dest}", max_seconds=max_seconds)
            return
        parent, target = posixpath.split(dest.rstrip("/"))
        with tempfile.NamedTemporaryFile(dir=source.parent, prefix=".localci-", suffix=".tar") as archive:

            def pack():
                with tarfile.open(fileobj=archive, mode="w") as bundle:
                    bundle.add(source, arcname=target)
                archive.flush()

            await asyncio.to_thread(pack)
            await self.command(
                "docker",
                "exec",
                "-i",
                name,
                "tar",
                "-xf",
                "-",
                "-C",
                parent or "/",
                stdin_file=Path(archive.name),
                max_seconds=max_seconds,
            )

    async def nested_docker_fault(self, name: str) -> bool:
        """Whether the worker's nested dockerd fails as after Sysbox's listener loss.

        Asks dockerd itself, so nothing a job printed can produce this answer. Also runs
        past the deadline: a job that hangs on a dead dockerd ends in the run's timeout.
        """
        if worker_runtime() != "sysbox-runc":
            return False
        try:
            code, output = await self.command(
                "docker",
                "exec",
                name,
                "sh",
                "-c",
                PROBE,
                check=False,
                capture=True,
                max_seconds=60,
                honor_cancel=False,
            )
        except Exception:
            return False
        if not code or not any(has_fault(line) for line in output.splitlines()):
            return False
        await asyncio.to_thread(self.log, f"Nested Docker probe failed:\n{output}\n")
        return True

    async def copy_review_export(self, name: str, filename: str, dest: Path, limit: int) -> bytes | None:
        """Bound Docker's tar stream before publishing a single redacted report."""

        def publish(path: Path):
            try:
                with tarfile.open(path, "r:") as bundle:
                    member = bundle.next()
                    if (
                        member is None
                        or member.name != filename
                        or not member.isfile()
                        or member.issparse()
                        or not 0 <= member.size <= limit
                    ):
                        return None
                    stream = bundle.extractfile(member)
                    if stream is None:
                        return None
                    with stream:
                        raw = stream.read(limit + 1)
                    if len(raw) != member.size or bundle.next() is not None:
                        return None
            except tarfile.TarError:
                return None
            data = redact(raw.decode(errors="replace"), self.sensitive).encode()
            if len(data) > limit:
                return None
            if not has_space(dest.parent, len(data)):
                raise RuntimeError("Insufficient disk space for review report")
            report = path.with_suffix(".redacted")
            report.write_bytes(data)
            report.replace(dest)
            return data

        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".localci-") as directory:
            path = Path(directory) / "report.tar"
            try:
                code, _ = await self.command(
                    "docker",
                    "cp",
                    f"{name}:/tmp/{filename}",
                    "-",
                    check=False,
                    quiet=True,
                    stdout_file=path,
                    stdout_limit=limit + 65536,
                )
            except ArchiveTooLarge:
                # A rejected optional export must not invalidate the primary report.
                return None
            if code or not path.exists():
                return None
            return await _archive_io(publish, path)

    async def copy_artifacts_from_worker(self, name: str, dest: Path, sysbox: bool):
        """Copy the worker's /artifacts tree into ``dest``; missing artifacts are not an error."""
        args = (
            ("docker", "exec", name, "tar", "-C", "/artifacts", "-cf", "-", ".")
            if sysbox
            else ("docker", "cp", f"{name}:/artifacts/.", "-")
        )
        with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".localci-", suffix=".tar") as archive:
            path = Path(archive.name)
            code, _ = await self.command(
                *args, stdout_file=path, stdout_limit=self.artifacts.wire_left, check=False
            )
            self.artifacts.wire_left -= path.stat().st_size
            if code:
                return
            try:
                await _archive_io(self.artifacts.unpack, path, dest)
            except (tarfile.TarError, OSError) as exc:
                await asyncio.to_thread(self.log, f"Could not copy CI artifacts: {exc}\n")

    async def _quiet_docker(self, *args: str) -> str | None:
        """Return stdout only on success. Never copy daemon diagnostics into logs."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
            )
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), 5)
            except (TimeoutError, asyncio.CancelledError):
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(proc.communicate(), 2)
                raise
        except (OSError, TimeoutError):
            return None
        return output.decode(errors="replace") if proc.returncode == 0 else None

    async def cleanup(self, name: str) -> bool:
        """Docker rm can race a lane's earlier cleanup. Confirm absence on failure."""
        for delay in (0, 0.25):
            await asyncio.sleep(delay)
            if await self._quiet_docker("rm", "-fv", name) is not None:
                return True
            selector = f"id={name}" if re.fullmatch("[a-f0-9]{64}", name) else f"name=^/{re.escape(name)}$"
            if await self._quiet_docker("ps", "-aq", "--filter", selector) == "":
                return True
        logging.getLogger(__name__).warning("Container removal pending for %.20s", name)
        return False

    async def remove_network(self, name: str):
        """Remove a per-run network, waiting briefly for its last container to detach.

        Container removal can outlive its own time limit; a network left behind is
        removed by the worker's sweep, but each one occupies a Docker address pool.
        """
        for delay in (0, 2, 5, 10):
            await asyncio.sleep(delay)
            await self._quiet_docker("network", "rm", name)
            listing = await self._quiet_docker(
                "network", "ls", "--filter", f"name={name}", "--format", "{{.Name}}"
            )
            if listing is not None and name not in listing.split():
                return

    async def cleanup_networks(self, *, startup: bool = False):
        """Sweep containers before networks, using immutable IDs from labeled inventory.

        At startup the exclusive worker has not admitted any runs or lane fixes.
        Otherwise consult leases *after* inventory so newly claimed work stays safe.
        """
        log = logging.getLogger(__name__)
        try:
            async with asyncio.timeout(45):
                for network in (False, True):
                    command = ("network", "ls") if network else ("ps", "-a")
                    field = "{{.Name}}" if network else "{{.Names}}"
                    listing = await self._quiet_docker(
                        *command,
                        "--no-trunc",
                        "--filter",
                        "label=localci.worker=true",
                        "--format",
                        "{{.ID}} " + field,
                    )
                    if listing is None:
                        log.warning("Worker resource inventory unavailable")
                        continue
                    for line in listing.splitlines():
                        fields = line.split()
                        if len(fields) != 2 or not re.fullmatch("[a-f0-9]{64}", fields[0]):
                            continue
                        identifier, name = fields
                        if match := re.fullmatch(r"localci-run-([a-f0-9]{32})(-review)?", name):
                            if network and match[2]:
                                continue
                            query = "SELECT state IN ('running','queued') AS active FROM runs WHERE id=?"
                        elif not network and (
                            match := re.fullmatch(r"localci-lane-fix-([a-f0-9]{32})", name)
                        ):
                            query = "SELECT finished IS NULL AS active FROM lane_attempts WHERE id=?"
                        else:
                            continue
                        rows = await asyncio.to_thread(self.store.rows, query, (match[1],))
                        if not rows or (not startup and rows[0]["active"]):
                            continue
                        if network:
                            if await self._quiet_docker("network", "rm", identifier) is None:
                                log.warning("Network removal pending for %.12s", identifier)
                        else:
                            await self.cleanup(identifier)
        except TimeoutError:
            log.warning("Worker resource sweep timed out")

    def step(self, name: str, state: str, message: str = "", **details):
        with self._write_lock:
            self._step(name, state, message, **details)

    def _steps(self):
        return json.loads(self.store.rows("SELECT steps FROM runs WHERE id=?", (self.run["id"],))[0]["steps"])

    def _step(self, name: str, state: str, message: str = "", **details):
        steps = self._steps()
        entry = next((s for s in steps if s["name"] == name), None)
        now = time.time()
        if entry:
            entry.update(state=state, message=message)
        else:
            entry = {"name": name, "state": state, "message": message, "started": now}
            steps.append(entry)
        entry.update(details)
        if state == "running":
            self.phase = name
            entry["started"] = now
            entry.pop("finished", None)
        elif state != "queued":
            entry["finished"] = now
        self.store.execute(
            "UPDATE runs SET steps=?,published=0 WHERE id=?", (json.dumps(steps), self.run["id"])
        )

    async def changed_paths(self, checkout: Path, base: str, head: str) -> list[str] | None:
        try:
            # Treat renames as delete plus add so both paths must be covered by the policy.
            code, diff = await self.command(
                "git",
                "diff",
                "--name-only",
                "--no-renames",
                "--no-ext-diff",
                "-z",
                f"{base}...{head}",
                "--",
                cwd=checkout,
                check=False,
                capture=True,
            )
        except Cancelled:
            raise
        except (OSError, RuntimeError):
            return None
        return changed_paths_from_diff(diff) if code == 0 else None

    async def review_paths_match(self, checkout: Path, base: str, head: str, globs: tuple[str, ...]) -> bool:
        paths = await self.changed_paths(checkout, base, head)
        return bool(paths) and paths_match_skip_globs(paths, globs)

    async def _trusted_base_mergecraft(
        self,
        checkout: Path,
        base: str,
        head: str,
        *,
        load_policy: bool,
        run_review: bool,
    ) -> tuple[dict, BaseException | None, CiSkipPolicy, list[str] | None]:
        review_config: dict = {}
        review_config_error = None
        ci_policy = CiSkipPolicy()
        changed_paths = None
        if not load_policy:
            return review_config, review_config_error, ci_policy, changed_paths
        try:
            code, base_config = await self.command(
                "git",
                "show",
                f"{base}:.mergecraft/config.yaml",
                cwd=checkout,
                capture=True,
                check=False,
                quiet=True,  # Optional file: absent in most repositories.
            )
            review_config = (yaml.safe_load(base_config) or {}) if code == 0 else {}
            ci_policy = take_ci_skip_policy(review_config)
            if ci_policy.global_globs or ci_policy.workflows:
                changed_paths = await self.changed_paths(checkout, base, head)
        except Cancelled:
            raise
        except (OSError, RuntimeError, yaml.YAMLError) as exc:
            # Let the review lane report the config error while CI still runs.
            if run_review:
                review_config_error = exc
        return review_config, review_config_error, ci_policy, changed_paths

    async def _apply_review_path_skip(
        self,
        checkout: Path,
        base: str,
        head: str,
        review_config: dict,
        config: dict,
        *,
        gated: bool,
        skip_reason: str,
        run_review: bool,
    ) -> tuple[bool, str, bool, bool]:
        skipped_by_policy = False
        use_lightweight_jobs = False
        globs = take_review_skip_globs(review_config)
        if run_review and globs and await self.review_paths_match(checkout, base, head, globs):
            skip_reason = SKIP_PATHS_SKIP
            skipped_by_policy = True
            run_review = False
            use_lightweight_jobs = config.get("variables", {}).get("LOCALCI_LIGHTWEIGHT_JOBS") == "true"
        if skipped_by_policy:
            skip_reason += (
                "; skipped by policy, which meets the passing-review requirement; CI still runs"
                if gated
                else "; skipped by policy; CI still runs"
            )
            await asyncio.to_thread(self.step, "mergeCraft", "skipped", skip_reason, skipped_by_policy=True)
        elif skip_reason:
            skip_reason += "; CI requires a passing review" if gated else "; CI still runs"
            await asyncio.to_thread(self.step, "mergeCraft", "skipped", skip_reason)
        return run_review, skip_reason, skipped_by_policy, use_lightweight_jobs

    async def _prepare_workflow_controls(
        self,
        checkout: Path,
        control: Path,
        run: dict,
        config: dict,
        secrets: dict,
        files: dict[str, str],
    ) -> tuple[list[str], list[str], dict[str, set[str]]]:
        prepared: list[str] = []
        blockers: list[str] = []
        workflow_secrets: dict[str, set[str]] = {}
        for path, filename in files.items():
            override = config.get("workflow_overrides", {}).get(path)
            if override:
                text = override["content"]
                origin = (
                    "uploaded or pasted here"
                    if is_local_workflow(path)
                    else f"imported from {override['source_ref']}"
                )
                await asyncio.to_thread(
                    self.log, f"Using local workflow v{override['version']}: {path} ({origin})\n"
                )
            elif is_local_workflow(path):
                # Deleted after it was selected: there is nothing in the repository to fall back to.
                blockers.append(
                    f"{path}: this local workflow was deleted; unselect it in repository settings"
                )
                await asyncio.to_thread(self.step, filename, "blocked", blockers[-1])
                continue
            else:
                code, text = await self.command(
                    "git",
                    "show",
                    f"{run['base']}:{path}",
                    cwd=checkout,
                    capture=True,
                    check=False,
                    quiet=True,
                )
                if code:
                    blockers.append(f"{path}: not found in base commit {run['base'][:12]}")
                    await asyncio.to_thread(self.step, filename, "blocked", blockers[-1])
                    continue
                await asyncio.to_thread(
                    self.log,
                    f"Using GitHub base {run['base'][:12]}: {path}; "
                    f"executing on {os.environ.get('LOCALCI_HOST_LABEL', 'local worker')}\n",
                )
            try:
                data, notes = plan(text, set(secrets), config.get("variables", {}))
                destination = control / filename
                destination.write_text(yaml.safe_dump(data, sort_keys=False))
                names, dynamic = secret_references(data)
                # Enabling host GitHub login is the operator's opt-in for every selected
                # workflow: actions default their token input to github.token without
                # naming it, so withholding it from "non-referencing" workflows breaks them.
                if "GITHUB_TOKEN" in secrets or github_token_referenced(data):
                    names.add("GITHUB_TOKEN")
                workflow_secrets[destination.name] = set(secrets) if dynamic else {n.upper() for n in names}
                prepared.append(destination.name)
                await asyncio.to_thread(self.log, "\n".join(notes) + "\n")
            except Blocked as exc:
                blockers.append(str(exc))
                await asyncio.to_thread(self.step, filename, "blocked", str(exc))
        return prepared, blockers, workflow_secrets

    async def execute(self, run: dict):
        self.run = run
        config = await asyncio.to_thread(json.loads, run["config"])
        pr = await asyncio.to_thread(json.loads, run["snapshot"])
        review_enabled = bool(config.get("review"))
        gated = bool(config.get("ci_requires_review"))
        skip_reason = DEPENDABOT_SKIP if review_enabled and dependabot_pr(pr) else ""
        run_review = review_enabled and not skip_reason
        # The trusted base's own review.skipWhenOnly policy matched: the repository decided
        # this diff needs no review, so the skip meets a "CI requires a passing review" gate.
        # Every other skip (Dependabot, disabled, credentials, errors) still blocks it.
        skipped_by_policy = False
        use_lightweight_jobs = False
        self.time_limit = config.get("timeout", 7200)
        self.deadline = time.monotonic() + self.time_limit
        lease = self.lease
        if not lease and Policy.read().required:
            raise RuntimeError("Required storage reservation missing")
        work = lease.path / "localci-work" if lease else self.root / "work" / run["id"]
        checkout, control = work / "repo", work / "control"
        self.log_path = self.root / "logs" / f"{run['id']}.log"
        name = f"localci-run-{run['id']}"
        review_name = name + "-review"
        network = name
        metrics = None
        resources = config.get("execution", {})
        final_state, message = "success", "All configured checks passed"
        end_reason = None
        docker_fault = False
        executed = 0  # CI jobs that ran, plus the review.
        ci_jobs = 0  # CI jobs alone: a passing review must not stand in for CI that never ran.
        try:
            await asyncio.to_thread(self.cancelled)
            work.mkdir(parents=True, mode=0o700)
            control.mkdir()
            token = await asyncio.to_thread(self.github.token)
            secrets = await asyncio.to_thread(self.secret_reader, run["repo"], "ci")
            if config.get("github_auth") == "gh":
                secrets = {**secrets, "GITHUB_TOKEN": token, "GH_TOKEN": token}
            self.sensitive = [token, *redaction_values(secrets, {})]
            metrics = asyncio.create_task(sample_resources(self.store, run["id"], {name, review_name}))
            await asyncio.to_thread(self.step, "Checkout", "running")
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            self.sensitive.append(basic)
            git_env = {
                **os.environ,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
            }
            for sha in (run["head"], run["base"]):
                if not re.fullmatch(r"[0-9a-f]{40}", sha):
                    raise Blocked("Invalid GitHub commit SHA")
            if git_mirrors_enabled(config.get("execution")) and (
                not lease or await asyncio.to_thread(lease.storage.available, "mirrors")
            ):
                await checkout_from_mirror(
                    self.command,
                    data_root=self.root,
                    repo=run["repo"],
                    head=run["head"],
                    base=run["base"],
                    checkout=checkout,
                    git_env=git_env,
                )
            else:
                await checkout_from_network(
                    self.command,
                    repo=run["repo"],
                    head=run["head"],
                    base=run["base"],
                    checkout=checkout,
                    git_env=git_env,
                )
            force_full_ci = bool(config.get("force_full_ci")) or pr_force_full_ci(pr)
            (
                review_config,
                review_config_error,
                ci_policy,
                changed_paths,
            ) = await self._trusted_base_mergecraft(
                checkout,
                run["base"],
                run["head"],
                load_policy=bool(run_review or config.get("workflows")),
                run_review=run_review,
            )
            (
                run_review,
                skip_reason,
                skipped_by_policy,
                use_lightweight_jobs,
            ) = await self._apply_review_path_skip(
                checkout,
                run["base"],
                run["head"],
                review_config,
                config,
                gated=gated,
                skip_reason=skip_reason,
                run_review=run_review,
            )
            review_secrets = (
                await asyncio.to_thread(self.secret_reader, run["repo"], "review") if run_review else {}
            )
            self.sensitive.extend(redaction_values({}, review_secrets))

            # Pin workflows to the trusted base. The tested tree is a real merge, like PR CI on GitHub.
            blockers = []
            files = workflow_files(config.get("workflows", []))
            workflow_order = list(files.values())
            path_by_filename = {filename: repo_path for repo_path, filename in files.items()}
            selected_workflow_paths = frozenset(path for path in files if not is_local_workflow(path))
            prepared, workflow_blockers, workflow_secrets = await self._prepare_workflow_controls(
                checkout, control, run, config, secrets, files
            )
            blockers.extend(workflow_blockers)
            ci_skip_reasons = {
                filename: ci_workflow_skip_reason(
                    changed_paths,
                    ci_policy,
                    path_by_filename[filename],
                    force_full=force_full_ci,
                    selected_workflow_paths=selected_workflow_paths,
                )
                for filename in prepared
            }
            ci_policy_skip_count = sum(1 for reason in ci_skip_reasons.values() if reason)
            runnable_ci = [filename for filename in prepared if not ci_skip_reasons.get(filename)]
            code, _ = await self.command(
                "git",
                "-c",
                "user.name=Local CI",
                "-c",
                "user.email=localci@localhost",
                "merge",
                "--no-ff",
                "--no-edit",
                run["head"],
                cwd=checkout,
                check=False,
            )
            if code:
                raise Blocked("PR does not merge cleanly into its base; resolve conflicts first")
            _, tested_sha = await self.command("git", "rev-parse", "HEAD", cwd=checkout, capture=True)
            await asyncio.to_thread(
                self.step,
                "Checkout",
                "success",
                f"Testing merge {tested_sha.strip()[:12]} of {run['head'][:12]} into {run['base'][:12]}",
            )
            event = {
                "action": "synchronize",
                "number": pr["number"],
                "pull_request": pr,
                "repository": pr["base"]["repo"],
                "sender": pr["user"],
            }
            (control / "event.json").write_text(json.dumps(event))
            (control / "vars").write_text(dotenv_file(config.get("variables", {})), encoding="utf-8")
            # Values referenced by each workflow; written and copied into the worker only
            # for the duration of that workflow's act invocation (see ci_phase), never
            # via argv/logs. With host GitHub login enabled, every workflow also gets the token.
            # Privileged CI remains host-root-equivalent and jobs of the SAME workflow
            # share its secrets and worker: this is least exposure, not a sandbox boundary.
            workflow_values = {
                filename: {
                    k: v
                    for k, v in secrets.items()
                    if k in workflow_secrets[filename] or k.upper() in workflow_secrets[filename]
                }
                for filename in prepared
            }
            ci_secret_dir = work / "ci-secrets"
            if not prepared and (not run_review or not review_secrets):
                if run_review and not review_secrets:
                    await asyncio.to_thread(self.step, "mergeCraft", "blocked", NO_REVIEW_CREDENTIAL)
                    blockers.append("mergeCraft requires a locally configured provider credential")
                raise Blocked("; ".join(blockers) or "No CI workflows selected")
            artifact_dir = self.root / "artifacts" / run["id"]
            artifact_dir.mkdir(parents=True, exist_ok=True)
            # Separate outer containers, repository exports and credential paths allow
            # review and CI to overlap without exposing review credentials to CI.
            # Both container limits together stay within the configured run budget.
            total_cpus = resources.get("cpus_per_run", 8)
            total_memory = resources.get("memory_gb_per_run", 24)
            parallel = not gated and bool(prepared and run_review and review_secrets)
            review_cpus = min(2, total_cpus / 4) if parallel else min(4, total_cpus)
            review_memory = min(4, total_memory / 4) if parallel else min(8, total_memory)
            ci_cpus = total_cpus - review_cpus if parallel else total_cpus
            ci_memory = total_memory - review_memory if parallel else total_memory
            for filename in prepared:
                await asyncio.to_thread(self.step, filename, "queued")
            if run_review:
                await asyncio.to_thread(self.step, "mergeCraft", "queued")

            async def remove_worker_secrets(filename: str) -> bool:
                (ci_secret_dir / f"{filename}.secrets").unlink(missing_ok=True)
                try:
                    code, _ = await self.command(
                        "docker",
                        "exec",
                        name,
                        "rm",
                        "-f",
                        f"/control/{filename}.secrets",
                        check=False,
                        capture=True,
                        max_seconds=60,
                        honor_cancel=False,
                    )
                except Exception:
                    return False
                return code == 0

            async def remove_nested_containers() -> bool:
                # Every container on the nested daemon, verified gone: a job of the
                # previous workflow could otherwise leave one running (detached, with
                # /control mounted) to read the next workflow's secrets file.
                try:
                    code, _ = await self.command(
                        "docker",
                        "exec",
                        name,
                        "sh",
                        "-c",
                        NESTED_CLEANUP,
                        check=False,
                        capture=True,
                        max_seconds=120,
                        honor_cancel=False,
                    )
                except Exception:
                    return False
                return code == 0

            async def ci_phase():
                nonlocal executed, ci_jobs, final_state, message
                for filename in prepared:
                    if reason := ci_skip_reasons.get(filename):
                        await asyncio.to_thread(
                            self.step, filename, "skipped", reason, skipped_by_policy=True
                        )
                if not runnable_ci:
                    return
                cache_wiring = None
                if config.get("dependency_cache_enabled"):
                    if lease:
                        available = await asyncio.to_thread(lease.storage.available, "caches")
                        host_root = lease.storage.optional.get("caches") if available else None
                    else:
                        host_root = await docker_host_path(self.command, self.root)
                    if host_root is None:
                        await asyncio.to_thread(
                            self.log,
                            "Dependency cache unavailable. Check storage mounts and free space. CI runs without it.\n",
                        )
                    else:
                        if lease:
                            # Persist across executor death. Only a successful Docker
                            # inventory and slot cleanup can clear this guard.
                            await _archive_io(guard_cache, self.root, run["repo"], lease.slot)
                        cache_wiring = await asyncio.to_thread(
                            wiring_for_run,
                            self.root,
                            run["repo"],
                            pr,
                            enabled=True,
                            host_root=host_root,
                            cache_mount=bool(lease),
                        )
                runtime = worker_runtime()
                sysbox = runtime == "sysbox-runc"
                # A user-defined bridge per run, for the CI worker only: concurrent runs
                # cannot reach each other's artifact server or job service ports over
                # Docker's shared default bridge. Named after the worker container;
                # removed only by _finalize (remove_network), after the container.
                await self.command("docker", "network", "rm", network, check=False, capture=True, quiet=True)
                await self.command(
                    "docker",
                    "network",
                    "create",
                    "--driver",
                    "bridge",
                    "--label",
                    "localci.worker=true",
                    network,
                )
                # Use the same per-run Docker isolation with either runner archive.
                job_image, job_archive = "localci-jobs:1", STANDARD_JOB_ARCHIVE
                if use_lightweight_jobs:
                    if LIGHTWEIGHT_JOB_ARCHIVE.is_file():
                        job_image, job_archive = "localci-jobs-lightweight:1", LIGHTWEIGHT_JOB_ARCHIVE
                        await asyncio.to_thread(
                            self.log, "Using lightweight CI job image after review policy match.\n"
                        )
                    else:
                        await asyncio.to_thread(
                            self.log,
                            "Lightweight CI job archive is unavailable; using the standard image.\n",
                        )
                worker_image = os.environ.get("LOCALCI_WORKER_IMAGE", "localci-worker:1")
                if lease:
                    worker_image = await bounded_image(self.command, worker_image, nested=True)
                storage = job_storage()
                # Without enough free memory the job's files stay on disk.
                job_memory = (
                    storage.memory_gb if await asyncio.to_thread(has_memory, storage.memory_gb) else 0
                )
                worker_args = [
                    "--name",
                    name,
                    "--label",
                    "localci.worker=true",
                    "--network",
                    network,
                    *WORKER_RUNTIMES[runtime],
                    *(lease.worker_args() if lease else ()),
                    f"--memory={ci_memory + job_memory}g",
                    f"--cpus={ci_cpus}",
                    "--pids-limit=8192",
                    "-e",
                    "DOCKER_TLS_CERTDIR=",
                    *(cache_wiring.worker_volumes if cache_wiring else ()),
                    worker_image,
                    "--host=unix:///var/run/docker.sock",
                    *nested_network_arguments(),
                    *nested_dns_arguments(),
                ]
                cloned = False
                if lease:
                    (lease.path / "localci-nested").mkdir(mode=0o700)
                    if storage.hybrid:
                        await asyncio.to_thread(
                            self.log, "Using reserved disk instead of unbounded image volumes.\n"
                        )
                elif storage.hybrid:
                    problem = await IMAGES.start_worker(
                        self.command,
                        name=name,
                        worker_args=worker_args,
                        worker_image=worker_image,
                        runtime_args=WORKER_RUNTIMES[runtime],
                        archive=job_archive,
                        data_root=self.root,
                        cancelled=self.cancelled,
                    )
                    cloned = not problem
                    await asyncio.to_thread(
                        self.log,
                        "CI job image cloned from the shared copy.\n"
                        if cloned
                        else f"Hybrid job storage unavailable ({problem}). Loading the job image from disk.\n",
                    )
                if not cloned:
                    await self.command("docker", "run", "-d", *worker_args)
                for _ in range(60):
                    code, _ = await self.command(
                        "docker", "exec", name, "docker", "info", capture=True, check=False, quiet=True
                    )
                    if code == 0:
                        break
                    await asyncio.sleep(1)
                else:
                    raise RuntimeError("Docker worker failed to start")
                if cache_wiring:
                    await asyncio.to_thread(
                        self.log, f"Per-repository dependency cache enabled ({cache_wiring.tier} tier).\n"
                    )
                await asyncio.to_thread(
                    self.log,
                    "Sysbox nested Docker ready. PR code runs in a user-namespaced system container "
                    "that shares the host kernel; trusted repositories only.\n"
                    if sysbox
                    else "Privileged nested Docker ready. PR code has host-root-equivalent access; "
                    "trusted repositories only.\n",
                )
                await self.copy_to_worker(name, checkout, "/workspace", sysbox)
                await self.copy_to_worker(name, control, "/control", sysbox)
                if cloned:
                    code, _ = await self.command(
                        "docker",
                        "exec",
                        name,
                        "docker",
                        "image",
                        "inspect",
                        job_image,
                        capture=True,
                        check=False,
                        quiet=True,
                    )
                    cloned = code == 0
                if storage.hybrid and not (
                    job_memory and await mount_job_memory(self.command, name, job_memory)
                ):
                    await asyncio.to_thread(
                        self.log, "Job volumes stay on disk: not enough free memory, or the mount failed.\n"
                    )
                # Seed the local runner image before starting act.
                if cloned:
                    pass
                elif sysbox:
                    await self.command(
                        "docker",
                        "exec",
                        "-i",
                        name,
                        "docker",
                        "load",
                        stdin_file=job_archive,
                        max_seconds=600,
                    )
                else:
                    await self.command(
                        "docker",
                        "cp",
                        str(job_archive),
                        f"{name}:/runner-image.tar",
                        max_seconds=600,
                    )
                    await self.command(
                        "docker",
                        "exec",
                        name,
                        "sh",
                        "-c",
                        "docker load -i /runner-image.tar && rm /runner-image.tar",
                        max_seconds=600,
                    )
                # Count the passing prefix of the selected order. A blocked file may
                # be absent from prepared and must still hold back its successors.
                passed_workflows = 0
                for index, filename in enumerate(prepared):
                    if ci_skip_reasons.get(filename):
                        # Meets the next one's requirement only if its own was met.
                        passed_workflows += filename == workflow_order[passed_workflows]
                        continue
                    if (
                        config.get("require_previous_workflow_success")
                        and filename != workflow_order[passed_workflows]
                    ):
                        reason = f"Requires {workflow_order[passed_workflows]} to pass"
                        await asyncio.to_thread(self.step, filename, "skipped", reason)
                        blockers.append(f"{filename}: {reason}")
                        continue
                    # Workflows share the worker and its nested daemon; fail closed if a
                    # previous workflow's containers cannot be removed. Still least
                    # exposure only: a privileged job can escape the nested daemon into
                    # the worker itself and outlive this cleanup.
                    if index and not await remove_nested_containers():
                        raise RuntimeError(
                            f"Could not remove containers left by the previous workflow from the "
                            f"CI worker; stopping CI before {filename}"
                        )
                    self.completed_jobs = 0
                    self.fault_evidence = FaultEvidence()
                    await asyncio.to_thread(self.step, filename, "running")
                    await asyncio.to_thread(self.log, f"\n--- {filename} ---\n")
                    args = [
                        "docker",
                        "exec",
                        "-w",
                        "/control",
                        name,
                        "act",
                        "pull_request",
                        "-C",
                        "/workspace",
                        "-W",
                        f"/control/{filename}",
                        "-e",
                        "/control/event.json",
                        "--actor",
                        pr["user"]["login"],
                        "--secret-file",
                        f"/control/{filename}.secrets",
                        "--var-file",
                        "/control/vars",
                        "--env-file",
                        "/dev/null",
                        "--input-file",
                        "/dev/null",
                        "--artifact-server-path",
                        "/artifacts",
                        "--artifact-server-addr",
                        "0.0.0.0",
                        "--artifact-server-port",
                        "34567",
                        "--network",
                        "host",
                        "--container-options",
                        merge_container_options(
                            "--init --security-opt seccomp=unconfined --shm-size=2g "
                            "--tmpfs /tmp:rw,exec,nosuid,size=4g,mode=1777",
                            cache_wiring,
                        ),
                        "--pull=false",
                        "--concurrent-jobs",
                        str(config.get("job_parallelism", 1)),
                        "--rm",
                        *(cache_wiring.act_args if cache_wiring else ()),
                    ]
                    for label in LOCAL_RUNNERS:
                        args += ["-P", f"{label}={job_image}"]
                    for label in EXTERNAL_RUNNERS:
                        args += ["-P", f"{label}={runtime_image(label, filename)}"]
                    # Only this workflow's secrets are present in the worker, and only
                    # while its act invocation runs; removed before the next starts.
                    ci_secret_dir.mkdir(mode=0o700, exist_ok=True)
                    secret_file = ci_secret_dir / f"{filename}.secrets"
                    secret_file.touch(mode=0o600)
                    secret_file.write_text(
                        dotenv_file({"GITHUB_TOKEN": "", **workflow_values[filename]}), encoding="utf-8"
                    )
                    removed = False
                    try:
                        await self.copy_to_worker(name, secret_file, f"/control/{filename}.secrets", sysbox)
                        code, _ = await self.command(*args, check=False, max_seconds=None)
                    finally:
                        removed = await remove_worker_secrets(filename)
                    if not removed:
                        raise RuntimeError(
                            f"Could not remove {filename} secrets from the CI worker; stopping CI"
                        )
                    if code and self.fault_evidence.verdict() and await self.nested_docker_fault(name):
                        raise NestedDockerFault(FAULT_MESSAGE)
                    executed += self.completed_jobs
                    ci_jobs += self.completed_jobs
                    state = "failure" if code else ("success" if self.completed_jobs else "skipped")
                    await asyncio.to_thread(
                        self.step,
                        filename,
                        state,
                        f"act exited {code}; {self.completed_jobs} jobs passed",
                    )
                    if state == "success":
                        passed_workflows += 1
                    if code:
                        final_state, message = "failure", "One or more CI workflows failed"
                # CI-controlled artifacts cannot overwrite review evidence.
                ci_artifacts = artifact_dir / "ci"
                ci_artifacts.mkdir(exist_ok=True)
                await self.copy_artifacts_from_worker(name, ci_artifacts, sysbox)

            async def ci_lane():
                try:
                    await ci_phase()
                except (Cancelled, NestedDockerFault):
                    raise
                except Exception as exc:
                    # The fault can also break my-ci's own commands (loading the job image,
                    # cleaning up between workflows) or leave jobs hanging until the timeout.
                    # A timeout alone may be the code's: it needs a failed step that shows the fault.
                    verdict = self.fault_evidence.verdict()
                    blameless = verdict is True or (verdict is None and not isinstance(exc, TimeoutError))
                    if blameless and await self.nested_docker_fault(name):
                        raise NestedDockerFault(f"{FAULT_MESSAGE}; {exc}") from exc
                    raise

            async def review_phase():
                nonlocal executed, final_state, message
                if run_review:
                    await asyncio.to_thread(self.step, "mergeCraft", "running")
                    if not review_secrets:
                        blockers.append("mergeCraft requires a locally configured provider credential")
                        await asyncio.to_thread(self.step, "mergeCraft", "blocked", blockers[-1])
                    else:
                        # Build an independent repository for review; linked worktree pointers cannot cross containers.
                        review_dir = work / "review-export"
                        await self.command("git", "clone", "--no-local", str(checkout), str(review_dir))
                        await self.command("git", "checkout", "--detach", run["head"], cwd=review_dir)
                        # Remove PR-authored agent configuration and prompt instructions at any depth.
                        removed = await asyncio.to_thread(remove_agent_configuration, review_dir)
                        if removed:
                            await asyncio.to_thread(
                                self.log,
                                f"Removed {len(removed)} PR-authored agent configuration entries from the review tree.\n",
                            )
                        if review_config_error is not None:
                            raise review_config_error
                        # Only the operator's snapshotted repo setting can override
                        # the trusted base budget; never load this from the PR head.
                        token_ceiling = config.get("review_token_ceiling")
                        effective = effective_review_config(
                            review_config,
                            pipeline=config.get("review_pipeline", []),
                            secret_names=set(review_secrets),
                            token_ceiling=token_ceiling,
                            secrets=review_secrets,
                        )
                        if effective.blockers:
                            blockers.append(effective.blockers[0].message)
                            await asyncio.to_thread(self.step, "mergeCraft", "blocked", blockers[-1])
                            return
                        # The function hands back the config the run writes, without the
                        # offline prompt the runner appends to the base instructions.
                        instructions = dict(effective.config.get("modeInstructions") or {})
                        instructions["Review"] = (
                            str(instructions.get("Review", ""))
                            + "\n\n"
                            + offline_review_prompt(run["head"], run["base"])
                        )
                        effective.config["modeInstructions"] = instructions
                        review_control = work / "review-control"
                        review_control.mkdir()
                        shutil.copyfile(
                            Path(__file__).with_name("review_bootstrap.py"),
                            review_control / "review-bootstrap.py",
                        )
                        credentials = effective.provider_env or {}
                        docker_env_file(credentials)  # Reject malformed input before selecting credentials.
                        try:
                            relay = ReviewRelay(
                                effective.config, credentials, pipeline=bool(config.get("review_pipeline"))
                            )
                        except ValueError as exc:
                            blockers.append(str(exc))
                            await asyncio.to_thread(self.step, "mergeCraft", "blocked", blockers[-1])
                            return
                        if relay.skipped:
                            await asyncio.to_thread(
                                self.log,
                                "Review models not available to isolated reviews: "
                                + ", ".join(relay.skipped)
                                + "\n",
                            )
                        shutil.copyfile(
                            Path(__file__).with_name("agent_sandbox_bridge.py"), review_control / "bridge.py"
                        )
                        shutil.copyfile(
                            Path(__file__).with_name("runtime_users_opencode.py"), review_control / "opencode"
                        )
                        (review_control / "opencode").chmod(0o755)
                        (review_control / "endpoints.json").write_text(json.dumps(relay.endpoints()))
                        (review_control / "review-config.yaml").write_text(yaml.safe_dump(effective.config))
                        # The exact bytes of the diff (non-UTF-8 hunks included); git's
                        # warnings (e.g. the rename limit) go to the run log, not the patch.
                        await self.command(
                            "git",
                            "diff",
                            f"{run['base']}...{run['head']}",
                            cwd=checkout,
                            output=review_control / "review.patch",
                        )
                        review_timeout = config.get("review_timeout", 3000)
                        (work / "review-env").write_text(
                            docker_env_file(
                                review_environment(relay.environment, review_timeout, token_ceiling)
                            ),
                            encoding="utf-8",
                        )
                        (work / "review-env").chmod(0o600)
                        await asyncio.to_thread(
                            self.log,
                            f"Independent mergeCraft review: {review_timeout // 60} minute limit, $5 budget; "
                            + (
                                f"operator token ceiling {token_ceiling:,} (zero tolerance); "
                                if token_ceiling is not None
                                else "token budget from trusted base config; "
                            )
                            + (
                                "CI requires a passing review.\n"
                                if gated
                                else "CI does not wait for review.\n"
                            ),
                        )
                        await self.command(
                            "docker",
                            "create",
                            "--init",
                            "--name",
                            review_name,
                            "--label",
                            "localci.worker=true",
                            *NETWORK_POLICY,
                            *(lease.layer_args() if lease else ()),
                            "--interactive",
                            "--user=mergecraft",
                            f"--memory={review_memory}g",
                            f"--cpus={review_cpus}",
                            "--pids-limit=1024",
                            "--env-file",
                            str(work / "review-env"),
                            "-w",
                            "/review",
                            "--entrypoint",
                            "python",
                            await bounded_image(
                                self.command, os.environ["LOCALCI_REVIEW_IMAGE"], nested=False
                            )
                            if lease
                            else os.environ["LOCALCI_REVIEW_IMAGE"],
                            "-I",
                            "/control/bridge.py",
                            "python",
                            "-I",
                            "/control/review-bootstrap.py",
                            "review",
                            "--diff",
                            "/control/review.patch",
                            "--agent",
                            "--prompt",
                            offline_review_prompt(run["head"], run["base"]),
                            "--json",
                            "/tmp/review.json",
                        )
                        (work / "review-env").unlink(missing_ok=True)
                        _, isolation = await self.command(
                            "docker",
                            "inspect",
                            "--format",
                            INSPECT,
                            review_name,
                            capture=True,
                            max_seconds=15,
                        )
                        if isolation.strip() != ISOLATED:
                            raise RuntimeError("Could not verify review isolation")
                        archive = work / "review.tar"
                        await asyncio.to_thread(pack_review, review_dir, archive)
                        await self.command("docker", "cp", "-a", "-", f"{review_name}:/", stdin_file=archive)
                        archive.unlink()
                        review_control.chmod(0o755)
                        for item in review_control.iterdir():
                            if item.name != "opencode":
                                item.chmod(0o644)
                        await self.command("docker", "cp", str(review_control), f"{review_name}:/control")
                        _, review_image_id = await self.command(
                            "docker",
                            "inspect",
                            "--format",
                            "{{.Image}}",
                            review_name,
                            check=False,
                            capture=True,
                        )
                        review_started = time.monotonic()
                        code, _ = await self.command(
                            "docker",
                            "start",
                            "-a",
                            "-i",
                            review_name,
                            relay=relay,
                            check=False,
                            max_seconds=review_timeout + 60,
                        )
                        (artifact_dir / "mergecraft-runtime.json").write_text(
                            json.dumps(
                                {
                                    "image": review_image_id.strip(),
                                    "run_id": run["id"],
                                    "repo": run["repo"],
                                    "head": run["head"],
                                    "base": run["base"],
                                    "exit_code": code,
                                    "terminal": self.review_events,
                                    "container_seconds": round(time.monotonic() - review_started, 2),
                                    "timeout_seconds": review_timeout,
                                    "model_attempt_limit": 3,
                                }
                            )
                        )
                        result_data = await self.copy_review_export(
                            review_name, "review.json", artifact_dir / "mergecraft.json", 2_000_000
                        )
                        if result_data is None:
                            await asyncio.to_thread(
                                self.log,
                                f"mergeCraft exited {code} without a JSON report; see its diagnostic output above.\n",
                            )
                        evidence_data = await self.copy_review_export(
                            review_name,
                            "mergecraft-evidence.json",
                            artifact_dir / "mergecraft-evidence.json",
                            10_000_000,
                        )
                        for filename, limit in (
                            ("mergecraft-review.md", 1_000_000),
                            ("mergecraft-metrics.json", 100_000),
                            ("mergecraft-profile.jsonl", 6_000_000),
                            ("mergecraft-usage.json", 100_000),
                        ):
                            await self.copy_review_export(
                                review_name, filename, artifact_dir / filename, limit
                            )

                        def bind_evidence():
                            runtime_path = artifact_dir / "mergecraft-runtime.json"
                            runtime = json.loads(runtime_path.read_text())
                            if evidence_data is not None:
                                runtime["evidence_sha256"] = hashlib.sha256(evidence_data).hexdigest()
                            runtime_path.write_text(json.dumps(runtime))

                        await asyncio.to_thread(bind_evidence)
                        findings = None
                        try:
                            findings = await asyncio.to_thread(primary_findings, artifact_dir)
                            primary_available = True
                        except (ValueError, TypeError, OSError):
                            primary_available = False
                        state, detail = classify_review(
                            code,
                            self.review_events,
                            primary_available=primary_available,
                            findings=findings,
                            failure_threshold=config.get("review_failure_threshold", "major"),
                            configuration_error=redact(
                                await asyncio.to_thread(configuration_diagnostic, self.store, run["id"]),
                                self.sensitive,
                            ),
                        )
                        if result_data is not None:
                            try:
                                findings = (await asyncio.to_thread(json.loads, result_data)).get(
                                    "findings", []
                                )
                                if isinstance(findings, list):
                                    for finding in findings[:100]:
                                        if isinstance(finding, dict):
                                            await asyncio.to_thread(
                                                self.log,
                                                f"mergeCraft {finding.get('severity', '')}: "
                                                f"{finding.get('path', '')}:{finding.get('start_line', '')} — "
                                                # Redact before truncating: a cut must not
                                                # leave an unredactable secret prefix.
                                                f"{sanitize(str(finding.get('message', '')), self.sensitive)[:3000]}\n"
                                                f"Suggested fix: "
                                                f"{sanitize(str(finding.get('remediation', '')), self.sensitive)[:3000]}\n",
                                            )
                                    if findings:
                                        detail += f"; {len(findings)} findings — see review details"
                            except (ValueError, AttributeError, OSError):
                                await asyncio.to_thread(
                                    self.log,
                                    "mergeCraft JSON report could not be parsed; see diagnostic output.\n",
                                )
                        executed += 1
                        await asyncio.to_thread(
                            self.step,
                            "mergeCraft",
                            state,
                            detail,
                            review_failure_threshold=config.get("review_failure_threshold", "major"),
                            non_blocking_findings=len(findings or []) if state == "success" else 0,
                        )
                        if state != "success":
                            final_state, message = state, detail
                        return state

            async def guarded(lane, names, action):
                nonlocal final_state, message, docker_fault
                self._lane.set(lane)
                if names:
                    self.phase = names[0]
                try:
                    return await action()
                except Cancelled:
                    raise
                except Exception as exc:
                    docker_fault = docker_fault or isinstance(exc, NestedDockerFault)
                    final_state, message = "error", redact(str(exc), self.sensitive)
                    await asyncio.to_thread(self.log, f"ERROR: {message}\n")
                    steps = await asyncio.to_thread(self._steps)
                    for step in steps:
                        if step["name"] in names and step["state"] in ("queued", "running"):
                            await asyncio.to_thread(self.step, step["name"], "error", message)
                finally:
                    try:
                        if lane == "review":
                            (work / "review-env").unlink(missing_ok=True)
                        else:
                            await asyncio.to_thread(shutil.rmtree, ci_secret_dir, ignore_errors=True)
                    finally:
                        await self.cleanup(name if lane == "ci" else review_name)

            review_task = asyncio.create_task(
                guarded("review", ["mergeCraft"] if run_review else [], review_phase)
            )

            async def conditional_ci():
                if gated and not skipped_by_policy and await review_task != "success":
                    reason = "CI requires a passing mergeCraft review"
                    blockers.append(reason)
                    for filename in prepared:
                        await asyncio.to_thread(self.step, filename, "skipped", reason)
                    return
                await guarded("ci", prepared, ci_lane)

            tasks = [review_task, asyncio.create_task(conditional_ci())]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if docker_fault:
                steps = await asyncio.to_thread(self._steps)
                # A check that really failed, here or in the review, keeps the run's result.
                if not any(step["state"] == "failure" for step in steps):
                    end_reason = NESTED_DOCKER_FAULT
                    await asyncio.to_thread(
                        self.log, "Re-queued automatically in a fresh container if still eligible.\n"
                    )
            if blockers and final_state == "success":
                final_state, message = "blocked", "; ".join(blockers)
            if prepared and not ci_jobs and final_state == "success" and ci_policy_skip_count < len(prepared):
                # Every selected workflow ran zero jobs (e.g. all `if:` false). The review's
                # own result stays on its step; the run is not green without CI.
                final_state, message = (
                    "blocked",
                    "No CI job executed in the selected workflows; check workflow conditions and variables",
                )
            if not prepared and not run_review:
                final_state, message = "blocked", "; ".join(blockers) or "No CI workflows selected"
            all_ci_skipped_by_policy = bool(prepared and ci_policy_skip_count == len(prepared))
            if final_state == "success" and not executed:
                if not (all_ci_skipped_by_policy and (not run_review or skipped_by_policy)):
                    final_state, message = (
                        "blocked",
                        "No checks executed; check workflow conditions and variables",
                    )
            await asyncio.to_thread(self.check_cancel)
            self.check_deadline("the final checks")
        except asyncio.CancelledError:
            # Graceful worker stop: the store may automatically re-queue this run.
            # Re-queued by the next poll without using the retry budget (see RECOVERABLE).
            final_state, message = (
                "error",
                "Execution worker stopped during this run; it is re-queued automatically if still eligible",
            )
            end_reason = "worker_interrupted"
        except Cancelled as exc:
            # Operator/superseded cancellation: the store recorded its reason at request time.
            final_state, message, end_reason = "cancelled", str(exc), None
        except Blocked as exc:
            final_state, message = "blocked", str(exc)
        except Exception as exc:
            final_state, message = "error", redact(str(exc) or type(exc).__name__, self.sensitive)
        finally:
            await self._finalize(
                run["id"], work, (review_name, name), metrics, final_state, message, end_reason
            )

    async def _finalize(self, rid, work, containers, metrics, state, message, reason):
        """Each step runs even if an earlier one fails; credential removal and
        run finalisation always complete, and a cancellation arriving meanwhile is
        re-raised afterwards instead of being swallowed.

        Discard credentials before bulk deletion and Docker teardown. Leave
        networks for the next sweep when interrupted.
        """
        interrupted: asyncio.CancelledError | None = None

        async def attempt(action, *args):
            nonlocal interrupted
            try:
                await action(*args)
            except asyncio.CancelledError as exc:
                interrupted = interrupted or exc
            except Exception:  # noqa: BLE001 - best effort; must not skip later steps
                pass

        async def complete(function, *args, **kwargs):
            # Shielded: a cancellation cannot abandon this step midway.
            nonlocal interrupted
            task = asyncio.ensure_future(asyncio.to_thread(function, *args, **kwargs))
            while True:
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError as exc:
                    interrupted = interrupted or exc

        async def stop_metrics():
            if metrics is not None:
                metrics.cancel()
                await asyncio.gather(metrics, return_exceptions=True)

        try:
            await complete(discard_credentials, work)
        except OSError:
            logging.getLogger(__name__).warning("Could not remove credentials before bulk cleanup")
        try:
            await complete(shutil.rmtree, work, ignore_errors=True)
        except OSError:
            logging.getLogger(__name__).warning("Could not remove run directory")
        await attempt(asyncio.to_thread, self.log, f"\n{state.upper()}: {message}\n")
        for container in containers:
            await attempt(self.cleanup, container)
        await attempt(stop_metrics)
        if os.getenv("LOCALCI_DASHBOARD_UID"):
            await attempt(asyncio.to_thread, share_outputs, self.root / "artifacts" / rid)
        try:
            await complete(self.store.finish, rid, state, message, reason=reason)
            # Once the CI worker container is gone: the network is named after it,
            # the last entry.
            if interrupted is None and reason != "worker_interrupted":
                await attempt(self.remove_network, containers[-1])
        finally:
            if interrupted is not None:
                raise interrupted

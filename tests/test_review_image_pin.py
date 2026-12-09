"""The pinned review-image revision, digest, Cosign identity and contract label.

Plan 0005 W1.1, spec §10 and decisions D1/D5/D6.  Every assertion here reads a file:
no Docker daemon, registry or provider is contacted, and nothing is built.  The
revision and digest are the values W0.2/W0.5 recorded for the mergeCraft release
that contains hosted mode.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
NEW_REVISION = "f6599f88c683b52a972cac5097d599e9c467c5a2"
OLD_REVISION = "6dc67ab3ce873a4b313553d5e1ac9e469295eb03"
NEW_DIGEST = "sha256:5593f475942f63aca1672eb552c55e56c3d25641594fb7cb38ca718966cbcdd5"
CONTRACT_LABEL = "org.my-ci.editor-contract"
HEX40 = re.compile(r"\b[0-9a-f]{40}\b")

# D1: the Cosign image, identity, issuer and workflow-sha argument are not edited.
COSIGN_BLOCK = (
    "  docker run --rm "
    "ghcr.io/sigstore/cosign/cosign:v3.1.3@"
    "sha256:9e5c2f2edc34351160407ca3416c61855bdf9403c3c5936e0f0be7fc261611b8 \\\n"
    "    verify --certificate-identity "
    "'https://github.com/alexhawat/mergeCraft/.github/workflows/ci-cd.yml@refs/heads/main' \\\n"
    "    --certificate-oidc-issuer 'https://token.actions.githubusercontent.com' \\\n"
    '    --certificate-github-workflow-sha "$revision" "$base_image" >/dev/null'
)


def read(name: str) -> str:
    return (ROOT / name).read_text()


def script_revision(script: str) -> str:
    match = re.search(r"^revision=([0-9a-f]{40})$", script, re.M)
    assert match is not None, "scripts/build_review.sh has no revision= line"
    return match.group(1)


def review_build_commands(script: str) -> list[str]:
    """The two ``docker build`` calls that build ``Dockerfile.review``.

    The arm64 path also builds mergeCraft's own Dockerfile from source; that call is
    not a review-image build and carries no editor-contract label.
    """
    commands = []
    for part in script.split("docker build")[1:]:
        if '"$root/Dockerfile.review"' not in part:
            continue
        command = []
        for line in part.splitlines():
            command.append(line)
            if line.strip() in {'"$root"', '"$source_dir"'}:
                break
        commands.append("\n".join(command))
    return commands


@pytest.mark.xfail(
    reason="green after W2: the revision moves to the mergeCraft commit with hosted mode",
    strict=False,
)
def test_the_revision_is_one_value_in_the_four_places():
    script = read("scripts/build_review.sh")
    dockerfile = read("Dockerfile.review")
    readme = read("README.md")
    assert HEX40.findall(script) == [NEW_REVISION]
    assert HEX40.findall(dockerfile) == [NEW_REVISION, NEW_REVISION]
    assert HEX40.findall(readme) == [NEW_REVISION]


@pytest.mark.xfail(reason="green after W2: the old pin is replaced everywhere", strict=False)
def test_the_revision_is_not_the_previous_pin():
    for name in ("scripts/build_review.sh", "Dockerfile.review", "README.md"):
        assert OLD_REVISION not in read(name), name


@pytest.mark.xfail(
    reason="green after W2: the published image of the new revision is pinned by digest",
    strict=False,
)
def test_the_base_image_is_digest_pinned_to_the_verified_release():
    dockerfile = read("Dockerfile.review")
    [base] = re.findall(r"^ARG BASE_IMAGE=(\S+)$", dockerfile, re.M)
    assert base == f"ghcr.io/alexhawat/mergecraft@{NEW_DIGEST}"
    assert re.fullmatch(r"ghcr\.io/alexhawat/mergecraft@sha256:[0-9a-f]{64}", base)


def test_the_cosign_lines_are_byte_equal_to_the_baseline():
    script = read("scripts/build_review.sh")
    assert COSIGN_BLOCK in script
    assert script.count("--certificate-identity") == 1
    assert script.count("--certificate-oidc-issuer") == 1


@pytest.mark.xfail(
    reason="green after W3: the script labels both review builds with the contract",
    strict=False,
)
def test_both_dockerfile_builds_carry_the_editor_contract_label():
    commands = review_build_commands(read("scripts/build_review.sh"))
    assert len(commands) == 2, commands
    for command in commands:
        assert "--label" in command, command
        assert CONTRACT_LABEL in command, command


@pytest.mark.xfail(
    reason="green after W3: the script reads the label before and verifies it after the build",
    strict=False,
)
def test_the_script_verifies_the_contract_after_the_build():
    script = read("scripts/build_review.sh")
    reads = [match.start() for match in re.finditer("--print-contract", script)]
    builds = [match.start() for match in re.finditer("docker build", script)]
    # D6: read from the verified base before building, then the same command in the
    # built image after it, failing when the two numbers differ.
    assert len(reads) >= 2, "the script must ask for the contract before and after the build"
    assert min(reads) < builds[0]
    assert max(reads) > builds[-1]
    assert "--network none" in script
    assert "--user mergecraft" in script
    # The label must be a small integer, never a guessed value.
    assert "[0-9]{1,4}" in script
    assert re.search(r"(-ne|!=)", script), "the two contract numbers must be compared"


def test_every_patch_test_is_copied_and_run_without_network():
    dockerfile = read("Dockerfile.review")
    tests = sorted(path.name for path in (ROOT / "patches").glob("test_*.py"))
    assert len(tests) == 14

    copied = set()
    for line in dockerfile.splitlines():
        if line.startswith("COPY") and "/opt/localci/" in line:
            copied.update(re.findall(r"patches/(test_[A-Za-z0-9_]+\.py)", line))
    assert copied == set(tests)

    runs = [line for line in dockerfile.splitlines() if line.startswith("RUN")]
    mentioned = set()
    for line in runs:
        for name in re.findall(r"/opt/localci/(test_[A-Za-z0-9_]+\.py)", line):
            mentioned.add(name)
            assert "--network=none" in line, line
    assert mentioned == set(tests)

"""Validate a protected release candidate and emit only its changelog section."""

import os
import re
import tomllib
from pathlib import Path


def validate(ref: str, protected: str, source: str, tested: str) -> str:
    if protected != "true" or not re.fullmatch(r"[a-f0-9]{40}", source) or source != tested:
        raise ValueError("expected protected ref and identical full source and tested commits")
    version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
    if (
        not re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}(?:(?:a|b|rc)\d*)?", version)
        or ref != f"refs/tags/v{version}"
    ):
        raise ValueError(
            "expected tag vX.Y.Z, optionally with an a, b or rc suffix, matching package version"
        )
    packages = tomllib.loads(Path("uv.lock").read_text())["package"]
    # uv writes a bare pre-release suffix with its implicit number: 0.0.1a becomes 0.0.1a0.
    locked = version if version[-1].isdigit() else version + "0"
    if [p["version"] for p in packages if p["name"] == "localci"] != [locked]:
        raise ValueError("stale package lock")
    sections = re.split(r"^## ", Path("CHANGELOG.md").read_text(), flags=re.M)[1:]
    notes = [s for s in sections if s.startswith(f"v{version}\n")]
    if len(notes) != 1:
        raise ValueError("expected one matching changelog entry")
    for title in ("Upgrade", "Data compatibility", "Rollback"):
        if not re.search(rf"^### {title}\n\s*[^#\s]", notes[0], re.M):
            raise ValueError(f"missing release notes for {title}")
    return "## " + notes[0].strip()


if __name__ == "__main__":
    print(
        validate(
            os.environ["GITHUB_REF"],
            os.environ["GITHUB_REF_PROTECTED"],
            os.environ["GITHUB_SHA"],
            os.environ["TESTED_SHA"],
        )
    )

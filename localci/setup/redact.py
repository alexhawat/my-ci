"""Redact credentials from setup wizard output."""

import re

_TOKEN_SHAPES = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|glpat-[A-Za-z0-9\-_]+)",
)


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = _TOKEN_SHAPES.sub("[redacted]", cleaned)
    return cleaned

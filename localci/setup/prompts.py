"""Interactive prompts for setup (testable without importing the full wizard)."""

from __future__ import annotations


def prompt(text: str, default: str = "", *, yes: bool) -> str:
    if yes:
        return default
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{text}{suffix}: ").strip()
    except EOFError:
        return default
    return value or default


def confirm(text: str, *, default_yes: bool, yes: bool) -> bool:
    if yes:
        return default_yes
    hint = "Y/n" if default_yes else "y/N"
    try:
        answer = input(f"{text} ({hint}): ").strip().casefold()
    except EOFError:
        return default_yes
    if not answer:
        return default_yes
    return answer in {"y", "yes"}

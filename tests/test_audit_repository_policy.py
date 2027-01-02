"""Check repository policy against the workflows that produce required checks."""

import json
import re
from pathlib import Path

import pytest
import yaml


def workflow(name):
    return yaml.safe_load(Path(f".github/workflows/{name}.yml").read_text())


def check_updates(updates):
    targets = {(entry["package-ecosystem"], entry["directory"]) for entry in updates}
    assert {
        ("github-actions", "/"),
        ("uv", "/"),
        ("docker", "/"),
        ("npm", "/tests/browser"),
        ("pip", "/.github/requirements"),
    } <= targets


def test_update_targets():
    updates = yaml.safe_load(Path(".github/dependabot.yml").read_text())["updates"]
    check_updates(updates)
    assert all(entry.get("target-branch") == "test" for entry in updates)
    for ecosystem in ("npm", "pip"):
        with pytest.raises(AssertionError):
            check_updates([u for u in updates if u["package-ecosystem"] != ecosystem])


def actions(document):
    return [step["uses"] for job in document["jobs"].values() for step in job["steps"] if "uses" in step]


def check_pins(backup):
    primary = actions(workflow("ci"))
    assert backup
    for ref in backup:
        action, pin = ref.split("@")
        assert re.fullmatch("[0-9a-f]{40}", pin)
        assert {item for item in primary if item.startswith(action + "@")} == {ref}


def test_backup_pins():
    backup = actions(yaml.safe_load(Path("ci/backup.yml").read_text()))
    check_pins(backup)
    with pytest.raises(AssertionError):
        check_pins([*backup, "actions/checkout@" + "0" * 40])


def test_codeql_includes_docs_only_changes():
    # BaseLoader keeps the literal "on" key and represents empty values as "".
    events = yaml.load(Path(".github/workflows/codeql.yml").read_text(), Loader=yaml.BaseLoader)["on"]
    assert events["pull_request"] == ""
    assert events["push"] == {"branches": ["main"]}
    assert "if" not in workflow("codeql")["jobs"]["analyze"]


def test_required_checks():
    policy = json.loads(Path(".github/rulesets/protect-main.json").read_text())
    rules = {rule["type"]: rule.get("parameters") for rule in policy["rules"]}
    review = rules["pull_request"]
    assert review["required_approving_review_count"] == 0
    assert review["require_code_owner_review"] is False
    assert policy["bypass_actors"] == [
        {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}
    ]
    job = workflow("codeql")["jobs"]["analyze"]
    languages = job["strategy"]["matrix"]["language"]
    assert set(languages) == {"actions", "python", "javascript-typescript"}
    # Only a manual run reports another name.
    review_name = re.fullmatch(
        r"\$\{\{ github\.event_name == 'workflow_dispatch' && '[^']+' \|\| '([^']+)' \}\}",
        workflow("mergecraft")["jobs"]["review"]["name"],
    )
    assert review_name
    expected = {
        workflow("ci")["jobs"]["gate"]["name"],
        review_name[1],
        *(job["name"].replace("${{ matrix.language }}", lang) for lang in languages),
    }
    checks = rules["required_status_checks"]["required_status_checks"]
    assert {(item["context"], item["integration_id"]) for item in checks} == {
        (name, 15368) for name in expected
    }

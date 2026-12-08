"""The two halves of the editor contract, kept in step (spec §3, D15).

``contract.json`` is the number my-ci's ``EDITOR_CONTRACT`` must equal and
``my-ci/<route>.json`` is the recorded answer of every route of this plan for one
synthetic repository.  The test rebuilds those answers through the real API, so a
field that changes without the fixture changing is a failure.  Green after W4.
"""

import json
import re
from pathlib import Path

import pytest
from editor_support import (
    API,
    API_KEY,
    BASE_TEXT,
    PIPELINE,
    SETTINGS,
    editor_harness,
    url,
)

CONTRACT = Path(__file__).parent / "fixtures" / "editor-contract"
ROUTES = ("effective", "index", "key-audit", "repo", "repos", "review")
RED = pytest.mark.xfail(reason="green after W4: localci.editor_api does not exist yet", strict=False)
CREDENTIAL_SHAPES = (
    r"gh[pousr]_[A-Za-z0-9_]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"sk-[A-Za-z0-9_-]{20,}",
    r"AKIA[0-9A-Z]{16}",
    r"AIza[0-9A-Za-z_-]{30,}",
    r"xox[baprs]-[A-Za-z0-9-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"synthetic-review-key",
)


def recorded(name: str) -> dict:
    return json.loads((CONTRACT / "my-ci" / f"{name}.json").read_text())


@RED
def test_the_contract_number_is_the_recorded_one():
    from localci.editor_api import EDITOR_CONTRACT

    assert EDITOR_CONTRACT == 1
    assert json.loads((CONTRACT / "contract.json").read_text()) == {"contract": EDITOR_CONTRACT}


def test_every_route_of_this_plan_has_a_recorded_answer():
    assert sorted(path.stem for path in (CONTRACT / "my-ci").glob("*.json")) == list(ROUTES)


def test_the_mergecraft_directory_waits_for_plan_0003():
    directory = CONTRACT / "mergecraft"
    assert directory.is_dir()
    assert sorted(path.name for path in directory.iterdir()) == [".gitkeep"]
    assert "plan 0003" in (CONTRACT / "README.md").read_text()


def test_no_fixture_holds_a_value_that_looks_like_a_credential():
    failures = [
        f"{path.name}: {pattern}"
        for path in sorted(CONTRACT.rglob("*"))
        if path.is_file()
        for pattern in CREDENTIAL_SHAPES
        if re.search(pattern, path.read_text())
    ]
    assert not failures, "Credential-shaped fixture values:\n" + "\n".join(failures)


@RED
def test_the_recorded_answers_equal_the_live_answers(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        http = harness.http
        answers = {"index": http.get(f"{API}/").json()}
        answers["repos"] = http.get(f"{API}/repos").json()
        loaded = http.get(url("o/r")).json()
        answers["repo"] = loaded
        answers["effective"] = http.post(
            url("o/r", "/effective"), json={"baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE}
        ).json()
        answers["review"] = http.put(
            url("o/r", "/review"),
            json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
        ).json()
        answers["key-audit"] = http.post(url("o/r", "/key-audit"), json={"name": API_KEY}).json()

    for name in ROUTES:
        assert answers[name] == recorded(name), f"my-ci/{name}.json no longer matches the API"


@RED
def test_the_recorded_save_answers_a_new_revision(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        loaded = harness.http.get(url("o/r")).json()
        saved = harness.http.put(
            url("o/r", "/review"),
            json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
        ).json()
    assert saved["revision"] != recorded("repo")["revision"]
    assert saved == recorded("review")

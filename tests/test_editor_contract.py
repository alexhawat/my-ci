"""The two halves of the editor contract, kept in step (spec §3, D15).

``contract.json`` is the number my-ci's ``EDITOR_CONTRACT`` must equal and
``my-ci/<route>.json`` is the recorded answer of every route of this plan for one
synthetic repository.  The test rebuilds those answers through the real API, so a
field that changes without the fixture changing is a failure.
"""

import json
import re
from pathlib import Path

from editor_base_pull_support import base_pull_harness
from editor_base_pull_support import body as base_pull_body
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
ROUTES = (
    "base-pull",
    "base-pull-dry-run",
    "effective",
    "index",
    "key-audit",
    "repo",
    "repos",
    "review",
)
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


def test_the_contract_number_is_the_recorded_one():
    from localci.editor_api import EDITOR_CONTRACT

    assert EDITOR_CONTRACT == 1
    assert json.loads((CONTRACT / "contract.json").read_text()) == {"contract": EDITOR_CONTRACT}


def test_every_route_of_this_plan_has_a_recorded_answer():
    assert sorted(path.stem for path in (CONTRACT / "my-ci").glob("*.json")) == list(ROUTES)


def test_the_mergecraft_answers_name_contract_one():
    directory = CONTRACT / "mergecraft"
    assert json.loads((directory / "contract.json").read_text()) == {"contract": 1}
    meta = json.loads((directory / "compute" / "meta.answer.json").read_text())
    assert meta["status"] == 200
    assert meta["body"]["contract"] == 1
    # mergeCraft records canonical JSON: indent=2, sorted keys, one trailing newline.
    for path in sorted((directory / "compute").glob("*.json")):
        assert path.read_text().endswith("\n"), path.name
        assert json.loads(path.read_text()) is not None


def test_no_fixture_holds_a_value_that_looks_like_a_credential():
    failures = [
        f"{path.name}: {pattern}"
        for path in sorted(CONTRACT.rglob("*"))
        if path.is_file()
        for pattern in CREDENTIAL_SHAPES
        if re.search(pattern, path.read_text())
    ]
    assert not failures, "Credential-shaped fixture values:\n" + "\n".join(failures)


def test_the_recorded_index_answer_equals_the_live_answer(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        answer = harness.http.get(f"{API}/").json()
    assert answer == recorded("index")


def test_the_recorded_answers_equal_the_live_answers(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        http = harness.http
        answers = {}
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
        answers["base-pull-dry-run"] = http.post(
            url("o/r", "/base-pull"), json=base_pull_body(dryRun=True)
        ).json()
        answers["base-pull"] = http.post(url("o/r", "/base-pull"), json=base_pull_body()).json()

    for name in ROUTES:
        if name == "index":
            continue
        assert answers[name] == recorded(name), f"my-ci/{name}.json no longer matches the API"


def test_the_recorded_save_answers_a_new_revision(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        loaded = harness.http.get(url("o/r")).json()
        saved = harness.http.put(
            url("o/r", "/review"),
            json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
        ).json()
    assert saved["revision"] != recorded("repo")["revision"]
    assert saved == recorded("review")

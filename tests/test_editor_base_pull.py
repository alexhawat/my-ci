"""The base-config pull request (spec §3.2, plan 0002).

Every request goes through the real dashboard app and every GitHub call ends at
``BasePullGitHub``, the recording fake built on ``FixGitHub``. The done-when order is
asserted as the exact (method, path) list, and each write body is asserted, so a route
that writes in another order or sends another tree fails here.
"""

from __future__ import annotations

import base64
import difflib
import json

import pytest
from editor_base_pull_support import (
    BASE_PATH,
    CHANGED_TEXT,
    DEFAULT_BRANCH,
    REPO,
    TIP,
    base_pull_harness,
    body,
)
from editor_support import API, BASE_TEXT, LOGIN, url

from tests.lane_fakes import blob_sha, made_sha, tree_of_commit


def post(harness, repo: str = REPO, **overrides):
    return harness.http.post(url(repo, "/base-pull"), json=body(**overrides))


def unified(old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            "a/.mergecraft/config.yaml",
            "b/.mergecraft/config.yaml",
        )
    )


def written(harness, method: str, suffix: str) -> dict:
    matches = [
        value
        for call, path, value in harness.github.requests
        if call == method and path == f"repos/{REPO}/{suffix}"
    ]
    assert len(matches) == 1, harness.github.methods_and_paths()
    return matches[0]


# ---------------------------------------------------------------- W1.1 the done-when


def test_a_dry_run_reads_the_tip_and_the_file_and_answers_my_ci_s_diff(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness, dryRun=True)
        assert response.status_code == 200
        assert response.json() == {"diff": unified(BASE_TEXT, CHANGED_TEXT), "branch": DEFAULT_BRANCH}
        assert harness.github.methods_and_paths() == [
            ("GET", f"repos/{REPO}/git/ref/heads/{DEFAULT_BRANCH}"),
            ("GET", f"repos/{REPO}/contents/{BASE_PATH}"),
        ]
        assert harness.controller.store.editor_audit(REPO) == []


def test_a_real_request_writes_one_file_in_the_done_when_order(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness)
        assert response.status_code == 200
        gh = harness.github
        assert gh.methods_and_paths() == [
            ("GET", f"repos/{REPO}/git/ref/heads/{DEFAULT_BRANCH}"),
            ("GET", f"repos/{REPO}/contents/{BASE_PATH}"),
            ("POST", f"repos/{REPO}/git/blobs"),
            ("GET", f"repos/{REPO}/git/commits/{TIP}"),
            ("POST", f"repos/{REPO}/git/trees"),
            ("POST", f"repos/{REPO}/git/commits"),
            ("POST", f"repos/{REPO}/git/refs"),
            ("GET", f"repos/{REPO}/pulls"),
            ("POST", f"repos/{REPO}/pulls"),
        ]

        blob_body = written(harness, "POST", "git/blobs")
        assert blob_body == {
            "content": base64.b64encode(CHANGED_TEXT.encode()).decode(),
            "encoding": "base64",
        }
        tree_body = written(harness, "POST", "git/trees")
        assert tree_body == {
            "base_tree": tree_of_commit(TIP),
            "tree": [
                {
                    "path": BASE_PATH,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob_sha(CHANGED_TEXT.encode()),
                }
            ],
        }
        commit_body = written(harness, "POST", "git/commits")
        assert commit_body == {
            "message": "Update the mergeCraft review pipeline",
            "tree": made_sha("tree", tree_body),
            "parents": [TIP],
        }
        commit = made_sha("commit", commit_body)
        ref_body = written(harness, "POST", "git/refs")
        branch = f"my-ci/reviewers-{commit[:8]}"
        assert ref_body == {"ref": f"refs/heads/{branch}", "sha": commit}
        pull = written(harness, "POST", "pulls")
        assert pull["head"] == branch
        assert pull["base"] == DEFAULT_BRANCH
        assert pull["title"] == "Update the mergeCraft review pipeline"
        assert unified(BASE_TEXT, CHANGED_TEXT) in pull["body"]
        assert "This change was made in my-ci's mergeCraft tab." in pull["body"]
        assert response.json() == {"url": f"https://github.com/{REPO}/pull/100", "number": 100}

        rows = harness.controller.store.editor_audit(REPO)
        assert len(rows) == 1
        row = rows[0]
        assert row["action"] == "open-base-pull"
        assert json.loads(row["changed"]) == [BASE_PATH]
        assert row["result"] == "ok"
        assert row["actor"] == f"tailscale:{LOGIN}"


def test_a_missing_file_at_the_tip_is_created(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch, current=None) as harness:
        dry = post(harness, dryRun=True)
        assert dry.status_code == 200
        assert dry.json() == {"diff": unified("", CHANGED_TEXT), "branch": DEFAULT_BRANCH}

        real = post(harness)
        assert real.status_code == 200
        assert (
            written(harness, "POST", "git/blobs")["content"]
            == base64.b64encode(CHANGED_TEXT.encode()).decode()
        )


def test_a_file_without_a_final_newline_diffs_as_difflib_does(tmp_path, monkeypatch):
    current = BASE_TEXT.rstrip("\n")
    with base_pull_harness(tmp_path, monkeypatch, current=current) as harness:
        response = post(harness, dryRun=True, configText=BASE_TEXT)
        assert response.status_code == 200
        assert response.json()["diff"] == unified(current, BASE_TEXT)


def test_no_write_uses_patch_delete_merge_force_or_the_default_branch(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        assert post(harness).status_code == 200
        gh = harness.github
        assert {method for method, _path, _body in gh.requests} == {"GET", "POST"}
        assert not [
            (method, path)
            for method, path, _body in gh.requests
            if method in {"PATCH", "PUT", "DELETE"} or path.endswith("/merges")
        ]
        refs = [value for method, path, value in gh.requests if path.endswith("/git/refs")]
        assert refs and all(value["ref"] != f"refs/heads/{DEFAULT_BRANCH}" for value in refs)
        assert not [
            value for _method, _path, value in gh.requests if isinstance(value, dict) and "force" in value
        ]


def test_a_non_utf8_current_file_is_diffed_from_empty_with_a_note(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch, unreadable_current=True) as harness:
        response = post(harness, dryRun=True)
        assert response.status_code == 200
        diff = response.json()["diff"]
        assert "not valid UTF-8" in diff.splitlines()[0]
        assert unified("", CHANGED_TEXT) in diff


# ---------------------------------------------------------------- W1.2 the refusals


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_moved_tip_is_stale_with_the_tip_in_the_answer(tmp_path, monkeypatch, dry_run):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness, baseCommit="d" * 40, dryRun=dry_run)
        assert response.status_code == 409
        answer = response.json()
        assert answer["code"] == "stale"
        assert answer["detail"]
        assert answer["branch"] == DEFAULT_BRANCH
        assert answer["commit"] == TIP
        assert harness.github.methods_and_paths() == [("GET", f"repos/{REPO}/git/ref/heads/{DEFAULT_BRANCH}")]


def sized(byte_count: int) -> str:
    """A YAML mapping exactly ``byte_count`` UTF-8 bytes long."""
    assert byte_count >= 3
    return "k: " + "a" * (byte_count - 3)


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_text_over_512_kib_is_refused_before_any_network(tmp_path, monkeypatch, dry_run):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness, configText=sized(512 * 1024 + 1), dryRun=dry_run)
        assert response.status_code == 422
        assert response.json()["code"] == "too-large"
        assert "512" in response.json()["detail"]
        assert harness.github.requests == []


def test_exactly_512_kib_is_accepted(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch, current="k: old\n") as harness:
        response = post(harness, configText=sized(512 * 1024), dryRun=True)
        assert response.status_code == 200


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_text_that_does_not_encode_is_not_utf8(tmp_path, monkeypatch, dry_run):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        # httpx encodes JSON with ensure_ascii=False; a raw lone surrogate has to be sent as
        # an escaped JSON string so the request itself is valid UTF-8.
        payload = json.dumps(body(configText="k: \ud800", dryRun=dry_run)).encode()
        response = harness.http.post(
            url(REPO, "/base-pull"),
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert response.json()["code"] == "not-utf8"
        assert harness.github.requests == []


@pytest.mark.parametrize("text", ["a: [\n", "- a\n- b\n", "hello\n", "", "[" * 500 + "]" * 500])
@pytest.mark.parametrize("dry_run", [True, False])
def test_a_text_that_is_not_a_yaml_mapping_is_refused(tmp_path, monkeypatch, text, dry_run):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness, configText=text, dryRun=dry_run)
        assert response.status_code == 422
        assert response.json()["code"] == "not-a-mapping"
        assert harness.github.requests == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_current_text_is_no_change(tmp_path, monkeypatch, dry_run):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness, configText=BASE_TEXT, dryRun=dry_run)
        assert response.status_code == 422
        assert response.json()["code"] == "no-change"
        assert harness.github.methods_and_paths() == [
            ("GET", f"repos/{REPO}/git/ref/heads/{DEFAULT_BRANCH}"),
            ("GET", f"repos/{REPO}/contents/{BASE_PATH}"),
        ]


@pytest.mark.parametrize("repo", ["o/watch", "o/off"])
@pytest.mark.parametrize("dry_run", [True, False])
def test_only_a_repository_in_run_mode_may_open_a_pull_request(tmp_path, monkeypatch, repo, dry_run):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness, repo=repo, dryRun=dry_run)
        assert response.status_code == 409
        assert response.json()["code"] == "read-only"
        assert harness.github.requests == []


def test_an_unknown_repository_is_404_unknown_repo(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness, repo="o/missing")
        assert response.status_code == 404
        assert response.json()["code"] == "unknown-repo"
        assert harness.github.requests == []


def test_with_the_add_on_off_the_route_is_absent(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch, mergecraft=False) as harness:
        response = post(harness)
        assert response.status_code == 404
        assert response.json() == harness.http.get(f"{API}/does-not-exist").json()
        assert harness.github.requests == []


# ---------------------------------------------------------------- W1.3 reuse and failures


def test_an_existing_branch_at_the_same_commit_is_reused(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.github.ref_conflict = "same"
        response = post(harness)
        assert response.status_code == 200
        paths = harness.github.methods_and_paths()
        ref_body = written(harness, "POST", "git/refs")
        branch = ref_body["ref"].removeprefix("refs/heads/")
        ref_index = paths.index(("POST", f"repos/{REPO}/git/refs"))
        assert paths[ref_index + 1] == ("GET", f"repos/{REPO}/git/ref/heads/{branch}")
        assert paths[ref_index + 2] == ("GET", f"repos/{REPO}/pulls")
        assert paths.count(("POST", f"repos/{REPO}/git/commits")) == 1


def test_an_existing_branch_at_another_commit_passes_githubs_422(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.github.ref_conflict = "other"
        response = post(harness)
        assert response.status_code == 422
        assert response.json()["code"] == "github-refused"
        assert response.json()["detail"]


def test_an_open_pull_request_for_the_head_is_returned_and_none_is_opened(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.github.pull_for_head = {
            "number": 7,
            "html_url": f"https://github.com/{REPO}/pull/7",
        }
        response = post(harness)
        assert response.status_code == 200
        assert response.json() == {"url": f"https://github.com/{REPO}/pull/7", "number": 7}
        assert ("POST", f"repos/{REPO}/pulls") not in harness.github.methods_and_paths()
        ref_body = written(harness, "POST", "git/refs")
        branch = ref_body["ref"].removeprefix("refs/heads/")
        assert harness.github.pull_queries == [{"state": "open", "head": f"o:{branch}"}]


@pytest.mark.parametrize("fragment", ["git/blobs", "git/trees", "git/commits", "git/refs", "pulls"])
@pytest.mark.parametrize("status", [403, 404, 422])
def test_each_of_the_five_writes_reports_githubs_status(tmp_path, monkeypatch, fragment, status):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.github.failures = [("POST", fragment, status)]
        response = post(harness)
        assert response.status_code == status
        assert response.json()["code"] == "github-refused"
        assert response.json()["detail"]


def test_a_connection_failure_is_502_github_unavailable(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.github.failures = [("POST", "git/blobs", "connect")]
        response = post(harness)
        assert response.status_code == 502
        assert response.json()["code"] == "github-unavailable"
        assert response.json()["detail"]


def test_a_failure_after_the_branch_exists_keeps_it_and_says_so(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.github.failures = [("POST", "pulls", 403)]
        response = post(harness)
        assert response.status_code == 403
        detail = response.json()["detail"]
        ref_body = written(harness, "POST", "git/refs")
        branch = ref_body["ref"].removeprefix("refs/heads/")
        assert branch in detail
        assert harness.github.branches[REPO][branch] == ref_body["sha"]


# ---------------------------------------------------------------- W1.4 the published text


def test_summary_lines_cannot_create_markup_mentions_links_or_a_second_item():
    from localci.editor_base_pull import pull_body

    summary = ["<script>alert(1)</script> @someone #1 [a](https://x) `code`\nsecond"]
    text = pull_body(summary, "same\n")
    first = text.split("\n\n", 1)[0]
    assert first.startswith("- ")
    assert first.count("\n") == 0
    assert "\\<script\\>" in first
    assert "\\@someone" in first
    assert "\\#1" in first
    assert "\\[a\\]\\(https://x\\)" in first
    assert "\\`code\\`" in first
    assert "<script>" not in first.replace("\\<", "").replace("\\>", "")
    assert "@someone" not in first.replace("\\@", "")
    assert "#1" not in first.replace("\\#", "")
    assert "](" not in first.replace("\\]", "").replace("\\(", "")


def test_the_published_fence_holds_the_dry_run_diff(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        diff = post(harness, dryRun=True).json()["diff"]
        assert post(harness).status_code == 200
        pull = written(harness, "POST", "pulls")
        assert f"```diff\n{diff}\n```" in pull["body"]


def test_the_fence_is_longer_than_any_backtick_run_in_the_diff():
    from localci.editor_base_pull import pull_body

    three = pull_body([], "alpha\n```\nomega\n")
    assert "````diff\n" in three
    assert three.rstrip("\n").endswith("````")
    assert "omega" in three

    five = pull_body([], "alpha\n`````\nomega\n")
    assert "``````diff\n" in five
    assert five.rstrip("\n").endswith("``````")
    assert "omega" in five


def test_a_long_diff_is_cut_with_a_note_and_the_body_stays_under_the_limit():
    from localci.editor_base_pull import pull_body

    summary = [f"{index:02d}" + "x" * 198 for index in range(50)]
    text = pull_body(summary, "d" * 70_000)
    assert len(text) < 65_536
    assert "cut" in text.lower()
    assert "d" * 60_001 not in text
    assert "d" * 1000 in text


def test_a_very_long_backtick_run_keeps_the_body_under_the_limit():
    from localci.editor_base_pull import pull_body

    text = pull_body([], "`" * 63_000 + "\nend\n")
    assert len(text) < 65_536
    assert text.endswith("```") or text.rstrip("\n").endswith("```")


def test_the_body_budget_cut_does_not_claim_a_60_000_character_diff():
    from localci.editor_base_pull import pull_body

    summary = [f"{index:02d}" + "x" * 198 for index in range(50)]
    text = pull_body(summary, "d" * 57_000)
    assert len(text) < 65_536
    assert "longer than 60,000" not in text
    assert "cut" in text.lower()


def test_a_summary_line_that_is_not_utf8_is_422_invalid(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        payload = json.dumps(body(summary=["ok", "\ud800"])).encode()
        response = harness.http.post(
            url(REPO, "/base-pull"),
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert response.json()["code"] == "invalid"
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit(REPO) == []


def test_dry_run_must_be_a_boolean(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = harness.http.post(url(REPO, "/base-pull"), json=body(dryRun="true"))
        assert response.status_code == 422
        assert response.json()["code"] == "invalid"
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit(REPO) == []


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"summary": ["line"] * 51}, id="51-lines"),
        pytest.param({"summary": ["x" * 201]}, id="201-characters"),
        pytest.param({"diff": "a diff"}, id="diff-key"),
    ],
)
def test_a_body_outside_the_shape_is_422_invalid(tmp_path, monkeypatch, overrides):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        payload = {**body(), **overrides}
        response = harness.http.post(url(REPO, "/base-pull"), json=payload)
        assert response.status_code == 422
        assert response.json()["code"] == "invalid"
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit(REPO) == []


def test_a_missing_dry_run_is_422_invalid(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        payload = body()
        del payload["dryRun"]
        response = harness.http.post(url(REPO, "/base-pull"), json=payload)
        assert response.status_code == 422
        assert response.json()["code"] == "invalid"
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit(REPO) == []


def test_fifty_lines_of_two_hundred_characters_are_accepted(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = post(harness, summary=[f"{index:02d}" + "x" * 198 for index in range(50)], dryRun=True)
        assert response.status_code == 200

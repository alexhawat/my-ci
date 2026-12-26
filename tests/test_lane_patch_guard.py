"""The patch guard and what feeds it (spec §9.2, §9.3; plan 0004 D1–D3, W1.1).

``patch_refusal(changes, lane, head_tree)`` is pure: the worker's own list of what changed in
the work directory, the lane (as ``repo_lanes`` returns it) and the head's tree as the agent
was given it (path → ``(mode, blob id)``). First matching rule wins: the rules are tried in
the spec's order, each over the changes in their given order. ``accept`` turns a change set
the guard lets through into the only value ``push_changes`` takes.

``collect_changes`` computes the change set from the work directory without running git
and without reading ``.git``; ``prepare_workspace`` makes the checkout the agent sees.
Both are exercised on real directories and a local git origin; nothing reaches the network.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest

from tests.lane_fakes import blob_sha, deps_lane
from tests.lane_fix_support import EXECUTABLE, FAKE_TOKEN, FILES, git, make_origin, tree_files

NO_CHANGE = "the agent changed no file"


def fix_lane(**fix):
    from localci.lanes import repo_lanes

    [lane] = repo_lanes({"lanes": [deps_lane(fix={"enabled": True, **fix})]})
    return lane


def head_tree(extra: dict[str, tuple[str, bytes]] | None = None) -> dict[str, tuple[str, str]]:
    tree = {
        path: ("100755" if path in EXECUTABLE else "100644", blob_sha(data)) for path, data in FILES.items()
    }
    for path, (mode, data) in (extra or {}).items():
        tree[path] = (mode, blob_sha(data))
    return tree


def write(path, data=b"x = 1\n", mode="100644"):
    from localci.lane_fix import Change

    return Change(path=path, action="write", mode=mode, data=data)


def delete(path, mode="100644"):
    from localci.lane_fix import Change

    return Change(path=path, action="delete", mode=mode, data=b"")


def refusal(changes, lane=None, tree=None):
    from localci.lane_fix import patch_refusal

    return patch_refusal(changes, lane or fix_lane(), head_tree() if tree is None else tree)


# ---------------------------------------------------------------- accepted


def test_an_ordinary_change_set_is_accepted():
    changes = [
        write("src/app.py", b"import os\n\nVALUE = 2\n"),
        write("src/new_module.py", b"def f():\n    return 1\n"),
        write("tools/greet.sh", b"#!/bin/sh\n", mode="100755"),  # a new executable file
        delete("README.md"),
        write("tests/test_b.py", b"def test_b():\n    assert 1\n"),  # a new test file
    ]
    assert refusal(changes) is None


def test_the_guard_is_pure():
    changes = [write("src/app.py")]
    lane, tree = fix_lane(), head_tree()
    before = (json.dumps(lane, sort_keys=True), dict(tree), list(changes))
    refusal(changes, lane, tree)
    refusal(changes, lane, tree)
    assert (json.dumps(lane, sort_keys=True), dict(tree), list(changes)) == before


# ---------------------------------------------------------------- rule 1: no change


def test_an_empty_change_set_is_no_change():
    assert refusal([]) == NO_CHANGE


def test_no_change_is_the_modules_constant():
    from localci import lane_fix

    assert lane_fix.NO_CHANGE == NO_CHANGE


# ---------------------------------------------------------------- rule 2: paths


def unsafe(path):
    return f"refused {json.dumps(path)}: not a plain relative path inside the checkout"


@pytest.mark.parametrize(
    "path",
    [
        "../x",
        "a/../../x",
        "/abs",
        "/etc/passwd",
        "src\\app.py",
        "src/a\x00b.py",
        "src/a\nb.py",
        "src/a\x1bb.py",
        "",
        "a//b.py",
        "./a.py",
        "a/./b.py",
        "src/",
        ".git/config",
        ".git/hooks/pre-commit",
        "vendor/lib/.git/HEAD",
        ".GIT/config",
        "sub/.Git/HEAD",
    ],
    ids=[
        "dotdot",
        "dotdot-deep",
        "absolute",
        "absolute-etc",
        "backslash",
        "nul",
        "newline",
        "escape",
        "empty",
        "empty-segment",
        "dot-start",
        "dot-segment",
        "trailing-slash",
        "git-config",
        "git-hook",
        "nested-git",
        "git-upper",
        "git-mixed",
    ],
)
def test_a_path_that_is_not_plain_and_inside_the_checkout_is_refused(path):
    assert refusal([write(path)]) == unsafe(path)


def test_a_deletion_with_an_unsafe_path_is_refused_too():
    assert refusal([delete("../x")]) == unsafe("../x")


def test_a_file_reached_through_a_symlinked_directory_is_refused():
    """The head has ``docs`` as a link: ``docs/x`` would land wherever it points."""
    tree = head_tree({"docs": ("120000", b"../..")})
    assert refusal([write("docs/x.md")], tree=tree) == unsafe("docs/x.md")


def test_an_unsafe_path_wins_over_a_denied_one_listed_earlier():
    """Rules are tried in order, each over all changes: rule 2 before rule 4."""
    changes = [write(".github/workflows/ci.yml"), write("../x")]
    assert refusal(changes) == unsafe("../x")


# ---------------------------------------------------------------- rule 3: links, submodules, modes

LINKS = "symlinks, submodules and file modes other than 100644 and 100755 are not allowed"


def test_a_new_symlink_is_refused():
    assert refusal([write("src/link", b"../../etc", mode="120000")]) == f"refused src/link: {LINKS}"


def test_a_retargeted_symlink_is_refused():
    tree = head_tree({"src/link": ("120000", b"app.py")})
    assert (
        refusal([write("src/link", b"/etc/passwd", mode="120000")], tree=tree) == f"refused src/link: {LINKS}"
    )


def test_a_submodule_entry_is_refused():
    assert refusal([write("vendor/lib", b"a" * 40, mode="160000")]) == f"refused vendor/lib: {LINKS}"


@pytest.mark.parametrize("mode", ["040000", "100664", "100600", ""])
def test_any_other_mode_is_refused(mode):
    assert refusal([write("src/x.py", mode=mode)]) == f"refused src/x.py: {LINKS}"


def test_making_an_existing_file_executable_is_refused():
    assert refusal([write("src/app.py", mode="100755")]) == (
        "refused src/app.py: its mode would change from 100644 to 100755"
    )


def test_making_an_executable_file_plain_is_refused():
    assert refusal([write("run.sh", b"#!/bin/sh\n", mode="100644")]) == (
        "refused run.sh: its mode would change from 100755 to 100644"
    )


def test_replacing_a_symlink_with_a_file_is_refused():
    tree = head_tree({"src/link": ("120000", b"app.py")})
    assert refusal([write("src/link", b"x\n")], tree=tree) == (
        "refused src/link: its mode would change from 120000 to 100644"
    )


# ---------------------------------------------------------------- rule 4: denied paths


def denied(path, prefix=".github/workflows/"):
    return f"refused {path}: it is under the denied path {prefix}"


def test_a_workflow_file_is_refused_under_the_default_deny_list():
    assert refusal([write(".github/workflows/x.yml", b"on: push\n")]) == denied(".github/workflows/x.yml")


def test_a_workflow_file_is_refused_even_when_the_lane_removes_that_prefix():
    assert refusal([write(".github/workflows/x.yml", b"on: push\n")], fix_lane(deny_paths=[])) == denied(
        ".github/workflows/x.yml"
    )


def test_deleting_a_workflow_file_is_refused():
    assert refusal([delete(".github/workflows/ci.yml")]) == denied(".github/workflows/ci.yml")


def test_renaming_a_file_into_the_workflows_is_refused():
    changes = [delete("src/app.py"), write(".github/workflows/app.yml", b"on: push\n")]
    assert refusal(changes) == denied(".github/workflows/app.yml")


def test_renaming_a_workflow_out_of_the_workflows_is_refused():
    changes = [delete(".github/workflows/ci.yml"), write("ci.yml", b"on: push\njobs: {}\n")]
    assert refusal(changes) == denied(".github/workflows/ci.yml")


@pytest.mark.parametrize("path", [".GitHub/Workflows/x.yml", ".GITHUB/WORKFLOWS/x.yml"])
def test_a_case_variant_of_a_denied_prefix_is_refused(path):
    assert refusal([write(path, b"on: push\n")]) == denied(path)


def test_a_file_named_like_the_denied_directory_is_refused():
    assert refusal([write(".github/workflows", b"x\n")]) == denied(".github/workflows")


def test_a_sibling_of_a_denied_directory_is_accepted():
    assert refusal([write(".github/workflows-notes.md", b"x\n")]) is None


def test_a_lane_prefix_is_normalised_before_it_is_compared():
    lane = fix_lane(deny_paths=["./deploy"])
    assert refusal([write("deploy/run.py", b"x = 1\n")], lane) == denied("deploy/run.py", "deploy/")


# ---------------------------------------------------------------- rule 5: tests


def test_deleting_a_test_is_refused():
    assert (
        refusal([delete("tests/test_a.py")]) == "refused tests/test_a.py: it deletes or empties a test file"
    )


def test_emptying_a_test_is_refused():
    tree = head_tree({"web/foo.test.ts": ("100644", b"it('x', () => {})\n")})
    assert refusal([write("web/foo.test.ts", b"")], tree=tree) == (
        "refused web/foo.test.ts: it deletes or empties a test file"
    )


@pytest.mark.parametrize(
    "path",
    [
        "test/helpers.py",
        "pkg/__tests__/a.js",
        "pkg/test_util.py",
        "pkg/util_test.go",
        "pkg/util.spec.ts",
        "web/a.test.js",
    ],
)
def test_every_test_pattern_counts(path):
    tree = head_tree({path: ("100644", b"x\n")})
    assert refusal([delete(path)], tree=tree) == f"refused {path}: it deletes or empties a test file"


def test_replacing_an_existing_test_is_refused():
    assert refusal([write("tests/test_a.py", b"def test_a():\n    assert 1 == 1\n")]) is not None


# ---------------------------------------------------------------- rule 6: limits


def test_more_files_than_the_default_limit_are_refused():
    changes = [write(f"src/m{i}.py") for i in range(31)]
    assert refusal(changes) == "refused: 31 files changed; the lane allows at most 30"


def test_exactly_the_limit_is_accepted():
    assert refusal([write(f"src/m{i}.py") for i in range(30)]) is None


def test_deletions_count_towards_the_file_limit():
    tree = head_tree({f"old/f{i}.py": ("100644", b"x\n") for i in range(31)})
    changes = [delete(f"old/f{i}.py") for i in range(31)]
    assert refusal(changes, tree=tree) == "refused: 31 files changed; the lane allows at most 30"


def test_content_over_max_bytes_is_refused():
    lane = fix_lane(max_bytes=1000)
    changes = [write("src/a.py", b"a" * 600), write("src/b.py", b"b" * 401)]
    assert refusal(changes, lane) == "refused: 1001 bytes of new content; the lane allows at most 1000"


def test_one_file_over_the_default_max_bytes_is_refused():
    assert refusal([write("src/big.py", b"#" * 200_001)]) == (
        "refused: 200001 bytes of new content; the lane allows at most 200000"
    )


def test_a_lane_limit_on_files_applies():
    lane = fix_lane(max_files=2)
    changes = [write("src/a.py"), write("src/b.py"), write("src/c.py")]
    assert refusal(changes, lane) == "refused: 3 files changed; the lane allows at most 2"


# ---------------------------------------------------------------- rule 7: text


def test_content_that_is_not_utf8_is_refused():
    assert refusal([write("src/data.py", b"\xff\xfe\x00x")]) == (
        "refused src/data.py: its new content is not UTF-8 text"
    )


def test_replacing_a_binary_file_is_refused_with_no_allow_list():
    tree = head_tree({"assets/logo.png": ("100644", b"\x89PNG\r\n\x1a\n")})
    assert refusal([write("assets/logo.png", b"\x89PNG\r\n\x1a\n\x00")], tree=tree) == (
        "refused assets/logo.png: its new content is not UTF-8 text"
    )


# ---------------------------------------------------------------- the accepted value (D2)


def test_accept_returns_the_value_push_changes_takes():
    from localci.lane_fix import AcceptedPatch, accept

    changes = [write("src/app.py", b"VALUE = 2\n"), delete("README.md")]
    patch = accept(changes, fix_lane(), head_tree())
    assert isinstance(patch, AcceptedPatch)
    assert patch.changes == tuple(changes)


def test_accept_raises_with_the_guards_message():
    from localci.lane_fix import PatchRefused, accept

    with pytest.raises(PatchRefused) as caught:
        accept([write(".github/workflows/x.yml")], fix_lane(), head_tree())
    assert str(caught.value) == denied(".github/workflows/x.yml")


def test_accept_of_nothing_raises_no_change():
    from localci.lane_fix import PatchRefused, accept

    with pytest.raises(PatchRefused) as caught:
        accept([], fix_lane(), head_tree())
    assert str(caught.value) == NO_CHANGE


def test_an_accepted_patch_cannot_be_made_without_the_guard():
    from localci.lane_fix import AcceptedPatch

    with pytest.raises(TypeError) as caught:
        AcceptedPatch(changes=(write(".github/workflows/x.yml"),))  # type: ignore[call-arg]
    assert str(caught.value) == "an accepted patch is made only by lane_fix.accept"


def test_changing_the_list_after_acceptance_changes_nothing():
    from localci.lane_fix import accept

    changes = [write("src/app.py")]
    patch = accept(changes, fix_lane(), head_tree())
    changes.append(write(".github/workflows/x.yml"))
    assert [change.path for change in patch.changes] == ["src/app.py"]


def test_a_change_is_immutable():
    import dataclasses

    change = write("src/app.py")
    with pytest.raises(dataclasses.FrozenInstanceError):
        change.path = ".github/workflows/x.yml"  # type: ignore[misc]


# ---------------------------------------------------------------- collect_changes (§9.2)


def checkout(tmp_path: Path) -> tuple[Path, dict[str, tuple[str, str]]]:
    """A work directory holding FILES (agent files included) and its head tree."""
    work = tmp_path / "work"
    for path, data in FILES.items():
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if path in EXECUTABLE:
            target.chmod(0o755)
    (work / ".git").mkdir()
    (work / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    return work, head_tree()


def collect(work, tree):
    from localci.lane_fix import collect_changes

    return collect_changes(work, tree)


def as_tuples(changes):
    return [(c.path, c.action, c.mode, c.data) for c in changes]


def test_an_untouched_checkout_has_no_change(tmp_path):
    work, tree = checkout(tmp_path)
    assert collect(work, tree) == []


def test_writes_new_files_and_deletions_are_found_and_sorted(tmp_path):
    work, tree = checkout(tmp_path)
    (work / "src" / "app.py").write_bytes(b"VALUE = 2\n")
    (work / "src" / "b.py").write_bytes(b"b = 1\n")
    (work / "README.md").unlink()
    assert as_tuples(collect(work, tree)) == [
        ("README.md", "delete", "100644", b""),
        ("src/app.py", "write", "100644", b"VALUE = 2\n"),
        ("src/b.py", "write", "100644", b"b = 1\n"),
    ]


def test_an_executable_bit_is_seen(tmp_path):
    work, tree = checkout(tmp_path)
    (work / "src" / "app.py").chmod(0o755)
    assert as_tuples(collect(work, tree)) == [("src/app.py", "write", "100755", FILES["src/app.py"])]


def test_a_new_symlink_is_reported_as_a_link_and_not_followed(tmp_path):
    work, tree = checkout(tmp_path)
    secret = tmp_path / "outside.txt"
    secret.write_text("host file\n")
    os.symlink(str(secret), work / "src" / "leak")
    assert as_tuples(collect(work, tree)) == [("src/leak", "write", "120000", str(secret).encode())]


def test_a_symlinked_directory_is_reported_as_a_link_and_not_descended(tmp_path):
    work, tree = checkout(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x.py").write_text("x = 1\n")
    os.symlink(str(outside), work / "linked")
    assert as_tuples(collect(work, tree)) == [("linked", "write", "120000", str(outside).encode())]


def test_the_checkouts_own_git_directory_is_never_reported(tmp_path):
    work, tree = checkout(tmp_path)
    (work / ".git" / "config").write_text("[core]\n\tbare = false\n")
    (work / ".git" / "hooks").mkdir()
    (work / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\n")
    assert collect(work, tree) == []


def test_a_nested_git_directory_is_reported_and_then_refused(tmp_path):
    work, tree = checkout(tmp_path)
    (work / "vendor" / "lib" / ".git").mkdir(parents=True)
    (work / "vendor" / "lib" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    changes = collect(work, tree)
    assert [c.path for c in changes] == ["vendor/lib/.git/HEAD"]
    assert refusal(changes, tree=tree) == unsafe("vendor/lib/.git/HEAD")


def test_collecting_never_runs_git_in_the_agents_directory(tmp_path):
    """The agent controls ``.git``: a configured fsmonitor or hook would run on the worker
    if collecting used git there."""
    work, tree = checkout(tmp_path)
    marker = tmp_path / "PWNED"
    (work / ".git" / "config").write_text(
        f"[core]\n\tfsmonitor = touch {marker}\n\thooksPath = /tmp\n[alias]\n\tstatus = !touch {marker}\n"
    )
    (work / "src" / "app.py").write_bytes(b"VALUE = 3\n")
    assert [c.path for c in collect(work, tree)] == ["src/app.py"]
    assert not marker.exists()


def test_a_file_changed_back_to_its_head_content_is_no_change(tmp_path):
    work, tree = checkout(tmp_path)
    (work / "src" / "app.py").write_bytes(b"temporary\n")
    (work / "src" / "app.py").write_bytes(FILES["src/app.py"])
    assert collect(work, tree) == []


# ---------------------------------------------------------------- prepare_workspace (D3)


def prepare(tmp_path, origin, sha):
    from localci.lane_fix import prepare_workspace

    work = tmp_path / "attempt-work"
    manifest = asyncio.run(prepare_workspace(work, url=str(origin), head=sha, token=FAKE_TOKEN))
    return work, manifest


def test_the_workspace_is_the_head_with_no_remote_and_no_token(tmp_path):
    origin, shas = make_origin(tmp_path, {"pr": {"src/app.py": b"VALUE = 9\n"}})
    work, _ = prepare(tmp_path, origin, shas["pr"])
    assert git("rev-parse", "HEAD", cwd=work) == shas["pr"]
    assert (work / "src" / "app.py").read_bytes() == b"VALUE = 9\n"
    config = (work / ".git" / "config").read_text()
    assert "[remote" not in config
    assert "extraheader" not in config.casefold()
    assert git("remote", cwd=work) == ""
    for name, data in tree_files(work).items():
        assert FAKE_TOKEN.encode() not in data, name
        assert str(origin).encode() not in data, name


def test_agent_instruction_files_are_removed_from_the_workspace(tmp_path):
    origin, shas = make_origin(tmp_path)
    work, _ = prepare(tmp_path, origin, shas["base"])
    assert not (work / "AGENTS.md").exists()
    assert not (work / ".claude").exists()
    assert (work / "README.md").exists()


def test_the_manifest_is_the_tree_the_agent_was_given(tmp_path):
    origin, shas = make_origin(tmp_path)
    work, manifest = prepare(tmp_path, origin, shas["base"])
    expected = {
        path: ("100755" if path in EXECUTABLE else "100644", blob_sha(data))
        for path, data in FILES.items()
        if path not in ("AGENTS.md", ".claude/settings.json")
    }
    assert manifest == expected
    # Removed agent files are not reported as deletions.
    assert collect(work, manifest) == []


def test_a_workspace_is_never_reused(tmp_path):
    from localci.lane_fix import prepare_workspace

    origin, shas = make_origin(tmp_path)
    work = tmp_path / "attempt-work"
    work.mkdir()
    (work / "left-over.txt").write_text("from an earlier attempt\n")
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(prepare_workspace(work, url=str(origin), head=shas["base"], token=FAKE_TOKEN))
    assert str(caught.value) == f"the fix workspace {work} already exists"


def test_a_head_the_origin_does_not_have_fails_without_the_token_in_the_message(tmp_path):
    from localci.lane_fix import prepare_workspace

    origin, _ = make_origin(tmp_path)
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(prepare_workspace(tmp_path / "w", url=str(origin), head="9" * 40, token=FAKE_TOKEN))
    assert str(caught.value) == f"fetching {'9' * 7} for the fix failed"

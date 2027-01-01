"""Rehearse skipped migrations and protected publication without live infrastructure."""

import json
import sqlite3
import subprocess
import tomllib
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.fernet import Fernet, InvalidToken

import backup
from localci.controller import Controller
from localci.store import SCHEMA_VERSION, Store
from scripts.release_contract import validate

SHA = "a" * 40
REPO = "example/project"
TAG = "v" + tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
REF = "refs/tags/" + TAG


def check_database(path, version, cipher):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (version,)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        row = db.execute("SELECT ciphertext FROM secrets WHERE name='ci:ONE'").fetchone()
        assert cipher.decrypt(row[0].encode()) == b"fixture-only"


@pytest.mark.parametrize("incoming", [15, 16])
@pytest.mark.parametrize("stale", [False, True])
def test_direct_upgrade(tmp_path, incoming, stale):
    root = tmp_path / "volume"
    path = root / "localci.db"
    copy = root / f"localci.pre-v{incoming + 1}.sqlite"
    initial = Controller(root)
    with closing(initial.store) as db:
        assert not list(root.glob("*.sqlite"))
        db.execute(
            "INSERT INTO secrets VALUES (?,?,?)",
            ("a/b", "ci:ONE", initial.cipher.encrypt(b"fixture-only").decode()),
        )
        db.execute(f"PRAGMA user_version={incoming}")
    if stale:
        copy.touch(mode=0o600)
    key = tmp_path / "independent"
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    archive = backup.create_backup(root, key, tmp_path / "archives")
    for _ in range(2):
        upgraded = Controller(root)
        with closing(upgraded.store):
            assert upgraded.secrets("a/b", "ci") == {"ONE": "fixture-only"}
        check_database(path, SCHEMA_VERSION, initial.cipher)
        assert list(root.glob("*.sqlite")) == [copy]
        assert copy.stat().st_mode & 0o777 == 0o600
        if stale:
            assert copy.read_bytes() == b""
        else:
            check_database(copy, incoming, initial.cipher)
    restored = tmp_path / "isolated"
    good = key.read_bytes()
    key.write_bytes(Fernet.generate_key())
    with pytest.raises(InvalidToken):
        backup.restore(archive, restored, key)
    assert not restored.exists()
    key.write_bytes(good)
    backup.restore(archive, restored, key)
    assert (restored / "encryption.key").read_bytes() == (root / "encryption.key").read_bytes()
    check_database(restored / "localci.db", incoming, initial.cipher)


def test_refuse_newer_database(tmp_path):
    path = tmp_path / "localci.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError, match="newer"):
        Store(path)


def test_rollback_guides():
    for name in (
        "CHANGELOG.md",
        "docs/releases.md",
        "docs/reference/verification.md",
        "docs/reference/operations.md",
    ):
        guide = Path(name).read_text()
        assert "localci.pre-v16.sqlite" in guide and "localci.pre-v17.sqlite" in guide
        assert f"schema {SCHEMA_VERSION}" in guide.lower()


@pytest.fixture
def publication(monkeypatch):
    from scripts import verify_release as release

    notes = validate(REF, "true", SHA, SHA)
    registry = f"ghcr.io/{REPO}"
    asset = f"RELEASE_TAG={TAG}\nSOURCE_SHA={SHA}\nRELEASE_REGISTRY={registry}\n"
    body = notes
    images = {}
    for target, digit in (("dashboard", "1"), ("executor", "2")):
        digest = digit * 64
        body += f"\n\n- {registry}/{target}@sha256:{digest}"
        asset += f"{target.upper()}_DIGEST={digest}\n"
        images[f"{REPO}/{target}", digest] = {
            "os": "linux",
            "architecture": "amd64",
            "config": {
                "Labels": {
                    "org.opencontainers.image.source": f"https://github.com/{REPO}",
                    "org.opencontainers.image.revision": SHA,
                }
            },
        }
    runs = {
        name: {
            "id": i,
            "actor": {"id": 1},
            "run_attempt": 1,
            "triggering_actor": {"id": 1},
            "conclusion": "success",
            "html_url": "fixture",
            "head_sha": SHA,
            "head_branch": branch,
            "event": "push",
        }
        for i, (name, branch) in enumerate((("ci", "main"), ("release", TAG)))
    }
    evidence = {
        f"git/matching-refs/tags/{TAG}": [{"ref": REF, "object": {"type": "tag", "sha": "b" * 40}}],
        "git/tags/" + "b" * 40: {"object": {"type": "commit", "sha": SHA}},
        "branches/main": {"commit": {"sha": SHA}},
        "rulesets?per_page=100": [{"target": "tag", "enforcement": "active", "id": 9}],
        "rulesets/9": {
            "bypass_actors": [],
            "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
            "rules": [{"type": t} for t in ("creation", "update", "deletion")],
        },
        "environments/release": {
            "deployment_branch_policy": {"custom_branch_policies": True},
            "protection_rules": [
                {"type": "required_reviewers", "reviewers": [{"id": 2}], "prevent_self_review": True}
            ],
        },
        "environments/release/deployment-branch-policies": {
            "total_count": 1,
            "branch_policies": [{"type": "tag", "name": "v*"}],
        },
        "actions/runs/1/approvals": [
            {"state": "approved", "user": {"id": 2}, "environments": [{"name": "release"}]}
        ],
        f"releases/tags/{TAG}": {
            "tag_name": TAG,
            "draft": False,
            "prerelease": False,
            "body": body + f"\n\nSource commit {SHA}\n",
            "html_url": "fixture",
        },
    }
    for workflow, run in runs.items():
        evidence[
            f"actions/workflows/{workflow}.yml/runs?event=push&head_sha={SHA}&branch={run['head_branch']}"
        ] = {"workflow_runs": [run]}
    monkeypatch.setattr(release, "api", lambda repo, path: evidence[path])
    monkeypatch.setattr(release, "image_config", lambda name, digest: images[name, digest])
    files = {"release.env": asset}
    original = subprocess.check_output

    def output(args, **kwargs):
        if args[0] == "gh":
            assert args == ["gh", "release", "download", TAG, "-R", REPO, "-p", "release.env", "-O", "-"]
            return files["release.env"]
        return original(args, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", output)
    return lambda: release.verify(REPO, TAG, SHA, notes), evidence, runs, files, images


def test_publication_states(publication):
    verify, evidence, runs, *_ = publication
    assert verify() == "verified"
    runs["release"]["conclusion"] = "failure"
    with pytest.raises(ValueError, match="partial uploads"):
        verify()
    evidence[f"git/matching-refs/tags/{TAG}"] = []
    assert verify() == "unpublished"


@pytest.mark.parametrize(
    "case",
    [
        "unprotected",
        "unapproved",
        "retry",
        "bypass",
        "trigger",
        "policy",
        "different run",
        "self-approval",
        "wrong tag",
        "wrong tip",
        "CI",
        "notes",
        "mutable",
        "digest",
        "env",
        "architecture",
        "source",
        "revision",
        "missing",
    ],
)
def test_reject_incomplete_publication(publication, case):
    verify, evidence, runs, files, images = publication
    image = images[f"{REPO}/executor", "2" * 64]
    match case:
        case "unprotected":
            evidence["rulesets/9"]["rules"].pop()
        case "retry":
            runs["release"]["run_attempt"] = 2
        case "bypass":
            evidence["rulesets/9"]["bypass_actors"] = [{"actor_id": 1}]
        case "trigger":
            runs["release"]["triggering_actor"]["id"] = 2
        case "policy":
            evidence["environments/release"]["protection_rules"][0]["prevent_self_review"] = False
        case "different run":
            runs["release"]["head_branch"] = "main"
        case "unapproved":
            evidence["actions/runs/1/approvals"] = []
        case "self-approval":
            runs["release"]["actor"]["id"] = 2
        case "wrong tag":
            evidence["git/tags/" + "b" * 40]["object"]["sha"] = "c" * 40
        case "wrong tip":
            evidence["branches/main"]["commit"]["sha"] = "d" * 40
        case "CI":
            runs["ci"]["conclusion"] = "cancelled"
        case "notes":
            evidence[f"releases/tags/{TAG}"]["body"] = "unrelated"
        case "mutable":
            files["release.env"] = files["release.env"].replace("2" * 64, "latest")
        case "digest":
            files["release.env"] = files["release.env"].replace("2" * 64, "3" * 64)
        case "env":
            files["release.env"] += "EXTRA=unexpected\n"
        case "architecture":
            image["architecture"] = "arm64"
        case "source":
            image["config"]["Labels"]["org.opencontainers.image.source"] = "wrong"
        case "revision":
            image["config"]["Labels"]["org.opencontainers.image.revision"] = "c" * 40
        case "missing":
            images.clear()
    with pytest.raises((ValueError, KeyError)):
        verify()


def test_registry_digest_chain(monkeypatch):
    import hashlib

    import httpx

    from scripts import verify_release as release

    responses = {"/token": b'{"token":"fixture-only"}'}

    def add(kind, document):
        data = json.dumps(document).encode()
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        responses[f"/v2/{REPO}/dashboard/{kind}/{digest}"] = data
        return digest

    config = add("blobs", {"architecture": "amd64"})
    manifest = add("manifests", {"config": {"digest": config}})
    index = add(
        "manifests",
        {
            "manifests": [
                {"platform": {"os": "linux", "architecture": "amd64"}, "digest": manifest},
                {"annotations": {"vnd.docker.reference.type": "attestation-manifest"}},
            ]
        },
    )

    def handler(request):
        assert request.method == "GET" and request.url.host == "ghcr.io"
        return httpx.Response(200, content=responses[request.url.path])

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs)
    )
    assert release.image_config(f"{REPO}/dashboard", index[7:]) == {"architecture": "amd64"}
    responses[f"/v2/{REPO}/dashboard/blobs/{config}"] = b"{}"
    with pytest.raises(ValueError, match="digest mismatch"):
        release.image_config(f"{REPO}/dashboard", index[7:])

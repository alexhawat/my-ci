"""Read-only checks for a reviewed main checkout and its public release."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import httpx

if __package__:
    from .release_contract import validate
else:
    from release_contract import validate

TARGETS = ("dashboard", "executor")
DIGEST = r"[0-9a-f]{64}"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def api(repo, path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"]))


def protection(repo, tag):
    rules = set()
    for item in api(repo, "rulesets?per_page=100"):
        if item["target"] != "tag" or item["enforcement"] != "active":
            continue
        detail = api(repo, f"rulesets/{item['id']}")
        refs = detail["conditions"]["ref_name"]
        if not refs["exclude"] and set(refs["include"]) & {"~ALL", "refs/tags/v*", f"refs/tags/{tag}"}:
            # Only creation may have a designated publisher bypass.
            bypass = detail["bypass_actors"]
            rules.update(
                rule["type"] for rule in detail["rules"] if rule["type"] == "creation" or bypass == []
            )
    require({"creation", "update", "deletion"} <= rules, "missing tag protections")
    env = api(repo, "environments/release")
    require(
        any(
            r["type"] == "required_reviewers" and r["reviewers"] and r["prevent_self_review"]
            for r in env["protection_rules"]
        ),
        "require release reviewers and prevent self-review",
    )
    policies = api(repo, "environments/release/deployment-branch-policies")
    require(
        env["deployment_branch_policy"]["custom_branch_policies"]
        and policies["total_count"] == 1
        and policies["branch_policies"][0]["type"] == "tag"
        and policies["branch_policies"][0]["name"] in ("v*", tag),
        "expected version tags only",
    )


def image_config(name, digest):
    """Use anonymous pull scope. Hash every manifest and config before trusting it."""
    accept = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        token = (
            client.get(
                "https://ghcr.io/token", params={"service": "ghcr.io", "scope": f"repository:{name}:pull"}
            )
            .raise_for_status()
            .json()["token"]
        )

        def fetch(kind, identity):
            require(re.fullmatch("sha256:" + DIGEST, identity), "expected immutable digest")
            result = client.get(
                f"https://ghcr.io/v2/{name}/{kind}/{identity}",
                headers={"Authorization": f"Bearer {token}", "Accept": accept},
            ).raise_for_status()
            require(
                "sha256:" + hashlib.sha256(result.content).hexdigest() == identity, "registry digest mismatch"
            )
            return result.json()

        manifest = fetch("manifests", "sha256:" + digest)
        if "manifests" in manifest:
            # BuildKit adds provenance descriptors with platform unknown/unknown.
            images = [
                m
                for m in manifest["manifests"]
                if m.get("annotations", {}).get("vnd.docker.reference.type") != "attestation-manifest"
            ]
            require(
                len(images) == 1 and images[0]["platform"] == {"os": "linux", "architecture": "amd64"},
                "unexpected image platforms",
            )
            manifest = fetch("manifests", images[0]["digest"])
        return fetch("blobs", manifest["config"]["digest"])


def compose(values):
    env = {"PATH": os.environ["PATH"], "LOCALCI_TAILSCALE_LOGIN": "fixture", **values}
    result = subprocess.check_output(
        [
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            "-f",
            "compose.yaml",
            "-f",
            "compose.release.yaml",
            "config",
            "--format",
            "json",
        ],
        env=env,
    )
    services = json.loads(result)["services"]
    for service, target in (("app", "dashboard"), ("runtime-init", "executor"), ("worker", "executor")):
        expected = f"{values['RELEASE_REGISTRY']}/{target}@sha256:{values[target.upper() + '_DIGEST']}"
        require(
            services[service]["image"] == expected and "build" not in services[service], f"unpinned {service}"
        )


def artifacts(repo, tag, sha, notes, body, asset):
    registry = "ghcr.io/" + repo.lower()
    values = {"RELEASE_TAG": tag, "SOURCE_SHA": sha, "RELEASE_REGISTRY": registry}
    for target in TARGETS:
        key = target.upper() + "_DIGEST"
        match = re.search(rf"^{key}=({DIGEST})$", asset, re.M)
        require(match, f"missing {target} digest")
        values[key] = match[1]
        notes += f"\n\n- {registry}/{target}@sha256:{match[1]}"
    require(asset.splitlines() == [f"{k}={v}" for k, v in values.items()], "unexpected release.env")
    require(values["DASHBOARD_DIGEST"] != values["EXECUTOR_DIGEST"], "duplicate images")
    require(body.rstrip() == notes + f"\n\nSource commit {sha}", "release notes mismatch")
    compose(values)
    for target in TARGETS:
        digest = values[target.upper() + "_DIGEST"]
        config = image_config(f"{repo.lower()}/{target}", digest)
        require(config["os"] == "linux" and config["architecture"] == "amd64", f"wrong {target} architecture")
        labels = config["config"]["Labels"]
        require(
            labels["org.opencontainers.image.revision"] == sha
            and labels["org.opencontainers.image.source"] == "https://github.com/" + repo,
            f"wrong {target} identity",
        )
        print(f"{target} sha256:{digest}")


def verify(repo, tag, sha, notes):
    refs = api(repo, f"git/matching-refs/tags/{tag}")
    ref = next((r["object"] for r in refs if r["ref"] == "refs/tags/" + tag), None)
    if ref is None:
        return "unpublished"
    print("tag object", ref["sha"])
    if ref["type"] == "tag":
        ref = api(repo, f"git/tags/{ref['sha']}")["object"]
    require(ref["type"] == "commit" and ref["sha"] == sha, "tag does not resolve to tested SHA")
    require(api(repo, "branches/main")["commit"]["sha"] == sha, "main moved from tested SHA")
    protection(repo, tag)
    for workflow, branch in (("ci", "main"), ("release", tag)):
        runs = api(repo, f"actions/workflows/{workflow}.yml/runs?event=push&head_sha={sha}&branch={branch}")[
            "workflow_runs"
        ]
        require(
            runs
            and runs[0]["conclusion"] == "success"
            and runs[0]["event"] == "push"
            and runs[0]["head_sha"] == sha
            and runs[0]["head_branch"] == branch,
            f"{workflow} incomplete or failed, check for partial uploads",
        )
        print(runs[0]["html_url"])
    run = runs[0]
    # Approval history is keyed by run, with no attempt number on each review.
    require(run["run_attempt"] == 1, "cannot attribute approvals to a retried release")
    reviews = api(repo, f"actions/runs/{run['id']}/approvals")
    require(
        any(
            r["state"] == "approved"
            and r["user"]["id"] not in (run["actor"]["id"], run["triggering_actor"]["id"])
            and any(e["name"] == "release" for e in r["environments"])
            for r in reviews
        ),
        "missing independent release approval",
    )
    release = api(repo, f"releases/tags/{tag}")
    require(
        release["tag_name"] == tag and not release["draft"] and not release["prerelease"],
        "expected published release",
    )
    asset = subprocess.check_output(
        ["gh", "release", "download", tag, "-R", repo, "-p", "release.env", "-O", "-"], text=True
    )
    artifacts(repo, tag, sha, notes, release["body"], asset)
    require(
        api(repo, "branches/main")["commit"]["sha"] == sha
        and api(repo, f"git/matching-refs/tags/{tag}") == refs,
        "main or tag changed during verification",
    )
    print(release["html_url"])
    return "verified"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", help="OWNER/REPOSITORY")
    parser.add_argument("tested", help="approved full main SHA")
    parser.add_argument("--offline", action="store_true", help="simulate protected tag and image digests")
    args = parser.parse_args()
    try:
        require(re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", args.repo), "invalid repository")
        tag = "v" + tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        require(not subprocess.check_output(["git", "status", "--porcelain"]), "expected clean checkout")
        notes = validate("refs/tags/" + tag, "true", sha, args.tested)
        if args.offline:
            compose(
                {
                    "RELEASE_REGISTRY": "ghcr.io/" + args.repo.lower(),
                    "DASHBOARD_DIGEST": "a" * 64,
                    "EXECUTOR_DIGEST": "b" * 64,
                }
            )
            print("offline preflight passed", tag, sha)
            return 0
        state = verify(args.repo, tag, sha, notes)
        print(state, tag, sha)
        return 0 if state == "verified" else 2
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OSError,
        subprocess.CalledProcessError,
        httpx.HTTPError,
    ) as error:
        print("failed:", error if isinstance(error, ValueError) else type(error).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

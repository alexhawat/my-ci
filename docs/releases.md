# Versioned releases

The first release is v0.0.1a. Before tagging, confirm the schema version and
[encrypted backup recovery](../README.md#backup-and-recovery), configure the GitHub
allowlist with verified id:NUMBER or org:NAME entries and rehearse recovery of legacy login-only
accounts with a separate administrator. Never infer ownership from a reused
login. A release must wait if these checks or the rollback rehearsal fail.

An alpha, beta or release candidate has a suffix: vX.Y.Za, vX.Y.Zb2 or vX.Y.Zrc1. The
workflow publishes it as a normal GitHub release, so the dashboard offers it as the latest one.

## Producer checklist

1. Set the same new X.Y.Z in pyproject.toml and the editable localci entry in
   uv.lock. Add one matching vX.Y.Z section in CHANGELOG.md with Upgrade,
   Data compatibility and Rollback headings. Run the rehearsal below.
2. Before allowing tag creation, protect main and v* tags. Limit tag creation
   to release maintainers, prohibit updates and deletion, and restrict the
   release environment to these tags with independent required approval.
   Check repository package access and Actions permissions. These are separate
   operator actions. This change enables none of those settings.
3. Only after required CI passes on the exact main tip, a maintainer may create
   a fresh protected vX.Y.Z tag there. Review the tag's resolved commit,
   workflow and changelog before approval. An unprotected tag skips verification.
   A moved main tip, version mismatch or failed test blocks publication.
   Never move a tag to retry. Investigate partial uploads and use a new version.
4. The workflow tests source on Python 3.14 and Node, checks out the same
   revision again, and checks both Linux amd64 images offline before logging
   into GHCR. It pushes those same images and captures the registry digests.
   A completed GitHub release includes notes, source SHA and release.env.
   GHCR creates both packages as private. After the first release, make the
   dashboard and executor packages public, or the dashboard updater cannot pull them.
   An image tag by itself is insufficient. Other architectures and optional
   helper images are outside this release.

## Local rehearsal without publication

Use a clean checkout, Python 3.12 or newer, uv and Docker Compose with
support for the !reset YAML tag. The protected flag below is simulated
only for the validator. No tag, login, registry write or release is needed.

```sh
uv sync --frozen
sha=$(git rev-parse HEAD)
GITHUB_REF=refs/tags/v0.0.1a GITHUB_REF_PROTECTED=true GITHUB_SHA="$sha" TESTED_SHA="$sha" \
  uv run --frozen python scripts/release_contract.py
uv run --frozen pytest -q tests/test_audit_release_contract.py
```

The test serves synthetic manifest responses on loopback, renders both
versions through Compose, verifies digest and revision selection, damages
a temporary SQLite volume and restores its snapshot with the previous pair.
It requires no daemon and does not boot a deployed stack. Separately, with
Docker and the required base images and build dependencies available, run
the following untagged import checks.

```sh
set -eu
for target in dashboard executor; do
  image=$(docker build -q --target "$target" --build-arg LOCALCI_VERSION="$(git rev-parse HEAD)" .)
  case "$target" in
    dashboard) docker run --rm --network none "$image" python -c 'import localci.web, os; assert os.getuid() == 10002' ;;
    executor) docker run --rm --network none "$image" python -c 'import localci.worker, localci.runtime_users_init' ;;
  esac
done
```

## Upgrade and recovery

The default compose.yaml still builds from source. For a published release,
verify release.env against the approved release notes and checked-out
commit. Expect RELEASE_TAG, full SOURCE_SHA, RELEASE_REGISTRY under the
repository's GHCR namespace, and DASHBOARD_DIGEST and EXECUTOR_DIGEST as
64 lowercase hex characters each. Use a clean shell without overrides for
these variables. Keep the existing deployment project name and settings.
Inspect the effective image list before starting anything.

```sh
release_compose() {
  docker compose --env-file .env --env-file release.env -f compose.yaml -f compose.release.yaml "$@"
}
release_compose config --images
release_compose pull runtime-init app worker
```

The app uses dashboard. Both runtime-init and worker must show the same
executor digest. Stop if anything differs. Drain jobs, stop all writers,
and retain the previous release.env, exact checkout, images, configuration
and a verified offline snapshot of the complete data volume including keys
and ownership. For an initial source deployment save its local images by
image ID and record the original Compose invocation. Test recovery in
isolation before upgrading. Keep the snapshot private.

```sh
release_compose up -d --no-build --force-recreate runtime-init app worker
release_compose ps -a
curl -fsS http://127.0.0.1:8787/healthz
```

Check successful initialization, dashboard access and worker progress
before resuming traffic. On failure stop the stack, preserve failed state
separately, and restore the verified pre-upgrade snapshot to a clean volume.
Restore the previous checkout, matching settings and release.env together.
Repeat the image comparison and startup with those inputs, or restore the
saved local images and previous source deployment command with builds
disabled. Verify health, login and retained data before reopening access.
Never run older code against the migrated database. Writes after the
snapshot require separate reconciliation. This overlay names images by digest,
so dashboard self-update is unavailable with it.

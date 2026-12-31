# Testing

## Automated checks

The Python suite covers queue persistence, retries, cancellation, workflow policy, reporting, redaction, credential isolation, artifact handling, dashboard authentication, execution limits, backup archive creation (read-only, non-migrating snapshots) and failure handling, database restore from backups, failure records (signature, redaction, capture before the prune, resolution, retention, and the search with its untrusted-data envelope), and lane fix precedents (who can be one, bounds, the unchanged guard, and the search measured on a synthetic set). JavaScript tests cover the dashboard modules: run history, filtering, sorting, selection, bounded reruns, the mergeCraft shell (including preview and try), repository and worker UI, mergeCraft UI, PR links, the worklist, log paths, the "Seen before" panel, and investigation views.

```sh
uv sync --frozen
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run pyright
node --check localci/static/app.js
node --test tests/*.mjs
```

Privacy release tests reject personal paths, non-public commit identities, common credential formats, concrete private IPv4/IPv6 and Tailscale addresses and hostnames (documented IPv6 ranges with an empty host part, such as `fd00::/8`, are allowed), the former private registry namespace, non-placeholder email addresses, and non-synthetic workflow fixtures without embedding a denylist of private names. Files and commit message bodies are both checked for personal paths, private network names and email addresses; the only allowed addresses are at example.com, example.org or example.net (and their subdomains), `users.noreply.github.com` addresses, `git@github.com`, and the `noreply@anthropic.com` co-author trailer. They also verify generic deployment defaults and configurable host labels.

## Dashboard browser tests

Run the production static dashboard against synthetic API responses in Chromium at desktop and phone sizes. The fixture serves local assets, blocks external requests and requires explicit handlers for mutations.

```sh
npm ci --prefix tests/browser
npm exec --prefix tests/browser -- playwright install chromium
npm --prefix tests/browser test
```

Set `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` to test an existing local Chromium or Chrome binary. Each browser project can run independently with `npm --prefix tests/browser test -- --project=phone` or `--project=desktop`.

## Docker validation

`smoke.py`, `smoke_parallel.py`, and `smoke_artifacts.py` use local fixture repositories to exercise execution, parallelism, intentional failures, and artifacts. Run them inside the execution worker service, which has the Docker socket, on a disposable CI host. `smoke.py` and `smoke_artifacts.py` require `LOCALCI_SMOKE_GH_AUTH=1` and the host token file (`LOCALCI_TOKEN_FILE`, default `/run/secrets/github-token`). They pass that real token to jobs that run third-party actions, so use a dedicated low-privilege account. `smoke_parallel.py` uses a fixture token. No paid model credentials are required. The authenticated smoke tests size their run using the Docker daemon's available CPUs and memory, just as the worker scheduler does.

On a host with Sysbox registered, run `docker compose run --rm --no-deps worker python smoke_sysbox.py` after building the images and saving the jobs image as described in the README. This fixture selects Sysbox, uses synthetic credentials, checks the outer container's runtime and privilege flag, and runs two workflows as the jobs image's unprivileged user. It checks the PR checkout, the per-workflow secret file, artifact contents, and worker and network cleanup.

Add `-e LOCALCI_JOB_STORAGE=hybrid` to that command to run the fixture on [hybrid job storage](docs/reference/configuration.md#hybrid-job-storage). It then also checks that the job image was cloned and that job volumes are in memory, and removes its image volume.

The parallel smoke test also checks that repository variables with shell metacharacters reach jobs unchanged. To pass a value literally, bind it with step-level `env:` and expand the quoted shell variable. GitHub Actions substitutes expressions in `run:` before the shell executes the script.

```yaml
- env:
    VALUE: ${{ vars.NAME }}
  run: printf '%s\n' "$VALUE"
```

Build the review runtime from its pinned public source with `scripts/build_review.sh`. The script needs network access for source and dependencies, but no private registry login or model-provider credential.

On a Linux Docker host with native ARM64 support or ARM64 emulation enabled, verify the ARM64 review image and its warmed analyzers with:

```sh
REVIEW_PLATFORM=linux/arm64 REVIEW_IMAGE=localci-review:arm64-check bash scripts/build_review.sh
docker image inspect --format '{{.Os}}/{{.Architecture}}' localci-review:arm64-check
docker run --rm --platform linux/arm64 --network none --user mergecraft --entrypoint python \
  localci-review:arm64-check /opt/localci/test_review_analyzers.py linux-arm64
```

The architecture output should be `linux/arm64`. The offline check refuses to run as root, validates the binary architecture of TruffleHog, OSV-Scanner and `semgrep-core`, checks the TruffleHog and OSV-Scanner versions, runs Semgrep against a local fixture, and exercises platform selection, catalog provenance, and checksum rejection. Managed analyzers outside the warm-up list retain on-demand provisioning. This check covers the review image. Full deployment and the jobs image require an x86-64 host.

Verify the hosted editor end to end on the host that runs the dashboard:

```sh
docker image inspect --format '{{ index .Config.Labels "org.my-ci.editor-contract" }}' localci-review:1
docker compose --profile mergecraft up -d editor
docker compose exec -T app python -m localci.editor_proxy --state
```

The label must be the contract number the base image printed (`2` for this release), and the state must be `{"state": "ready"}` once the editor is up. Then send one compute request through the proxy and confirm it reaches the hosted app's answer:

```sh
docker compose exec -T app python - <<'PYX'
import json, urllib.request
request = urllib.request.Request(
    "http://localhost:8787/api/editor/v1/compute/check",
    data=json.dumps({"configText": None}).encode(),
    headers={"Content-Type": "application/json", "Tailscale-User-Login": "owner@example.com"},
    method="POST",
)
print(urllib.request.urlopen(request).read().decode())
PYX
```

With an image built before hosted mode (no `org.my-ci.editor-contract` label), the same state command reports `image-too-old` and the tab shows its rebuild command; that is the expected contrast, not a defect. A review on the scratch pull request is the operator-run acceptance check.

Live GitHub reporting and paid provider reviews are optional acceptance checks, not prerequisites for the unit suite. Use dedicated test repositories and narrow credentials if you choose to run them.

## Compatibility limits

The workflow adapter rejects unsupported features explicitly. A skipped or unsupported check is not evidence of a successful scan. Browser, PostgreSQL, artifact, and nested Docker behavior require the relevant Docker smoke coverage in addition to mocked unit tests.

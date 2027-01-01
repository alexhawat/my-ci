# Changelog

## v0.0.1a

First published release, an alpha, with separate dashboard and executor images and a digest-pinned Compose overlay.

### Upgrade

Stop app and worker, preserve the previous checkout and images and verify an offline backup before starting runtime-init. See [release operations](docs/releases.md).

### Data compatibility

The schema 14 migration requires id:NUMBER for individual OAuth allowlist entries (org:NAME remains supported) and verified recovery for legacy login-only identities. Startup may migrate SQLite tables and change data ownership for the non-root dashboard. Preserve the entire data volume including keys. Downgrading in place is unsupported.

Schema 15 separates credential and agent token keys. Backups now require an independent private key file. Rehearse [encrypted backup recovery](README.md#backup-and-recovery) before upgrading.

Schema 17 adds failure records, review summaries and their search index. Existing rows do not change. Records are kept for 365 days unless [`LOCALCI_FAILURE_MEMORY_DAYS`](docs/reference/configuration.md#configuration) says otherwise.

**Recovery correction after publication.** The snapshot suffix is the incoming version plus one. A direct upgrade from 15 creates `localci.pre-v16.sqlite` containing 15. From 16 it creates `localci.pre-v17.sqlite` containing 16. Existing files are skipped even if incomplete. Rehearse recovery from an independent encrypted backup.

### Seen before

A failed run and a lane attempt show [earlier failures like them and what fixed them](docs/reference/operations.md#seen-before). Agents with the `read` scope can ask through `GET /api/agent/v1/failures/similar` and the MCP tool [`find_similar_failures`](docs/agent-access.md#failure-memory). The operator can delete a repository's failure records from its settings.

### Precedents for lane fixes

A lane can look for [earlier fixed failures](docs/lanes.md#precedents) like the one its fix agent works on and hand up to three to the agent. The new lane setting `fix.precedents` is `off` by default. Try `shadow` and [measure the search](docs/reference/operations.md#measuring-the-search-for-precedents) before `on`. What the guard accepts does not change.

### Hybrid job storage

`LOCALCI_JOB_STORAGE=hybrid` clones one unpacked job image for every run and [keeps job volumes in memory](docs/reference/configuration.md#hybrid-job-storage), so more runs fit on one drive. `LOCALCI_CPU_OVERCOMMIT` lets their CPU limits overlap. Both are off by default. The dashboard accepts up to 16 simultaneous runs instead of 8.

### Update source

**Execution settings → my-ci version** can [update from the latest commit on `main` or `test`](docs/reference/configuration.md#updating-from-a-branch) as well as from the latest release. Self-update also accepts the tracked `compose.lightweight.yaml` overlay.

### Rollback

Stop the candidate and restore the matching pre-upgrade snapshot, configuration and previous image pair together. The first upgrade from a source build requires the original source revision and saved local images.

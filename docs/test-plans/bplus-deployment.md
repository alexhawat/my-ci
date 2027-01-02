# Verify client separation and storage recovery

Use a disposable deployment of the **tested commit** and synthetic accounts,
repositories and runs. Keep worker storage and credentials isolated from live
services. Do not fill the host filesystem or change production settings.

The [offline checker](../../scripts/check_deployment_proof.py) validates a
redacted operator record. It does not authenticate the observer, contact a
service or prove a deployment exists. Have an independent reviewer compare
the measurements to the actual rehearsal before accepting a result. Repeat
when the revision, ingress chain, storage configuration or host changes.

## 1. Check the ingress

Follow [local login behind a reverse proxy](../../SECURITY.md#local-login-behind-a-reverse-proxy).
For `direct`, leave `FORWARDED_ALLOW_IPS` empty. For `sanitized-proxy`, restrict
access to the trusted edge, replace incoming forwarding headers there and
trust only individual proxy addresses. A shared, unsanitized gateway cannot
qualify. Run the direct control and the intended profile separately.

1. Use distinct client addresses A and B and a working disposable local
   account. Use a fresh browser session per attempt. Record the effective
   `MYCI_LOGIN_MAX_FAILURES` and `MYCI_LOGIN_LOCKOUT_SECONDS` as
   `max_failures` and `lockout_seconds` (defaults 5 and 900).
2. Record `started_at` on A's first invalid password. Send exactly the
   configured number of bad attempts from A. Count invalid-credentials
   responses as `invalid_attempts`. A pre-existing lock invalidates this run.
3. Before expiry, submit correct credentials from A, repeat from A with a
   forged `X-Forwarded-For`, then try B. Record `a`, `a_spoofed` and `b`
   in that order. Record `checked_at` when B finishes. Both A requests must
   be `throttled` and B must establish a `session`. Both login outcomes use
   redirects. Distinguish the “Too many attempts” error without a session
   from a new authenticated session. See the [login handler](../../localci/auth_routes.py).
4. After the lockout expires, A must establish a session with the same
   credentials. Record `a_after_expiry` and `finished_at`. Record a failing
   outcome as observed, or leave missing evidence out. Never include a
   cookie, header, login, password, IP address or raw log.

On failure restore the previous explicit trust list or empty value, recreate
the dashboard, remove the disposable sessions and repeat with fresh budgets.

## 2. Check the worker

Use [storage limits and capacity diagnostics](../reference/configuration.md#storage-limits).
The compatibility default `advisory` cannot demonstrate hard limits. This
rehearsal needs `required` on Linux with local Docker, classic overlay2 on
XFS and enforced project quotas. Provision two dedicated, fully
allocated ext4 or XFS scratch filesystems (one per slot), the
daemon probe and separate bounded mirror and cache filesystems. Enable both
optional stores. Never resize or remove a live mount. Use bounded fixtures
and keep unrelated writes off the test devices.

1. Record `started_at` and the observed profile. Check worker startup,
   available space, configured layer size, headroom logs and the dashboard
   capacity warning. Throughout the run sample minimum free bytes on data
   and daemon storage (same minimum if shared). Both must retain the 1 GiB
   floor. In an isolated test layer, verify a write beyond its project quota
   is refused. Confirm the layer limit caused the refusal.
2. With CPU and memory for a second run, hold one synthetic run active.
   Arrange capacity for its reservation and the floor but insufficient
   headroom for a second reservation. Use a pre-sized disposable daemon
   filesystem or a bounded removable fixture. Queue a second run. Observe
   a storage refusal while the run is still queued and count claims under
   pressure. Count active leases beforehand and the same leases surviving
   pressure. Confirm a harmless SQLite-backed setting change persists after
   rereading, then restore it. Do not edit the database directly. Restore
   daemon headroom and verify the same queued run is claimed.
3. Separately lower free space on the dedicated mirror and cache filesystems
   below the greater of 1 GiB and 10% of each device. Verify network checkout
   and uncached execution for new runs. Optional-store fallback alone must
   not block admission. Use worker warnings and actual run behavior to
   distinguish these cases from a disabled store.
4. Remove only rehearsal fixtures, observe recovery messages, verify both
   stores return and confirm a new run uses them. Set
   `finished_at` after these checks. Record false for observed failures.
   If a probe cannot run, omit its measurement and leave the gate open.

Drain jobs and verify container removal and backup integrity before stopping
services, restoring prior mounts and settings, and recreating the services.
Reverting to advisory removes hard limits.

## 3. Validate the record

Use one UTF-8 JSON object, at most 16 KiB, with exactly the fields below.
Use the full lowercase product commit and UTC Unix seconds as integers.
Each section must start and finish in the last 24 hours, in order. The
ingress checks must finish before expiry and the final login at or after it.
This **synthetic, expired example** illustrates the format and cannot
serve as deployment evidence.

```json
{
  "version": 1,
  "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "ingress": {
    "profile": "sanitized-proxy",
    "started_at": 1699999080,
    "checked_at": 1699999100,
    "finished_at": 1699999990,
    "max_failures": 5,
    "invalid_attempts": 5,
    "lockout_seconds": 900,
    "a": "throttled",
    "a_spoofed": "throttled",
    "b": "session",
    "a_after_expiry": "session"
  },
  "storage": {
    "started_at": 1699999900,
    "finished_at": 1699999999,
    "policy": "required",
    "os": "linux",
    "daemon": "local",
    "driver": "overlay2",
    "filesystem": "xfs",
    "project_quotas": true,
    "dedicated_fully_allocated_slots": true,
    "minimum_data_free_bytes": 1073741824,
    "minimum_daemon_free_bytes": 1073741824,
    "active_leases": 1,
    "surviving_leases": 1,
    "claims_under_pressure": 0,
    "layer_write_refused": true,
    "mirror_fallback": true,
    "cache_fallback": true,
    "sqlite_marker_read_back": true,
    "optional_stores_recovered": true,
    "queued_run_claimed": true
  }
}
```

From the clean tested checkout, select the intended profile independently
of the record and supply the private path to the redacted file in `RECEIPT`.

```sh
python3 scripts/check_deployment_proof.py "$RECEIPT" --revision "$(git rev-parse HEAD)" --ingress sanitized-proxy
```

Both lines must say `verified` for exit 0. A failed measurement reports
`failed`. Missing, stale, malformed or unsupported evidence reports
`unverified`. An invalid envelope, ambiguous JSON or revision mismatch
invalidates both sections. Otherwise each section reports independently.
Keep the redacted record outside the checkout. Record date, tested revision,
profile, reviewer, negative controls and rollback result in the handoff.

## Regression checks

```sh
uv run --frozen pytest -q tests/test_deployment_proof.py tests/test_audit_ingress_async.py tests/test_audit_storage_bounds.py tests/test_audit_run_limits.py
```

The tests use disposable SQLite, simulated devices and a synchronization
barrier to verify that the worker can commit a heartbeat while an audit
read is held. Passing these tests leaves the real ingress and Linux
quota rehearsals open.

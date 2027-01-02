# Scheduled runtime smoke

The weekly schedule (Monday 03:37 UTC) checks the scheduled SHA on main only.
It has no manual, push or PR trigger. No deployment, database migration,
release overlay or required PR check changes. **Pending operator activation.**
A queued job, missing runner, timeout, missing credential or failed stage
leaves runtime coverage unverified.

## Provision before use

1. Protect main and review changes to the workflow, build inputs and scripts.
   Use an independent provisioner to verify the queued job ID with GitHub,
   including repository, scheduled event, workflow path, main ref, trusted SHA,
   run ID and attempt. Only then register a one-job runner with no default
   labels and the single label `runtime-smoke-<run ID>-<attempt>`. A label is
   public and **does not authenticate a job**. Before executing any steps,
   enforce an independent runner admission check against GitHub's actual job
   assignment for that runner. Reject any other job ID, PR, ref or unverifiable
   assignment and destroy the VM. Never trust values supplied by the job
   itself. Keep provisioner credentials outside the runner. If the admission
   check is unavailable, leave the pool offline. Never use standing runners.
2. Launch one clean ephemeral Linux x64 VM per job, with a matching
   self-hosted runner, Bash, GNU timeout, Docker Engine on the local socket,
   BuildKit, Compose v2 and Sysbox registered as `sysbox-runc`. Allow privileged
   Docker-in-Docker. Reserve enough disk for the jobs image and its tarball.
   Provide public dependency and image access, block internal services and
   cloud metadata, and keep production networks, caches, tokens and model keys
   off the VM. Never share the daemon. Destroy the VM and disks independently
   on completion, cancellation or loss of the runner, even after a hard kill.
3. Restrict the `runtime-smoke` GitHub environment to the protected main branch
   and configure its secret `RUNTIME_SMOKE_TOKEN` only there. Use a short-lived,
   read-only public access token from a separate test account with no private
   access or write privileges. The authenticated jobs expose it to third-party
   actions as described in [TESTING.md](../TESTING.md). Rotate on expiry and
   revoke on suspected exposure. Keep runner debug logging off.

## Verify and recover

The script requires a fresh workspace without a runtime directory. It builds
the executor, worker and jobs images from compose.yaml, saves the jobs tarball,
checks act and boots nested Docker in privileged and Sysbox modes. Each smoke
runs in a separate worker with a 15-minute limit. Parallel and Sysbox use
synthetic credentials and an empty token bind. Only smoke.py and
smoke_artifacts.py receive the test token on stdin. The script removes its
Compose project, volumes, labeled worker containers and networks and temporary
files. The VM teardown covers image layers, build caches and interrupted cleanup.

For the first scheduled run, record the Actions run link, commit, successful
nested probes, PASS lines for all four scripts and cleanup, and VM disposal
confirmation. Keep only the stage report in Actions logs. Raw child output can
contain credentials and is discarded. Investigate failures with synthetic
fixtures on a new isolated VM. To roll back, disable the schedule, drain and
destroy the pool and revoke the test credential. The manual procedures in
TESTING.md remain available.

## Check a redacted receipt

After verifying [main protections](repository-security.md), collect evidence
for one scheduled run and attempt. Record its Actions URL separately. Use
the JSON shape of the `smoke` fixture in
[the readiness tests](../tests/test_audit_ci_readiness.py) with the
`--smoke` option in the main protection check. Supply only metadata.

- Obtain `job` from GitHub and `admission` independently from the provisioner.
  Each must identify repository, workflow path, event, ref, sha, run_id,
  attempt, job_id, runner_id, labels and environment. Verify `trusted_sha`
  against the protected main revision at scheduling time.
- Set `branches` to the allowed environment branches and `token_scopes` to
  the scopes containing the RUNTIME_SMOKE_TOKEN name. Expect only main and
  runtime-smoke respectively. Check for inherited access. Never copy values.
- Require completed status and success conclusion for both job and run.
  Copy the two nested Docker PASS lines, four script PASS lines and cleanup
  PASS in order into `stages`. Reject any failure, skip or truncated log.
- From the independent VM lifecycle record, verify `admitted_before_steps`,
  `ephemeral`, `jobs_on_vm` (only the assigned ID), `deregistered` and
  `destroyed` including disks. An empty runner list proves none of these.

The comparison checks the supplied evidence only. Keep activation pending
until an operator confirms the source records for the same attempt. On
failure drain the pool, deregister the runner, destroy the VM and disks,
revoke the test credential and verify disposal before another schedule.

## Corroborate the receipt with GitHub

From a clean checkout, use an authenticated GitHub CLI with read access to
Actions on github.com. Pass the independently recorded run ID, attempt and
full main SHA from the provisioner, plus the redacted JSON file described
above. Do not select the revision from the result you are trying to check.

```sh
python3 scripts/check_smoke_run.py "$RUN_ID" "$ATTEMPT" "$TRUSTED_SHA" receipt.json
```

This command issues GET requests only. It checks the current run's repository,
scheduled event, workflow, main branch, SHA, attempt and outcome. It reads
the jobs for that exact attempt (at most four pages of 100 jobs, 30 seconds
per request). Expect one successful `smoke` job with a successful
`Check isolated runtime` step, the unique run label and the same job and
runner IDs in GitHub and both receipt records. It applies the existing
seven-stage and VM lifecycle checks, then reads the run again to rule out
a superseding attempt. For a retry, collect a new receipt.

- Exit 0 (`verified`) means the metadata and the supplied receipt agree.
  GitHub does not attest to the seven log lines, environment restrictions,
  credential scope, admission timing or destruction. Check those independent
  records before signing off. Never copy a successful conclusion into a
  missing provisioner field.
- Exit 1 (`failed`) means the run or evidence did not meet the requirements.
  A cancellation or a queued job cannot establish coverage.
- Exit 2 (`unknown`) covers unusable input, inaccessible metadata, incomplete
  pagination or API errors. Check the inputs and read access before retrying.

Keep the gate open on either nonzero result and follow the recovery procedure
above. The offline receipt check alone cannot corroborate a GitHub assignment.

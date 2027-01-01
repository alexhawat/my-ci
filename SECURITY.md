# Security policy

## Reporting vulnerabilities

Report vulnerabilities privately through GitHub private vulnerability reporting for this repository: open the **Security** tab and choose **Report a vulnerability** (<https://github.com/alexhawat/my-ci/security/advisories/new>). Include the affected revision and an impact summary. Do not open public issues for unpatched vulnerabilities, and do not include live credentials, private deployment details, or customer/project data in any report.

## Dashboard writes

For protected dashboard writes, including Try, base configuration PRs and Update,
the middleware uses these rules.

| Dashboard login | Identity | Origin and CSRF |
| --- | --- | --- |
| On | Signed session plus a matching `Tailscale-User-Login` if `LOCALCI_TAILSCALE_LOGIN` is configured | A valid `X-CSRF-Token` is mandatory even without `Origin`. An absent origin is accepted. A nonempty mismatched origin returns 403 even with valid CSRF. |
| Off | A configured, matching Tailscale identity is mandatory | Require `Origin` matching `LOCALCI_URL`. Missing or mismatched origins return 403. No session CSRF check. |

Stock Compose requires the Tailscale setting. In a separate login-enabled deployment
without it, a session suffices for identity. Update still requires CSRF and the
origin policy above. Passing authentication does not authorize an arbitrary
revision. Confirm the current revision and exact published release, including
repository, tag, SHA and image digests. Refresh and reconfirm if anything changes.

## Deployment trust boundary

PR code is effectively root on the host and can read every stored credential. CI workers use privileged Docker-in-Docker and share the host kernel. Each run's privileged CI worker is on its own Docker bridge network, which isolates the CI workers of concurrent runs from each other over the network but is not a host boundary. The review container is not attached to it: it uses Docker's default bridge and needs only outbound access to the model provider, so PR code in the CI worker has no direct network path to the review container. Enable only repositories and contributors you would trust with host-root access. With `LOCALCI_WORKER_RUNTIME=sysbox-runc`, CI workers are Sysbox system containers in a user namespace instead of `--privileged` containers. That removes the direct host-root equivalence of privileged Docker-in-Docker, but the worker still shares the host kernel, so a kernel or Sysbox flaw remains a path to the host: keep the same trust requirement. Fork PRs are not executed, but that does not make same-repository code safe.

Bot-authored PRs (GitHub user type `Bot` or a login ending in `[bot]`) are not run automatically: my-ci records a blocked run awaiting operator approval, and the operator starts it from the dashboard after reviewing the change. That approval covers only the revision of the held run; a retry is refused if the PR's head or base commit has changed since. A system-ended run (for example, one interrupted by a worker restart) of a bot-authored PR is re-queued automatically only if an operator had started that revision or `run_bot_prs` is on; otherwise a new held run awaits approval. The per-repository `run_bot_prs` setting (off by default) restores automatic runs and should stay off unless you trust that bot's changes with host-root access.

Stored review settings and the reviewer pipeline are writable by agent tokens holding `write-config`, through the same validation, revision check and audit as the dashboard's mergeCraft tab, and never together with secret values, pull requests, preview/try, compute access or a dashboard login.

Preview reads only stored pull-request rows and the draft review settings, pipeline and base text. It makes no GitHub call, uses no secret value, writes no audit row and answers only the stored author, labels, bot flag and skip reason; a pull request not stored for the repository is `404 unseen-pull`. Try is a retry, not a new execution path: under the dashboard write rules above and after the shell's own confirmation it finds the latest run of a stored pull request and calls the same `retry_pull_request_run` as the dashboard's retry button, so disabled-repository, paused pull request, eligibility, retry-limit, bot-approval and revision-changed checks still apply. A pull request not stored or with no run is `404 unseen-pull` and creates no run. Try accepts no draft settings, is limited to one request per repository per 30 seconds, writes one `editor_audit` row (`try`, `["pull:<n>"]`, `ok` or `refused:<code>`) and is not exposed to agent tokens. The mergeCraft tab's own edits use the same `PUT …/review` validation and audit as the dashboard's Configure dialog. `docs/repository-security.md` remains the document for this repository's own GitHub settings.

A dashboard user can open one pull request that changes `.mergecraft/config.yaml` on GitHub. The request is subject to the dashboard write rules above; it is not an agent path and a bearer agent token reaches no part of it. my-ci computes the diff itself from the file at the default branch tip and the edited text, shows that diff before the confirmation, and publishes that same diff; it never publishes a diff supplied by the request. It writes one blob, one tree with the single path `.mergecraft/config.yaml`, one commit whose only parent is the tip, and one branch `my-ci/reviewers-<8>`, then opens one pull request into the default branch. It never commits to the default branch, force-updates a ref, merges, deletes a branch or writes another path. A dry run writes nothing and is not rate-limited; a real request is limited to one per repository per 30 seconds. Each real request writes one `editor_audit` row (`open-base-pull`, the path, and `ok` or `refused:<code>`) and records neither the configuration text, the diff nor the summary. The GitHub login my-ci already reports with needs **Contents: Read and write** (blob, tree, commit and branch) and **Pull requests: Read and write** (the pull request), or the `repo` scope for a classic token; without them GitHub's refusal is returned and nothing further is written.

Use a dedicated single-user host. Keep the backend bound to loopback behind the documented authenticated ingress. Any local user or container able to reach port 8787 can forge the identity header. An alternative ingress must strip client-supplied identity headers and insert the authenticated `Tailscale-User-Login` value itself.

Use narrow credentials. Each workflow's secrets file holds only the secrets it references (all of them if it reads secrets dynamically, such as `toJSON(secrets)`) and exists in the worker only while it runs; between workflows of one run, every container of the nested Docker daemon is removed before the next workflow's secrets file is copied in. This limits exposure but is not a sandbox, since jobs of a workflow share it and PR code can read the data volume. GitHub App credentials are not passed to CI or review containers but are stored in that volume. The optional host GitHub login is not permission-narrowed by workflow YAML, and once `login.sh` has run its token file exists on the host whether or not a repository enables it; use a dedicated low-privilege GitHub account. Keep the Docker socket, runtime token, database encryption key, backups, and provider credentials out of public artifacts and logs.

The hosted mergeCraft editor (the mergeCraft tab) is a separate container from the same review image, started only with the `mergecraft` Compose profile. It runs as `mergecraft` with a read-only root, all capabilities dropped, `no-new-privileges`, no network, no Docker socket, no data volume and no GitHub or provider secret. It holds only the `editor-run` volume, where it writes its Unix socket and a per-start token. The dashboard is the only client: it mounts that volume read-only, proxies a fixed set of compute and static routes, forwards no cookie or session header and adds the token. The token is read from disk when the socket or token changes, kept in memory and never logged or sent to the browser. It is defence in depth behind the dashboard write rules above, not a replacement for it.

The editor page is meant to run only inside the tab's sandboxed iframe. To keep that true even if the page is opened top-level, the proxy enforces `sandbox allow-scripts` on the `Content-Security-Policy` of every forwarded `/mergecraft/static/` response: it appends the directive when the editor sent none, replaces any upstream sandbox tokens, and keeps every other directive and the `Access-Control-Allow-Origin` header unchanged. The editor's static files are served on the dashboard origin, but the enforced opaque origin means they receive no dashboard session cookie or CSRF token and no same-origin access, whether framed or opened directly.

The frame is not trusted. It can send only the fixed message set of the hosted editor contract, and the dashboard's shell answers only those messages. The shell binds every request to the repository it opened, so a repository named in a payload is refused; it confirms every write in my-ci's own dialog; and it never sends a token, cookie, login or header into a message. A key typed in the tab goes from the browser straight to my-ci's secret store and never reaches the editor process or a message. A repository my-ci only watches, or that is off, opens read-only and answers `read-only` to every write. The editor cannot reach the dashboard session even if its own page has a scripting flaw.

| Asset | Who can reach it after this change |
|-------|------------------------------------|
| GitHub token, CI and review secret values | Unchanged: the dashboard and worker processes. Not the editor container, not the frame. |
| Stored review settings | Dashboard users (as today) through one more route. |
| Stored pull request data | A dashboard user's `preview` reads stored rows for the repository named in the address; no GitHub call and no secret value. |
| Pull request runs | A dashboard user can start one ordinary retry of a stored pull request from the tab, after native confirmation; agents cannot call `try`. |
| Repository content on GitHub | A dashboard user can open one pull request changing `.mergecraft/config.yaml`. |
| The dashboard session | Not the frame: opaque origin, no cookie, messages only. |
| The editor socket | The dashboard container and the editor container. |

Dashboard updates trust the stable releases of `LOCALCI_UPDATE_REPO` (default `alexhawat/my-ci`). Choose this repository as carefully as a host administrator because its executor receives Docker access. The old `LOCALCI_UPDATE_BRANCH` setting has no effect. Set `LOCALCI_SELF_UPDATE=0` to disable updates.

Verify a backup before confirming the release commit. The helper waits for active runs to finish, checks the tag against the confirmed commit and verifies the image digests and revision labels. It requires a fast-forward, a clean tracked checkout and an unchanged database schema. If startup fails, it attempts to restore the previous checkout and images. Recovery does not restore data. See [dashboard updates](README.md#updating-from-the-dashboard) for prerequisites and recovery steps.

### Local login behind a reverse proxy

Local password attempts share a budget per client address resolved by Uvicorn.
With direct connections leave `FORWARDED_ALLOW_IPS` empty. Forwarding headers
then have no effect. Behind a proxy the server may see a single peer for
everyone, so one client can exhaust the budget for all users.

1. Identify the immediate socket peer **as seen by the dashboard container**
   after routing and address translation. Restrict dashboard access to the
   ingress. At the edge discard incoming forwarding headers and replace
   `X-Forwarded-For` with the actual client address and `X-Forwarded-Proto`
   with the actual scheme. Only controlled downstream hops may append addresses.
2. Set, for example, `FORWARDED_ALLOW_IPS=192.0.2.10,2001:db8::10` using
   only your individual trusted proxy IPs. Compose passes this variable
   to the dashboard. Recreate the service to apply changes. Never use a
   wildcard, subnet or hostname. If a shared gateway hides untrusted peers
   or the edge cannot sanitize headers, leave trust empty and expect a shared budget.
3. On an isolated deployment use disposable accounts and two distinct client
   addresses. Exhaust the first source with wrong passwords. A valid password
   from that source must still fail with a forged forwarding header, while the
   second source succeeds. Retry the first after the lockout expires. Repeat
   directly with trust empty to check spoof rejection. Record only outcomes.
   On failure restore the previous explicit list (or empty value), recreate
   the service and repeat the check.

## Supported versions

Security fixes are applied to the latest commit on `main`. Older commits and local forks should be reviewed and upgraded by their operators.

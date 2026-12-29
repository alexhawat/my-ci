# Agent access (HTTP API + MCP)

Programmatic access lets automation and LLM clients read my-ci state and perform a small set of operator actions. Both surfaces are **off by default** until you enable **Manage → Settings → Agent access**.

## Threat model

| Layer | Control |
|-------|---------|
| Network | **Tailnet only.** Expose the dashboard with `tailscale serve` (or equivalent private ingress). Do not use Tailscale Funnel or a public reverse proxy without the same identity guarantees. |
| Authentication | **Bearer tokens** you create in the dashboard (`mci_<id>.<secret>`). Only an HMAC of the secret is stored; the plaintext is shown once at creation. Tokens created before the id-prefixed format was introduced are revoked on upgrade—create new ones. |
| Authorization | **Scopes:** `read`, `write-config` (repo enable/review, and the stored review settings and reviewer pipeline), `write-runs` (retry a run, promote a lane, retry a lane's parked pull request). See [audit records](#audit-records) for transport-specific detail. |
| Secrets | Tokens never set, replace, delete or read a secret value, open a pull request, or start a review. Agent responses exclude secret material; a credential name can appear, its value never does. A key the pipeline needs but the store lacks is entered in the mergeCraft tab. |
| Revocation | Revoke a token in the dashboard; agents receive **401** on the next call. |

Assume anyone who can reach the dashboard origin on your tailnet can attempt authentication; keep ACLs tight and use least-privilege scopes.

## Setup

1. Deploy my-ci with `LOCALCI_URL` set to your **tailnet HTTPS origin** (including port), e.g. `https://YOUR_TAILNET_HOST:9443`.
2. On the worker: `tailscale serve --bg --https=9443 http://127.0.0.1:8787` (match your compose port).
3. Open **Manage → Settings** and enable **Agent access**.
4. Open **Connect an agent**, create a token with required scopes, copy it once.
5. On the agent machine: join the same tailnet, then call the API or configure MCP.

## HTTP API

- Base: `{LOCALCI_URL}/api/agent/v1`
- Header: `Authorization: Bearer mci_<token-id>.<secret>`

Interactive OpenAPI docs are intentionally disabled on this surface.

An agent token does not open the mergeCraft tab: the tab and its editor routes are dashboard-session paths only, so a bearer token reaches no part of them.

Example (set `MY_CI_TOKEN` to the value from the dashboard; do not commit it):

```sh
export MY_CI_TOKEN='paste-once-from-dashboard'
curl -sS "$LOCALCI_URL/api/agent/v1/queue" -H "Authorization: Bearer ${MY_CI_TOKEN}"
```

### Run timing

Both reports require `read` scope. Use `repo=owner/name` to select one repository.
The `days` window counts back from now by run creation time. Choose 1, 7, 14, 30
(the default), or 90 days.

| HTTP route | MCP tool | Result |
|---|---|---|
| `GET /analytics/timing` | `get_timing_stats` | Run durations, queue times and outcome rates, overall and by repository |
| `GET /analytics/slowest-steps` | `get_slowest_steps` | Workflow checks ranked by p95 and total runtime. `limit` defaults to 10 and accepts 1–50 |

After detailed runs expire at 14 days, the reports use compact run usage and
workflow timings retained for 90 days. Queue and workflow statistics include
only recorded samples. Missing timings contribute no sample.

### Merge lanes

| Operation | Scope | Route |
|-----------|-------|-------|
| List lanes, pass results, routed and promotion pull requests with their attempts, promotions, pause reasons and pending promote-now requests (exactly the dashboard's `GET /api/lanes`) | `read` | `GET /lanes` |
| One lane attempt: summary, outcome, cost and the size of its agent log (`log_bytes`; the log itself is not returned, as for runs) | `read` | `GET /lanes/attempts/{attempt_id}` |
| Promote a lane now | `write-runs` | `POST /repos/{owner}/{repo}/lanes/{lane_id}/promote` |
| Retry a parked pull request of a lane (its fix attempts start again) | `write-runs` | `POST /repos/{owner}/{repo}/lanes/{lane_id}/prs/{number}/retry` |

The two writes are requests: they are stored and the execution worker applies them at the lane's next pass, so the answer means "requested", not "done". Read `GET /lanes` again to see the effect (`request` is empty again and the pull request has moved). Retry answers **409** for a pull request that is not parked, and promote for a lane that is off, whose promotion is off or that is paused (in that order); an unknown repository, lane or pull request is **404**. Pausing, resuming and releasing a pull request from a lane are dashboard-only. See [Merge lanes](lanes.md).

### Review pipeline

These routes answer the same JSON as the mergeCraft tab's `/api/editor/v1` routes. They require the **mergeCraft** add-on as well as agent access; with mergeCraft off every one answers **404** before the scope check. A `write-config` token can save but cannot read: editing a pipeline needs both `read` and `write-config`.

| Operation | Scope | Route |
|-----------|-------|-------|
| Editor state (contract number and whether the editor container is ready) | `read` | `GET /editor` |
| Repository list with mode, review switch, reviewer source, threshold and last-load blockers | `read` | `GET /editor/repos` |
| Load one repository: revision, stored review settings, reviewer pipeline, credential **names**, base text and base state | `read` | `GET /editor/repos/{owner}/{repo}` |
| Effective review configuration of a draft (fixed values, blockers, last-load base) | `read` | `POST /editor/repos/{owner}/{repo}/effective` |
| Save review settings and the reviewer pipeline through the dashboard's validation and revision check | `write-config` | `PUT /editor/repos/{owner}/{repo}/review` |

The save body is `{"revision", "settings", "pipeline"}`; extra keys are refused. A stale revision is **409** with the current revision, and a repository my-ci does not run is **409** read-only. The save replaces only the review keys: enablement, workflows, lanes and auto-merge are untouched. It cannot enable a repository, open a pull request, start a review or set a key. The load route reads the base configuration from GitHub and records the last load; the effective route reads no network.

When the add-on is disabled, agent routes return **404**. Invalid tokens return **401**; missing scope returns **403**.

## MCP

- URL: `{LOCALCI_URL}/agent/mcp`
- Transport: streamable HTTP (stateless)
- Same Bearer header as the HTTP API

Tools: `list_repos`, `list_runs`, `get_run`, `get_review`, `get_queue`, `rerun`, `set_repo_review`, and for merge lanes `list_lanes`, `get_lane_attempt(attempt_id)` (`read`), `promote_lane(repo, lane)` and `retry_lane_pr(repo, lane, number)` (`write-runs`; `repo` is `owner/name`). The review pipeline adds `get_review_pipeline(repo)` (`read`; the load route's answer) and `set_review_pipeline(repo, revision, settings, pipeline)` (`write-config`; the save route). The editor state, list and effective answers stay HTTP-only.

### Cursor (example)

```json
{
  "mcpServers": {
    "my-ci": {
      "url": "https://YOUR_TAILNET_HOST:9443/agent/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_MY_CI_TOKEN"
      }
    }
  }
}
```

### Claude Code (example)

```json
{
  "mcpServers": {
    "my-ci": {
      "type": "http",
      "url": "https://YOUR_TAILNET_HOST:9443/agent/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_MY_CI_TOKEN"
      }
    }
  }
}
```

Replace the URL and token placeholder; never commit real tokens.

## Audit records

Authenticated REST requests record the route and action, for example `read` on
`/api/agent/v1/repos`, or `write` with a detail such as `retry`. Denials can
record `denied`. An authenticated MCP request records one `auth` row with
detail `mcp` and the request path (currently `/agent/mcp/` for the mounted
endpoint, historically `/`). This records authentication only. It cannot
identify a tool or prove it succeeded. Anonymous failures increment a counter
and can trigger rate-limited warnings without consuming token history.

Each insert applies the age and row limits independently. Nonpositive integers
disable that limit. Disabling both allows unbounded growth. To change the
defaults, set these variables in the dashboard process. Stock Compose does
not forward them from `.env` alone. For a manually managed installation,
put the following in `compose.override.yaml` and recreate `app`.

```yaml
services:
  app:
    environment:
      LOCALCI_AGENT_AUDIT_RETENTION_DAYS: "30"
      LOCALCI_AGENT_AUDIT_MAX_ROWS: "10000"
```

Extra Compose files prevent dashboard self-update. Remove the override and
recreate services with stock Compose to restore defaults. Lowering a limit
can permanently prune history on the next insert. Back up before changing it.

## Operations

- **Rotate:** create a new token, update clients, revoke the old token.
- **Audit:** `agent_token_audit` holds token id, timestamp, action, path and detail, pruned by default after 30 days or 10,000 rows. A review-pipeline save also writes `editor_audit` (actor `agent:<token id>`, action `save-review`, the changed key/reviewer names and the result, never a value); those rows are kept 180 days. A scope denial writes only the agent audit row.
- **Disable add-on:** turns off API and MCP immediately (404 for agents); existing dashboard access unchanged.

# Agent access (HTTP API + MCP)

Programmatic access lets automation and LLM clients read my-ci state and perform a small set of operator actions. Both surfaces are **off by default** until you enable **Manage → Settings → Agent access**.

## Threat model

| Layer | Control |
|-------|---------|
| Network | **Tailnet only.** Expose the dashboard with `tailscale serve` (or equivalent private ingress). Do not use Tailscale Funnel or a public reverse proxy without the same identity guarantees. |
| Authentication | **Bearer tokens** you create in the dashboard (`mci_<id>.<secret>`). Only an HMAC of the secret is stored; the plaintext is shown once at creation. Tokens created before the id-prefixed format was introduced are revoked on upgrade—create new ones. |
| Authorization | **Scopes:** `read`, `write-config` (repo enable/review), `write-runs` (retry a run, promote a lane, retry a lane's parked pull request). Each request is audit-logged with token id, path, and action. |
| Secrets | Tokens never gate access to workflow credentials, GitHub App keys, or review provider secrets. Agent responses are filtered to exclude secret material. |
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

### Merge lanes

| Operation | Scope | Route |
|-----------|-------|-------|
| List lanes, pass results, routed and promotion pull requests with their attempts, promotions, pause reasons and pending promote-now requests (exactly the dashboard's `GET /api/lanes`) | `read` | `GET /lanes` |
| One lane attempt: summary, outcome, cost and the size of its agent log (`log_bytes`; the log itself is not returned, as for runs) | `read` | `GET /lanes/attempts/{attempt_id}` |
| Promote a lane now | `write-runs` | `POST /repos/{owner}/{repo}/lanes/{lane_id}/promote` |
| Retry a parked pull request of a lane (its fix attempts start again) | `write-runs` | `POST /repos/{owner}/{repo}/lanes/{lane_id}/prs/{number}/retry` |

The two writes are requests: they are stored and the execution worker applies them at the lane's next pass, so the answer means "requested", not "done". Read `GET /lanes` again to see the effect (`request` is empty again and the pull request has moved). Retry answers **409** for a pull request that is not parked, and promote for a lane that is off, whose promotion is off or that is paused (in that order); an unknown repository, lane or pull request is **404**. Pausing, resuming and releasing a pull request from a lane are dashboard-only. See [Merge lanes](lanes.md).

When the add-on is disabled, agent routes return **404**. Invalid tokens return **401**; missing scope returns **403**.

## MCP

- URL: `{LOCALCI_URL}/agent/mcp`
- Transport: streamable HTTP (stateless)
- Same Bearer header as the HTTP API

Tools: `list_repos`, `list_runs`, `get_run`, `get_review`, `get_queue`, `rerun`, `set_repo_review`, and for merge lanes `list_lanes`, `get_lane_attempt(attempt_id)` (`read`), `promote_lane(repo, lane)` and `retry_lane_pr(repo, lane, number)` (`write-runs`; `repo` is `owner/name`).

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

## Operations

- **Rotate:** create a new token, update clients, revoke the old token.
- **Audit:** `agent_token_audit` in the SQLite database (token id, timestamp, action, path).
- **Disable add-on:** turns off API and MCP immediately (404 for agents); existing dashboard access unchanged.
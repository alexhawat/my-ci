# Needs a decision lane — implementation plan

## Goal

On the Overview screen (static SPA polling `GET /api/state`), show a ranked **Needs a decision** lane above the existing latest-runs table. Each row is a pull request or run that is waiting on a human operator, sorted by priority.

## Decision criteria (from existing data)

| Reason | Detection |
|--------|-----------|
| mergeCraft blocking | Latest attempt for the current head has a `mergeCraft` step in `failure` / `error` / `blocked`, or a success-path message matching “N of M findings meet failure threshold”. |
| Retry cap | Latest attempt for the current head has `retry_limit_reached` and is not passing (`failure` / `error` / `blocked`). |
| Bot approval | Latest blocked run with `end_reason` `awaiting_approval` on the current head. |
| Approval waiting | Cached GitHub snapshot: `review_decision` is `REVIEW_REQUIRED` on the current head. |
| Stale changes requested | `review_decision` is `CHANGES_REQUESTED` and the newest `CHANGES_REQUESTED` review in `latestReviews` is not on the PR head (new commits landed since the review). |

## Backend

1. **`localci/decisions.py`** — pure collection + `score_decision()` + `rank_decisions()`. Score combines merge-blocked weight, highest finding severity (0–3), and age in hours (capped).
2. **GitHub snapshot** — extend `PR_CHECKS_QUERY` with `latestReviews { commit { oid } state }`. Persist per-repository JSON in `settings` key `github_checks:<repo>` during the worker `poll()` for watched repositories (same cadence as PR sync).
3. **`github_checks()`** — add `stale_changes_requested` when applicable.
4. **`GET /api/state`** — add `needs_decision: [...]` with stable fields: `id`, `repo`, `pr`, `title`, `reason`, `kind`, `score`, `age_seconds`, `href`, `run_id` (optional).

## Frontend

1. **`localci/static/decisions.mjs`** — render lane markup from `state.needs_decision`; mirror scoring only in tests if needed.
2. **`index.html`** — container `#needs-decision` above `#recent-runs`.
3. **`style.css`** — lane layout; entrance via CSS `@keyframes` + WAAPI only when `prefers-reduced-motion: no-preference`.
4. **`app.js`** — call decision renderer from overview refresh path.

## Tests

- `tests/test_decisions.py` — unit tests for scoring and candidate collection.
- `tests/test_decisions.mjs` — row rendering / sorting display.
- Extend `tests/browser/fixture.cjs` with `needs_decision` fixture rows.
- Optional browser spec asserting the lane is visible above the run list.

## Agent API (mergeCraft friend UI, mergeCraft PR #1729)

- `GET /api/agent/v1/editor/decisions` — read scope, mergeCraft add-on required (same as other `/editor/*` agent routes).
- Response exactly `{"items": [...]}`; items use camelCase fields and the four `kind` values consumed by mergeCraft.
- Shared ranking via `list_ranked_decisions()` and `agent_decisions_response()`.

## Non-goals

- No changes to mergeCraft tab embed.
- No Motion library.
- No deploy / no changes to Alex's running hosts.
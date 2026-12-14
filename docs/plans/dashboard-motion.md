# Dashboard motion polish

## Dashboard surface (inventory)

The production UI is a single-page app served as static assets from `localci/static/` (`index.html`, ES modules, CSS). FastAPI mounts them at `/static/` and serves `index.html` at `/` (`localci/app.py`). There is no React bundler; only `tests/browser/package.json` holds frontend test tooling.

| Route (`?view=`) | Primary motion targets |
| --- | --- |
| `overview` | Run list rows, result badges, evidence panel status, queue strip |
| `prs` | PR rows, local result badges, evidence panel |
| `runs` | History table rows and result badges |
| `repositories` | Repo cards (subtle enter only when list rebuilds) |
| `lanes` | Lane cards (out of scope unless cheap; lane states are slower) |
| `mergecraft` | **Do not change** iframe embed, proxy, or CSP |
| `logs` | Timeline rows on page change (CSS only) |
| `execution` | Worker health, capacity table |
| `analytics` | Chart/metrics (static after load; no continuous animation) |
| `preferences` | Connection cards |

Dialogs (`settings`, `run-detail`, `merge-dialog`, etc.) open with native `<dialog>`; motion uses CSS only.

## Approach

**Motion library:** Not vendored. Status transitions, row enter, and badge emphasis are handled with CSS custom properties (`--motion-duration-*`, `--motion-ease-*`), `@keyframes` for running pulse and skeleton shimmer, and the Web Animations API in `motion.mjs` hooked from `replaceHTML`. This keeps `script-src 'self'` unchanged and avoids shipping a large third-party bundle for a handful of list updates on a five-second poll.

**`prefers-reduced-motion`:** All WAAPI paths no-op when `reduce` is set; CSS animations and transitions are disabled in `motion.css` under the same media query.

**Poll refresh:** Rows carry `data-motion-row`, `data-motion-key`, and `data-motion-state`. After each `replaceHTML`, `reconcileListMotion` fades in new keys and flashes badges when `data-motion-state` changes.

## Out of scope

- mergeCraft hosted editor iframe contract, sandbox, CSP, proxy allowlist
- Decorative or looping motion except the running-state pulse (functional: shows liveness)

## Verification

- `node --test tests/test_motion.mjs`
- `npm --prefix tests/browser test -- motion.spec.cjs`
- Full suites per `TESTING.md` / `CONTRIBUTING.md`
- Screenshots: `NODE_PATH=tests/browser/node_modules node scripts/capture-dashboard-screens.cjs <dir>`
- Status GIF: `tests/browser/motion.spec.cjs` records transition or script `scripts/capture-status-gif.cjs`
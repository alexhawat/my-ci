# The editor contract fixtures

`contract.json` is the number both halves of the contract share: my-ci's
`EDITOR_CONTRACT` and mergeCraft's `CONTRACT_VERSION` (friend spec §3.1). A test fails
when the two differ.

`my-ci/` holds the recorded answer of every editor route of plan 0001, taken from the
synthetic installation of `tests/editor_support.py`. `tests/test_editor_contract.py`
rebuilds them through the real API and fails on any difference. This plan's fixtures are
the source of record: mergeCraft copies this directory, byte for byte, to
`tests/friend/hosted/contract/my-ci/` in its own checkout (friend spec §3.2, "Recorded
answers").

`mergecraft/` holds mergeCraft's recorded compute answers, copied byte for byte by plan
0006 from `tests/friend/hosted/contract/` in `alexhawat/mergeCraft` (`main`
`309e2d1b`): `contract.json` and the `compute/<case>.request.json` / `.answer.json`
pairs, now contract 2. The in-process editor stub in `tests/editor_stub.py` answers from
them. `contract.json` here says 2, matching my-ci's `EDITOR_CONTRACT` and mergeCraft's
`CONTRACT_VERSION`.

`page/hosted-model.mjs` is the hosted page's own reply checks, copied byte for byte from
`src/mergecraft/friend/static/hosted-model.js` in `alexhawat/mergeCraft` at the revision in
`page/source.json`. `tests/test_editor_page.mjs` sends the recorded answers through the
shell and these checks, and fails when that revision is not the one
`scripts/build_review.sh` builds. Copy the file again whenever the pin moves.

`agent/` holds plan 0008's recorded answers of the agent editor routes, one file per
route. Each file maps a scenario (`success`, `forbidden`, `not-loaded`, `stale`,
`read-only`, `unknown`, `addon-off`) to `{"request", "status", "body"}`; a route carries
only the scenarios that apply to it. Every success body equals its `my-ci/<route>.json`
recording. `tests/test_editor_contract.py` rebuilds the directory through the live agent
API (`WRITE_EDITOR_CONTRACT=1`) and fails on any difference. mergeCraft's plan 0005 copies
it, so the values are synthetic only.

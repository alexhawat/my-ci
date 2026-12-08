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

`mergecraft/` receives mergeCraft's recorded compute answers, copied here by plan 0003.
It stays empty until then.

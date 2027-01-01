# Verify the operator guide

Run from the root of a full checkout with Python 3.12+, uv, Git and Node.
These checks use temporary databases, synthetic credentials and mocked GitHub
and mail transports. The setup command only prints the plan. Follow
[Testing](../../TESTING.md) separately for deployment checks.

## Reproduction

```bash
uv sync --frozen
MYCI_SETUP_TARGET=local MYCI_SETUP_URL=https://ci.example.com MYCI_TAILSCALE_LOGIN=you@example.com ./setup.sh --yes --dry-run
node --check localci/static/app.js
node --test tests/*.mjs
uv run pytest -q tests/test_audit_{merge_gate,patch_approval,signup,audit_retention,safe_updates}.py tests/test_auth.py tests/test_updater.py tests/test_editor_state.py tests/test_review_image_pin.py tests/test_public_release.py
# Only grep status 1 means no private paths were found.
status=0
git grep -n -E '[.]ignorelocal/' -- docs/test-plans || status=$?
test "$status" -eq 1
```

The previous README named three Node files. The [CI workflow](../../.github/workflows/ci.yml)
uses the same glob as above. Both the Node and focused Python commands should
discover tests and finish with no failures. Counts change as the suites grow.
The seven historical test plans
now link tracked test sources in place of 29 private paths. Both the
[API](../../localci/editor_api.py) and [browser](../../localci/static/editor-shell.mjs)
declare editor contract 2. Verify an installed image separately using the label
and state commands in Testing.

## Behavioral controls

| Claim | Code | Observed boundary |
| --- | --- | --- |
| Automated merge | [head_refusal](../../localci/auto_merge.py), [admin fixtures](../../tests/test_audit_merge_gate.py) | Direct, lane and promotion paths warn for ADMIN. CLEAN with an explicit null decision passes. CHANGES_REQUESTED on the same state blocks. |
| Origin | [middleware](../../localci/auth_middleware.py) | With login, absent and matching origins reached Update with valid CSRF. Mismatch or invalid CSRF returned 403. Without login, require both configured identity and matching origin. |
| Update | [request_update](../../localci/dashboard.py), [release fixtures](../../tests/test_updater.py) | With a session and CSRF, unset or matching identity reached the offline handler (400). Wrong identity returned 403. A changed confirmation returns 409 on an available worker. |
| Signup | [signup_allowed](../../localci/auth_signup.py), [mailer tests](../../tests/test_audit_signup.py) | The valid mailbox produced a single envelope. Multiple recipients and an unlisted subdomain failed. |
| Agent audit | [MCP](../../localci/agent_mcp.py), [history tests](../../tests/test_audit_audit_retention.py) | REST recorded read and the route. One MCP initialization recorded auth, /agent/mcp/ and mcp. The older / observation differs from the current mounted path. Anonymous traffic retained both authenticated rows. |
| Query count | [candidate methods](../../localci/github.py), [lane reads](../../localci/lane_engine.py) | One page per loop produced two GraphQL POST calls before any lane recheck. Conditional caching applies to GET. |

### Exercise the update middleware and count candidate queries

No confirmation is supplied, so these requests cannot queue an update.

```sh
PYTHONPATH=tests uv run python - <<'PY'
import asyncio, tempfile, pytest
from pathlib import Path
from unittest.mock import AsyncMock
from test_auth import auth_env, login_session
from localci.github import GitHub, AUTO_MERGE_QUERY

with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as env:
    fixture = auth_env.__wrapped__(Path(tmp), env)
    http, controller = next(fixture)
    login_session(http, controller)
    valid = http.cookies["myci_csrf"]
    def update(csrf, **headers):
        return http.post("/api/update", headers={"X-CSRF-Token": csrf, **headers}).status_code
    for origin in ({}, {"Origin": controller.base_url}, {"Origin": "https://other.example.com"}):
        assert update(valid, **origin) == (403 if "other" in str(origin) else 400)
        assert update("invalid", **origin) == 403
    env.setenv("LOCALCI_TAILSCALE_LOGIN", "admin@example.com")
    assert update(valid, **{"Tailscale-User-Login":"admin@example.com"}) == 400
    assert update(valid, **{"Tailscale-User-Login":"other@example.com"}) == 403
    fixture.close()

async def check():
    gh = GitHub(Path("unused"))
    gh.graphql = AsyncMock(return_value={"repository":{"pullRequests":{"nodes":[]}}})
    await gh.auto_merge_candidates("owner/repo")
    await gh.lane_candidates("owner/repo")
    assert [c.args[0] for c in gh.graphql.await_args_list] == [AUTO_MERGE_QUERY] * 2
asyncio.run(check())
PY
```

### Check local Markdown links and original README bookmarks

This parses Markdown links and rendered HTML anchors. It checks paths and
heading fragments locally. Remote availability and GitHub settings need
separate verification. The bookmark comparison needs the pre-migration README at
commit `d752d10f7a141ca19babd793813af58d704f38f4`. In a shallow clone, run
`git fetch --unshallow origin main` before the check. A missing baseline
means the comparison could not run.

```sh
uv run --with markdown-it-py python - <<'PY'
from markdown_it import MarkdownIt
from pathlib import Path
from urllib.parse import unquote, urlsplit
import re, subprocess

md = MarkdownIt().enable("table")
def parse(text):
    headings, links = set(), []
    headings.update(re.findall(r'<a (?:id|name)="([^"]+)"', md.render(text)))
    tokens = md.parse(text)
    for i, t in enumerate(tokens):
        if t.type == "heading_open":
            title = "".join(c.content for c in tokens[i+1].children if c.type in ("text","code_inline"))
            headings.add(re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-"))
        for c in t.children or []:
            if c.type == "link_open":
                links.append(c.attrGet("href"))
    return headings, links

pages = {p.resolve():parse(p.read_text()) for p in [*Path(".").glob("*.md"), *Path("docs").rglob("*.md")]}
old = subprocess.check_output(["git","show","d752d10f7a141ca19babd793813af58d704f38f4:README.md"], text=True)
assert parse(old)[0] <= pages[Path("README.md").resolve()][0]
count = 0
for page, (_, links) in pages.items():
    for href in links:
        url = urlsplit(href)
        if url.scheme or url.netloc:
            continue
        target = (page.parent / unquote(url.path)).resolve() if url.path else page
        assert target.exists(), (page, href)
        if url.fragment:
            assert unquote(url.fragment) in pages[target][0], (page, href)
        count += 1
print(len(pages), count, len(parse(old)[0]))
PY
```

## Upgrade and rollback checklist

1. Stop writers, preserve images and rehearse [encrypted recovery](operations.md#backup-and-recovery).
   Check [GitHub identity migration](configuration.md#optional-dashboard-login)
   from schema 14 and key separation from schema 15 before upgrading to schema 17.
   Verify the source version and integrity on an isolated copy. Expect version 15
   in `localci.pre-v16.sqlite` or 16 in `localci.pre-v17.sqlite`. A pre-existing
   file can be stale. Follow the [restore rehearsal](operations.md#backup-and-recovery). Keep a tested local administrator. Never infer
   ownership from a reused login. Review signup grants and agent limits.
2. Run stock Compose with its networkless runtime initializer. It prepares the
   volume for the non-root dashboard. Recreate runtime-init, app and worker
   together after rotating the host token. The worker retains Docker access.
   Monitor free space above the [1 GiB floor](../../localci/run_limits.py)
   and preserve needed artifacts before [pruning](operations.md#logs-artifacts-and-retention).
3. Recheck [merge permissions and lane budgets](merging.md#auto-merge)
   before enabling automation. Leave fixes disabled until the isolated agent,
   provider limits and human approval flow have been verified.
4. Use [confirmed updates](configuration.md#updating-from-the-dashboard)
   only for matching schemas. On failure check both service identities and
   health. For data rollback stop writers and restore the old volume, key and
   images together. Reverting this documentation alone changes no defaults.
5. Check [ruleset enforcement](../repository-security.md), hosted review access,
   [runner activation](../runtime-smoke.md) and [release publication](../releases.md)
   separately. Local tests establish none of these. No live deployment,
   paid model review or authenticated runtime smoke is part of this check.

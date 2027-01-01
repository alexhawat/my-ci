const {test, expect, makeFixture, openDashboard} = require('./fixture.cjs');
const {lowestContrast} = require('./contrast.cjs');

const REPO = 'example/atlas';
const WATCH = 'example/relay';

function script(page, scenario) {
  return page.addInitScript(value => { window.__mergecraftScenario = value; }, scenario);
}

function replies(page) {
  const seen = [];
  page.on('console', message => {
    const text = message.text();
    if (text.startsWith('MERGE_REPLY ')) seen.push(JSON.parse(text.slice('MERGE_REPLY '.length)).data);
  });
  return seen;
}

function withReviewers(fixture) {
  fixture.state.repos[0].config.review_pipeline = [
    [{label: 'Primary', model: 'openai/gpt-5', credential: 'OPENAI_API_KEY'}],
    [{label: 'Second', model: 'anthropic/claude-sonnet', credential: 'ANTHROPIC_API_KEY'}],
  ];
  return fixture;
}

async function openTab(page, {fixture = makeFixture(), repo = REPO, query} = {}) {
  await openDashboard(page, {fixture, query: query || '?view=mergecraft&repo=' + encodeURIComponent(repo)});
  return fixture;
}

const editorRequests = fixture => fixture.requests.filter(row => row.path.startsWith('/api/editor/'));

async function openExplorer(page) {
  if (await page.locator('#mergecraft-nav').isHidden()) await page.locator('#mergecraft-toggle').click();
}

async function navClick(page, view) {
  const toggle = page.locator('#menu-toggle');
  if (await toggle.isVisible() && await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
  await page.locator(`#primary-nav a[data-view="${view}"]`).click();
}

test('the done-when list and sandboxed frame hold at both colour schemes', async ({page}) => {
  for (const scheme of ['light', 'dark']) {
    await script(page, 'ready-only');
    const fixture = withReviewers(makeFixture());
    await page.emulateMedia({colorScheme: scheme});
    await openTab(page, {fixture});

    const list = page.locator('#mergecraft-list');
    await expect(list).toContainText(REPO);
    await expect(list).toContainText('my-ci pipeline · 2 reviewers');
    await expect(list).toContainText('Minor and above');
    await expect(list).toContainText('missing-credential: OPENAI_API_KEY');
    await expect(list).toContainText('review off');
    await expect(list.locator('[data-mergecraft-repo="' + WATCH + '"]')).toContainText('review off');

    const frame = page.locator('#mergecraft-panel iframe');
    await expect(frame).toHaveCount(1);
    await expect(frame).toHaveAttribute('sandbox', 'allow-scripts');
    await expect(frame).toHaveAttribute('referrerpolicy', 'no-referrer');
    await expect(frame).toHaveAttribute('src', '/mergecraft/static/hosted.html');
    await expect(frame).toHaveAttribute('title', 'mergeCraft pipeline editor');
    expect(await frame.evaluate(element => element.getAttributeNames().sort()))
      .toEqual(['referrerpolicy', 'sandbox', 'src', 'title']);
    await expect(frame.contentFrame().locator('body')).toContainText('mergeCraft stub');

    const contrast = await page.evaluate(lowestContrast, '#mergecraft');
    expect(contrast.ratio, `${scheme}: lowest contrast "${contrast.sample}"`).toBeGreaterThanOrEqual(4.5);

    expect(editorRequests(fixture).some(row => row.path.includes('/example/relay'))).toBe(false);
  }
});

test('the list names every repository and where its reviewers come from', async ({page}) => {
  await script(page, 'ready-only');
  const fixture = withReviewers(makeFixture());
  await openTab(page, {fixture});
  const list = page.locator('#mergecraft-list');
  await expect(list).toContainText('example/atlas');
  await expect(list).toContainText('my-ci pipeline · 2 reviewers');
  await expect(list).toContainText('Minor and above');
  await expect(list).toContainText('missing-credential: OPENAI_API_KEY');
  await expect(list).toContainText('example/relay');
  await expect(list).toContainText('review off');
  await expect(list.locator('[data-mergecraft-repo="example/atlas"]')).toHaveAttribute('aria-pressed', 'true');
});

test('save-my-ci confirms the repository and sends exactly one review PUT', async ({page}) => {
  const seen = replies(page);
  await script(page, 'save-my-ci');
  const fixture = withReviewers(makeFixture());
  await openTab(page, {fixture});
  const dialog = page.locator('#confirm-action');
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText(REPO);
  await expect(dialog.locator('#confirmation-details')).toContainText('Raise the review budget');
  await expect(dialog.locator('#confirmation-details')).toContainText('<img src=x onerror="window.__frameXss=1">');
  expect(await page.locator('#confirm-action img').count()).toBe(0);
  await page.locator('#confirmation-accept').click();
  await expect.poll(() => seen.some(reply => reply.id === 2 && reply.ok)).toBe(true);
  const writes = fixture.requests.filter(row => row.path === '/api/editor/v1/repos/example/atlas/review');
  expect(writes).toHaveLength(1);
  expect(writes[0].method).toBe('PUT');
  const body = JSON.parse(writes[0].body);
  expect(Object.keys(body).sort()).toEqual(['pipeline', 'revision', 'settings']);
  expect(body.revision).toBe('a4ff1559f95837bf');
  await expect(page.locator('#notice')).toContainText('Review settings saved for example/atlas');
  expect(seen.some(message => message.type === 'reload')).toBe(false);
  expect(await page.evaluate(() => window.__frameXss)).toBeUndefined();
});

test('cancelling save-my-ci sends nothing', async ({page}) => {
  await script(page, 'save-my-ci');
  const fixture = withReviewers(makeFixture());
  await openTab(page, {fixture});
  await expect(page.locator('#confirm-action')).toBeVisible();
  await page.locator('#confirmation-cancel').click();
  await page.waitForTimeout(300);
  expect(fixture.requests.filter(row => row.path.endsWith('/review'))).toEqual([]);
});

test('the stub frame add, reorder and remove edits save through save-my-ci', async ({page}) => {
  const seen = replies(page);
  await script(page, 'pipeline-edits-save');
  const fixture = withReviewers(makeFixture());
  await openTab(page, {fixture});
  const dialog = page.locator('#confirm-action');
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('#confirmation-details')).toContainText(REPO);
  await expect(dialog.locator('#confirmation-details')).toContainText('Added a reviewer');
  await expect(dialog.locator('#confirmation-details')).toContainText('Reordered reviewers');
  await expect(dialog.locator('#confirmation-details')).toContainText('Removed a slot');
  await page.locator('#confirmation-accept').click();
  await expect.poll(() => seen.some(reply => reply.id === 2 && reply.ok)).toBe(true);
  const writes = fixture.requests.filter(row => row.path === '/api/editor/v1/repos/example/atlas/review');
  expect(writes).toHaveLength(1);
  expect(writes[0].method).toBe('PUT');
  const body = JSON.parse(writes[0].body);
  expect(Object.keys(body).sort()).toEqual(['pipeline', 'revision', 'settings']);
  expect(body.pipeline).toEqual([
    {
      name: 'reviewer-2', label: 'Second', after: null, lens: null, required: true,
      timeoutSeconds: null,
      chain: [{label: 'Primary', model: 'anthropic/claude-sonnet', credential: 'ANTHROPIC_API_KEY'}],
    },
    {
      name: 'reviewer', label: 'Primary', after: null, lens: null, required: true,
      timeoutSeconds: null,
      chain: [{label: 'Primary', model: 'openai/gpt-5', credential: 'OPENAI_API_KEY'}],
    },
  ]);
  expect(body.review_key_updates).toBeUndefined();
});

test('the stub frame preview then try confirms natively and posts once on accept', async ({page}) => {
  const seen = replies(page);
  await script(page, 'preview-try');
  const fixture = withReviewers(makeFixture());
  await openTab(page, {fixture});
  const dialog = page.locator('#confirm-action');
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText(REPO);
  const details = dialog.locator('#confirmation-details');
  await expect(details).toContainText('#7');
  await expect(details).toContainText('Add the reviewer panel');
  await expect(details).toContainText('runs the saved pipeline as an ordinary retry');
  await expect(details).toContainText('unsaved changes are not used');
  await page.locator('#confirmation-accept').click();
  await expect.poll(() => seen.some(reply => reply.ok && reply.payload?.run)).toBe(true);
  expect(seen.find(reply => reply.ok && reply.payload?.run).payload).toEqual({run: '9'.repeat(32)});
  const previews = fixture.requests.filter(row => row.path === '/api/editor/v1/repos/example/atlas/preview');
  expect(previews).toHaveLength(1);
  expect(previews[0].method).toBe('POST');
  expect(JSON.parse(previews[0].body).pull).toBe(7);
  const tries = fixture.requests.filter(row => row.path === '/api/editor/v1/repos/example/atlas/try');
  expect(tries).toHaveLength(1);
  expect(tries[0].method).toBe('POST');
  expect(JSON.parse(tries[0].body)).toEqual({pull: 7});
});

test('cancelling the stub frame try sends nothing and replies cancelled', async ({page}) => {
  const seen = replies(page);
  await script(page, 'preview-try');
  const fixture = withReviewers(makeFixture());
  await openTab(page, {fixture});
  const dialog = page.locator('#confirm-action');
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('#confirmation-details')).toContainText('Add the reviewer panel');
  await page.locator('#confirmation-cancel').click();
  await expect.poll(() => seen.some(reply => reply.ok === false && reply.error.code === 'cancelled')).toBe(true);
  await expect(dialog).toBeHidden();
  expect(fixture.requests.filter(row => row.path === '/api/editor/v1/repos/example/atlas/try')).toEqual([]);
});

test('save-base shows my-ci\'s dry-run diff, then sends the same body with dryRun false', async ({page}) => {
  await script(page, 'save-base');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  const details = page.locator('#confirmation-details');
  await expect(details).toContainText('--- a/.mergecraft/config.yaml');
  await expect(details).toContainText('+  verifier: {role: verifier, model: openai/gpt-5}');
  await page.locator('#confirmation-accept').click();
  await expect.poll(() => fixture.requests.filter(row => row.path.endsWith('/base-pull')).length).toBe(2);
  const calls = fixture.requests.filter(row => row.path.endsWith('/base-pull'));
  const dry = JSON.parse(calls[0].body), real = JSON.parse(calls[1].body);
  expect(dry.dryRun).toBe(true);
  expect(real.dryRun).toBe(false);
  expect(real.baseCommit).toBe(dry.baseCommit);
  expect(real.configText).toBe(dry.configText);
  expect(real.summary).toEqual(dry.summary);
  await expect(page.locator('#notice a.pr-link')).toHaveAttribute('href', /^https:\/\/github\.com\/example\/atlas\/pull\/\d+$/);
});

test('a refused dry run reports the server code and opens no dialog', async ({page}) => {
  const seen = replies(page);
  await script(page, 'save-base');
  const fixture = makeFixture();
  fixture.editor.basePullRefusal = {status: 409, code: 'stale', detail: 'The default branch moved'};
  await openTab(page, {fixture});
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  const refusal = seen.find(reply => reply.id === 2);
  expect(refusal.ok).toBe(false);
  expect(refusal.error.code).toBe('stale');
  expect(refusal.error.message).toBe('The default branch moved');
  await expect(page.locator('#confirm-action')).toBeHidden();
  expect(fixture.requests.filter(row => row.path.endsWith('/base-pull'))).toHaveLength(1);
});

test('a diff key from the frame is refused and never shown or sent', async ({page}) => {
  const seen = replies(page);
  await script(page, 'save-base-diff-key');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  expect(seen.find(reply => reply.id === 2).error.code).toBe('bad-payload');
  await expect(page.locator('#confirm-action')).toBeHidden();
  expect(fixture.requests.filter(row => row.path.endsWith('/base-pull'))).toEqual([]);
  expect(await page.evaluate(() => window.__frameXss)).toBeUndefined();
});

test('a repository named in a payload causes no request for it', async ({page}) => {
  const seen = replies(page);
  await script(page, 'foreign-repo');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  expect(seen.find(reply => reply.id === 2).error.code).toBe('bad-payload');
  expect(fixture.requests.some(row => row.path.includes('example/relay'))).toBe(false);
});

test('a valid message from a second, non-sandboxed frame is ignored', async ({page}) => {
  const seen = replies(page);
  await script(page, 'ready-only');
  const fixture = makeFixture();
  await openDashboard(page, {fixture, query: '?view=mergecraft&repo=' + encodeURIComponent(REPO), setup: async page => {
    await page.route('**/attacker.html', route => route.fulfill({contentType: 'text/html',
      body: '<!doctype html><html><body><script src="/attacker.js"></script></body></html>'}));
    await page.route('**/attacker.js', route => route.fulfill({contentType: 'text/javascript',
      body: "parent.postMessage({friend:1,id:99,type:'save-my-ci',payload:{revision:'x',settings:{},pipeline:[],summary:['attacker']}},'*');"}));
  }});
  await page.evaluate(() => {
    const frame = document.createElement('iframe');
    frame.src = '/attacker.html';
    document.body.append(frame);
  });
  await page.waitForTimeout(500);
  expect(seen.some(reply => reply.id === 99)).toBe(false);
  await expect(page.locator('#confirm-action')).toBeHidden();
  expect(fixture.requests.filter(row => row.path.endsWith('/review'))).toEqual([]);
});

test('set-key stores the typed value, audits the name and never posts it', async ({page}) => {
  const seen = replies(page);
  await script(page, 'set-key');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  const dialog = page.locator('#mergecraft-key-dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('OPENAI_API_KEY');
  await page.locator('#mergecraft-key-value').fill('sk-live-secret');
  await page.locator('#mergecraft-key-save').click();
  await expect.poll(() => seen.some(reply => reply.id === 2 && reply.ok)).toBe(true);
  const secrets = fixture.requests.filter(row => row.path === '/api/repos/example/atlas/secrets');
  expect(secrets).toHaveLength(1);
  expect(JSON.parse(secrets[0].body)).toEqual({name: 'OPENAI_API_KEY', value: 'sk-live-secret', scope: 'review'});
  const audit = fixture.requests.filter(row => row.path === '/api/editor/v1/repos/example/atlas/key-audit');
  expect(audit).toHaveLength(1);
  expect(JSON.parse(audit[0].body)).toEqual({name: 'OPENAI_API_KEY'});
  expect(JSON.stringify(seen)).not.toContain('sk-live-secret');
  expect(seen.find(reply => reply.id === 2).payload).toEqual({stored: true});
});

test('cancelling the key dialog stores nothing and replies stored false', async ({page}) => {
  const seen = replies(page);
  await script(page, 'set-key');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  await expect(page.locator('#mergecraft-key-dialog')).toBeVisible();
  await page.locator('#mergecraft-key-cancel').click();
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  expect(seen.find(reply => reply.id === 2).payload).toEqual({stored: false});
  expect(fixture.requests.filter(row => row.path.endsWith('/secrets') || row.path.endsWith('/key-audit'))).toEqual([]);
});

test('a key named GITHUB_TOKEN is refused before any dialog', async ({page}) => {
  const seen = replies(page);
  await script(page, 'set-key-forbidden');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  expect(seen.find(reply => reply.id === 2).error.code).toBe('bad-payload');
  await expect(page.locator('#mergecraft-key-dialog')).toBeHidden();
  expect(fixture.requests.filter(row => row.path.endsWith('/secrets'))).toEqual([]);
});

test('markup returned as the dry-run diff is shown as text', async ({page}) => {
  await script(page, 'save-base');
  const fixture = makeFixture();
  fixture.editor.diff = '<img src=x onerror="window.__frameXss=1">\n+line\n';
  await openTab(page, {fixture});
  const details = page.locator('#confirmation-details');
  await expect(details).toContainText('<img src=x onerror="window.__frameXss=1">');
  expect(await page.locator('#confirm-action img').count()).toBe(0);
  await page.locator('#confirmation-cancel').click();
  expect(await page.evaluate(() => window.__frameXss)).toBeUndefined();
});

test('a watched repository is read-only, shows the banner and refuses every write', async ({page}) => {
  const seen = replies(page);
  await script(page, 'save-my-ci');
  const fixture = makeFixture();
  await openTab(page, {fixture, repo: WATCH});
  await expect(page.locator('#mergecraft-banner')).toBeVisible();
  await expect(page.locator('#mergecraft-banner')).toContainText('my-ci does not review this repository; nothing can be saved from here');
  await expect.poll(() => seen.some(reply => reply.id === 1)).toBe(true);
  expect(seen.find(reply => reply.id === 1).payload.readOnly).toBe(true);
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  expect(seen.find(reply => reply.id === 2).error.code).toBe('read-only');
  await expect(page.locator('#confirm-action')).toBeHidden();
  expect(fixture.requests.filter(row => row.path.endsWith('/review'))).toEqual([]);
});

for (const [state, text, command] of [
  ['not-running', 'The editor service is not running. Start it on the my-ci host:', 'docker compose --profile mergecraft up -d editor'],
  ['image-too-old', 'The review image is older than the editor. Rebuild it with', 'scripts/build_review.sh'],
  ['contract-mismatch', 'my-ci speaks editor contract', 'Update my-ci, or rebuild the review image, so that they match'],
]) {
  test(`the ${state} panel keeps the list and shows the command`, async ({page}) => {
    await script(page, 'ready-only');
    const fixture = makeFixture();
    fixture.editor.state = {state, detail: '', contract: state === 'contract-mismatch' ? 1 : null};
    await openTab(page, {fixture});
    const panel = page.locator('#mergecraft-panel');
    await expect(panel).toContainText(text);
    await expect(panel.locator('code')).toContainText(command);
    await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(0);
    await expect(page.locator('#mergecraft-list')).toContainText(REPO);
  });
}

test('the editor that never answers is replaced by the no-answer panel', async ({page}) => {
  await script(page, 'never-ready');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  await expect(page.locator('#mergecraft-panel')).toContainText('The editor did not answer', {timeout: 15_000});
  await expect(page.locator('#mergecraft-panel')).toContainText('LOCALCI_URL');
  await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(0);
  await expect(page.locator('#mergecraft-list')).toContainText(REPO);
});

for (const [name, target] of [
  ['Try again', '[data-mergecraft-retry]'],
  ['a click on the selected repository', `[data-mergecraft-repo="${REPO}"]`],
]) {
  test(`${name} loads an editor that did not answer once more`, async ({page}) => {
    const seen = replies(page);
    await page.clock.install();
    await script(page, 'never-ready');
    await openTab(page);
    await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(1);
    await page.clock.fastForward(11_000);
    await expect(page.locator('#mergecraft-panel')).toContainText('The editor did not answer');

    await script(page, 'ready-only');
    if (target.includes('mergecraft-repo')) await openExplorer(page);
    await page.locator(target).click();
    await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(1);
    await expect.poll(() => seen.some(reply => reply.id === 1 && reply.ok)).toBe(true);
    await expect(page.locator('#mergecraft-panel')).not.toContainText('The editor did not answer');
  });
}

test('the dirty guard asks before a nav click and before Back', async ({page}) => {
  const seen = replies(page);
  await script(page, 'dirty');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);

  await navClick(page, 'prs');
  await expect(page.locator('#confirm-action')).toBeVisible();
  await expect(page.locator('#confirmation-title')).toContainText('Leave the editor');
  await page.locator('#confirmation-cancel').click();
  await expect(page.locator('#mergecraft')).toBeVisible();

  await navClick(page, 'prs');
  await page.locator('#confirmation-accept').click();
  await expect(page.locator('#prs')).toBeVisible();

  // Back: return to mergeCraft on the repository, mark it dirty, then go Back and cancel.
  await navClick(page, 'mergecraft');
  await expect(page.locator('#mergecraft')).toBeVisible();
  await page.locator('#mergecraft-list [data-mergecraft-repo="example/atlas"]').click();
  await expect.poll(() => seen.filter(reply => reply.id === 2).length).toBeGreaterThanOrEqual(2);
  const url = page.url();
  const original = await page.locator('#mergecraft-panel iframe').elementHandle();
  await page.goBack();
  await expect(page.locator('#confirm-action')).toBeVisible();
  await page.locator('#confirmation-cancel').click();
  await expect(page.locator('#mergecraft')).toBeVisible();
  await expect(page).toHaveURL(url);
  await expect(page.locator('#mergecraft-panel iframe')).toBeFocused();
  expect(await original.evaluate(node => node.isConnected)).toBe(true);
  await page.goBack();
  await page.locator('#confirmation-accept').click();
  await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(0);
});

test('switching repositories while dirty asks before dropping the frame', async ({page}) => {
  const seen = replies(page);
  await script(page, 'dirty');
  const fixture = withReviewers(makeFixture());
  await openTab(page, {fixture});
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  const beforeUnload = () => page.evaluate(() => {
    const event = new Event('beforeunload', {cancelable: true});
    window.dispatchEvent(event);
    return event.defaultPrevented;
  });
  expect(await beforeUnload()).toBe(true);

  await openExplorer(page);
  const relay = page.locator('#mergecraft-list [data-mergecraft-repo="example/relay"]');
  await relay.click();
  await expect(page.locator('#confirm-action')).toBeVisible();
  await expect(page.locator('#confirmation-title')).toContainText('Leave the editor');
  await page.locator('#confirmation-cancel').click();
  await expect(page.locator('#mergecraft-list [data-mergecraft-repo="example/atlas"]')).toHaveAttribute('aria-pressed', 'true');
  expect(await beforeUnload()).toBe(true);

  await relay.click();
  await page.locator('#confirmation-accept').click();
  await expect(page).toHaveURL(/repo=example%2Frelay/);
  await expect(page.locator('#mergecraft-list [data-mergecraft-repo="example/relay"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#mergecraft-banner')).toBeVisible();
  expect(await beforeUnload()).toBe(false);
});

test('an Edit in mergeCraft link also asks before dropping a dirty frame', async ({page}) => {
  const seen = replies(page);
  await script(page, 'dirty-open-relay-run');
  const fixture = makeFixture();
  const relayRun = {...fixture.runs[0], id: '9'.repeat(32), repo: 'example/relay', pr: 7, title: 'Relay run'};
  fixture.runs.push(relayRun);
  fixture.state.runs.push(relayRun);
  fixture.state.latest_runs.push(relayRun);
  await openTab(page, {fixture});
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  await expect(page.locator('#run-detail')).toBeVisible();
  const link = page.locator('#run-mergecraft-link a');
  await expect(link).toBeVisible();

  await link.click();
  await expect(page.locator('#confirm-action')).toBeVisible();
  await expect(page.locator('#confirmation-title')).toContainText('Leave the editor');
  await page.locator('#confirmation-cancel').click();
  await expect(page.locator('#mergecraft-list [data-mergecraft-repo="example/atlas"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(1);

  await link.click();
  await page.locator('#confirmation-accept').click();
  await expect(page).toHaveURL(/repo=example%2Frelay/);
  await expect(page.locator('#mergecraft-list [data-mergecraft-repo="example/relay"]')).toHaveAttribute('aria-pressed', 'true');
});

test('a ready frame stays mounted past the no-answer timeout', async ({page}) => {
  const seen = replies(page);
  await page.clock.install();
  await script(page, 'ready-only');
  const fixture = makeFixture();
  await openTab(page, {fixture});
  await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(1);
  await expect.poll(() => seen.some(reply => reply.id === 1 && reply.ok)).toBe(true);
  await page.clock.fastForward(11_000);
  await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(1);
  await expect(page.locator('#mergecraft-panel')).not.toContainText('The editor did not answer');
});

test('the Configure summary and its Edit in mergeCraft link open the tab', async ({page}) => {
  await script(page, 'ready-only');
  const fixture = withReviewers(makeFixture());
  await openDashboard(page, {fixture, query: '?view=repositories'});
  await page.locator('[data-repo="example/atlas"]').click();
  await expect(page.locator('#settings')).toBeVisible();
  await expect(page.locator('#repo-mergecraft-summary')).toContainText('my-ci pipeline · 2 reviewers');
  await page.locator('#repo-mergecraft-edit').click();
  await expect(page.locator('#mergecraft')).toBeVisible();
  await expect(page).toHaveURL(/view=mergecraft.*repo=example%2Fatlas/);
});

test('the pull request row links to the same repository in the tab', async ({page}) => {
  await script(page, 'ready-only');
  const fixture = makeFixture();
  await openDashboard(page, {fixture, query: '?view=prs'});
  const link = page.locator('#pr-list a[data-mergecraft-repo="example/atlas"]').first();
  await expect(link).toBeVisible();
  await link.click();
  await expect(page.locator('#mergecraft')).toBeVisible();
  await expect(page).toHaveURL(/view=mergecraft.*repo=example%2Fatlas/);
});

test('the run detail links to the same repository in the tab', async ({page}) => {
  await script(page, 'ready-only');
  const fixture = makeFixture();
  const run = fixture.runs[0];
  await openDashboard(page, {fixture, query: '?view=prs&run=' + run.id});
  await expect(page.locator('#run-detail')).toBeVisible();
  const link = page.locator('#run-mergecraft-link a');
  await expect(link).toBeVisible();
  await link.click();
  await expect(page.locator('#mergecraft')).toBeVisible();
  await expect(page).toHaveURL(/view=mergecraft.*repo=example%2Fatlas/);
});

test('with the add-on off the tab is absent and its address shows Overview', async ({page}) => {
  const fixture = makeFixture();
  fixture.state.integrations.mergecraft = false;
  await openDashboard(page, {fixture, query: '?view=mergecraft&repo=' + encodeURIComponent(REPO)});
  await expect(page.locator('#heading')).toHaveText('Build activity');
  await expect(page.locator('#mergecraft')).toBeHidden();
  await expect(page.locator('#primary-nav a[data-view="mergecraft"]')).toBeHidden();
  expect(fixture.requests.some(row => row.path.startsWith('/api/editor/'))).toBe(false);
  expect(fixture.requests.some(row => row.path.startsWith('/mergecraft/'))).toBe(false);
});

test('search, shortcuts and keyboard selection preserve a dirty editor until confirmed', async ({page}) => {
  const seen = replies(page);
  await script(page, 'dirty');
  const fixture = await openTab(page);
  await expect.poll(() => seen.some(reply => reply.id === 2)).toBe(true);
  const original = page.url();
  const requests = editorRequests(fixture).length;
  const frame = await page.locator('#mergecraft-panel iframe').elementHandle();
  await page.keyboard.press('Control+k');
  const search = page.locator('#mergecraft-search');
  await expect(search).toBeFocused();
  await search.fill('no-such-owner');
  await expect(page.locator('#mergecraft-list')).toContainText('No matching');
  await page.locator('#mergecraft-clear').click();
  await page.locator('[data-pin="example/relay"]').click();
  await expect(page.locator('[data-shortcut="example/relay"]')).toHaveCount(1);
  await search.fill('EXAMPLE/REL');
  await expect(page.locator('#mergecraft-current')).toHaveText(REPO);
  expect(editorRequests(fixture)).toHaveLength(requests);
  await search.press('ArrowDown');
  const destination = page.locator('#mergecraft-list [data-mergecraft-repo="example/relay"]');
  await expect(destination).toBeFocused();
  await destination.press('Enter');
  await page.locator('#confirmation-cancel').click();
  await expect(destination).toBeFocused();
  await expect(page).toHaveURL(original);
  expect(await frame.evaluate(node => node.isConnected)).toBe(true);
  await destination.press('Escape');
  await expect(page.locator('#mergecraft-toggle')).toBeFocused();
});

test('resizing and cancelling reload keep the same draft, a lost session cannot restore it', async ({page}) => {
  const seen = replies(page);
  await script(page, 'dirty-loaded');
  await openTab(page);
  await expect.poll(() => seen.some(reply => reply.id === 3)).toBe(true);
  await expect(page.locator('#mergecraft-revision')).toContainText('Settings a4ff1559');
  await expect(page.locator('#mergecraft-revision')).toContainText('Base main · cccccccc');
  await expect(page.locator('#mergecraft-connection')).toContainText('Unsaved');
  const frame = await page.locator('#mergecraft-panel iframe').elementHandle();
  for (const width of [1280, 768, 320, 1280]) {
    await page.setViewportSize({width, height: 720});
    await page.locator('#mergecraft-toggle').click();
    expect(await frame.evaluate(node => node.isConnected)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  }
  await page.locator('#mergecraft-reload').click();
  await page.locator('#confirmation-cancel').click();
  expect(await frame.evaluate(node => node.isConnected)).toBe(true);
  await frame.evaluate(node => node.remove());
  await expect(page.locator('#mergecraft-panel')).toContainText('cannot be recovered');
  await expect(page.locator('#mergecraft-revision')).toBeEmpty();
  await expect(page.locator('#mergecraft-reload')).toBeHidden();
  await page.locator('[data-mergecraft-retry]').click();
  await expect.poll(() => seen.filter(reply => reply.id === 3).length).toBe(2);
  await expect(page.locator('#mergecraft-panel iframe')).toHaveCount(1);
});

test('a service outage preserves the dirty frame and offers explicit reload', async ({page}) => {
  const seen = replies(page);
  await script(page, 'dirty-save');
  const fixture = await openTab(page);
  await expect(page.locator('#confirmation-accept')).toBeVisible();
  const frame = await page.locator('#mergecraft-panel iframe').elementHandle();
  fixture.editor.state = {state: 'not-running', detail: '', contract: null};
  await page.locator('#confirmation-accept').click();
  await expect(page.locator('#mergecraft-return')).toBeVisible();
  await page.locator('#mergecraft-return').click();
  expect(await frame.evaluate(node => document.activeElement === node)).toBe(true);
  await page.locator('#mergecraft-reload').click();
  await page.locator('#confirmation-accept').click();
  await expect(page.locator('#mergecraft-panel')).toContainText('not running');
  expect(await frame.evaluate(node => node.isConnected)).toBe(false);
  expect(seen.filter(reply => reply.id === 3)).toHaveLength(1);
});

test('review hash history preserves the repository document, selection and undo', async ({page}) => {
  const seen = replies(page);
  await script(page, 'history');
  const fixture = await openTab(page);
  const url = page.url();
  const frame = page.locator('#mergecraft-panel iframe');
  const editor = frame.contentFrame();
  const original = await frame.elementHandle();
  const review = editor.getByRole('button', {name: 'Review and save'});
  const back = editor.getByRole('button', {name: 'Back to editor'});
  const order = editor.locator('output');
  await editor.getByText('Move backup up').click();
  await expect(page.locator('#mergecraft-connection')).toContainText('Unsaved');
  const identity = await order.evaluate(() => (window.sessionId = crypto.randomUUID()));
  await review.click();
  await expect(back).toBeVisible();
  for (let cycle = 0; cycle < 2; cycle++) {
    await page.evaluate(() => history.back());
    await expect(review).toBeVisible();
    await expect(order).toHaveText('backup, primary / selected backup');
    await expect(page).toHaveURL(url);
    await page.evaluate(() => history.forward());
    await expect(back).toBeVisible();
    await expect(page).toHaveURL(url);
  }
  await back.click();
  await expect(review).toBeFocused();
  await expect(order).toHaveText('backup, primary / selected backup');
  expect(await order.evaluate(() => window.sessionId)).toBe(identity);
  await editor.getByText('Undo').click();
  await expect(order).toContainText('primary, backup');
  await expect(page.locator('#mergecraft-connection')).toHaveText('Connected');
  expect(await original.evaluate(node => node.isConnected)).toBe(true);
  await expect(frame).toHaveCount(1);
  await expect(page.locator('#mergecraft-panel')).not.toContainText('session ended');
  await expect(page.locator('[data-mergecraft-retry]')).toHaveCount(0);
  expect(seen.filter(reply => reply.id === 1)).toHaveLength(1);
  expect(editorRequests(fixture).filter(row => row.method !== 'GET')).toEqual([]);
});

for (const dirty of [false, true]) {
  test(`a real iframe reload ends a ${dirty ? 'dirty' : 'clean'} session and retries once`, async ({page}) => {
    const seen = replies(page);
    await script(page, dirty ? 'dirty' : 'ready-only');
    const fixture = await openTab(page);
    const panel = page.locator('#mergecraft-panel');
    const connection = page.locator('#mergecraft-connection');
    await expect(connection).toHaveText(dirty ? 'Connected · Unsaved changes' : 'Connected');
    await panel.locator('iframe').contentFrame().locator('body').evaluate(() => location.reload());
    await expect(panel).toContainText('session ended');
    expect((await panel.textContent()).includes('cannot be recovered')).toBe(dirty);
    await expect(panel.locator('iframe')).toHaveCount(0);
    const retry = panel.locator('[data-mergecraft-retry]');
    await expect(retry).toHaveCount(1);
    await retry.click();
    await expect(connection).toContainText('Connected');
    await expect.poll(() => seen.filter(reply => reply.id === 1).length).toBe(2);
    await expect(panel.locator('iframe')).toHaveCount(1);
    expect(editorRequests(fixture).filter(row => row.method !== 'GET')).toEqual([]);
  });
}

test('same repository history does not ask to discard the draft', async ({page}) => {
  await script(page, 'dirty');
  await openTab(page);
  await expect(page.locator('#mergecraft-connection')).toContainText('Unsaved');
  const url = page.url();
  await page.evaluate(() => history.pushState({}, '', '?view=mergecraft&repo=example/atlas'));
  await page.goBack();
  await expect(page).toHaveURL(url);
  await expect(page.locator('#confirm-action')).toBeHidden();
  await expect(page.locator('#mergecraft-connection')).toContainText('Unsaved');
});

test('cancelled Forward restores the exact entry and focus and allows another Forward', async ({page}) => {
  await script(page, 'history');
  await openTab(page, {query: '?repo=example%2Fatlas&view=mergecraft'});
  const url = page.url();
  const frame = page.locator('#mergecraft-panel iframe');
  const child = frame.contentFrame();
  await expect(child.getByText('Move backup up')).toBeVisible();
  await navClick(page, 'prs');
  await expect(page.locator('#prs')).toBeVisible();
  await page.goBack();
  await child.getByText('Move backup up').click();
  await expect(page.locator('#mergecraft-connection')).toContainText('Unsaved');
  await page.goForward();
  await page.locator('#confirmation-cancel').click();
  await expect(page).toHaveURL(url);
  await expect(frame).toBeFocused();
  await expect(child.locator('output')).toContainText('backup, primary');
  await page.goForward();
  await page.locator('#confirmation-accept').click();
  await expect(page.locator('#prs')).toBeVisible();
  await expect(frame).toHaveCount(0);
});

test('a replacement handshake cannot reuse the dirty session before iframe load', async ({page}) => {
  const seen = replies(page);
  await script(page, 'dirty');
  await openTab(page);
  await expect(page.locator('#mergecraft-connection')).toContainText('Unsaved');
  // Delay load so a new document can send ready through the same WindowProxy first.
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  await page.route('**/hosted.js', async route => {
    await blocked;
    await route.fallback();
  });
  await page.addInitScript(() => {
    if (window !== parent) parent.postMessage({friend: 1, id: 42, type: 'ready', payload: {contract: 2}}, '*');
  });
  try {
    await page.frameLocator('#mergecraft-panel iframe').locator('body').evaluate(() => location.reload());
    await expect(page.locator('#mergecraft-panel')).toContainText('cannot be recovered');
    expect(seen.some(reply => reply.id === 42)).toBe(false);
  } finally {
    release();
  }
});

// Captured in one M2 session per case. The stub supplies the initial ready.
const m2 = require('../fixtures/editor-contract/mergecraft/dirty.json');
const editorFrame = '#mergecraft-panel iframe';

function askEditorHost(page, message) {
  return page.frameLocator(editorFrame).locator('body').evaluate((_, request) => new Promise(resolve => {
    function receive(event) {
      if (event.source !== parent || event.data?.friend !== 1 || event.data.id !== request.id) return;
      removeEventListener('message', receive);
      resolve(event.data);
    }
    addEventListener('message', receive);
    parent.postMessage(request, '*');
  }), message);
}

async function expectGuard(page, dirty) {
  await expect(page.locator('#mergecraft-connection')).toHaveText(dirty ? 'Connected · Unsaved changes' : 'Connected');
  const prevented = await page.evaluate(() => {
    const event = new Event('beforeunload', {cancelable: true});
    let calls = 0;
    event.preventDefault = () => { calls++; Event.prototype.preventDefault.call(event); };
    window.dispatchEvent(event);
    return {calls, blocked: event.defaultPrevented};
  });
  expect(prevented).toEqual({calls: dirty ? 1 : 0, blocked: dirty});
}

async function replayDirty(page, message) {
  expect(await askEditorHost(page, message)).toEqual({friend: 1, id: message.id, ok: true, payload: message.payload});
  await expectGuard(page, message.payload.dirty);
}

async function attemptExit(page, action) {
  if (action === 'Back') return page.goBack();
  if (action === 'Forward') return page.goForward();
  if (action === 'Reload') return page.locator('#mergecraft-reload').click();
  await openExplorer(page);
  await page.locator(`#mergecraft-list [data-mergecraft-repo="${WATCH}"]`).click();
}

for (const action of ['Back', 'Forward', 'Reload', 'Switch repository']) {
  for (const [step, end] of [['initial', 0], ['reset', 2], ['redo', 4]]) {
    test(`M2 ${action} respects the draft through the ${step} state`, async ({page}) => {
      const fixture = await openTab(page, {query: action === 'Back' ? '?view=mergecraft' : undefined});
      if (action === 'Back') {
        await openExplorer(page);
        await page.locator(`#mergecraft-list [data-mergecraft-repo="${REPO}"]`).click();
      }
      if (action === 'Forward') {
        await expectGuard(page, false);
        await navClick(page, 'prs');
        await expect(page.locator('#prs')).toBeVisible();
        await page.goBack();
      }
      await expectGuard(page, false);
      const original = await page.locator(editorFrame).elementHandle();
      const url = page.url();
      await page.evaluate(() => {
        window.leavePrompts = 0;
        document.querySelector('#confirm-action').addEventListener('beforetoggle', event => {
          if (event.newState === 'open') window.leavePrompts++;
        });
      });
      let prompts = 0;
      for (const message of m2.analyzer.slice(1, end + 1)) {
        await replayDirty(page, message);
        if (!message.payload.dirty) continue;
        await attemptExit(page, action);
        await expect(page.locator('#confirmation-title')).toContainText('Leave the editor');
        await page.locator('#confirmation-cancel').click();
        await expect(page).toHaveURL(url);
        await expectGuard(page, true);
        expect(await original.evaluate(node => node.isConnected)).toBe(true);
        expect(await page.evaluate(() => window.leavePrompts)).toBe(++prompts);
      }
      await attemptExit(page, action);
      await expect.poll(() => original.evaluate(node => node.isConnected)).toBe(false);
      expect(await page.evaluate(() => window.leavePrompts)).toBe(prompts);
      await expect(page.locator('#confirm-action')).toBeHidden();
      expect(editorRequests(fixture).filter(row => row.method !== 'GET')).toEqual([]);
    });
  }
}

function request(page, id, type, payload) {
  return askEditorHost(page, {friend: 1, id, type, payload});
}

async function cancelDirtyExit(page) {
  const url = page.url();
  await navClick(page, 'prs');
  await expect(page.locator('#confirmation-title')).toContainText('Leave the editor');
  await page.locator('#confirmation-cancel').click();
  await expect(page.locator('#confirm-action')).toBeHidden();
  await expect(page).toHaveURL(url);
  await expectGuard(page, true);
}

async function finishDraft(page, message) {
  await replayDirty(page, message);
  await navClick(page, 'prs');
  await expect(page.locator('#prs')).toBeVisible();
  await expect(page.locator('#confirm-action')).toBeHidden();
}

for (const destination of ['save-my-ci', 'save-base']) {
  test(`M2 ${destination} and refresh leave the other destination guarded until reset`, async ({page}) => {
    const fixture = await openTab(page);
    await expectGuard(page, false);
    const {revision, settings, pipeline, base, baseText} = fixture.editor.repo;
    const mixed = {settings: {...settings, timeoutSeconds: 900}, pipeline,
      baseText: baseText.replace('role: verifier', 'role: verifier, required: true')};
    await replayDirty(page, m2.analyzer[1]);
    expect((await request(page, 9, 'effective', mixed)).ok).toBe(true);
    const savingSettings = destination === 'save-my-ci';
    const payload = savingSettings
      ? {revision, settings: mixed.settings, pipeline, summary: ['Change timeout']}
      : {baseCommit: base.commit, configText: mixed.baseText, summary: ['Require verifier']};
    const save = request(page, 10, destination, payload);
    await page.locator('#confirmation-accept').click();
    expect((await save).ok).toBe(true);
    await expectGuard(page, true);
    expect((await request(page, 11, 'load', {})).ok).toBe(true);
    await cancelDirtyExit(page);
    const writes = editorRequests(fixture).filter(row => /\/(review|base-pull)$/.test(row.path));
    expect(writes.map(row => row.path.split('/').pop())).toEqual(
      savingSettings ? ['review'] : ['base-pull', 'base-pull']);
    await finishDraft(page, m2.analyzer[2]);
  });
}

test('M2 pending validation, rejected 3060 and a late success keep the guard until correction', async ({page}) => {
  await openTab(page);
  await expectGuard(page, false);
  const [, edited, valid, invalid, correction, clean] = m2.timeout;
  let release;
  const delayed = new Promise(resolve => { release = resolve; });
  await page.route('**/compute/stage-parse', async route => {
    const settings = JSON.parse(route.request().postDataJSON().text);
    if (settings.timeoutSeconds === 3000) await delayed;
    if (settings.timeoutSeconds === 3060) {
      return route.fulfill({status: 422, json: {code: 'settings', detail: 'timeoutSeconds: Maximum 3000'}});
    }
    await route.fulfill({json: {value: settings}});
  });
  await replayDirty(page, edited);
  const started = page.waitForRequest('**/compute/stage-parse');
  const pending = askEditorHost(page, valid);
  await started;
  await cancelDirtyExit(page);
  const refusal = await askEditorHost(page, invalid);
  expect(refusal.error.code).toBe('settings');
  await expectGuard(page, true);
  release();
  expect((await pending).ok).toBe(true);
  await cancelDirtyExit(page);
  expect((await askEditorHost(page, correction)).ok).toBe(true);
  await expectGuard(page, true);
  await finishDraft(page, clean);
});

test('M2 cancelling Set key, an empty diff and an external conflict never clear the draft', async ({page}) => {
  const fixture = await openTab(page);
  await expectGuard(page, false);
  await replayDirty(page, m2.analyzer[1]);
  const key = request(page, 9, 'set-key', {name: 'OPENAI_API_KEY'});
  await page.locator('#mergecraft-key-cancel').click();
  expect((await key).payload).toEqual({stored: false});
  await cancelDirtyExit(page);
  fixture.editor.diff = '';
  const payload = {baseCommit: fixture.editor.repo.base.commit, configText: 'agents: {}', summary: []};
  const save = request(page, 10, 'save-base', payload);
  await page.locator('#confirmation-cancel').click();
  expect((await save).error.code).toBe('cancelled');
  await expectGuard(page, true);
  fixture.editor.basePullRefusal = {status: 409, code: 'stale', detail: 'The default branch moved'};
  expect((await request(page, 11, 'save-base', payload)).error.code).toBe('stale');
  await cancelDirtyExit(page);
  expect(fixture.requests.filter(row => row.method !== 'GET').map(row =>
    [row.path.split('/').pop(), JSON.parse(row.body).dryRun])).toEqual([['base-pull', true], ['base-pull', true]]);
  await finishDraft(page, m2.analyzer[2]);
});

const workspace = require('../fixtures/editor-contract/mergecraft/workspace.json');

test('workspace shortcuts focus repository search from the graph and input without losing a dirty reviewer', async ({page}) => {
  await script(page, 'workspace');
  const fixture = makeFixture();
  for (let i = 0; i < 110; i++) {
    fixture.editor.repos.push({...fixture.editor.repos[0], repo: 'team-' + i + '/atlas', review: i < 2});
  }
  await openTab(page, {fixture});
  const url = page.url();
  const child = page.frameLocator(editorFrame);
  const reviewer = child.getByLabel('Reviewer');
  await reviewer.fill('Backup');
  await expectGuard(page, true);
  const search = page.locator('#mergecraft-search');
  for (const control of [child.getByText('Graph'), reviewer]) {
    for (const key of ['Control+k', 'Meta+k']) {
      await control.press(key);
      await expect(search).toBeFocused();
      await search.press('Escape');
      await expect(page.locator(editorFrame)).toBeFocused();
    }
  }
  await reviewer.press('Control+Shift+k');
  await reviewer.press('Meta+Alt+k');
  await expect(search).not.toBeFocused();
  await reviewer.press('Control+k');
  await expect(search).toBeFocused();
  await search.fill('team-1/');
  await expect(page.locator('#mergecraft-count')).toHaveText('1 of 113 repositories');
  await search.press('ArrowDown');
  const other = page.locator('[data-mergecraft-repo="team-1/atlas"]');
  await expect(other).toBeFocused();
  await other.press('Enter');
  await page.locator('#confirmation-cancel').click();
  await expect(other).toBeFocused();
  await expect(page).toHaveURL(url);
  await page.locator('#mergecraft-clear').click();
  await expect(page.locator(`#mergecraft-list [data-mergecraft-repo="${REPO}"]`)).toHaveAttribute('aria-pressed', 'true');
  await search.press('Escape');
  await expect(page.locator(editorFrame)).toBeFocused();
  await expect(reviewer).toHaveValue('Backup');
  await expectGuard(page, true);
  expect(editorRequests(fixture).filter(row => row.method !== 'GET')).toEqual([]);
});

test('workspace dashboard shortcuts ignore IME, conflicting modifiers and cancelled events', async ({page}) => {
  await openTab(page);
  const toggle = page.locator('#mergecraft-toggle');
  const search = page.locator('#mergecraft-search');
  for (const key of ['Control+k', 'Meta+k']) {
    await toggle.press(key);
    await expect(search).toBeFocused();
    await search.press('Escape');
    await expect(toggle).toBeFocused();
  }
  for (const flags of [{isComposing: true}, {shiftKey: true}, {altKey: true}, {metaKey: true}, {repeat: true}, {cancel: true}]) {
    await toggle.evaluate((button, init) => {
      const event = new KeyboardEvent('keydown', {bubbles: true, cancelable: true, key: 'k', ctrlKey: true, ...init});
      if (init.cancel) event.preventDefault();
      button.dispatchEvent(event);
    }, flags);
    await expect(search).toBeHidden();
  }
});

test('workspace handles the M3 recording, rejects extra data and ignores a retired frame', async ({page}) => {
  await openTab(page);
  await expectGuard(page, false);
  const [search, expand, restore] = workspace.requests;
  const frame = page.locator(editorFrame);
  const nav = page.locator('#mergecraft-nav');
  const wasOpen = await nav.isVisible();
  for (const message of [expand, restore]) {
    expect(await askEditorHost(page, message)).toEqual({...workspace.success, id: message.id});
    await expect(nav).toBeVisible({visible: message === restore && wasOpen});
  }
  expect(await askEditorHost(page, search)).toEqual(workspace.success);
  await expect(page.locator('#mergecraft-search')).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(frame).toBeFocused();
  expect((await request(page, 5, 'workspace', {action: 'search', text: 'test'})).error.code).toBe('bad-payload');
  await expect(nav).toBeHidden();
  const retired = await frame.evaluateHandle(node => node.contentWindow);
  await page.locator('#mergecraft-reload').click();
  await expect.poll(() => frame.evaluate((node, old) => node.contentWindow !== old, retired)).toBe(true);
  await expectGuard(page, false);
  await page.evaluate(([source, data]) => window.dispatchEvent(new MessageEvent('message', {source, origin: 'null', data})),
    [retired, search]);
  await expect(nav).toBeHidden();
});

test('workspace focus mode fits rotation, narrow screens and long warnings without replacing the editor', async ({page}) => {
  const seen = replies(page);
  await script(page, 'workspace');
  const fixture = makeFixture();
  fixture.editor.repos[0].blockers = ['missing-credential: ' + 'LONG_'.repeat(20) + 'API_KEY'];
  await page.emulateMedia({reducedMotion: 'reduce'});
  await openTab(page, {fixture});
  const frame = page.locator(editorFrame);
  const reviewer = frame.contentFrame().getByLabel('Reviewer');
  await reviewer.fill('Backup');
  await expectGuard(page, true);
  const original = await frame.elementHandle();
  const focus = page.locator('#mergecraft-focus');
  const nav = page.locator('#mergecraft-nav');
  const toggle = page.locator('#mergecraft-toggle');
  await openExplorer(page);
  await page.locator(`[data-pin="${REPO}"]`).click();
  await page.locator('#mergecraft-filter').selectOption('0');
  await expect(page.locator('#mergecraft-count')).toHaveText('1 of 3 repositories');
  await expect(focus).toBeVisible();
  await focus.click();
  await expect(focus).toHaveText('Exit focus');
  await expect(nav).toBeHidden();
  await expect(page.locator('.app-bar')).toBeHidden();
  for (const [width, height] of [[320,740], [740,320], [768,960], [1280,720], [640,360]]) {
    await page.setViewportSize({width, height});
    await expect(focus).toBeInViewport({ratio: 1});
    await expect(toggle).toBeInViewport({ratio: 1});
    await expect(frame).toBeInViewport({ratio: 1});
    expect((await frame.boundingBox()).height).toBeGreaterThan(height * 0.6);
    await toggle.click();
    await expect(page.locator('#mergecraft-search')).toBeFocused();
    expect(await nav.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
    await toggle.click();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  }
  await focus.click();
  await expect(frame).toBeFocused();
  await expect(nav).toBeVisible();
  await expect(page.locator('#mergecraft-list h3')).toHaveText(['Pinned', 'Recent', 'Review on']);
  await expect(page.locator('#mergecraft-filter')).toHaveValue('0');
  await toggle.click();
  await focus.click();
  await focus.click();
  await expect(nav).toBeHidden();
  await expect(reviewer).toHaveValue('Backup');
  expect(await original.evaluate(node => node.isConnected)).toBe(true);
  await expectGuard(page, true);
  expect(seen.filter(reply => reply.id === 1)).toHaveLength(1);
});

test('workspace shows separate revisions and contextual help on hover, keyboard and touch', async ({page}, testInfo) => {
  await script(page, 'dirty-loaded');
  await openTab(page);
  const revision = page.locator('#mergecraft-revision');
  await expect(revision).toContainText('Settings a4ff1559');
  await expect(revision).toContainText('Base main · cccccccc');
  await openExplorer(page);
  const tip = page.locator('#context-help-tip');
  const pin = page.locator(`[data-pin="${REPO}"]`);
  if (testInfo.project.use.hasTouch) {
    await page.locator('.app-bar [data-help-toggle]').tap();
    await pin.tap();
    await expect(pin).toHaveAttribute('aria-pressed', 'false');
  } else {
    await pin.hover();
  }
  await expect(tip).toContainText('this page');
  await page.keyboard.press('Escape');
  await page.locator('#mergecraft-search').press('Tab');
  await expect(tip).toContainText('mode');
  await page.locator('#mergecraft-clear').press('Tab');
  await page.locator(`#mergecraft-list [data-mergecraft-repo="${REPO}"]`).focus();
  await expect(tip).toContainText('missing-credential');
});

test('workspace focus mode exits on frame loss and stays available with a legacy editor', async ({page}) => {
  await script(page, 'dirty-loaded');
  await openTab(page);
  await expectGuard(page, true);
  const expand = page.getByRole('button', {name: 'Expand editor'});
  await expect(expand).toBeVisible();
  await expand.click();
  await expect(page.locator('.app-bar')).toBeHidden();
  await page.locator(editorFrame).evaluate(node => node.remove());
  await expect(page.locator('.app-bar')).toBeVisible();
  await expect(page.locator('#mergecraft-focus')).toBeHidden();
  await expect(page.locator('[data-mergecraft-retry]')).toBeVisible();
});

test('workspace keeps the footer below the open drawer and editor on short screens', async ({page}) => {
  await page.setViewportSize({width: 740, height: 320});
  await script(page, 'dirty-loaded');
  await openTab(page);
  await expectGuard(page, true);
  await openExplorer(page);
  const frame = await page.locator(editorFrame).boundingBox();
  const footer = await page.locator('.app-main > footer').boundingBox();
  expect(footer.y).toBeGreaterThanOrEqual(frame.y + frame.height);
});

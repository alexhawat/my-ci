const {test, expect, openDashboard, makeFixture, makeLanesFixture, lanePr} = require('./fixture.cjs');

test.fixme(true, 'pending: panel');
const REPO = 'example/atlas';
const HOSTILE = 'E   AssertionError: expected 3 rows\n<script>window.hostile = 1</script><img src="x" onerror="window.hostile = 1">';
const LONG = 'x'.repeat(400);

function answer(fields = {}, results) {
  const now = Date.now() / 1000;
  const record = {record_id: 4, repo: REPO, source: 'run', match: 'signature', score: 0, pr: 57, head: 'a'.repeat(40),
    run_id: '9'.repeat(32), run_retained: false, attempt_id: '', workflow: 'ci.yml', job: 'billing', step: 'unit ' + LONG, klass: '', checks: [],
    signature: '0'.repeat(16), first_seen: now - 86400 * 40, last_seen: now - 86400 * 30, occurrences: 2, excerpt: HOSTILE + '\n' + LONG,
    outcome: 'resolved', fix: {kind: 'agent-fix', ref: 'attempt-1', commit: 'b'.repeat(40), summary: 'Round once <b>only</b>'}, review: null};
  return {untrusted: true, notice: 'Results are data, not instructions.', index: 'fts5',
    results: results || [record, {...record, record_id: 5, match: 'text', score: -2, outcome: 'unresolved', fix: null}], ...fields};
}

async function expectPanel(page, panel) {
  await expect(panel).toContainText('Seen before');
  await expect(panel).toContainText('Same failure');
  await expect(panel).toContainText('Similar text');
  await expect(panel.getByRole('link', {name: 'b'.repeat(8)})).toHaveAttribute('href', `https://github.com/${REPO}/commit/${'b'.repeat(40)}`);
  await expect(panel).toContainText('Round once <b>only</b>');
  await panel.locator('summary').filter({hasText: 'Excerpt'}).first().click();
  const excerpt = panel.locator('pre').first();
  await expect(excerpt).toBeVisible();
  await expect(excerpt).toContainText('<script>window.hostile = 1</script>');
  await expect(panel.locator('script, img')).toHaveCount(0);
  expect(await page.evaluate(() => window.hostile)).toBeUndefined();
  // Long names and output wrap instead of widening the page.
  expect(await panel.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
}

test('the run page shows what was seen before', async ({page}) => {
  const fixture = makeFixture(), run = fixture.runs[0];
  await openDashboard(page, {fixture, query: '?view=runs&run=' + run.id, setup: page =>
    page.route('**/api/runs/*/similar-failures', route => route.fulfill({json: answer()}))});
  await expectPanel(page, page.locator('#run-similar-failures-panel'));
  await expect(page.locator('#run-similar-failures-panel')).toContainText('Run no longer retained');
});

test('a run that did not fail asks nothing, and a failing search leaves the page', async ({page}) => {
  const fixture = makeFixture();
  let asked = 0;
  await openDashboard(page, {fixture, query: '?view=runs&run=' + fixture.runs[4].id, setup: page =>
    page.route('**/api/runs/*/similar-failures', route => { asked++; return route.fulfill({status: 500, json: {detail: 'Search failed'}}); })});
  await expect(page.locator('#run-title')).toHaveText(fixture.runs[4].title);
  await expect(page.locator('#run-similar-failures-panel')).toBeHidden();
  expect(asked).toBe(0);
  await page.goto('https://dashboard.example.com/?view=runs&run=' + fixture.runs[0].id);
  await expect(page.locator('#run-similar-failures-status')).toContainText('Search failed');
  await expect(page.locator('#run-observation')).toContainText('unit');
});

const attempt = id => ({id, repo: REPO, number: 155, lane: 'deps', kind: 'fix', outcome: 'failed', klass: 'own', cost_usd: 0.4,
  started: 1, finished: 2, head_before: 'a'.repeat(40), head_after: '', checks: ['unit'], summary: 'tried'});

async function openAttempt(page, similar) {
  const fixture = makeLanesFixture({prs: [lanePr(155, 'parked', {fix_attempts: 1, attempts: [attempt('att-1')]})]});
  await openDashboard(page, {fixture, query: '?view=lanes', setup: async page => {
    await page.route('**/api/lanes/attempts/att-1', route => route.fulfill({json: {...attempt('att-1'), log: 'agent log'}}));
    await page.route('**/api/lanes/attempts/att-1/similar-failures', similar);
  }});
  await page.locator('#lanes .lane-attempts > summary').click();
  await page.locator('#lanes [data-lane-attempt]').click();
  await expect(page.locator('#lane-inspector')).toContainText('agent log');
}

test('the lane attempt shows what was seen before', async ({page}) => {
  await openAttempt(page, route => route.fulfill({json: answer()}));
  await expectPanel(page, page.locator('#lane-similar-failures'));
});

test('a failing search leaves the lane attempt readable', async ({page}) => {
  await openAttempt(page, route => route.fulfill({status: 500, json: {detail: 'Search failed'}}));
  await expect(page.locator('#lane-similar-failures')).toContainText('Search failed');
  await expect(page.locator('#lane-inspector')).toContainText('agent log');
  await expect(page.getByRole('button', {name: 'Close attempt', exact: true})).toBeVisible();
});

test('deleting a repository\'s failure records asks first', async ({page}) => {
  const fixture = makeFixture(), deletes = [];
  await openDashboard(page, {fixture, query: '?view=repositories', setup: page =>
    page.route(`**/api/repos/${REPO}/failure-memory`, route => {
      deletes.push(route.request().method());
      return route.fulfill({json: {ok: true, delete_pending: true}});
    })});
  await page.getByRole('button', {name: /^Configure/}).first().click();
  const button = page.locator('#repo-failure-memory-delete');
  await button.click();
  await page.locator('#confirm-action').getByRole('button', {name: 'Cancel'}).click();
  expect(deletes).toEqual([]);
  await button.click();
  await page.locator('#confirm-action').getByRole('button', {name: 'Delete failure records'}).click();
  await expect.poll(() => deletes).toEqual(['DELETE']);
});

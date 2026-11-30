const {test, expect, openDashboard, makeFixture} = require('./fixture.cjs');

test('inspector loads optional evidence on demand, keeps the reading position, and has independent retries', async ({page}) => {
  const fixture = makeFixture(), run = fixture.runs[1];
  let artifactsReady = false;
  await page.clock.install();
  await openDashboard(page,{fixture,query:'?run=' + run.id,setup:async page => {
    await page.route('**/api/runs/' + run.id + '/artifacts', route => artifactsReady ?
      route.fulfill({json:[{path:'results/report.txt',bytes:110}]}) :
      route.fulfill({status:503,json:{detail:'Evidence storage unavailable'}}));
  }});
  const dialog = page.locator('#run-detail');
  const requests = name => fixture.requests.filter(r => r.path === '/api/runs/' + run.id + '/' + name).length;
  await expect(dialog).toHaveAccessibleName(run.title);
  await expect.poll(() => requests('reports')).toBe(1);
  await expect.poll(async () => {
    await page.clock.runFor(5001);
    return fixture.requests.filter(r => r.path === '/api/state').length;
  }).toBeGreaterThan(2);
  expect(requests('reports')).toBe(1);
  for (const name of ['resources','artifacts','log','events']) expect(requests(name)).toBe(0);
  await dialog.locator('#run-reports-panel > summary').click();
  await dialog.getByText('billing · running',{exact:true}).click();
  await page.clock.runFor(5100);
  await expect(dialog.locator('#run-reports details').first()).toHaveAttribute('open','');
  await dialog.locator('#run-artifacts-panel > summary').click();
  await expect(dialog.locator('#run-artifacts-status')).toHaveText(/Evidence storage unavailable/);
  artifactsReady = true;
  await dialog.locator('#run-artifacts-status button').click();
  await expect(dialog.locator('#run-artifacts a')).toHaveText(/results\/report.txt/);
  await dialog.locator('#run-resources-panel > summary').click();
  await expect(dialog.locator('#run-resources')).toContainText('Measured peak 46%');
  await expect(dialog.locator('#run-resources')).toContainText('Chart maximum 100%');
  await dialog.locator('#run-output-panel > summary').click();
  await expect.poll(() => requests('events')).toBeGreaterThan(0);
  expect(requests('log')).toBe(0);
  await dialog.locator('#log-view').selectOption('raw');
  await expect(dialog.locator('#run-log')).toContainText(run.title);
  await expect(dialog.locator('#export-log')).toHaveAttribute('href','/api/runs/' + run.id + '/download-log');
});

test('History keeps identity, revision, and actions reachable across grouping and filters', async ({page}) => {
  const fixture = makeFixture();
  const target = fixture.runs[0];
  fixture.runs[4] = {...target,id:'6'.repeat(32),attempt:1,head:'d'.repeat(40),base:'e'.repeat(40),created:target.created-300};
  await openDashboard(page,{fixture,query:'?view=runs'});
  await expect(page.locator('#runs')).toBeVisible();
  await page.locator('#run-search').fill('Fix invoice');
  await page.locator('#history-group').check();
  await expect(page.locator('#all-runs .ledger-group')).toHaveText(/#148 · 2 attempts/);
  const attempt = page.getByRole('link',{name:target.title + ', attempt 2 of example/atlas #148'});
  await expect(attempt).toHaveAttribute('href','?view=runs&run=' + target.id);
  await attempt.click();
  await expect(page.locator('#run-title')).toHaveText(target.title);
  await page.locator('#run-detail [data-close]').click();
  await expect(attempt).toBeFocused();
  await expect(page.locator('#run-search')).toHaveValue('Fix invoice');
  await expect(page.getByRole('columnheader',{name:'Sort by Commit',exact:true})).toBeVisible();
  await expect(page.locator('#all-runs')).toContainText('Base ' + 'e'.repeat(40));
  await page.locator('#run-search').fill('e'.repeat(40));
  await expect(page.locator('#all-runs [data-run]')).toHaveCount(1);
  await expect(page.locator('#all-runs [data-history-action]')).toHaveAttribute('data-run-id','6'.repeat(32));
});

test('a log event opens the exact attempt and closing preserves an older filtered cursor', async ({page}) => {
  const fixture = makeFixture(), target = fixture.runs[0];
  await openDashboard(page,{fixture,query:'?view=logs',setup: page => page.route('**/api/logs/events?**',route => {
    const url = new URL(route.request().url());
    const older = url.searchParams.has('before');
    return route.fulfill({json:{events:older ? fixture.events : [],next:older ? null : 'older-page'}});
  })});
  await expect(page.locator('#logs')).toBeVisible();
  await page.locator('#logs-filters [name=q]').fill('invoice');
  await page.locator('#logs-filters [type=submit]').click();
  await expect(page.locator('#logs-page-status')).toContainText('Search older events');
  await page.locator('#logs-older-events').click();
  const eventLink = page.getByRole('link',{name:'Attempt 2 ' + target.id.slice(0,8)});
  await expect(eventLink).toHaveAttribute('href','?view=logs&run=' + target.id);
  await eventLink.click();
  await expect(page.locator('#run-title')).toHaveText(target.title);
  await page.locator('#run-detail [data-close]').click();
  await expect(eventLink).toBeFocused();
  await expect(page.locator('#logs-filters [name=q]')).toHaveValue('invoice');
  await expect(page.locator('#logs-event-table')).toContainText('Expected invoice total');
  await expect(page.locator('#logs-newer-events')).toBeEnabled();
  await expect(page.locator('#logs-copy')).toHaveText('Copy full system service log');
});

test('run output keeps a manual scroll position and can resume following the tail', async ({page}) => {
  const fixture = makeFixture(), run = fixture.runs[1];
  let generation = 0;
  await page.clock.install();
  await openDashboard(page,{fixture, query:'?run=' + run.id, setup:page => page.route('**/api/runs/' + run.id + '/log', route => {
    generation++;
    const log = Array.from({length:170 + generation},(_,index) => 'worker line ' + index).join('\n');
    return route.fulfill({contentType:'text/plain',body:log});
  })});
  const dialog = page.locator('#run-detail'), pre = dialog.locator('#run-log');
  await dialog.locator('#run-output-panel > summary').click();
  await dialog.locator('#log-view').selectOption('raw');
  await expect(pre).toContainText('worker line 100');
  await pre.evaluate(el => { el.scrollTop = 95; el.dispatchEvent(new Event('scroll')); });
  await expect(dialog.locator('#follow-output')).not.toBeChecked();
  await expect.poll(async () => {await page.clock.runFor(5100); return generation;}).toBeGreaterThan(1);
  await expect.poll(() => pre.evaluate(el => el.scrollTop)).toBe(95);
  await dialog.locator('#follow-output').check();
  expect(await pre.evaluate(el => el.scrollTop + el.clientHeight >= el.scrollHeight - 10)).toBe(true);
});

test('a terminal attempt can pick up newly published evidence', async ({page}) => {
  const fixture = makeFixture(), run = fixture.runs[0];
  let published = false;
  await openDashboard(page,{fixture,query:'?run=' + run.id,setup:page => page.route('**/api/runs/' + run.id + '/reports',route =>
    route.fulfill({json:published ? {ci:{state:'failure',findings:[],diagnostics:['Published billing exception']}} : {}}))});
  await expect(page.locator('#run-title')).toHaveText(run.title);
  await expect(page.locator('#run-reports')).toContainText('No reports have been published');
  published = true;
  await page.locator('#run-reload').click();
  await expect(page.locator('#run-observation')).toContainText('Published billing exception');
  const dimensions = await page.locator('#run-detail').evaluate(el => [el.scrollWidth,el.clientWidth]);
  expect(dimensions[0]).toBeLessThanOrEqual(dimensions[1]+1);
});

const { test, expect, makeFixture, openDashboard } = require('./fixture.cjs');

const views = ['overview', 'repositories', 'prs', 'runs', 'analytics', 'logs', 'execution', 'preferences'];

test('each dashboard destination can be linked directly and fits the viewport', async ({ page }) => {
  await openDashboard(page);
  for (const view of views) {
    await page.goto('https://dashboard.example.com/?view=' + view);
    await expect(page.locator('#' + view)).toBeVisible();
    await expect(page.locator('.view:visible')).toHaveCount(1);
    const fits = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1);
    expect(fits, view + ' should fit the viewport').toBe(true);
  }
});

test('system, light and dark appearance works across reloads', async ({ page }) => {
  await openDashboard(page);
  const select = page.locator('#theme');
  for (const mode of ['light', 'dark']) {
    await select.selectOption(mode, { force: true });
    await expect(page.locator('html')).toHaveAttribute('data-theme', mode);
    await page.reload();
    await expect(page.locator('html')).toHaveAttribute('data-theme', mode);
  }
  await select.selectOption('system', { force: true });
  await page.emulateMedia({ colorScheme: 'light' });
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
  await page.emulateMedia({ colorScheme: 'dark' });
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
});

test('history combines included results with exclusions and resets both', async ({page}) => {
  await openDashboard(page);
  await page.goto('https://dashboard.example.com/?view=runs');
  const results=page.locator('#run-result');
  await results.getByRole('button',{name:'Include Failure'}).click();
  const plus=results.getByRole('button',{name:'Include Running'});
  const minus=results.getByRole('button',{name:'Exclude Running'});
  await plus.click();
  await expect(page.locator('#history-count')).toContainText('2 of 5');
  await minus.click();
  await expect(plus).toHaveAttribute('aria-pressed','false');
  await expect(minus).toHaveAttribute('aria-pressed','true');
  await expect(page.locator('#history-count')).toContainText('1 of 5');
  await minus.click();
  await results.getByRole('button',{name:'Include Failure'}).click();
  await results.getByRole('button',{name:'Exclude Success'}).click();
  await results.getByRole('button',{name:'Exclude Blocked'}).click();
  await expect(page.locator('#history-count')).toContainText('3 of 5');
  await page.locator('#history-reset').click();
  await expect(page.locator('#history-count')).toContainText('5 of 5');
});

test('log level buttons apply and clear severity filters', async ({page}) => {
  await openDashboard(page,{query:'?view=logs'});
  const levels=page.locator('#logs-level');
  await levels.getByRole('button',{name:'Include Warning'}).click();
  await levels.getByRole('button',{name:'Exclude Info'}).click();
  async function submit(action) {
    const request=page.waitForRequest(req=>new URL(req.url()).pathname==='/api/logs/events');
    await page.locator('#logs-filters').getByRole('button',{name:action,exact:true}).click();
    return new URL((await request).url()).searchParams;
  }
  const applied=await submit('Apply filters');
  expect(applied.getAll('level')).toEqual(['warning']);
  expect(applied.getAll('exclude_level')).toEqual(['info']);
  const cleared=await submit('Clear');
  expect(cleared.has('level') || cleared.has('exclude_level')).toBe(false);
  await expect(levels.locator('[aria-pressed=true]')).toHaveCount(0);
});

test('timing cards display workflow labels as plain text', async ({page}) => {
  const fixture = makeFixture();
  const label = '<em>release</em>';
  fixture.slowestGating = [{label, p95_seconds: 45, samples: 2}];
  await openDashboard(page, {fixture});
  await page.goto('https://dashboard.example.com/?view=analytics');
  const metrics = page.locator('#analytics-timing-metrics');
  await expect(metrics).toContainText(label);
  await expect(metrics.locator('em')).toHaveCount(0);
});

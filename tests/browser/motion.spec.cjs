const { test, expect, openDashboard, makeFixture } = require('./fixture.cjs');

async function motionTestPage(page, stateHandler) {
  const fixture = makeFixture();
  let polls = 0;
  await page.clock.install();
  await openDashboard(page, {
    setup: async pg => {
      await pg.route('**/api/sync', route => route.fulfill({ json: { ok: true } }));
      await pg.route('**/api/state', async route => {
        polls += 1;
        if (stateHandler) stateHandler(fixture, polls);
        await route.fulfill({ json: fixture.state });
      });
    },
  });
  return { fixture, polls: () => polls };
}

test('run result change flashes the row when motion is allowed', async ({ page }) => {
  await motionTestPage(page, (fixture, polls) => {
    if (polls >= 2) {
      const run = fixture.state.latest_runs[1];
      run.state = 'success';
      run.finished = Math.floor(Date.now() / 1000);
      run.checks_summary = 'All checks passed';
    }
  });
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  const rowKey = '2'.repeat(32);
  const row = page.locator('[data-motion-key="' + rowKey + '"]');
  await expect(row).toHaveAttribute('data-motion-state', 'running');
  const changed = page.waitForFunction(key => {
    const rowEl = document.querySelector('[data-motion-key="' + key + '"]');
    return rowEl?.dataset.motionStateChanged === '1' ||
      rowEl?.querySelector('[data-motion-status-flash]');
  }, rowKey, { timeout: 5000 });
  await page.clock.runFor(5100);
  await expect(row).toHaveAttribute('data-motion-state', 'success', { timeout: 5000 });
  await changed;
});

test('reduced motion skips state-change markers on refresh', async ({ page }) => {
  await motionTestPage(page, (fixture, polls) => {
    if (polls >= 2) fixture.state.latest_runs[1].state = 'failure';
  });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const row = page.locator('[data-motion-key="' + '2'.repeat(32) + '"]');
  await page.clock.runFor(5100);
  await expect(row).toHaveAttribute('data-motion-state', 'failure', { timeout: 5000 });
  await page.waitForTimeout(400);
  await expect(row).not.toHaveAttribute('data-motion-state-changed', /.*/);
});

test('loading skeleton appears while dashboard state is not ready', async ({ page }) => {
  const fixture = makeFixture();
  delete fixture.state.queue;
  fixture.state.latest_runs = [];
  fixture.state.runs = [];
  await openDashboard(page, { fixture });
  await expect(page.locator('#recent-runs .loading-skeleton')).toBeVisible();
});
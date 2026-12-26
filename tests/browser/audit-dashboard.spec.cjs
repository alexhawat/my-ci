const {test, expect, openDashboard} = require('./fixture.cjs');

for (const status of [401, 403]) {
  test(`dashboard handles HTTP ${status} during refresh`, async ({page}) => {
    await page.clock.install();
    await openDashboard(page);
    await expect(page.locator('#account')).toContainText('GitHub connected');
    let logins = 0;
    await page.route('**/auth/login', route => {
      logins++;
      return route.fulfill({contentType:'text/html', body:'Sign in'});
    });
    await page.route('**/api/state', route => route.fulfill({status, json:{detail:'Access denied'}}));
    await page.clock.fastForward(5100);
    if (status === 401) {
      await expect(page).toHaveURL('https://dashboard.example.com/auth/login');
      expect(logins).toBe(1);
    } else {
      await expect(page.locator('#notice')).toHaveText('Access denied');
      expect(logins).toBe(0);
    }
  });
}

test('declining sign-in preserves the repository draft and leaves polling stopped', async ({page}) => {
  await page.clock.install();
  await openDashboard(page, {query:'?view=repositories'});
  await page.getByRole('button', {name:'Configure example/atlas', exact:true}).click();
  const off = page.locator('#settings').getByRole('radio', {name:'Off', exact:true});
  await off.check();
  await expect(page.locator('#repo-draft')).toContainText('Mode');
  await page.locator('.repo-dialog-actions [data-close="settings"]').click();
  await expect(page.locator('#confirmation-title')).toContainText('Discard repository changes');
  let requests = 0;
  await page.route('**/api/state', route => {
    requests++;
    return route.fulfill({status:401, json:{}});
  });
  await page.clock.fastForward(5100);
  await expect(page.locator('#confirmation-title')).toContainText('Discard changes and sign in');
  await page.locator('#confirmation-cancel').click();
  await page.clock.fastForward(120000);
  await expect(off).toBeChecked();
  expect(requests).toBe(1);
});

test('a view failure backs off even while dashboard state remains healthy', async ({page}) => {
  await page.clock.install();
  let requests = 0;
  await openDashboard(page, {
    query:'?view=analytics',
    setup: page => page.route('**/api/analytics?*', route => {
      requests++;
      return route.fulfill({status:503, json:{detail:'Usage offline'}});
    }),
  });
  await expect(page.locator('#analytics-status')).toContainText('Usage offline');
  await page.clock.fastForward(5100);
  expect(requests).toBe(1);
  await page.clock.fastForward(5100);
  await expect.poll(() => requests).toBe(2);
  await expect(page.locator('#notice')).toBeHidden();
});

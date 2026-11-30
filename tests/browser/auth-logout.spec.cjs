const { test, expect, openDashboard, makeFixture } = require('./fixture.cjs');

test('sign out is hidden without a dashboard session', async ({ page }) => {
  await openDashboard(page);
  await expect(page.locator('#logout-dashboard')).toBeHidden();
});

test('sign out is shown with a dashboard session', async ({ page }) => {
  const fixture = makeFixture();
  fixture.state.dashboard_auth = { enabled: true, session: true };
  await openDashboard(page, { fixture });
  await expect(page.locator('#logout-dashboard')).toBeVisible();
});

test('sign out posts to logout and opens the login page', async ({ page }) => {
  const fixture = makeFixture();
  fixture.state.dashboard_auth = { enabled: true, session: true };
  let sawLogout = false;
  await openDashboard(page, { fixture });
  await page.route('**/auth/logout', (route) => {
    sawLogout = route.request().method() === 'POST';
    return route.fulfill({ status: 204 });
  });
  await page.route('**/auth/login', (route) =>
    route.fulfill({ contentType: 'text/html', body: '<html><body><h1>Sign in</h1></body></html>' })
  );
  await page.locator('#logout-dashboard').click();
  await expect.poll(() => sawLogout).toBe(true);
  await expect(page).toHaveURL(/\/auth\/login/);
});
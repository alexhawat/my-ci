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
  await page.context().addCookies([
    { name: 'myci_csrf', value: 'fixture-token', url: 'https://dashboard.example.com' },
  ]);
  await openDashboard(page, { fixture });
  await page.route('**/auth/logout', (route) => {
    sawLogout = route.request().method() === 'POST'
      && route.request().headers()['x-csrf-token'] === 'fixture-token';
    return route.fulfill({ status: 204 });
  });
  await page.route('**/auth/login', (route) =>
    route.fulfill({ contentType: 'text/html', body: '<html><body><h1>Sign in</h1></body></html>' })
  );
  await page.locator('#logout-dashboard').click();
  await expect.poll(() => sawLogout).toBe(true);
  await expect(page).toHaveURL(/\/auth\/login/);
});

test('refused logout keeps the dashboard open', async ({ page }) => {
  const fixture = makeFixture();
  fixture.state.dashboard_auth = { enabled: true, session: true };
  await openDashboard(page, { fixture });
  await page.route('**/auth/logout', route => route.fulfill({ status: 403 }));
  await page.locator('#logout-dashboard').click();
  await expect(page.getByText('Sign out failed (403)')).toBeVisible();
  await expect(page.locator('#logout-dashboard')).toBeVisible();
});

// The dedicated Python harness starts the real app and a temporary editor socket.
const origin = process.env.MYCI_BROWSER_FIXTURE;
if (origin && /^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) {
  test('auth pages render with the shipped CSP', async ({ page }) => {
    const violations = [];
    page.on('console', message => {
      if (/content security policy/i.test(message.text())) violations.push(message.text());
    });
    for (const path of ['login', 'login?error=Denied', 'signup', 'signup/verify']) {
      await page.goto(origin + '/auth/' + path);
      await expect(page.locator('main')).toHaveCSS('max-width', '420px');
      await expect(page.locator('body')).toHaveCSS('display', 'grid');
      if (path.includes('Denied')) await expect(page.locator('#notice')).toHaveText('Denied');
    }
    expect(violations).toEqual([]);
  });

  test('opaque editor loads its module and stylesheet with login enabled', async ({ page }) => {
    await page.goto(origin + '/auth/login');
    await page.locator('[name=email]').fill('user@example.com');
    await page.locator('[name=password]').fill('fixture-only-password');
    await page.locator('form[action="/auth/login"] button').click();
    await expect(page).toHaveURL(origin + '/');
    await expect(page.locator('#logout-dashboard')).toBeVisible();
    const moduleResponse = page.waitForResponse(response => response.url().endsWith('/hosted.js'));
    await page.evaluate(() => {
      const frame = document.createElement('iframe');
      frame.sandbox = 'allow-scripts';
      frame.referrerPolicy = 'no-referrer';
      frame.src = '/mergecraft/static/hosted.html';
      document.body.append(frame);
    });
    const response = await moduleResponse;
    expect(response.status()).toBe(200);
    expect(await response.request().headerValue('cookie')).toBeNull();
    const editor = page.frameLocator('iframe[src*="hosted.html"]').locator('#editor');
    await expect(editor).toHaveCSS('font-family', 'system-ui, sans-serif');
    expect(await editor.evaluate(async () => (await import('./hosted.js')).STUB)).toBe('hosted-editor-stub');
    await page.locator('#logout-dashboard').click();
    await expect(page).toHaveURL(origin + '/auth/login');
    expect((await page.request.get(response.url())).status()).toBe(401);
  });
}

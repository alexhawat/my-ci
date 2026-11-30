const { test, expect, openDashboard } = require('./fixture.cjs');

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

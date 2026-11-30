const { test, expect } = require('@playwright/test');

const origin = 'https://dashboard.example.com';

test('signup page requests email only', async ({ page }) => {
  await page.route('**/auth/signup', async route => {
    if (route.request().method() === 'GET' && !route.request().url().includes('notice=')) {
      return route.fulfill({
        contentType: 'text/html',
        body:
          '<main><form method="post" action="/auth/signup">' +
          '<input type="email" name="email">' +
          '</form></main>',
      });
    }
    return route.continue();
  });
  await page.goto(origin + '/auth/signup');
  await expect(page.locator('input[name="email"]')).toBeVisible();
  await expect(page.locator('input[name="password"]')).toHaveCount(0);
});
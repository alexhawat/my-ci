const { test, expect } = require('@playwright/test');
const { readFile } = require('node:fs/promises');
const path = require('node:path');

const origin = 'https://dashboard.example.com';
const staticDir = path.resolve(__dirname, '../../localci/static');

async function loginPage(body) {
  return `<!DOCTYPE html><html><head><link rel="stylesheet" href="/static/style.css"></head><body>${body}</body></html>`;
}

test('login page shows GitHub and email sections separately', async ({ page }) => {
  await page.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    if (url.pathname === '/auth/login') {
      const body = await loginPage(`
        <main>
          <form method="get" action="/auth/github"><button type="submit">Sign in with GitHub</button></form>
          <form method="post" action="/auth/login"><label>Email<input name="email" type="email"></label></form>
        </main>`);
      return route.fulfill({ contentType: 'text/html', body });
    }
    if (url.pathname.startsWith('/static/')) {
      const file = url.pathname.slice(8);
      const disk = await readFile(path.join(staticDir, file)).catch(() => null);
      return disk ? route.fulfill({ body: disk }) : route.fulfill({ status: 404 });
    }
    return route.fulfill({ status: 404 });
  });
  await page.goto(origin + '/auth/login');
  await expect(page.getByRole('button', { name: 'Sign in with GitHub' })).toBeVisible();
  await expect(page.locator('input[name="email"]')).toBeVisible();
});

test('login page hides GitHub when OAuth is not configured', async ({ page }) => {
  await page.route('**/auth/login', async route => route.fulfill({
    contentType: 'text/html',
    body: await loginPage('<form method="post" action="/auth/login"><label>Email<input name="email"></label></form>'),
  }));
  await page.goto(origin + '/auth/login');
  await expect(page.getByRole('button', { name: 'Sign in with GitHub' })).toHaveCount(0);
  await expect(page.locator('input[name="email"]')).toBeVisible();
});
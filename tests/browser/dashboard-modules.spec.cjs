const { test, expect, openDashboard } = require('./fixture.cjs');
const { navigate } = require('./manage-navigation.cjs');

test('a late initial audit cannot replace a keyboard refresh', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await openDashboard(page);
  await navigate(page, 'repositories');
  let release;
  let refreshes = 0;
  const initial = new Promise((resolve) => {
    release = resolve;
  });
  await page.route('**/workflow-audit', async (route) => {
    if (route.request().method() === 'GET') {
      await initial;
      await route.fulfill({ json: { ref: 'stale' } });
    } else {
      refreshes++;
      await route.fulfill({ json: { ref: 'latest', checks: [{ title: '<img src=x>', status: 'pass' }] } });
    }
  });
  const pending = page.waitForRequest('**/workflow-audit');
  await page.getByRole('button', { name: 'Configure example/atlas' }).click();
  await pending;
  const status = page.locator('#workflow-audit-status');
  await expect(status).toContainText('Loading');
  const refresh = page.locator('#workflow-audit-refresh');
  await refresh.focus();
  await page.keyboard.press('Enter');
  await expect(status).toContainText('latest');
  const finished = page.waitForEvent('requestfinished', (request) =>
    request.url().endsWith('/workflow-audit'),
  );
  release();
  await finished;
  await page.evaluate(
    () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
  );
  await expect(status).toContainText('latest', { timeout: 1000 });
  await expect(page.locator('#workflow-audit-checks')).toContainText('<img src=x>');
  await expect(page.locator('#workflow-audit-checks img')).toHaveCount(0);
  expect(refreshes).toBe(1);
});

test('typing during a save leaves a draft protected on session expiry', async ({ page }) => {
  await openDashboard(page, { query: '?view=repositories' });
  await page.getByRole('button', { name: 'Configure example/atlas' }).click();
  await page.locator('[data-edit-workflow]').first().click();
  const field = page.locator('#workflow-yaml');
  await expect(field).toHaveValue(/name: CI/);
  let release;
  const pending = new Promise((resolve) => {
    release = resolve;
  });
  const writes = [];
  await page.route('**/workflow', async (route) => {
    writes.push(route.request().postDataJSON());
    if (writes.length === 1) {
      await pending;
      await route.fulfill({ json: { version: 1 } });
    } else {
      await route.fulfill({ status: 401, json: {} });
    }
  });
  await field.fill('name: first');
  const save = page.locator('#workflow-save');
  await save.click();
  await expect(save).toBeDisabled();
  await field.fill('name: second');
  release();
  await expect(save).toBeEnabled();
  await expect(field).toHaveValue('name: second');
  await save.click();
  await expect(page.locator('#confirmation-title')).toContainText('Discard changes and sign in');
  await page.locator('#confirmation-cancel').click();
  await expect(field).toHaveValue('name: second');
  expect(writes).toMatchObject([
    { content: 'name: first', expected_version: 0 },
    { content: 'name: second', expected_version: 1 },
  ]);
});

test('failed rediscovery preserves draft selections and cannot resurrect a deleted workflow', async ({
  page,
}) => {
  const local = 'local:check.yml',
    kept = '.github/workflows/ci.yml',
    draft = 'custom.yml';
  let payload;
  await openDashboard(page, { query: '?view=repositories' });
  await page.route('**/repos/example/atlas/workflows', (route) =>
    route.fulfill({
      json: [kept, local, draft].map((path) => ({ path, name: path, pr: true })),
    }),
  );
  await page.route('**/repos/example/atlas/workflow?*', (route) =>
    route.fulfill({
      json:
        route.request().method() === 'DELETE'
          ? {}
          : { path: local, version: 1, versions: [], content: 'name: test', source_ref: 'local' },
    }),
  );
  await page.route('**/repos/example/atlas/workflow', (route) => route.fulfill({ json: { version: 2 } }));
  await page.route('**/repos/example/atlas', async (route) => {
    payload = route.request().postDataJSON();
    await route.fulfill({ json: { ok: true } });
  });
  await page.getByRole('button', { name: 'Configure example/atlas' }).click();
  const checkbox = (path) => page.locator(`input[name=workflow][value="${path}"]`);
  await checkbox(local).check();
  await checkbox(draft).check();
  await page.route('**/repos/example/atlas/workflows', (route) =>
    route.fulfill({ status: 503, json: { detail: 'Discovery offline' } }),
  );
  await page.locator(`[data-edit-workflow="${local}"]`).click();
  await page.locator('#workflow-save').click();
  await expect(page.locator('#editor-result')).toContainText('Saved local v2');
  await expect(page.locator('#workflow-save')).toBeEnabled();
  await expect(checkbox(draft)).toBeChecked({ timeout: 1500 });
  await page.locator('#workflow-reset').click();
  await page.locator('#confirmation-accept').click();
  await expect(page.locator('#workflow-editor')).toBeHidden();
  await expect(page.locator('#settings-error')).toContainText('Discovery offline');
  await expect(checkbox(local)).toHaveCount(0);
  await expect(checkbox(draft)).toBeChecked();
  await page.locator('#repo-save').click();
  await expect(page.locator('#settings')).toBeHidden();
  expect(payload.workflows).toEqual([kept, draft]);
});

test('resetting an override keeps its GitHub workflow selected on save', async ({ page }) => {
  const path = '.github/workflows/ci.yml';
  let payload;
  await openDashboard(page, { query: '?view=repositories' });
  await page.route('**/repos/example/atlas/workflow?*', (route) =>
    route.fulfill({
      json: route.request().method() === 'DELETE'
        ? {}
        : { path, version: 1, versions: [], content: 'name: edited', source_ref: 'base' },
    }),
  );
  await page.route('**/repos/example/atlas', async (route) => {
    payload = route.request().postDataJSON();
    await route.fulfill({ json: { ok: true } });
  });
  await page.getByRole('button', { name: 'Configure example/atlas' }).click();
  await page.locator(`[data-edit-workflow="${path}"]`).click();
  await expect(page.locator('#workflow-yaml')).toHaveValue('name: edited');
  await page.locator('#workflow-reset').click();
  await expect(page.getByText('Future runs use the GitHub base workflow.', { exact: false }).first()).toBeVisible();
  await page.locator('#repo-timeout').fill('5');
  await page.locator('#repo-save').click();
  await expect(page.locator('#settings')).toBeHidden();
  expect(payload.workflows).toEqual([path]);
});

const { test, expect, makeFixture, openDashboard } = require('./fixture.cjs');

test('changing attempts removes old actions and evidence before the next identity resolves', async ({page}) => {
  const fixture = makeFixture();
  const [first, second] = fixture.runs;
  let releaseRecord, releaseReport;
  await openDashboard(page, {fixture, setup:async page => {
    await page.route('**/api/runs/' + second.id, async route => {
      await new Promise(resolve => { releaseRecord = resolve; });
      await route.fulfill({json:second});
    });
    await page.route('**/api/runs/' + first.id + '/reports', async route => {
      await new Promise(resolve => { releaseReport = resolve; });
      await route.fulfill({json:{ci:{state:'failure', diagnostics:['Late report from old run'], findings:[]}}});
    });
    await page.route('**/api/runs/' + second.id + '/artifacts', route =>
      route.fulfill({status:503, json:{detail:'Artifact store unavailable'}}));
  }});
  await page.locator('#sidebar [data-view="runs"]').click();
  const history = page.locator('#all-runs');
  await history.locator('[data-run="' + first.id + '"]').first().click();
  const dialog = page.locator('#run-detail');
  await expect(dialog).toHaveAccessibleName(first.title);
  await expect(dialog.locator('#export-log')).toHaveAttribute('href', new RegExp(first.id));
  await expect.poll(() => !!releaseReport).toBe(true);
  await dialog.locator('[data-close]').click();
  await history.locator('[data-run="' + second.id + '"]').first().click();
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('#run-title')).not.toHaveText(first.title);
  await expect(dialog.locator('#retry')).toBeHidden();
  await expect(dialog.locator('#cancel')).toBeDisabled();
  await expect(dialog.locator('#export-log')).not.toHaveAttribute('href', /.+/);
  await expect.poll(() => !!releaseRecord).toBe(true);
  releaseRecord();
  await expect(dialog).toHaveAccessibleName(second.title);
  releaseReport();
  await dialog.locator('#run-artifacts-panel > summary').click();
  await expect(dialog.locator('#run-artifacts-status')).toContainText('Artifact store unavailable');
  await expect(dialog.locator('#cancel')).toBeEnabled();
  await expect(dialog.locator('#export-log')).toHaveAttribute('href', new RegExp(second.id));
  await expect(dialog).not.toContainText('Late report from old run');
  expect(fixture.requests.filter(request => request.method !== 'GET')).toEqual([]);
});

test('an expired public run link leaves subsequent state polls running', async ({page}) => {
  await page.clock.install();
  const fixture = await openDashboard(page, {query:'?run=' + 'f'.repeat(32)});
  await expect(page.locator('#run-status')).toContainText('Attempt unavailable');
  await expect(page.locator('#cancel')).toBeHidden();
  await expect(page.locator('#export-log')).not.toHaveAttribute('href', /.+/);
  await page.clock.runFor(5010);
  await expect.poll(() => fixture.requests.filter(r => r.path === '/api/state').length).toBeGreaterThan(1);
  await page.clock.runFor(5010);
  await expect.poll(() => fixture.requests.filter(r => r.path === '/api/state').length).toBeGreaterThan(2);
});

test('all native dialogs use their visible headings', async ({page}) => {
  await openDashboard(page);
  const names = await page.locator('dialog').evaluateAll(dialogs => dialogs.map(dialog => {
    const id = dialog.getAttribute('aria-labelledby');
    return !!id && dialog.querySelector('h2')?.id === id;
  }));
  expect(names.length).toBeGreaterThanOrEqual(5);
  expect(names.every(Boolean)).toBe(true);
});

test('YAML editor leaves Tab and Shift+Tab available and restores the invoker', async ({page}) => {
  await openDashboard(page);
  await page.locator('#sidebar [data-view="repositories"]').click();
  await page.locator('#repo-list [data-repo="example/atlas"]').first().click();
  const editorTrigger = page.locator('[data-edit-workflow]').first();
  // Configuration may put workflow controls in a dedicated navigation section.
  if (!await editorTrigger.isVisible()) {
    const workflows = page.getByRole('button', {name:/^Workflows?$/i}).first();
    if (await workflows.isVisible()) await workflows.click();
  }
  await editorTrigger.click();
  const editor = page.locator('#workflow-editor');
  await expect(editor).toHaveAccessibleName('.github/workflows/ci.yml');
  const yaml = editor.locator('#workflow-yaml');
  await expect(yaml).toHaveValue(/name: CI/);
  const original = await yaml.inputValue();
  await yaml.focus();
  await page.keyboard.press('Shift+Tab');
  await expect(editor.locator('#editor-version')).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(yaml).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(editor.locator('#workflow-reset')).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(editor.locator('#workflow-save')).toBeFocused();
  await expect(yaml).toHaveValue(original);
  await page.keyboard.press('Escape');
  await expect(editor).toBeHidden();
  await expect(editorTrigger).toBeFocused();
});

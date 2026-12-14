const {test,expect,openDashboard,makeFixture} = require('./fixture.cjs');
const {navigate} = require('./manage-navigation.cjs');

test('help explains each view, column and dialog, preserving normal control actions',async({page,isMobile})=>{
  const fixture = await openDashboard(page);
  const help = page.locator('.bar-inner [data-help-toggle]'), tip=page.getByRole('tooltip');
  for (const [view,selector,meaning] of [
    ['overview','#sync','GitHub'],['prs','#prs-closed','closed'],['runs','#history-group','attempts'],
    ['logs','#logs-source','worker'],['execution','#run-memory','GiB'],['analytics','#analytics-days','reporting window'],
    ['preferences','#integration-mergecraft','per-repository'],['repositories','#search','directory'],
  ]) {
    if (view !== 'overview') await navigate(page,view);
    const control=page.locator(selector);
    if (isMobile) {
      await help.tap(); await control.tap();
    } else await control.hover();
    await expect(tip.locator('strong')).not.toBeEmpty();
    await expect(tip.locator('span')).toContainText(meaning);
    if (isMobile) await help.tap(); else await page.keyboard.press('Escape');
  }
  await page.locator('#repo-list [data-repo]').first().click();
  const dialog = page.locator('#settings');
  const dialogHelp = dialog.locator('[data-help-toggle]');
  await dialogHelp.click();
  await dialog.locator('#repo-save').click();
  await expect(tip.locator('span')).toContainText('pending repository settings');
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeVisible();
  await expect(tip).toBeHidden();
  await dialog.locator('[data-edit-workflow]').first().click();
  await page.keyboard.press('Tab');
  const editor = page.locator('#workflow-editor'), yaml=editor.locator('#workflow-yaml');
  await yaml.focus();
  await expect(tip).toContainText('workflow definition');
  await expect(yaml).toHaveAttribute('aria-describedby',/context-help-tip/);
  expect(fixture.requests.filter(r=>r.method !== 'GET')).toEqual([]);
});

test.skip('the Edit in mergeCraft link has its own help tip [green after W4]',async({page})=>{
  const fixture=makeFixture();
  await openDashboard(page,{fixture,query:'?view=repositories'});
  await page.locator('#repo-list [data-repo]').first().click();
  const settings=page.locator('#settings');
  await expect(settings).toBeVisible();
  await settings.locator('[data-help-toggle]').click();
  await settings.locator('#repo-mergecraft-edit').click();
  const tip=page.getByRole('tooltip');
  await expect(tip.locator('strong')).not.toBeEmpty();
  await expect(tip.locator('span')).toContainText('mergeCraft tab');
  await expect(settings).toBeVisible();
  expect(fixture.requests.filter(r=>r.method !== 'GET')).toEqual([]);
});

test('PR readiness changes from running to green and retracts on failed refresh',async({page})=>{
  const fixture = makeFixture();
  const pr = fixture.prs[0];
  pr.watch_only=true; pr.latest_run=null; pr.github={...pr.github,head_checks:'pending',draft:false,state:'running',summary:'1 running · 12 passed'};
  const url='**/api/prs?**';
  let fail=false;
  await page.clock.install();
  await openDashboard(page,{fixture,query:'?view=prs',setup:p=>p.route(url,r=>fail ? r.fulfill({status:503,json:{detail:'Unavailable'}}) : r.fulfill({json:{prs:[pr],last_poll:fixture.state.last_poll}}))});
  const row=page.locator('.pr-row').first(), badge=row.locator('.pr-readiness');
  await expect(badge).toHaveText('Checks running');
  await expect(row.locator('.ready')).toHaveCount(0);
  pr.github={...pr.github,head_checks:'passed',state:'success',summary:'13 passed'};
  await expect.poll(async()=>{await page.clock.runFor(5500);return badge.textContent();}).toContain('✓ Ready to merge');
  const menu=page.locator('column-picker[for=prs]');
  await menu.locator('summary').click();
  await menu.getByText('Compact',{exact:true}).click();
  await menu.locator('summary').click();
  await expect(badge).toBeVisible();
  await page.locator('#pr-filters > summary').click();
  await page.locator('#pr-status').getByRole('button',{name:'Include Ready to merge'}).click();
  await expect(row).toContainText(pr.title);
  fail=true;
  await expect.poll(async()=>{await page.clock.runFor(5500);return page.locator('.pr-readiness.ready').count();}).toBe(0);
  await expect(page.locator('#pr-errors')).toContainText('Unavailable');
});

test('merge methods, merge confirmation and destructive confirmations explain their actions without applying them',async({page})=>{
  const fixture=makeFixture();
  fixture.state.repos[0].secrets=['ci:FIXTURE_KEY'];
  await openDashboard(page,{fixture,query:'?view=prs'});
  const tip=page.getByRole('tooltip');
  await page.locator('#pr-inspector [data-merge]').click();
  const methods=page.locator('#pr-merge-options');
  await methods.locator('[data-help-toggle]').click();
  await methods.locator('[data-method=squash]').click();
  await expect(tip).toContainText('Combine all commits');
  await methods.locator('[data-help-toggle]').click();
  await methods.locator('[data-method=squash]').click();
  const merge=page.locator('#merge-dialog');
  await merge.locator('[data-help-toggle]').click();
  await merge.locator('#merge-confirm').click();
  await expect(tip).toContainText('exact head');
  await page.keyboard.press('Escape');
  await merge.getByRole('button',{name:'Cancel',exact:true}).click();
  await navigate(page,'repositories');
  await page.locator('#repo-list [data-repo]').first().click();
  const settings=page.locator('#settings');
  await settings.locator('#add-reviewer').click();
  const slot=page.locator('#slot-editor');
  await slot.locator('[data-help-toggle]').click();
  await slot.locator('#slot-key').click();
  await expect(tip).toContainText('credential name');
  await page.keyboard.press('Escape');
  await slot.getByRole('button',{name:'Cancel',exact:true}).click();
  await settings.locator('[data-delete-secret]').first().click();
  const confirm=page.locator('#confirm-action');
  await confirm.locator('[data-help-toggle]').click();
  await confirm.locator('#confirmation-accept').click();
  await expect(tip).toContainText('takes effect immediately');
  await page.keyboard.press('Escape');
  await confirm.locator('#confirmation-cancel').click();
  expect(fixture.requests.filter(r=>r.method !== 'GET')).toEqual([]);
});

const {navigate}=require('./manage-navigation.cjs');
const {test,expect,openDashboard,makeFixture}=require('./fixture.cjs');

test('worker budget matches the host reserve and preserves a refused draft',async({page})=>{
  await openDashboard(page);
  await navigate(page,'execution');
  await expect(page.locator('#capacity-plan')).toContainText('4 cores remaining');
  await page.locator('#max-runs').selectOption('5');
  await expect(page.locator('#capacity-plan')).toContainText('0 GiB remaining');
  await page.locator('#run-memory').fill('5');
  await expect(page.locator('#capacity-plan')).toContainText('5 GiB over budget');
  await page.route('**/api/execution',route=>route.fulfill({status:503,json:{detail:'Host unavailable'}}));
  await page.getByRole('button',{name:'Save execution settings'}).click();
  await expect(page.locator('#execution-result')).toHaveText('Host unavailable');
  await expect(page.locator('#run-memory')).toHaveValue('5');
});

test('late analytics responses cannot overwrite newer usage or its period',async({page})=>{
  await openDashboard(page);
  let release;
  await page.route('**/api/analytics?days=30',async route=>{
    await new Promise(resolve=>{release=resolve;});
    await route.fulfill({status:503,json:{detail:'Old error'}});
  });
  await navigate(page,'analytics');
  await expect.poll(()=>typeof release).toBe('function');
  await page.locator('#analytics-days').selectOption('1');
  await expect(page.locator('#analytics-status')).toContainText('24 hours');
  release();
  await expect(page.locator('#analytics-status')).toContainText('24 hours');
  await page.locator('#analytics-measure').selectOption('cpu_minutes');
  await expect(page.locator('#analytics-chart svg')).toHaveAccessibleName(/CPU core-minutes/);
  await expect(page.locator('#analytics-metrics')).toContainText('3 of 5 runs sampled');
  const measurements=page.getByRole('region',{name:'Repository measurements'});
  await expect(measurements).toContainText('example/atlas');
  await measurements.focus();
  await expect(measurements).toBeFocused();
});

test('update polling announces draining, restart, disconnection and recovery',async({page})=>{
  const fixture=makeFixture();
  await page.clock.install();
  await openDashboard(page,{fixture});
  const sequence=['requested','running','offline','succeeded'];
  await page.route('**/api/update',async route=>{
    const state=sequence.shift()||'succeeded';
    if(state==='offline')return route.fulfill({status:503,json:{detail:'Restarting'}});
    await route.fulfill({json:{current:'c'.repeat(40),latest:{sha:'d'.repeat(40)},active_runs:1,update:{state,started:fixture.state.last_poll,requested:fixture.state.last_poll,finished:fixture.state.last_poll,log:'Fixture update log'}}});
  });
  await navigate(page,'execution');
  await expect(page.locator('#update-status')).toContainText('1 active run');
  await expect(page.locator('#update-cancel')).toBeVisible();
  await page.clock.fastForward(5100);
  await expect(page.locator('#update-status')).toContainText('Updating since');
  await expect(page.locator('#update-cancel')).not.toBeVisible();
  await page.clock.fastForward(5100);
  await expect(page.locator('#update-status')).toContainText('Waiting for my-ci');
  await page.clock.fastForward(5100);
  await expect(page.locator('#update-status')).toContainText('Last update finished');
  await expect(page.locator('#update-log')).toHaveText('Fixture update log');
});

test('operator confirms the full release revision before submitting pinned identities',async({page})=>{
  await openDashboard(page);
  const latest={repo:'example/project',tag:'v1.2.3',sha:'d'.repeat(40),dashboard:'sha256:'+'1'.repeat(64),executor:'sha256:'+'2'.repeat(64)};
  const current='c'.repeat(40);
  let submitted;
  await page.route('**/api/update',async route=>{
    if(route.request().method()==='POST') submitted=route.request().postDataJSON();
    await route.fulfill({json:{current,latest,update:{}}});
  });
  await navigate(page,'execution');
  await page.locator('#update-now').click();
  await expect(page.locator('#confirmation-message')).toContainText(latest.sha);
  expect(submitted).toBeUndefined();
  await page.locator('#confirmation-accept').click();
  await expect.poll(()=>submitted).toEqual({...latest,from:current});
});

test('a branch can be chosen as the update source',async({page})=>{
  await openDashboard(page);
  const current='c'.repeat(40);
  const tips={main:'a'.repeat(40),test:'b'.repeat(40)};
  let submitted,update={};
  await page.route(/\/api\/update(\?|$)/,async route=>{
    const branch=new URL(route.request().url()).searchParams.get('branch');
    if(route.request().method()==='POST') submitted=route.request().postDataJSON();
    const latest=branch?{repo:'example/project',branch,sha:tips[branch],url:'https://example.com',date:1}:{error:'No verified release available.'};
    await route.fulfill({json:{current,latest,update}});
  });
  await navigate(page,'execution');
  await expect(page.locator('#update-versions')).toContainText('No verified release available');
  await expect(page.locator('#update-now')).toBeDisabled();
  await expect(page.locator('#update-branch')).toBeDisabled();
  await page.getByLabel('Update from the latest commit on a branch').check();
  await expect(page.locator('#update-now')).toHaveText('Update to latest main');
  await page.locator('#update-branch').selectOption('test');
  await expect(page.locator('#update-versions')).toContainText('Latest commit on test from example/project: bbbbbbb');
  await page.locator('#update-now').click();
  await expect(page.locator('#confirmation-message')).toContainText(`branch test at commit ${tips.test}`);
  await page.locator('#confirmation-accept').click();
  await expect.poll(()=>submitted).toEqual({repo:'example/project',branch:'test',sha:tips.test,from:current});
  await page.locator('#update-from-branch').uncheck();
  await expect(page.locator('#update-now')).toHaveText('Update to release');
  await expect(page.locator('#update-now')).toBeDisabled();

  // After an update from a branch, a fresh page starts on that branch.
  update={state:'succeeded',finished:1,to:tips.test,release:{repo:'example/project',branch:'test',sha:tips.test}};
  await page.reload();
  await expect(page.locator('#update-from-branch')).toBeChecked();
  await expect(page.locator('#update-branch')).toHaveValue('test');
  await expect(page.locator('#update-now')).toHaveText('Update to latest test');
});

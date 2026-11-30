const {test, expect, openDashboard, makeFixture} = require('./fixture.cjs');

test('overview title and local action fit on four viewport sizes', async ({page}) => {
  for (const [width,height] of [[1440,900],[768,1024],[390,844],[320,720]]) {
    await page.setViewportSize({width,height});
    await openDashboard(page, {fixture:makeFixture()});
    const link = page.locator('#recent-runs a[data-run]').first();
    await expect(link).toBeVisible();
    const box = await link.boundingBox();
    expect(box.x + box.width).toBeLessThanOrEqual(width);
    expect(box.y + box.height).toBeLessThanOrEqual(height);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  }
});

test('run navigation restores its filtered worklist and invoking link', async ({page}) => {
  await openDashboard(page, {fixture:makeFixture()});
  await page.getByRole('button',{name:'Needs attention',exact:true}).click();
  const link = page.locator('#recent-runs a[data-run]').first();
  await link.click();
  await expect(page).toHaveURL(/run=/);
  await page.goBack();
  await expect(page.locator('#run-detail')).not.toBeVisible();
  await expect(page.getByRole('button',{name:'Needs attention',exact:true})).toHaveAttribute('aria-pressed','true');
  await expect(link).toBeFocused();
});

test('opens a destination directly and restores it with Back and Forward', async ({page}) => {
  await openDashboard(page, {fixture:makeFixture(),query:'?view=runs'});
  await expect(page.locator('#runs')).toBeVisible();
  if (await page.locator('#menu-toggle').isVisible()) await page.locator('#menu-toggle').click();
  await page.locator('#primary-nav a[data-view="prs"]').click();
  await expect(page.locator('#heading')).toBeFocused();
  await expect(page.locator('#primary-nav a[aria-current="page"]')).toHaveAttribute('data-view','prs');
  await page.goBack();
  await expect(page.locator('#runs')).toBeVisible();
  await page.goForward();
  await expect(page.locator('#prs')).toBeVisible();
});

test('worklist uses the latest attempt per PR for attention and keeps selection scoped to visible rows', async ({page}) => {
  const fixture = makeFixture(), original = fixture.runs[0];
  fixture.state.latest_runs = [...fixture.state.runs];
  fixture.state.runs.push({...original,id:'9'.repeat(32),attempt:1,created:original.created-900});
  await openDashboard(page,{fixture});
  await page.getByRole('button',{name:'Needs attention',exact:true}).click();
  await expect(page.locator('#recent-runs .activity-row')).toHaveCount(2);
  await page.getByRole('button',{name:'Select runs',exact:true}).click();
  await page.locator('#select-visible-runs').check();
  await expect(page.locator('#selection-count')).toContainText('2 unique PRs');
  await page.locator('#overview-search').fill(original.title);
  await expect(page.locator('#selection-count')).toContainText('1 unique PR');
  await expect(page.locator('#selection-count')).toContainText('1 selected');
  await page.getByRole('button',{name:'All',exact:true}).click();
  await page.locator('#overview-filters summary').click();
  await page.locator('#overview-latest').uncheck();
  await page.locator('#overview-filters summary').click();
  await expect(page.locator('#recent-runs .activity-row')).toHaveCount(2);
  await page.locator('#select-visible-runs').check();
  await expect(page.locator('#selection-count')).toContainText('2 selected · 1 unique PR');
  await page.route('**/api/runs/*/retry',route=>route.fulfill({json:{id:'new-attempt'}}));
  await page.locator('#run-selected').click();
  await expect(page.locator('#selection-result')).toContainText('Created 1 new run');
  expect(fixture.requests.filter(r=>r.path.endsWith('/retry')).length).toBe(1);
});

test('merge confirmation captures method and head, names absent checks and keeps refusals visible', async ({page}) => {
  const fixture = makeFixture(), pr = fixture.prs[0];
  pr.latest_run.state='success';
  await openDashboard(page,{fixture,query:'?view=prs'});
  const launch = async () => {
    await page.locator('#pr-inspector [data-merge]').click();
    await page.locator('#pr-merge-options [data-method=squash]').click();
  };
  await launch();
  const dialog = page.locator('#merge-dialog');
  await expect(dialog).toContainText('No external GitHub checks reported');
  await expect(dialog).toContainText('Squash and merge');
  await expect(dialog).toContainText(pr.head);
  await dialog.getByRole('button',{name:'Cancel',exact:true}).click();
  expect(fixture.requests.filter(r=>r.method==='POST')).toHaveLength(0);
  await launch();
  await page.route('**/prs/*/merge',route=>route.fulfill({status:409,json:{detail:'Pull request head changed'}}));
  await page.locator('#merge-confirm').click();
  await expect(page.locator('#merge-result')).toContainText('head changed');
  const posts = fixture.requests.filter(r=>r.method==='POST');
  expect(posts).toHaveLength(1);
  expect(JSON.parse(posts[0].body)).toEqual({sha:pr.head,method:'squash'});
});

test('Overview pauses the PR from an earlier attempt and resumes it on a fresh visit', async ({page}) => {
  const fixture = makeFixture(), run = fixture.runs[1], pr = fixture.prs[1];
  const earlier = {...run, id:'9'.repeat(32), state:'cancelled', head:'e'.repeat(40), created:run.created-900};
  fixture.state.latest_runs = [...fixture.runs];
  fixture.runs.push(earlier);
  fixture.state.repos[0].prs = fixture.prs.filter(p => p.number !== fixture.prs[0].number);
  await openDashboard(page,{fixture});
  const action = (name, target = pr) => page.locator('#recent-runs').getByRole('button',{
    name:`${name} for ${target.repo} #${target.number}`, exact:true,
  });
  const row = attempt => page.locator('.activity-row').filter({has:page.locator(`[data-run="${attempt.id}"]`)});
  await expect(action('Pause PR', fixture.prs[0])).toHaveCount(0);
  await page.locator('#overview-filters summary').click();
  await page.locator('#overview-latest').uncheck();
  await page.locator('#overview-filters summary').click();
  const path = `/api/repos/${pr.repo}/prs/${pr.number}`;
  await page.route('**' + path + '/*', async route => {
    const paused = route.request().url().endsWith('/pause');
    pr.paused = run.pr_paused = earlier.pr_paused = paused;
    await route.fulfill({json:{paused, github_actions_pending:false, github_actions:null}});
  });
  await row(earlier).getByRole('button',{name:/^Pause PR/}).click();
  await expect(action('Resume PR')).toHaveCount(2);
  await expect(action('Pause PR',fixture.prs[2])).toBeEnabled();
  await page.goto(new URL('?view=overview', page.url()).href);
  await expect(row(run)).toContainText('PR paused');
  await row(run).getByRole('button',{name:/^Resume PR/}).click();
  await expect(row(run).getByRole('button',{name:/^Pause PR/})).toBeEnabled();
  expect(fixture.requests.filter(r=>r.method==='POST').map(r=>r.path)).toEqual([path+'/pause',path+'/resume']);
  expect(fixture.requests.filter(r=>r.path==='/api/prs')).toHaveLength(0);
});

test('pause preserves partial hosted sync and clears it after retry', async ({page}) => {
  const fixture=makeFixture(), pr=fixture.prs[0];
  fixture.state.repos[0].config.github_actions_pause=true;
  await openDashboard(page,{fixture,query:'?view=prs'});
  let requests=0;
  await page.route('**/prs/*/pause',async route=>{
    pr.paused=true; pr.github_actions_pending=++requests===1;
    await route.fulfill({json:{paused:true,github_actions_pending:pr.github_actions_pending,
      github_actions:{label_synced:!pr.github_actions_pending,errors:pr.github_actions_pending?['Hosted sync refused']:[]}}});
  });
  await page.locator('#pr-inspector').getByRole('button',{name:/^Pause PR/}).click();
  await expect(page.locator('#pr-inspector')).toContainText('GitHub synchronization pending');
  await page.locator('#pr-inspector').getByRole('button',{name:/^Retry GitHub sync/}).click();
  await expect(page.locator('#pr-inspector')).not.toContainText('synchronization pending');
  expect(requests).toBe(2);
});

test('run preview uses the same recorded intervals as the full investigator', async ({page}) => {
  const fixture = makeFixture(), run = fixture.runs[0];
  run.finished = null;
  run.steps = [
    {name:'Checkout',state:'success',started:100,finished:110},
    {name:'Incomplete sample',state:'running',started:110},
    {name:'Reversed sample',state:'failure',started:150,finished:120},
  ];
  await page.setViewportSize({width:1440,height:900});
  await openDashboard(page,{fixture});
  const detail = page.locator('#overview-inspector');
  await expect(detail.locator('.timing-item rect')).toHaveCount(1);
  await expect(detail.locator('.timing-value')).toHaveText(['0m 10s','Unmeasured','Unmeasured']);
  await expect(detail.locator('.evidence-top').filter({hasText:'Check timings'})).toContainText('Unmeasured');
});

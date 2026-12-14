const {navigate}=require('./manage-navigation.cjs');
const {test, expect, openDashboard, makeFixture} = require('./fixture.cjs');

async function openRepo(page, name) {
  await navigate(page,'repositories');
  await page.getByRole('button',{name:'Configure '+name,exact:true}).click();
  return page.locator('#settings');
}

test('scoped removal requires confirmation and keeps the other scope', async ({page}) => {
  const fixture = makeFixture();
  fixture.state.repos[0].secrets = ['ci:FIXTURE_KEY','review:FIXTURE_KEY'];
  await openDashboard(page,{fixture});
  const settings = await openRepo(page,'example/atlas');
  await settings.locator('#secret-list code').click();
  const deletions=[];
  await page.route('**/secrets/ci/FIXTURE_KEY',async route=>{
    deletions.push(route.request().method());await route.fulfill({json:{ok:true}});
  });
  const remove = settings.getByRole('button',{name:'Remove CI credential FIXTURE_KEY'});
  await remove.click();await page.locator('#confirmation-cancel').click();expect(deletions).toHaveLength(0);
  await remove.click();await page.locator('#confirmation-accept').click();
  await expect(settings.locator('#ci-credential-result')).toContainText('Removed FIXTURE_KEY');
  expect(deletions).toEqual(['DELETE']);
  await expect(settings.locator('#review-secret-list code')).toHaveText('FIXTURE_KEY');
  await expect(settings.locator('#secret-choice')).toBeFocused();
});

test('watched repository preserves workflow selection through discovery failure and draft changes', async ({page})=>{
  const fixture=makeFixture(), repo=fixture.state.repos[1];
  repo.config.workflows=['.github/workflows/ci.yml'];
  let payload;
  await openDashboard(page,{fixture, setup:async page=>{
    await page.route('**/repos/example/relay/workflows',route=>route.fulfill({status:503,json:{detail:'Discovery pending'}}));
    await page.route('**/repos/example/relay',async route=>{payload=route.request().postDataJSON();await route.fulfill({json:{ok:true}});});
  }});
  const settings=await openRepo(page,'example/relay');
  await expect(settings.getByRole('radio',{name:'Watch',exact:true})).toBeChecked();
  await settings.getByRole('radio',{name:'Run local checks'}).check();
  await settings.getByRole('radio',{name:'Off',exact:true}).check();
  await settings.getByRole('radio',{name:'Run local checks'}).check();
  await expect(settings.locator('#repo-draft')).toContainText('Mode');
  await settings.getByRole('button',{name:'Save repository settings'}).click();
  await expect(settings).not.toBeVisible();
  expect(payload).toMatchObject({enabled:true,watch_only:false,workflows:repo.config.workflows});
});

test('discarding a repo draft preserves independently saved credentials',async({page})=>{
  const fixture=makeFixture(), repo=fixture.state.repos[0];
  await openDashboard(page,{fixture,setup:async page=>{
    await page.route('**/repos/example/atlas/secrets',async route=>{
      repo.secrets=['ci:FIXTURE_KEY'];await route.fulfill({json:{ok:true}});
    });
  }});
  const settings=await openRepo(page,'example/atlas');
  await settings.locator('#repo-timeout').fill('4');
  await settings.locator('#secret-name').fill('FIXTURE_KEY');
  await settings.locator('#secret-value').fill('fixture-only');
  await settings.getByRole('button',{name:'Save CI credential',exact:true}).click();
  await expect(settings.locator('#repo-draft')).toContainText('Saved separately');
  await settings.getByRole('button',{name:'Close',exact:true}).last().click();
  await page.locator('#confirmation-accept').click();
  await expect(settings).not.toBeVisible();
  await openRepo(page,'example/atlas');
  await expect(settings.locator('#secret-list code')).toHaveText('FIXTURE_KEY');
  await expect(settings.locator('#repo-timeout')).toHaveValue('120');
});

test('repeated saves issue one request while the repository change is pending',async({page})=>{
  let release, saves=0;
  await openDashboard(page,{setup:async page=>{
    await page.route('**/repos/example/relay',async route=>{
      saves++;
      await new Promise(resolve=>{release=resolve;});
      await route.fulfill({json:{ok:true}});
    });
  }});
  const settings=await openRepo(page,'example/relay');
  await settings.locator('#settings-form').evaluate(form=>{
    form.requestSubmit();form.requestSubmit();form.requestSubmit();
  });
  await expect.poll(()=>typeof release).toBe('function');
  await expect(settings.locator('#repo-save')).toBeDisabled();
  release();
  await expect(settings).not.toBeVisible();
  expect(saves).toBe(1);
});

test('discovery preserves an unlisted saved workflow until it is explicitly removed', async ({page}) => {
  const fixture = makeFixture(), repo = fixture.state.repos[0];
  const missing = '.github/workflows/legacy.yml';
  repo.config.workflows = ['.github/workflows/ci.yml',missing];
  const writes = [];
  await openDashboard(page,{fixture,setup:async page => {
    await page.route('**/api/repos/example/atlas',route => {
      const body = route.request().postDataJSON();
      writes.push(body.workflows);
      repo.config.workflows = body.workflows;
      return route.fulfill({json:{ok:true}});
    });
  }});
  const settings = await openRepo(page,'example/atlas');
  const preserved = settings.getByRole('checkbox',{name:new RegExp('legacy[.]yml')});
  await expect(preserved).toBeChecked();
  await settings.locator('#repo-timeout').fill('5');
  await expect(settings.locator('#repo-draft')).not.toContainText('Workflows');
  await settings.getByRole('button',{name:'Save repository settings'}).click();
  await expect(settings).toBeHidden();
  expect(writes[0]).toEqual(['.github/workflows/ci.yml',missing]);
  await openRepo(page,'example/atlas');
  await preserved.uncheck();
  await expect(settings.locator('#repo-draft')).toContainText('Workflows');
  await settings.getByRole('button',{name:'Save repository settings'}).click();
  await expect(settings).toBeHidden();
  expect(writes[1]).toEqual(['.github/workflows/ci.yml']);
});

test('repository can require a passing mergeCraft review before CI', async ({page}) => {
  let payload;
  await openDashboard(page,{setup:async page=>{
    await page.route('**/api/repos/example/atlas',route=>{
      payload=route.request().postDataJSON();
      return route.fulfill({json:{ok:true}});
    });
  }});
  const settings=await openRepo(page,'example/atlas');
  await settings.getByRole('button',{name:'mergeCraft',exact:true}).click();
  const section=settings.locator('#repo-mergecraft');
  await section.locator('#repo-review').check();
  await section.locator('#repo-ci-requires-review').check();
  await expect(section.locator('#repo-publish-workflow-review')).toBeVisible();
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect(payload).toMatchObject({review:true,ci_requires_review:true});
});

test('repository backup CI loads its grace period and saves the primary workflow',async({page})=>{
  const fixture=makeFixture(), repo=fixture.state.repos[0];
  Object.assign(repo.config,{backup_workflow:'ci.yml',backup_delay_minutes:7});
  let saved;
  await openDashboard(page,{fixture,setup:async page=>{
    await page.route('**/api/repos/example/atlas',route=>{
      saved=route.request().postDataJSON();return route.fulfill({json:{ok:true}});
    });
  }});
  const settings=await openRepo(page,'example/atlas');
  await expect(settings.getByRole('radio',{name:'Backup CI',exact:true})).toBeChecked();
  const workflow=settings.getByLabel('Hosted workflow filename');
  await expect(workflow).toHaveValue('ci.yml');
  await expect(settings.getByLabel('Grace period (minutes)')).toHaveValue('7');
  await workflow.fill('checks.yml');
  await expect(settings.locator('#repo-draft')).toContainText('Backup CI');
  await settings.getByRole('button',{name:'Save repository settings'}).click();
  await expect(settings).not.toBeVisible();
  expect(saved).toMatchObject({enabled:true,watch_only:false,backup_workflow:'checks.yml',backup_delay_minutes:7});
});


test('watch can switch to backup and then immediate local CI',async({page})=>{
  const fixture=makeFixture(), repo=fixture.state.repos[1], writes=[];
  repo.config.workflows=['.github/workflows/ci.yml'];
  await openDashboard(page,{fixture,setup:async page=>{
    await page.route('**/api/repos/example/relay',route=>{
      const config=route.request().postDataJSON();writes.push(config);
      Object.assign(repo,{enabled:config.enabled,config});
      return route.fulfill({json:{ok:true}});
    });
  }});
  const settings=await openRepo(page,repo.name);
  await settings.getByRole('radio',{name:'Backup CI',exact:true}).check();
  const workflow=settings.getByLabel('Hosted workflow filename');
  await workflow.fill('');
  await settings.getByRole('button',{name:'Save repository settings'}).click();
  expect(writes).toHaveLength(0);
  await workflow.fill('ci.yml');
  await settings.getByRole('button',{name:'Save repository settings'}).click();
  await expect(settings).not.toBeVisible();
  expect(writes[0]).toMatchObject({enabled:true,watch_only:false,backup_workflow:'ci.yml'});
  await openRepo(page,repo.name);
  await expect(settings.getByRole('radio',{name:'Backup CI',exact:true})).toBeChecked();
  await settings.getByRole('radio',{name:'Run local checks'}).check();
  await expect(workflow).toBeHidden();
  await settings.getByRole('button',{name:'Save repository settings'}).click();
  await expect(settings).not.toBeVisible();
  expect(writes[1]).toMatchObject({enabled:true,watch_only:false,backup_workflow:''});
});

const PIPELINES = [
  ['empty', [], 'base config'],
  ['v1', [[{label: 'Primary', model: 'openai/gpt-5', credential: 'OPENAI_API_KEY'}]], 'my-ci pipeline · 1 reviewer'],
  ['v2', [{
    name: 'security', label: 'Security', after: null, lens: 'security', required: false,
    timeoutSeconds: 300,
    chain: [{label: 'Primary', model: 'anthropic/claude-sonnet', credential: 'ANTHROPIC_API_KEY'}],
  }], 'my-ci pipeline · 1 reviewer'],
];

for (const [name, pipeline, sentence] of PIPELINES) {
  test.skip(`the dialog keeps the summary and link and shows no editor for a ${name} pipeline [green after W4]`, async ({ page }) => {
    const fixture = makeFixture();
    const repo = fixture.state.repos[0];
    repo.config.review = true;
    repo.config.review_pipeline = JSON.parse(JSON.stringify(pipeline));
    await openDashboard(page, {fixture, query: '?view=repositories'});
    const settings = await openRepo(page, 'example/atlas');
    const summary = settings.locator('#repo-mergecraft-summary');
    await expect(summary).toBeVisible();
    await expect(summary).toContainText(sentence);
    const link = settings.locator('#repo-mergecraft-edit');
    await expect(link).toBeVisible();
    await expect(link).toContainText('Edit in mergeCraft');
    await expect(link).toHaveAttribute('data-mergecraft-repo', 'example/atlas');
    await expect(link).toHaveAttribute('href', /view=mergecraft/);
    await expect(settings.locator('#pipeline-graph')).toHaveCount(0);
    await expect(settings.locator('#add-reviewer')).toHaveCount(0);
    await expect(settings.locator('#slot-editor')).toHaveCount(0);
    await expect(settings).not.toContainText('Reviewer pipeline');
    await expect(settings.getByRole('button', {name: 'Add reviewer'})).toHaveCount(0);
  });

  test.skip(`a dialog save omits both pipeline keys and keeps the stored ${name} pipeline [green after W4]`, async ({ page }) => {
    const fixture = makeFixture();
    const repo = fixture.state.repos[0];
    repo.config.review = true;
    repo.config.review_pipeline = JSON.parse(JSON.stringify(pipeline));
    const original = JSON.parse(JSON.stringify(pipeline));
    let payload;
    await openDashboard(page, {fixture, setup: async page => {
      await page.route('**/api/repos/example/atlas', async route => {
        payload = route.request().postDataJSON();
        if (Object.hasOwn(payload, 'review_pipeline')) repo.config.review_pipeline = payload.review_pipeline;
        await route.fulfill({json: {ok: true}});
      });
    }});
    const settings = await openRepo(page, 'example/atlas');
    await settings.getByRole('button', {name: 'Save repository settings'}).click();
    await expect(settings).not.toBeVisible();
    expect(payload).toBeTruthy();
    expect(payload.review_pipeline).toBeUndefined();
    expect(payload.review_key_updates).toBeUndefined();
    expect(repo.config.review_pipeline).toEqual(original);
  });
}

test('a pipeline the dialog cannot express is edited in the tab and saved without it', async ({page}) => {
  const fixture = makeFixture(), repo = fixture.state.repos[0];
  repo.config.review = true;
  repo.config.review_pipeline = [
    {name: 'reviewer', label: 'Primary', after: null, lens: null, required: true,
      timeoutSeconds: null, chain: [{label: 'Primary', model: 'openai/gpt-5', credential: 'OPENAI_API_KEY'}]},
    {name: 'security', label: 'Security', after: 'reviewer', lens: 'security', required: false,
      timeoutSeconds: 300, chain: [{label: 'Primary', model: 'anthropic/claude-sonnet', credential: 'ANTHROPIC_API_KEY'}]},
  ];
  let payload;
  await openDashboard(page, {fixture, setup: async page => {
    await page.route('**/api/repos/example/atlas', async route => {
      payload = route.request().postDataJSON();
      await route.fulfill({json: {ok: true}});
    });
  }});
  const settings = await openRepo(page, 'example/atlas');
  await expect(settings.locator('#add-reviewer')).toBeHidden();
  await expect(settings.locator('#pipeline-graph')).toBeHidden();
  await expect(settings.locator('#repo-mergecraft-edit')).toBeVisible();
  await settings.getByRole('button', {name: 'Save repository settings'}).click();
  await expect(settings).not.toBeVisible();
  expect(payload).toBeTruthy();
  expect(payload.review_pipeline).toBeUndefined();
  expect(payload.review_key_updates).toBeUndefined();
});

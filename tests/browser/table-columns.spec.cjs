const {test, expect, makeFixture, openDashboard} = require('./fixture.cjs');
const {navigate} = require('./manage-navigation.cjs');

const table = (page,id) => page.locator('table[data-column-table="'+id+'"]');
const picker = (page,id) => page.locator('column-picker[for="'+id+'"]');

async function openPicker(page,id) {
  const menu = picker(page,id);
  await menu.locator('summary').click();
  const box = await menu.locator('.column-options').boundingBox();
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(page.viewportSize().width + 1);
  return menu;
}

test('historical run fields return by default and preferences survive reload independently',async ({page})=>{
  const fixture = await openDashboard(page);
  const original = ['repository','result','checks','branch','trigger','workflow','created','started','finished','queue','duration','cpu','memory','commit','actions'];
  const headers = id => table(page,id).locator('thead [data-field]:visible').evaluateAll(els=>els.map(el=>el.dataset.field));
  await expect.poll(()=>headers('overview')).toEqual(original);
  const menu = await openPicker(page,'overview');
  await expect(menu.getByRole('checkbox',{name:'Repository / PR',exact:true})).toBeDisabled();
  await menu.getByLabel('Workflow source').uncheck();
  await menu.getByLabel('Run ID').check();
  await menu.getByLabel('Reporting method').check();
  await menu.locator('summary').press('Escape');
  await expect(table(page,'overview').locator('tbody [data-field=id]').first()).toHaveText(fixture.runs[0].id);
  await page.reload();
  await expect(table(page,'overview').locator('thead [data-field=workflow]')).toBeHidden();
  await expect(table(page,'overview').locator('thead [data-field=id]')).toBeVisible();
  await table(page,'overview').getByRole('button',{name:'Sort by Result',exact:true}).click();
  await expect(page.locator('#overview-sort')).toHaveValue('result');
  await expect(page.locator('#overview-order')).toHaveValue('asc');
  await navigate(page,'runs');
  await expect.poll(()=>headers('runs')).toEqual(original);
  await page.locator('#history-group').check();
  const history = await openPicker(page,'runs');
  await history.getByRole('button',{name:'Compact'}).click();
  await expect(table(page,'runs').locator('.ledger-group th').first()).toHaveAttribute('colspan','6');
  await history.getByRole('button',{name:'Show all'}).click();
  await expect(table(page,'runs').locator('.ledger-group th').first()).toHaveAttribute('colspan','17');
  await history.getByRole('button',{name:'Reset'}).click();
  await expect.poll(()=>headers('runs')).toEqual(original);
});

test('columns are available in every remaining view and both analytics tables',async ({page})=>{
  const fixture = makeFixture();
  fixture.state.integrations.agent_access = true;
  await openDashboard(page,{fixture,setup:p=>p.route('**/api/agent-tokens',r=>r.fulfill({json:[{id:'fixture-id',name:'Fixture agent',scopes:['read']}]}))});
  for (const [view,id,key,label,value] of [
    ['prs','prs','head','Head SHA',fixture.prs[0].head],
    ['repositories','repos','workflows','Workflows','.github/workflows/ci.yml'],
    ['logs','logs','job','Job','unit'],
    ['execution','capacity','total','Host total','12 cores'],
    ['analytics','usage','unmeasured','Unmeasured runs','2'],
    ['analytics','daily','unmeasured','Unmeasured runs','2'],
    ['preferences','tokens','id','Token ID','fixture-id'],
  ]) {
    if (id === 'daily') await page.getByText('Daily measurements',{exact:true}).click();
    else await navigate(page,view);
    const grid = table(page,id);
    await expect(grid).toBeVisible();
    if (id === 'prs') {
      await expect(grid.locator('thead th:visible')).toHaveCount(11);
      await expect(grid.locator('tbody [data-field=state]').first()).toContainText('contributor');
    }
    const header = grid.locator('thead [data-field="'+key+'"]');
    await expect(header).toBeHidden();
    const menu = await openPicker(page,id);
    await menu.getByRole('checkbox',{name:label,exact:true}).check();
    await menu.locator('summary').click();
    await expect(header).toBeVisible();
    const cells = grid.locator('tbody [data-field="'+key+'"]');
    await expect(id === 'daily' ? cells.last() : cells.first()).toContainText(value);
    const width = await page.evaluate(()=>document.documentElement.scrollWidth);
    expect(width,view).toBeLessThanOrEqual(page.viewportSize().width + 1);
  }
});

test('run evidence tables can be personalized without losing the attempt',async ({page})=>{
  const fixture = makeFixture(), run = fixture.runs[0];
  await openDashboard(page,{fixture,query:'?run='+run.id,setup:p=>p.route('**/api/runs/*/reports',r=>r.fulfill({json:{review:{record:{profile:{complete:true,mcp:{read:{calls:2,seconds:1.25,errors:0}}}}}}}))});
  const steps = await openPicker(page,'steps');
  await steps.getByLabel('Phase',{exact:true}).check();
  await steps.locator('summary').click();
  await expect(table(page,'steps').locator('tbody [data-field=phase]').first()).toHaveText('checkout');
  await page.locator('#run-output-panel > summary').click();
  const events = await openPicker(page,'events');
  await events.getByLabel('Job',{exact:true}).uncheck();
  await events.locator('summary').click();
  await expect(table(page,'events').locator('tbody [data-field=message]').first()).toContainText('invoice');
  await expect(table(page,'events').locator('thead [data-field=job]')).toBeHidden();
  await page.locator('#run-reports-panel > summary').click();
  await page.locator('[data-disclosure=profile] > summary').click();
  const profile = await openPicker(page,'profile');
  await profile.getByLabel('Errors').uncheck();
  await expect(table(page,'profile').locator('thead [data-field=errors]')).toBeHidden();
  await expect(page.locator('#run-detail')).toHaveAccessibleName(run.title);
});

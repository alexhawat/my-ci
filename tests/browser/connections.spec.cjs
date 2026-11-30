const {test,expect,openDashboard,makeFixture}=require('./fixture.cjs');
const {navigate}=require('./manage-navigation.cjs');

test('connections load once and ordinary polls preserve a one-time token and focus',async({page})=>{
  const fixture=makeFixture(), tokens=[];
  fixture.state.integrations.agent_access=true;
  let created=0;
  const marker='fixture-only-token-display';
  await page.clock.install();
  await openDashboard(page,{fixture,setup:async page=>{
    await page.route('**/api/agent-tokens',async route=>{
      if(route.request().method()==='POST'){
        created++;tokens.push({id:'fixture-id',scopes:['read'],name:'Fixture agent',created:fixture.state.last_poll});
        return route.fulfill({json:{token:marker}});
      }
      return route.fulfill({json:tokens});
    });
  }});
  await navigate(page,'preferences');
  await expect(page.locator('#agent-access-status')).toContainText('Fixture connection');
  await page.locator('#agent-token-name').fill('Fixture agent');
  await page.locator('#agent-token-form').evaluate(form=>{form.requestSubmit();form.requestSubmit();});
  await expect(page.locator('#agent-token-value')).toHaveText(marker);
  expect(created).toBe(1);
  await page.locator('#copy-agent-token').focus();
  await page.clock.fastForward(11000);
  await expect(page.locator('#copy-agent-token')).toBeFocused();
  expect(fixture.requests.filter(r=>r.path==='/api/agent-access')).toHaveLength(1);
  expect(await page.evaluate(value=>location.href.includes(value)||JSON.stringify(localStorage).includes(value)||JSON.stringify(sessionStorage).includes(value),marker)).toBe(false);
  await navigate(page,'overview');
  await expect(page.locator('#agent-token-value')).toBeEmpty();
  await navigate(page,'preferences');
  await expect(page.locator('#agent-token-once')).toBeHidden();
  await expect(page.locator('#agent-token-list')).toContainText('Fixture agent');
});

test('partial agent connection and scoped revoke keep the token table usable',async({page})=>{
  const fixture=makeFixture();fixture.state.integrations.agent_access=true;
  const record={id:'fixture-id',name:'Runner fixture',scopes:['read'],created:fixture.state.last_poll};
  let revocations=0;
  await openDashboard(page,{fixture,setup:async page=>{
    await page.route('**/api/agent-access',route=>route.fulfill({status:503,json:{detail:'Tailnet unavailable'}}));
    await page.route('**/api/agent-tokens',route=>route.fulfill({json:[record]}));
    await page.route('**/api/agent-tokens/fixture-id',route=>{revocations++;record.revoked=true;return route.fulfill({json:{ok:true}});});
  }});
  await navigate(page,'preferences');
  await expect(page.locator('#agent-access-status')).toContainText('Tailnet unavailable');
  const button=page.getByRole('button',{name:'Revoke token Runner fixture'});
  await button.click();await page.locator('#confirmation-cancel').click();expect(revocations).toBe(0);
  await button.click();await page.locator('#confirmation-accept').click();
  await expect(page.locator('#agent-token-list')).toContainText('Revoked');
  expect(revocations).toBe(1);
  await expect(page.locator('#refresh-agent')).toBeFocused();
});

test('GitHub App fallback and removing mergeCraft describe local consequences',async({page})=>{
  const fixture=makeFixture();fixture.state.repos[0].config.review=true;
  fixture.state.github_app={app_id:'12',name:'Example app'};
  const updates=[];
  await openDashboard(page,{fixture,setup:async page=>{
    await page.route('**/api/integrations',route=>{
      updates.push(route.request().postDataJSON());Object.assign(fixture.state.integrations,updates.at(-1));
      return route.fulfill({json:{integrations:fixture.state.integrations,review_turned_off:['example/atlas']}});
    });
  }});
  await navigate(page,'preferences');
  await expect(page.locator('#reporting-status')).toContainText('Example app');
  await expect(page.locator('#reporting-status')).toContainText('example-operator');
  await page.locator('#integration-mergecraft').click();
  await expect(page.locator('#confirmation-message')).toContainText('example/atlas');
  await page.locator('#confirmation-cancel').click();
  await expect(page.locator('#integration-mergecraft')).toBeChecked();
  expect(updates).toEqual([]);
  await page.locator('#integration-mergecraft').click();await page.locator('#confirmation-accept').click();
  await expect(page.locator('#integration-result')).toContainText('Review turned off in example/atlas');
  expect(updates).toEqual([{mergecraft:false}]);
});

test('a refused App connection keeps the chosen file for retry and a successful connection clears it', async ({page}) => {
  let attempts = 0;
  await openDashboard(page,{query:'?view=preferences',setup:async page => {
    await page.route('**/api/github-app',route => {
      attempts++;
      return attempts === 1
        ? route.fulfill({status:503,json:{detail:'Validation unavailable'}})
        : route.fulfill({json:{name:'Fixture App'}});
    });
  }});
  await page.locator('#reporting-setup summary').click();
  const picker = page.locator('#app-key');
  await page.locator('#app-id').fill('123');
  await picker.setInputFiles({name:'test.pem',mimeType:'text/plain',buffer:Buffer.from('fixture-only sample file')});
  await page.locator('#app-connect').click();
  await expect(page.locator('#app-result')).toHaveText('Validation unavailable');
  expect(await picker.evaluate(input => input.files[0]?.name)).toBe('test.pem');
  await page.locator('#app-connect').click();
  await expect(page.locator('#app-result')).toContainText('Connected Fixture App');
  await expect(picker).toHaveValue('');
  expect(attempts).toBe(2);
});

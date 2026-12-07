const {test, expect, makeFixture, openDashboard}=require('./fixture.cjs');

test('incident banner links the advisory and PR details show the observed symptom',async({page})=>{
  const fixture=makeFixture();
  fixture.state.github_status={checked:Date.now()/1000,stale:false,incidents:[
    {id:'test123',name:'Delayed workflows',status:'monitoring',components:['Actions']},
  ]};
  fixture.prs[0].github_incident_notes=['Hosted Actions checks are queued · Possible impact from Delayed workflows'];
  await openDashboard(page,{fixture,query:'?view=prs'});
  const banner=page.getByRole('complementary',{name:'GitHub Status'});
  await expect(banner.getByRole('link',{name:'Delayed workflows'})).toHaveAttribute('href','https://www.githubstatus.com/incidents/test123');
  await expect(page.locator('#pr-inspector')).toContainText('Hosted Actions checks are queued');
});

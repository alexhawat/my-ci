const {test, expect, makeFixture, openDashboard}=require('./fixture.cjs');
const {lowestContrast}=require('./contrast.cjs');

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

for (const theme of ['light','dark']) {
  test(`stale status notice sits in the page flow in the ${theme} theme`,async({page})=>{
    const fixture=makeFixture();
    fixture.state.github_status={checked:Date.now()/1000-7200,stale:true,incidents:[
      {id:'test123',name:'Delayed workflows',status:'monitoring',components:['Actions']},
    ]};
    await page.emulateMedia({colorScheme:theme});
    await openDashboard(page,{fixture});
    const banner=page.getByRole('complementary',{name:'GitHub Status'});
    await expect(banner).toContainText('current status unavailable');
    await expect(page.locator('#overview')).toBeVisible();
    const layout=await banner.evaluate(panel=>{
      const rect=element=>element.getBoundingClientRect();
      const box=rect(panel), main=rect(panel.parentElement);
      const overlaps=[...document.querySelectorAll('.app-bar, .app-main > *')]
        .filter(element=>element!==panel && element.checkVisibility())
        .filter(element=>{
          const other=rect(element);
          return other.left<box.right && other.right>box.left && other.top<box.bottom && other.bottom>box.top;
        }).map(element=>element.id || element.className);
      return {overlaps,inside:box.left>=main.left && box.right<=main.right,
        scrolls:document.documentElement.scrollWidth>document.documentElement.clientWidth};
    });
    expect(layout).toEqual({overlaps:[],inside:true,scrolls:false});
    // A trial click fails when another element would receive the pointer.
    await page.getByRole('link',{name:'my-ci home'}).click({trial:true});
    await page.locator('#overview [data-scope="all"]').click({trial:true});
    const contrast=await page.evaluate(lowestContrast,'#github-incidents');
    expect(contrast.ratio,contrast.sample).toBeGreaterThanOrEqual(4.5);
  });
}

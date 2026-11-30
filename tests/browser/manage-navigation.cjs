async function navigate(page,name) {
  const nav=page.locator('#primary-nav');
  if(!(await nav.count())) {
    await page.locator(`.nav[data-view="${name}"]`).click();
    return;
  }
  const target=nav.locator(`[data-view="${name}"]`);
  if(await page.locator('#menu-toggle').isVisible() && !(await nav.isVisible())) await page.locator('#menu-toggle').click();
  if(!(await target.isVisible())) await nav.locator('#admin-menu summary').click();
  await target.click();
}
module.exports={navigate};

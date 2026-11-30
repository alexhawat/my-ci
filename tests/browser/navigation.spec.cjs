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
  await page.locator('#primary-nav a[data-view="prs"]').click();
  await expect(page.locator('#heading')).toBeFocused();
  await expect(page.locator('#primary-nav a[aria-current="page"]')).toHaveAttribute('data-view','prs');
  await page.goBack();
  await expect(page.locator('#runs')).toBeVisible();
  await page.goForward();
  await expect(page.locator('#prs')).toBeVisible();
});

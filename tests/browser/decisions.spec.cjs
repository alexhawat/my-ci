const { test, expect, openDashboard } = require('./fixture.cjs');

test('overview shows the needs a decision lane above latest runs', async ({page}) => {
  await openDashboard(page, {query: '?view=overview'});
  const lane = page.locator('#needs-decision');
  await expect(lane).toBeVisible();
  await expect(lane).toContainText('Needs a decision');
  await expect(lane).toContainText('mergeCraft blocking');
  const recent = page.locator('#recent-runs');
  const laneBox = await lane.boundingBox();
  const recentBox = await recent.boundingBox();
  expect(laneBox.y).toBeLessThan(recentBox.y);
});
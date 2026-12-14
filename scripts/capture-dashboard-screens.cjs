#!/usr/bin/env node
/** Capture dashboard screenshots via the browser-test fixture (no live backend). */
const { chromium } = require('@playwright/test');
const { mkdir } = require('node:fs/promises');
const path = require('node:path');
const { openDashboard } = require('../tests/browser/fixture.cjs');

async function main() {
  const outDir = process.argv[2];
  if (!outDir) {
    console.error('Usage: node scripts/capture-dashboard-screens.cjs <output-dir>');
    process.exit(1);
  }
  await mkdir(outDir, { recursive: true });

  const views = ['overview', 'prs', 'runs', 'repositories', 'logs', 'execution', 'analytics'];
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  await openDashboard(page);

  for (const view of views) {
    await page.goto('https://dashboard.example.com/?view=' + view);
    await page.locator('#' + view).waitFor({ state: 'visible' });
    await page.waitForTimeout(200);
    await page.screenshot({ path: path.join(outDir, `${view}.png`), fullPage: true });
  }

  await browser.close();
  console.log('Wrote', views.length, 'screenshots to', path.resolve(outDir));
}

main().catch(err => { console.error(err); process.exit(1); });
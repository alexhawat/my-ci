#!/usr/bin/env node
/** Record a short status transition clip (WebM) via the browser fixture. */
const { chromium } = require('@playwright/test');
const { mkdir } = require('node:fs/promises');
const path = require('node:path');
const { openDashboard, makeFixture } = require('../tests/browser/fixture.cjs');

async function main() {
  const outDir = process.argv[2] || '/opt/cursor/artifacts/dashboard-motion-after';
  await mkdir(outDir, { recursive: true });
  const fixture = makeFixture();
  let polls = 0;
  const browser = await chromium.launch();
  const context = await browser.newContext({
    viewport: { width: 1280, height: 720 },
    recordVideo: { dir: outDir, size: { width: 1280, height: 720 } },
  });
  const page = await context.newPage();
  await openDashboard(page, {
    fixture,
    setup: async pg => {
      await pg.route('**/api/state', async route => {
        polls += 1;
        if (polls >= 2) {
          const run = fixture.state.latest_runs[1];
          run.state = 'success';
          run.finished = Math.floor(Date.now() / 1000);
          run.checks_summary = 'All checks passed';
        }
        await route.fulfill({ json: fixture.state });
      });
    },
  });
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await page.waitForTimeout(400);
  await page.locator('#sync').click();
  await page.waitForTimeout(1200);
  const video = page.video();
  await page.close();
  const recorded = video ? await video.path() : null;
  await context.close();
  await browser.close();
  if (recorded) {
    const webm = path.join(outDir, 'status-transition.webm');
    const { rename } = require('node:fs/promises');
    await rename(recorded, webm);
    console.log('Wrote', webm);
  }
}

main().catch(err => { console.error(err); process.exit(1); });
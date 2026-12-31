// The Lanes screen and the rules editor, over the synthetic lanes
// payload in fixture.cjs. Writes end at handlers registered here; any other mutation
// fails the test through the fixture's audit.
const {test, expect, openDashboard, makeLanesFixture, makeLiveLanesFixture, PAUSE_REASON, exampleLane, lanePr} = require('./fixture.cjs');
const {navigate} = require('./manage-navigation.cjs');
const {lowestContrast} = require('./contrast.cjs');

const REPO = 'example/atlas';
const SENTENCE = 'Pull requests by dependabot[bot], or labelled refactor, go to dep_test; promoted to main every 6 hours; fixing on, 3 attempts';
const PENDING = 'requested; applies at the next pass';
const TITLE_ONLY = "Title and branch name are written by the pull request's author; add an author or a label";

const panel = page => page.locator(`#lanes .lane-panel[data-repo="${REPO}"][data-lane="deps"]`);
const group = (page, state) => panel(page).locator(`.lane-group[data-state="${state}"]`);
const row = (page, number) => panel(page).locator(`.lane-pr[data-number="${number}"]`);
const writes = fixture => fixture.requests.filter(r => r.method !== 'GET');
const lanePrs = fixture => fixture.lanes.repos[0].prs;

async function openLanes(page, options = {}) {
  const fixture = await openDashboard(page, {query: '?view=lanes', ...options, fixture: options.fixture || makeLanesFixture()});
  await expect(page.locator('#lanes')).toBeVisible();
  return fixture;
}

async function openRepo(page, name) {
  await navigate(page, 'repositories');
  await page.getByRole('button', {name: 'Configure ' + name, exact: true}).click();
  return page.locator('#settings');
}

test('Lanes is a top-level destination between Pull requests and Run history', async ({page}) => {
  const fixture = await openDashboard(page, {fixture: makeLanesFixture()});
  const topLevel = await page.locator('#primary-nav > a').evaluateAll(links => links.map(link => link.dataset.view));
  expect(topLevel).toEqual(['overview', 'prs', 'lanes', 'mergecraft', 'runs', 'logs']);
  await expect(page.locator('#admin-menu [data-view="lanes"]')).toHaveCount(0);
  await navigate(page, 'lanes');
  await expect(page).toHaveURL(/[?]view=lanes$/);
  await expect(page.locator('#lanes')).toBeVisible();
  await expect(page.locator('.view:visible')).toHaveCount(1);
  await expect(page.locator('#heading')).toHaveText('Lanes');
  await expect(page.locator('#heading')).toBeFocused();
  await expect(page.locator('#primary-nav a[aria-current="page"]')).toHaveAttribute('data-view', 'lanes');
  await expect(row(page, 151)).toBeVisible();
  expect(fixture.requests.some(r => r.method === 'GET' && r.path === '/api/lanes')).toBe(true);
});

test('the done-when scenario renders five groups with their PRs, reasons and controls', async ({page}) => {
  const fixture = await openLanes(page);
  await expect(page.locator('#heading')).toHaveText('Lanes');
  await expect(panel(page)).toBeVisible();
  await expect(panel(page).locator('.lane-rule')).toHaveText(SENTENCE);
  const states = await panel(page).locator('.lane-group').evaluateAll(groups => groups.map(g => g.dataset.state));
  expect(states).toEqual(['waiting', 'red', 'fixing', 'green', 'parked']);
  for (const [state, number] of [['waiting', 151], ['red', 152], ['fixing', 153], ['green', 154], ['parked', 155]]) {
    await expect(group(page, state).locator('.lane-pr')).toHaveCount(1);
    await expect(group(page, state).locator(`.lane-pr[data-number="${number}"]`)).toBeVisible();
  }
  await expect(row(page, 151)).toContainText('Bump lodash from 4.17.20 to 4.17.21');
  await expect(row(page, 151)).toContainText('dependabot[bot]');
  await expect(row(page, 151)).toContainText('checks pending or failing: unit pending');
  await expect(row(page, 151).getByRole('link', {name: `${REPO} #151`, exact: true})).toHaveAttribute('href', `https://github.com/${REPO}/pull/151`);
  await expect(row(page, 152)).toContainText('red (base-wide)');
  await expect(row(page, 152)).toContainText('waiting for the staging-branch fix #160');
  await expect(row(page, 153)).toContainText('fixing 2/3');
  await expect(row(page, 154)).toContainText('ready to merge');
  await expect(row(page, 155)).toContainText('fix budget spent');
  // Retry on the parked PR only; Release on every PR still in the lane.
  await expect(panel(page).getByRole('button', {name: /^Retry /})).toHaveCount(1);
  await expect(row(page, 155).getByRole('button', {name: `Retry for ${REPO} #155`, exact: true})).toBeVisible();
  await expect(panel(page).getByRole('button', {name: /^Release /})).toHaveCount(5);
  await expect(panel(page).getByRole('button', {name: `Pause lane deps in ${REPO}`, exact: true})).toBeVisible();
  // Promotion and attempts are not live in this payload, so their controls are not rendered.
  await expect(panel(page).locator('.lane-next-promotion')).toHaveText('Next promotion time not known yet');
  await expect(panel(page).getByRole('button', {name: /^Promote /})).toHaveCount(0);
  await expect(panel(page).locator('.lane-attempts')).toHaveCount(0);
  await expect(panel(page).locator('.lane-notice')).toHaveCount(0);
  const fits = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1);
  expect(fits, 'the Lanes view fits the viewport').toBe(true);
  expect(writes(fixture)).toEqual([]);
});

test('every control states its scope before acting, and cancel sends nothing', async ({page}) => {
  const fixture = await openLanes(page);
  const dialog = page.locator('#confirm-action'), message = page.locator('#confirmation-message');
  const cancel = async () => {
    await page.locator('#confirmation-cancel').click();
    await expect(dialog).toBeHidden();
  };
  await row(page, 155).getByRole('button', {name: `Retry for ${REPO} #155`, exact: true}).click();
  await expect(dialog).toBeVisible();
  await expect(message).toContainText(`${REPO} #155`);
  await expect(message).toContainText(/fix attempts/);
  await cancel();
  await row(page, 151).getByRole('button', {name: `Release for ${REPO} #151`, exact: true}).click();
  await expect(message).toContainText(`${REPO} #151`);
  await expect(message).toContainText('stays on dep_test');
  await expect(message).toContainText('stops tracking');
  await cancel();
  await panel(page).getByRole('button', {name: `Pause lane deps in ${REPO}`, exact: true}).click();
  await expect(message).toContainText('nothing is routed, fixed, merged or promoted');
  await cancel();
  expect(writes(fixture)).toEqual([]);
  await expect(row(page, 155)).not.toContainText(PENDING);
  await expect(group(page, 'parked').locator('.lane-pr[data-number="155"]')).toHaveCount(1);
});

test('Retry sends one request and shows it pending until the worker has applied it', async ({page}) => {
  const fixture = makeLanesFixture();
  const parked = lanePrs(fixture).find(pr => pr.number === 155);
  await page.clock.install();
  await openLanes(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}/lanes/deps/prs/155/retry`, route => {
      parked.request = 'retry';
      return route.fulfill({json: {lane: 'deps', number: 155, request: 'retry'}});
    });
  }});
  const retry = row(page, 155).getByRole('button', {name: `Retry for ${REPO} #155`, exact: true});
  await retry.click();
  await page.locator('#confirmation-cancel').click();
  expect(writes(fixture)).toEqual([]);
  await retry.click();
  await page.locator('#confirmation-accept').click();
  await expect(row(page, 155)).toContainText(PENDING);
  expect(writes(fixture).map(r => r.method + ' ' + r.path)).toEqual([`POST /api/repos/${REPO}/lanes/deps/prs/155/retry`]);
  // The POST alone is not success: the PR stays where the worker last put it.
  await expect(group(page, 'parked').locator('.lane-pr[data-number="155"]')).toHaveCount(1);
  await expect(row(page, 155).getByRole('button', {name: /^Retry /})).toHaveCount(0);
  await page.clock.runFor(5100);
  await expect(row(page, 155)).toContainText(PENDING);
  await expect(group(page, 'parked').locator('.lane-pr[data-number="155"]')).toHaveCount(1);
  // The worker consumes the request at its next pass.
  Object.assign(parked, {state: 'waiting', request: '', fix_attempts: 0, reason: 'checks pending or failing: unit pending'});
  await expect.poll(async () => {
    await page.clock.runFor(5100);
    return group(page, 'waiting').locator('.lane-pr').count();
  }).toBe(2);
  await expect(group(page, 'parked')).toHaveCount(0);
  await expect(row(page, 155)).not.toContainText(PENDING);
  expect(writes(fixture)).toHaveLength(1);
});

test('Pause sends one request and the lane reads as paused only once the payload says so', async ({page}) => {
  const fixture = makeLanesFixture();
  const lane = fixture.lanes.repos[0].lanes[0];
  let answered = false;
  await page.clock.install();
  await openLanes(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}/lanes/deps/pause`, route => {
      answered = true;
      return route.fulfill({json: {lane: 'deps', paused: true}});
    });
  }});
  await panel(page).getByRole('button', {name: `Pause lane deps in ${REPO}`, exact: true}).click();
  await page.locator('#confirmation-accept').click();
  await expect.poll(() => answered).toBe(true);
  await expect(panel(page)).toContainText(PENDING);
  await expect(panel(page).getByRole('button', {name: `Resume lane deps in ${REPO}`, exact: true})).toHaveCount(0);
  lane.paused = true;
  await expect.poll(async () => {
    await page.clock.runFor(5100);
    return panel(page).getByRole('button', {name: `Resume lane deps in ${REPO}`, exact: true}).count();
  }).toBe(1);
  await expect(panel(page)).not.toContainText(PENDING);
  await expect(panel(page).locator('.lane-next-promotion')).toHaveText('Lane paused: nothing is promoted while it is paused');
  expect(writes(fixture).map(r => r.method + ' ' + r.path)).toEqual([`POST /api/repos/${REPO}/lanes/deps/pause`]);
});

test('keyboard focus on a PR row survives a poll that re-renders the board', async ({page}) => {
  const fixture = makeLanesFixture();
  await page.clock.install();
  await openLanes(page, {fixture});
  const link = row(page, 151).getByRole('link', {name: `${REPO} #151`, exact: true});
  await link.focus();
  await expect(link).toBeFocused();
  lanePrs(fixture).find(pr => pr.number === 154).reason = 'merge requested; GitHub says OPEN';
  await expect.poll(async () => {
    await page.clock.runFor(5100);
    return row(page, 154).textContent();
  }).toContain('merge requested; GitHub says OPEN');
  await expect(link).toBeFocused();
});

test('Promote now appears when the lane reports its next promotion and names source and target', async ({page}) => {
  const fixture = makeLanesFixture();
  fixture.lanes.repos[0].result.lanes.deps.next_promotion = Date.now() / 1000 + 3600;
  await openLanes(page, {fixture});
  await expect(panel(page).locator('.lane-next-promotion')).toHaveText('Next promotion in 1 h');
  await panel(page).getByRole('button', {name: `Promote lane deps in ${REPO} now`, exact: true}).click();
  const message = page.locator('#confirmation-message');
  await expect(message).toContainText('dep_test');
  await expect(message).toContainText('main');
  await page.locator('#confirmation-cancel').click();
  expect(writes(fixture)).toEqual([]);
});

test('a lane that cannot act says why at the top of its panel, in words', async ({page}) => {
  const permission = 'lanes do nothing: the GitHub login my-ci uses cannot write to example/atlas. GitHub reports READ access.';
  const fixture = makeLanesFixture({result: {checked: 1, error: permission, permission,
    lanes: {deps: {error: '', counts: {}, next_promotion: null, decisions: []}}}});
  await openLanes(page, {fixture});
  const notice = panel(page).locator('.lane-notice');
  await expect(notice).toHaveCount(1);
  await expect(notice).toHaveText(permission);
  const first = await panel(page).evaluate(el => {
    const notice = el.querySelector('.lane-notice'), groups = el.querySelector('.lane-group');
    return !!(notice.compareDocumentPosition(groups) & Node.DOCUMENT_POSITION_FOLLOWING);
  });
  expect(first, 'the notice comes before the board').toBe(true);
  await expect(group(page, 'parked')).toBeVisible();
});

test('GitHub-sourced text is shown as text, never as markup', async ({page}) => {
  // Every injected element carries data-xss, so the check cannot confuse it with the
  // screen's own markup.
  const hostile = {
    title: '<img data-xss src=x onerror="window.__laneXss=1">Bump & <b data-xss>bold</b>',
    author: '<script data-xss>window.__laneXss=2</script>',
    reason: 'checks failing: <img data-xss src=y onerror="window.__laneXss=3"> lint',
    base: 'dep_<b data-xss>test</b>',
  };
  const lane = exampleLane({staging_branch: 'dep_<img data-xss src=z>'});
  const fixture = makeLanesFixture({lane, prs: [lanePr(151, 'red', hostile), lanePr(155, 'parked', {title: '<i data-xss>x</i>'})],
    result: {checked: 1, error: 'Could not check pull requests: <img data-xss src=w>', permission: '',
      lanes: {deps: {error: '<b data-xss>lane error</b>', counts: {}, next_promotion: null, decisions: []}}}});
  await openLanes(page, {fixture});
  await expect(row(page, 151)).toContainText(hostile.title);
  await expect(row(page, 151)).toContainText(hostile.author);
  await expect(row(page, 151)).toContainText(hostile.reason);
  await expect(row(page, 155)).toContainText('<i data-xss>x</i>');
  await expect(panel(page).locator('.lane-rule')).toContainText('go to dep_<img data-xss src=z>');
  await expect(panel(page)).toContainText('Could not check pull requests: <img data-xss src=w>');
  await expect(panel(page)).toContainText('<b data-xss>lane error</b>');
  await expect(page.locator('#lanes [data-xss], #lanes script, #lanes [onerror]')).toHaveCount(0);
  await row(page, 151).getByRole('button', {name: /^Release /}).click();
  await expect(page.locator('#confirmation-message')).toContainText('dep_<img data-xss src=z>');
  await expect(page.locator('#confirm-action [data-xss]')).toHaveCount(0);
  await page.locator('#confirmation-cancel').click();
  expect(await page.evaluate(() => window.__laneXss)).toBeUndefined();
  expect(writes(fixture)).toEqual([]);
});

test('both colour schemes keep the Pull requests view\'s text contrast', async ({page}) => {
  const fixture = makeLanesFixture();
  await openDashboard(page, {fixture, query: '?view=prs'});
  for (const scheme of ['light', 'dark']) {
    await page.emulateMedia({colorScheme: scheme});
    await page.goto('https://dashboard.example.com/?view=prs');
    await expect(page.locator('html')).toHaveAttribute('data-theme', scheme);
    await expect(page.locator('#pr-list .pr-choice').first()).toBeVisible();
    const reference = await page.evaluate(lowestContrast, '#prs');
    await page.goto('https://dashboard.example.com/?view=lanes');
    await expect(row(page, 155)).toBeVisible();
    const lanes = await page.evaluate(lowestContrast, '#lanes');
    expect(lanes.ratio, `${scheme}: lowest contrast "${lanes.sample}"`).toBeGreaterThanOrEqual(Math.min(reference.ratio, 4.5));
  }
  expect(writes(fixture)).toEqual([]);
});

test('the Lanes screen links to the rules editor in the repository dialog', async ({page}) => {
  const fixture = await openLanes(page);
  await panel(page).getByRole('button', {name: `Edit lane rules for ${REPO}`, exact: true}).click();
  const settings = page.locator('#settings');
  await expect(settings).toBeVisible();
  await expect(settings.locator('#lane-settings')).toBeInViewport();
  await expect(settings.locator('#lane-rules')).toContainText(SENTENCE);
  expect(writes(fixture)).toEqual([]);
});

test('the rules editor shows the server\'s refusal of a title-only matcher beside the field', async ({page}) => {
  const fixture = makeLanesFixture();
  const saves = [];
  await openDashboard(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}`, route => {
      if (route.request().method() !== 'PUT') return route.fallback();
      saves.push(route.request().postDataJSON());
      // The dashboard's real answer to this body (FastAPI's 422 for the lane model's refusal).
      return route.fulfill({status: 422, json: {detail: [{type: 'value_error', loc: ['body', 'lanes', 1, 'match', 0],
        msg: 'Value error, ' + TITLE_ONLY, input: {title_regex: '^Bump '}, ctx: {error: {}}}]}});
    });
  }});
  const settings = await openRepo(page, REPO);
  await settings.getByRole('button', {name: 'Lanes', exact: true}).click();
  const section = settings.locator('#lane-settings');
  await expect(section.locator('#lane-advanced')).not.toHaveAttribute('open', /.*/);
  await section.getByRole('button', {name: 'Add lane', exact: true}).click();
  await section.getByRole('button', {name: 'Blank lane', exact: true}).click();
  await section.getByLabel('Lane id', {exact: true}).fill('titles');
  await section.getByLabel('Staging branch', {exact: true}).fill('title_test');
  const matcher = section.getByRole('group', {name: 'Matcher 1', exact: true});
  const field = matcher.getByLabel('Title pattern', {exact: true});
  await field.fill('^Bump ');
  await settings.locator('#repo-save').click();
  await expect.poll(() => saves.length).toBe(1);
  expect(saves[0].lanes).toHaveLength(2);
  expect(saves[0].lanes[0]).toEqual(exampleLane());
  expect(saves[0].lanes[1]).toMatchObject({id: 'titles', staging_branch: 'title_test', match: [{title_regex: '^Bump '}]});
  await expect(matcher.getByText(TITLE_ONLY, {exact: true})).toBeVisible();
  await expect(field).toHaveAttribute('aria-invalid', 'true');
  const described = await field.evaluate(el => (el.getAttribute('aria-describedby') || '').split(/\s+/)
    .map(id => document.getElementById(id)?.textContent || '').join(' '));
  expect(described).toContain(TITLE_ONLY);
  await expect(settings).toBeVisible();
  expect(saves).toHaveLength(1);
  expect(writes(fixture).map(r => r.method + ' ' + r.path)).toEqual([`PUT /api/repos/${REPO}`]);
});

test('editing a lane in the dialog saves every field of the rule, the advanced ones included', async ({page}) => {
  const fixture = makeLanesFixture();
  const saves = [];
  await openDashboard(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}`, route => {
      if (route.request().method() !== 'PUT') return route.fallback();
      saves.push(route.request().postDataJSON());
      return route.fulfill({json: {ok: true}});
    });
  }});
  const settings = await openRepo(page, REPO);
  await settings.getByRole('button', {name: 'Lanes', exact: true}).click();
  const section = settings.locator('#lane-settings');
  await expect(section.locator('#lane-rules')).toContainText(SENTENCE);
  await section.getByRole('button', {name: 'Edit lane deps', exact: true}).click();
  await expect(section.locator('#lane-effect')).toContainText('dep_test');
  await expect(section.locator('#lane-effect')).toContainText(/watch/i);
  await section.getByLabel('Fix attempts per pull request', {exact: true}).fill('2');
  await section.locator('#lane-advanced summary').click();
  // A lane saved before the setting existed has none: it reads as Off.
  const precedents = section.getByLabel('Earlier fixed failures', {exact: true});
  await expect(precedents).toHaveValue('off');
  await precedents.selectOption('shadow');
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect(saves).toHaveLength(1);
  expect(saves[0].lanes).toEqual([exampleLane({fix: {...exampleLane().fix, max_attempts: 2, precedents: 'shadow'}})]);
});

// ------------------------------------------------------------ app bar with dashboard login
test('the signed-in app bar fits with Sign out on one line and every link shown from 761 to 960 px', async ({page}) => {
  const fixture = makeLanesFixture();
  fixture.state.dashboard_auth = {enabled: true, session: true};
  // 961 and 1100: just past the range, where the links grow back to their full size.
  for (const width of [761, 768, 900, 960, 961, 1100]) {
    await page.setViewportSize({width, height: 800});
    await openDashboard(page, {fixture, query: '?view=lanes'});
    const signOut = page.locator('#logout-dashboard');
    await expect(signOut).toBeVisible();
    await expect(row(page, 151)).toBeVisible();
    const bar = await page.evaluate(() => {
      const inner = document.querySelector('.bar-inner'), box = inner.getBoundingClientRect();
      const right = box.right - parseFloat(getComputedStyle(inner).paddingRight);
      const parts = [...inner.children].filter(el => el.getClientRects().length).map(el => {
        const r = el.getBoundingClientRect();
        return {name: el.id || el.className || el.localName, left: r.left, right: r.right};
      });
      const lines = node => { const range = document.createRange(); range.selectNodeContents(node); return range.getClientRects().length; };
      const links = [...document.querySelectorAll('#primary-nav > a, #admin-menu > summary')];
      return {
        scroll: document.documentElement.scrollWidth, right, parts,
        signOutLines: lines(document.getElementById('logout-dashboard')),
        links: links.map(link => ({view: link.dataset.view || 'manage', visible: link.getClientRects().length > 0,
          top: Math.round(link.getBoundingClientRect().top), lines: lines(link)})),
        theme: document.getElementById('theme').getClientRects().length > 0,
      };
    });
    expect(bar.scroll, `${width}: page width`).toBeLessThanOrEqual(width);
    for (const part of bar.parts) expect(part.right, `${width}: ${part.name} inside the bar`).toBeLessThanOrEqual(bar.right + 0.5);
    expect(bar.signOutLines, `${width}: Sign out on one line`).toBe(1);
    expect(bar.links.map(link => link.view)).toEqual(['overview', 'prs', 'lanes', 'mergecraft', 'runs', 'logs', 'manage']);
    for (const link of bar.links) {
      expect(link.visible, `${width}: ${link.view} shown`).toBe(true);
      expect(link.lines, `${width}: ${link.view} on one line`).toBe(1);
    }
    expect(new Set(bar.links.map(link => link.top)).size, `${width}: links on one row`).toBe(1);
    expect(bar.theme, `${width}: theme select shown`).toBe(true);
  }
  expect(writes(fixture)).toEqual([]);
});

test('the signed-in app bar fits on a phone with Sign out on one line', async ({page}) => {
  const fixture = makeLanesFixture();
  fixture.state.dashboard_auth = {enabled: true, session: true};
  for (const width of [320, 375, 390]) {
    await page.setViewportSize({width, height: 800});
    await openDashboard(page, {fixture, query: '?view=lanes'});
    await expect(page.locator('#logout-dashboard')).toBeVisible();
    await expect(page.locator('#menu-toggle')).toBeVisible();
    const bar = await page.evaluate(() => {
      const button = document.getElementById('logout-dashboard'), range = document.createRange();
      range.selectNodeContents(button);
      return {scroll: document.documentElement.scrollWidth, lines: range.getClientRects().length,
        help: document.querySelector('.bar-inner > .help-toggle').getBoundingClientRect().right};
    });
    expect(bar.scroll, `${width}: page width`).toBeLessThanOrEqual(width);
    expect(bar.help, `${width}: help button inside the viewport`).toBeLessThanOrEqual(width);
    expect(bar.lines, `${width}: Sign out on one line`).toBe(1);
  }
  expect(writes(fixture)).toEqual([]);
});

// ------------------------------------------- the dialog never sends a stale pause (F1)
// The dashboard keeps each saved lane's stored `paused` (only pause and resume change it).
// These handlers answer a PUT the same way, so the screen after Save shows what the real
// dashboard would store.
function savesLikeTheDashboard(fixture, saves) {
  return async page => page.route(`**/api/repos/${REPO}`, route => {
    if (route.request().method() !== 'PUT') return route.fallback();
    const body = route.request().postDataJSON();
    saves.push(body);
    const repo = fixture.state.repos[0];
    if ('lanes' in body) {
      const stored = Object.fromEntries(repo.config.lanes.map(lane => [lane.id, lane.paused]));
      repo.config.lanes = body.lanes.map(lane => lane.id in stored ? {...lane, paused: stored[lane.id]} : lane);
      fixture.lanes.repos[0].lanes = repo.config.lanes;
    }
    return route.fulfill({json: {ok: true}});
  });
}

function pauseUnderneath(fixture) {
  // The worker, another tab or another operator pauses the lane while the dialog is open.
  const repo = fixture.state.repos[0];
  repo.config.lanes = repo.config.lanes.map(lane => ({...lane, paused: true}));
  fixture.lanes.repos[0].lanes = repo.config.lanes;
}

test('saving the dialog without touching Lanes sends no lanes, so a pause made meanwhile stays', async ({page}) => {
  const fixture = makeLanesFixture(), saves = [];
  await page.clock.install();
  await openLanes(page, {fixture, setup: savesLikeTheDashboard(fixture, saves)});
  await panel(page).getByRole('button', {name: `Edit lane rules for ${REPO}`, exact: true}).click();
  const settings = page.locator('#settings');
  await expect(settings).toBeVisible();
  pauseUnderneath(fixture);
  await page.clock.runFor(5100);
  await settings.locator('#repo-timeout').fill('100');
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect(saves).toHaveLength(1);
  expect(saves[0].timeout).toBe(6000);
  expect('lanes' in saves[0], 'an untouched Lanes section is not sent').toBe(false);
  await expect.poll(async () => {
    await page.clock.runFor(5100);
    return panel(page).getByRole('button', {name: `Resume lane deps in ${REPO}`, exact: true}).count();
  }).toBe(1);
  await expect(panel(page).locator('.lane-switch')).toHaveText('Paused');
  expect(writes(fixture).map(r => r.method + ' ' + r.path)).toEqual([`PUT /api/repos/${REPO}`]);
});

test('saving an edited lane sends the lanes, and the lane keeps the pause it has on the server', async ({page}) => {
  const fixture = makeLanesFixture(), saves = [];
  await page.clock.install();
  await openLanes(page, {fixture, setup: savesLikeTheDashboard(fixture, saves)});
  await panel(page).getByRole('button', {name: `Edit lane rules for ${REPO}`, exact: true}).click();
  const settings = page.locator('#settings'), section = settings.locator('#lane-settings');
  await expect(settings).toBeVisible();
  pauseUnderneath(fixture);
  await page.clock.runFor(5100);
  await section.getByLabel('Fix attempts per pull request', {exact: true}).fill('2');
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect(saves).toHaveLength(1);
  // The edit is sent; the dialog's copy of `paused` is whatever it loaded.
  expect(saves[0].lanes).toHaveLength(1);
  expect(saves[0].lanes[0].fix.max_attempts).toBe(2);
  await expect.poll(async () => {
    await page.clock.runFor(5100);
    return panel(page).getByRole('button', {name: `Resume lane deps in ${REPO}`, exact: true}).count();
  }).toBe(1);
  await expect(panel(page).locator('.lane-switch')).toHaveText('Paused');
  await expect(panel(page).locator('.lane-rule')).toContainText('fixing on, 2 attempts');
});

// ------------------------------------------------- a refusal is shown where it belongs (F4)
test('a refused Retry is shown in its row, announced, and cleared when the row changes', async ({page}) => {
  const fixture = makeLanesFixture();
  const parked = lanePrs(fixture).find(pr => pr.number === 155);
  await page.clock.install();
  await openLanes(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}/lanes/deps/prs/155/retry`, route =>
      route.fulfill({status: 409, json: {detail: 'Only a parked pull request can be retried'}}));
  }});
  const retry = row(page, 155).getByRole('button', {name: `Retry for ${REPO} #155`, exact: true});
  await retry.click();
  await page.locator('#confirmation-accept').click();
  const refusal = row(page, 155).locator('.lane-refusal');
  await expect(refusal).toContainText('Only a parked pull request can be retried');
  await expect(page.locator('#lanes-announce')).toContainText('Only a parked pull request can be retried');
  await expect(page.locator('#lanes-status')).toHaveText('');
  await expect(row(page, 151).locator('.lane-refusal')).toHaveCount(0);
  const contrast = await page.evaluate(lowestContrast, `#lanes .lane-pr[data-number="155"] .lane-refusal`);
  expect(contrast.ratio, `refusal contrast "${contrast.sample}"`).toBeGreaterThanOrEqual(4.5);
  // A poll that does not change the row keeps it; a change to the row clears it.
  await page.clock.runFor(5100);
  await expect(refusal).toHaveCount(1);
  Object.assign(parked, {state: 'waiting', fix_attempts: 0, reason: 'checks pending or failing: unit pending'});
  await expect.poll(async () => {
    await page.clock.runFor(5100);
    return row(page, 155).locator('.lane-refusal').count();
  }).toBe(0);
  expect(writes(fixture).map(r => r.method + ' ' + r.path)).toEqual([`POST /api/repos/${REPO}/lanes/deps/prs/155/retry`]);
});

test('a refusal can be dismissed, and a refused lane control reports in its lane panel', async ({page}) => {
  const fixture = makeLanesFixture();
  fixture.lanes.repos[0].result.lanes.deps.next_promotion = Date.now() / 1000 + 3600;
  await openLanes(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}/lanes/deps/prs/151/release`, route =>
      route.fulfill({status: 409, json: {detail: 'This pull request has already left the lane'}}));
    await page.route(`**/api/repos/${REPO}/lanes/deps/promote`, route =>
      route.fulfill({status: 409, json: {detail: 'Promotion is off for lane deps'}}));
  }});
  await row(page, 151).getByRole('button', {name: `Release for ${REPO} #151`, exact: true}).click();
  await page.locator('#confirmation-accept').click();
  const refusal = row(page, 151).locator('.lane-refusal');
  await expect(refusal).toContainText('This pull request has already left the lane');
  await refusal.getByRole('button', {name: `Dismiss the message for ${REPO} #151`, exact: true}).click();
  await expect(row(page, 151).locator('.lane-refusal')).toHaveCount(0);
  const focused = await page.evaluate(() => document.activeElement?.id || document.activeElement?.localName);
  expect(['lanes-list', 'body']).not.toContain(focused);
  await panel(page).getByRole('button', {name: `Promote lane deps in ${REPO} now`, exact: true}).click();
  await page.locator('#confirmation-accept').click();
  const laneRefusal = panel(page).locator(':scope > .lane-refusal');
  await expect(laneRefusal).toContainText('Promotion is off for lane deps');
  await expect(page.locator('#lanes-announce')).toContainText('Promotion is off for lane deps');
  await expect(page.locator('#lanes-status')).toHaveText('');
  await expect(panel(page)).not.toContainText(PENDING);
});

// ------------------------------------------------------------------ focus (F3, F5)
test('after a confirmed or cancelled request, focus stays on the row or lane, never the list', async ({page}) => {
  const fixture = makeLanesFixture();
  fixture.lanes.repos[0].result.lanes.deps.next_promotion = Date.now() / 1000 + 3600;
  fixture.lanes.repos[0].promote_requested = {deps: false};
  await openLanes(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}/lanes/deps/prs/*/*`, route => {
      const [, number, action] = new URL(route.request().url()).pathname.match(/prs\/(\d+)\/(\w+)$/);
      lanePrs(fixture).find(pr => pr.number === Number(number)).request = action;
      return route.fulfill({json: {lane: 'deps', number: Number(number), request: action}});
    });
    await page.route(`**/api/repos/${REPO}/lanes/deps/pause`, route => route.fulfill({json: {lane: 'deps', paused: true}}));
    await page.route(`**/api/repos/${REPO}/lanes/deps/promote`, route => {
      fixture.lanes.repos[0].promote_requested = {deps: true};
      return route.fulfill({json: {lane: 'deps', requested: true}});
    });
  }});
  const retry = row(page, 155).getByRole('button', {name: `Retry for ${REPO} #155`, exact: true});
  await retry.click();
  await page.locator('#confirmation-cancel').click();
  await expect(retry).toBeFocused();
  await retry.click();
  await page.locator('#confirmation-accept').click();
  await expect(row(page, 155)).toContainText(PENDING);
  await expect(row(page, 155).getByRole('link', {name: `${REPO} #155`, exact: true})).toBeFocused();
  await row(page, 151).getByRole('button', {name: `Release for ${REPO} #151`, exact: true}).click();
  await page.locator('#confirmation-accept').click();
  await expect(row(page, 151)).toContainText(PENDING);
  await expect(row(page, 151).getByRole('link', {name: `${REPO} #151`, exact: true})).toBeFocused();
  const heading = panel(page).locator('h3');
  await panel(page).getByRole('button', {name: `Pause lane deps in ${REPO}`, exact: true}).click();
  await page.locator('#confirmation-accept').click();
  await expect(panel(page).locator(':scope > .lane-request')).toContainText(PENDING);
  await expect(heading).toBeFocused();
  // The lane is paused now (Promote now is gone); resume it in the payload and promote.
  fixture.lanes.repos[0].lanes[0].paused = false;
  await page.evaluate(() => document.querySelector('#primary-nav a[data-view="lanes"]').click());
  const promote = panel(page).getByRole('button', {name: `Promote lane deps in ${REPO} now`, exact: true});
  await promote.click();
  await page.locator('#confirmation-accept').click();
  await expect(panel(page)).toContainText('Promotion ' + PENDING);
  await expect(heading).toBeFocused();
});

test('closing the attempt inspector returns focus to the button that opened it', async ({page}) => {
  const now = Date.now() / 1000;
  const attempt = (id, number) => ({id, repo: REPO, number, lane: 'deps', kind: 'fix', outcome: 'failed', klass: '',
    cost_usd: 0.42, started: now - 600, finished: now - 300, head_before: 'a'.repeat(40), head_after: '', checks: [], summary: 'tried'});
  const fixture = makeLanesFixture({prs: [
    lanePr(153, 'fixing', {fix_attempts: 1, attempts: [attempt('att-153', 153)]}),
    lanePr(155, 'parked', {fix_attempts: 3, attempts: [attempt('att-155a', 155), attempt('att-155b', 155)]}),
  ]});
  await openLanes(page, {fixture, setup: async page => {
    await page.route('**/api/lanes/attempts/*', route => {
      const id = new URL(route.request().url()).pathname.split('/').pop();
      const number = Number(id.slice(4, 7));
      return route.fulfill({json: {...attempt(id, number), log: 'log of ' + id}});
    });
  }});
  await panel(page).locator('.lane-attempts > summary').click();
  const opener = panel(page).getByRole('button', {name: `View fix attempt on ${REPO} #155`}).nth(1);
  await opener.click();
  await expect(page.locator('#lane-inspector')).toContainText('log of att-155b');
  await page.locator('#lane-inspector').getByRole('button', {name: 'Close attempt', exact: true}).click();
  await expect(page.locator('#lane-inspector')).toBeHidden();
  await expect(page.locator('#lanes [data-lane-attempt="att-155b"]')).toBeFocused();
});

// ------------------------------------------- Promote now stays requested until consumed (F6)
test('Promote now reads as requested until the payload shows the request was consumed', async ({page}) => {
  const fixture = makeLanesFixture();
  const repo = fixture.lanes.repos[0];
  repo.result.lanes.deps.next_promotion = Date.now() / 1000 + 3600;
  repo.promote_requested = {deps: false};
  await page.clock.install();
  await openLanes(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}/lanes/deps/promote`, route => {
      repo.promote_requested = {deps: true};
      return route.fulfill({json: {lane: 'deps', requested: true}});
    });
  }});
  await panel(page).getByRole('button', {name: `Promote lane deps in ${REPO} now`, exact: true}).click();
  await page.locator('#confirmation-accept').click();
  await expect(panel(page)).toContainText('Promotion ' + PENDING);
  await expect(panel(page).getByRole('button', {name: /^Promote /})).toHaveCount(0);
  // A pass that has not consumed it (its result changes, the request is still there).
  repo.result = {...repo.result, checked: repo.result.checked + 60};
  lanePrs(fixture).find(pr => pr.number === 154).reason = 'merge requested; a later pass';
  await expect.poll(async () => {
    await page.clock.runFor(5100);
    return row(page, 154).textContent();
  }).toContain('a later pass');
  await expect(panel(page)).toContainText('Promotion ' + PENDING);
  await expect(panel(page).getByRole('button', {name: /^Promote /})).toHaveCount(0);
  // The worker consumed it.
  repo.promote_requested = {deps: false};
  await expect.poll(async () => {
    await page.clock.runFor(5100);
    return panel(page).getByRole('button', {name: `Promote lane deps in ${REPO} now`, exact: true}).count();
  }).toBe(1);
  await expect(panel(page)).not.toContainText(PENDING);
  expect(writes(fixture).map(r => r.method + ' ' + r.path)).toEqual([`POST /api/repos/${REPO}/lanes/deps/promote`]);
});

test('a lane whose promotion is off never offers Promote now', async ({page}) => {
  const fixture = makeLanesFixture({lane: exampleLane({promote: {enabled: false, every_hours: 6, method: 'merge', auto_merge: false}})});
  fixture.lanes.repos[0].result.lanes.deps.next_promotion = Date.now() / 1000 + 3600;
  await openLanes(page, {fixture});
  await expect(panel(page).locator('.lane-next-promotion')).toHaveText('No promotion configured');
  await expect(panel(page).getByRole('button', {name: /^Promote /})).toHaveCount(0);
});

// --------------------------------------------------------------- small things (F8-F10)
test('an Off lane shows its state and Edit rules, and no Pause', async ({page}) => {
  const fixture = makeLanesFixture({lane: exampleLane({enabled: false})});
  await openLanes(page, {fixture});
  await expect(panel(page).locator('.lane-switch')).toHaveText('Off');
  await expect(panel(page).getByRole('button', {name: /^(Pause|Resume) lane /})).toHaveCount(0);
  await expect(panel(page).getByRole('button', {name: `Edit lane rules for ${REPO}`, exact: true})).toBeVisible();
});

test('each group heading explains its state in one sentence', async ({page, isMobile}) => {
  await openLanes(page);
  const help = page.locator('.bar-inner [data-help-toggle]'), tip = page.getByRole('tooltip');
  const meanings = {
    waiting: /checks/i, red: /failed/i, fixing: /agent/i, green: /merge/i, parked: /retry or release/i,
  };
  if (isMobile) await help.tap();
  for (const [state, meaning] of Object.entries(meanings)) {
    const heading = group(page, state).locator('h4 .state-label');
    await heading.scrollIntoViewIfNeeded();
    if (isMobile) await heading.tap(); else await heading.hover();
    await expect(tip.locator('span')).toContainText(meaning);
    const text = await tip.locator('span').textContent();
    expect(text.trim().split(/(?<=\.)\s/).length, `${state}: one sentence`).toBe(1);
    if (!isMobile) { await page.keyboard.press('Escape'); await page.mouse.move(0, 0); }
  }
});

test('Retry is confirmed with a plain button; Release keeps the danger styling', async ({page}) => {
  await openLanes(page);
  const accept = page.locator('#confirmation-accept');
  await row(page, 155).getByRole('button', {name: `Retry for ${REPO} #155`, exact: true}).click();
  await expect(accept).toHaveText('Retry');
  await expect(accept).not.toHaveClass(/\bdanger\b/);
  await page.locator('#confirmation-cancel').click();
  await row(page, 151).getByRole('button', {name: `Release for ${REPO} #151`, exact: true}).click();
  await expect(accept).toHaveClass(/\bdanger\b/);
  await page.locator('#confirmation-cancel').click();
});

// ------------------------------------------- the diagnoser and the promoter are live
const lanePanel = (page, id) => page.locator(`#lanes .lane-panel[data-repo="${REPO}"][data-lane="${id}"]`);

test('a classed red pull request, its attempts, the promotion and the next promotion are shown', async ({page}) => {
  const fixture = makeLiveLanesFixture();
  await openLanes(page, {fixture, setup: async page => {
    await page.route('**/api/lanes/attempts/*', route => {
      const id = new URL(route.request().url()).pathname.split('/').pop();
      const attempt = lanePrs(fixture).flatMap(pr => pr.attempts).find(item => item.id === id);
      return route.fulfill({json: {...attempt, repo: REPO, log: ''}});
    });
  }});
  await expect(row(page, 152)).toContainText('red (flaky)');
  // Routed pull requests stay in their state groups; the promotion is shown apart from them.
  const grouped = await panel(page).locator('.lane-group .lane-pr').evaluateAll(rows => rows.map(r => Number(r.dataset.number)));
  expect(grouped).toEqual([151, 152, 154, 155]);
  const promotion = panel(page).locator('.lane-promotions .lane-promotion[data-number="170"]');
  await expect(promotion).toContainText('Promotion');
  await expect(promotion).toContainText('Promote dep_test to main');
  await expect(promotion).toContainText('from promote/dep_test-20261208-0600 into main');
  await expect(promotion).toContainText('ready; waiting for the operator to merge');
  await expect(promotion.getByRole('link', {name: `${REPO} #170`, exact: true})).toHaveAttribute('href', `https://github.com/${REPO}/pull/170`);
  await expect(promotion.getByRole('button')).toHaveCount(0);
  await expect(panel(page).getByRole('button', {name: /^Release /})).toHaveCount(4);
  // An open promotion is named, and Promote now waits until it is settled.
  await expect(panel(page).locator('.lane-next-promotion')).toHaveText('Promotion open (#170)');
  await expect(panel(page).getByRole('button', {name: /^Promote /})).toHaveCount(0);
  await expect(lanePanel(page, 'tooling').locator('.lane-next-promotion')).toHaveText('Next promotion in 2 h 10 min');
  await expect(lanePanel(page, 'tooling').getByRole('button', {name: `Promote lane tooling in ${REPO} now`, exact: true})).toBeVisible();
  // The attempts panel lists the re-run and the branch update; the inspector shows one.
  const attempts = panel(page).locator('.lane-attempts');
  await attempts.locator('summary').click();
  await expect(attempts.locator('tbody tr')).toHaveCount(2);
  await expect(attempts).toContainText('rerun');
  await expect(attempts).toContainText('update');
  await attempts.getByRole('button', {name: `View update attempt on ${REPO} #152`, exact: true}).click();
  await expect(page.locator('#lane-inspector')).toContainText('Updated the branch with dep_test');
  await expect(page.locator('#lane-inspector')).toContainText('behind');
  const fits = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1);
  expect(fits, 'the Lanes view fits the viewport').toBe(true);
  expect(writes(fixture)).toEqual([]);
});

// ------------------------------------------------------------------- the fixer is live
test("fix attempts, my-ci's fix of the staging branch and today's fix spending are shown", async ({page}) => {
  const fixture = makeLiveLanesFixture();
  const repo = fixture.lanes.repos[0], now = Date.now() / 1000;
  const fixAttempt = (id, number, kind, fields) => ({id, number, lane: 'deps', kind, head_before: '3'.repeat(40), head_after: '',
    klass: 'base-wide', checks: ['lint'], summary: '', outcome: 'pushed', cost_usd: 2, started: now - 600, finished: now - 500, ...fields});
  const ownFix = fixAttempt('1a2b3c4d5e6f708192a3b4c5d6e7f809', 153, 'fix', {klass: 'own', outcome: 'running', finished: null, started: now - 120});
  const pushed = fixAttempt('c0ffee12aabbccddeeff00112233445f', 180, 'base-fix', {summary: 'Fix the shared lint failure', head_after: '4'.repeat(40)});
  const refused = fixAttempt('deadbeef00112233445566778899aabb', 0, 'base-fix', {outcome: 'refused', started: now - 1200, finished: now - 1100,
    summary: 'fix refused: a changed path is under .github/workflows/'});
  repo.prs.push(
    lanePr(153, 'fixing', {fix_attempts: 1, reason: 'an agent is working on a fix (attempt 1a2b3c4d)', attempts: [ownFix]}),
    lanePr(180, 'waiting', {kind: 'base-fix', author: '', title: 'fix(deps): Fix the shared lint failure', attempts: [pushed],
      reason: 'opened to fix the staging branch dep_test; checks are read at the next pass'}),
  );
  repo.staging_attempts = [refused];
  repo.fix_spent_today = {deps: 6, tooling: 0, refactors: 0};
  const attempts = [{...ownFix, precedents: {mode: 'shadow', count: 2}}, pushed, refused];
  await openLanes(page, {fixture, setup: async page => {
    await page.route('**/api/lanes/attempts/*', route => {
      const id = new URL(route.request().url()).pathname.split('/').pop();
      return route.fulfill({json: {...attempts.find(item => item.id === id), repo: REPO, log: ''}});
    });
  }});
  await expect(row(page, 153)).toContainText('fixing 1/3');
  await expect(row(page, 153)).toContainText('an agent is working on a fix (attempt 1a2b3c4d)');
  // my-ci's own fix pull request is shown apart, with its branch and no Retry or Release.
  const grouped = await panel(page).locator('.lane-group .lane-pr').evaluateAll(rows => rows.map(r => Number(r.dataset.number)));
  expect(grouped).not.toContain(180);
  const fix = panel(page).locator('.lane-staging-fixes .lane-staging-fix[data-number="180"]');
  await expect(fix).toContainText('Staging-branch fix');
  await expect(fix).toContainText('fix(deps): Fix the shared lint failure');
  await expect(fix).toContainText('from lane-fix/deps-c0ffee12 into dep_test');
  await expect(fix).toContainText('waiting');
  await expect(fix.getByRole('button')).toHaveCount(0);
  await expect(panel(page).locator('.lane-budget')).toHaveText('Fix spending today (UTC): $6.00 of $10.00');
  // The attempts list has the fix, the staging-branch fixes and the earlier re-run and update.
  const list = panel(page).locator('.lane-attempts');
  await list.locator('summary').click();
  await expect(list.locator('tbody tr')).toHaveCount(5);
  await expect(list.locator('tbody tr').first()).toContainText('staging branch dep_test');
  await list.getByRole('button', {name: 'View base-fix attempt on the staging branch dep_test', exact: true}).click();
  const inspector = page.locator('#lane-inspector');
  await expect(inspector).toContainText('staging branch');
  await expect(inspector).toContainText('fix refused: a changed path is under .github/workflows/');
  await expect(inspector).not.toContainText('Earlier failures');
  await expect(inspector).not.toContainText('#0');
  await page.locator('[data-lane-inspector-close]').click();
  await list.getByRole('button', {name: `View fix attempt on ${REPO} #153`, exact: true}).click();
  await expect(inspector).toContainText('fix attempt · running');
  await expect(inspector).toContainText('2 found, not given to the agent (shadow)');
  const fits = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1);
  expect(fits, 'the Lanes view fits the viewport').toBe(true);
  expect(writes(fixture)).toEqual([]);
});

test('a paused lane shows its stored reason first in its panel, and Resume says what it does not check', async ({page}) => {
  const fixture = makeLiveLanesFixture();
  await openLanes(page, {fixture});
  const paused = lanePanel(page, 'refactors');
  const first = paused.locator(':scope > *').first();
  await expect(first).toHaveClass(/lane-pause-notice/);
  await expect(first).toContainText(PAUSE_REASON);
  await expect(first).toContainText(/^Paused since /);
  // The engine also reports it as the lane's error; it is shown once.
  await expect(paused.locator('.lane-notice')).toHaveCount(1);
  await expect(paused.locator('.lane-switch')).toHaveText('Paused');
  await expect(paused.getByRole('button', {name: /^Promote /})).toHaveCount(0);
  await paused.getByRole('button', {name: `Resume lane refactors in ${REPO}`, exact: true}).click();
  const message = page.locator('#confirmation-message');
  await expect(message).toContainText('It was paused because: ' + PAUSE_REASON);
  await expect(message).toContainText('my-ci does not check ref_test again before resuming, so fix what caused the pause first');
  await page.locator('#confirmation-cancel').click();
  expect(writes(fixture)).toEqual([]);
});

test('an Off lane never offers Promote now, even with a next promotion time', async ({page}) => {
  const fixture = makeLanesFixture({lane: exampleLane({enabled: false})});
  fixture.lanes.repos[0].result.lanes.deps.next_promotion = Date.now() / 1000 + 3600;
  await openLanes(page, {fixture});
  await expect(panel(page).locator('.lane-next-promotion')).toHaveText('Lane off: nothing is promoted until it is turned on');
  await expect(panel(page).getByRole('button', {name: /^Promote /})).toHaveCount(0);
});

test('after a refused request focus returns to its control once it is enabled, and the refusal is announced', async ({page}) => {
  const fixture = makeLiveLanesFixture();
  await openLanes(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}/lanes/deps/prs/155/retry`, route =>
      route.fulfill({status: 409, json: {detail: 'Only a parked pull request can be retried'}}));
    await page.route(`**/api/repos/${REPO}/lanes/tooling/promote`, route =>
      route.fulfill({status: 409, json: {detail: 'Lane tooling is off'}}));
  }});
  // The live region is in the page, empty, before any text is put in it.
  const live = page.locator('#lanes-announce');
  await expect(live).toHaveAttribute('role', 'status');
  await expect(live).toHaveText('');
  const retry = row(page, 155).getByRole('button', {name: `Retry for ${REPO} #155`, exact: true});
  await retry.click();
  await page.locator('#confirmation-accept').click();
  await expect(row(page, 155).locator('.lane-refusal')).toContainText('Only a parked pull request can be retried');
  await expect(live).toHaveText('Retry was not recorded: Only a parked pull request can be retried');
  await expect(retry).toBeEnabled();
  await expect(retry).toBeFocused();
  const promote = lanePanel(page, 'tooling').getByRole('button', {name: `Promote lane tooling in ${REPO} now`, exact: true});
  await promote.click();
  await page.locator('#confirmation-accept').click();
  await expect(live).toHaveText('Promote now was not recorded: Lane tooling is off');
  await expect(promote).toBeFocused();
});

test('the rules editor keeps a saved lane id and lets a new lane have one', async ({page}) => {
  await openDashboard(page, {fixture: makeLanesFixture()});
  const settings = await openRepo(page, REPO);
  await settings.getByRole('button', {name: 'Lanes', exact: true}).click();
  const section = settings.locator('#lane-settings');
  await section.getByRole('button', {name: 'Edit lane deps', exact: true}).click();
  const id = section.getByLabel('Lane id', {exact: true});
  await expect(id).toHaveValue('deps');
  await expect(id).toHaveAttribute('readonly', '');
  await expect(section.locator('#lane-id-hint')).toBeVisible();
  await expect(section.locator('#lane-id-hint')).toContainText('releases its pull requests');
  await section.getByRole('button', {name: 'Add lane', exact: true}).click();
  await section.getByRole('button', {name: 'Blank lane', exact: true}).click();
  await expect(id).toHaveValue('');
  await expect(id).not.toHaveAttribute('readonly', /.*/);
  await expect(section.locator('#lane-id-hint')).toBeHidden();
  await id.fill('titles');
  await expect(id).toHaveValue('titles');
});

test('hostile values in the live payload are shown as text', async ({page}) => {
  const fixture = makeLiveLanesFixture();
  const repo = fixture.lanes.repos[0];
  const x = '<img src=x data-xss onerror="window.__x=1">';
  const promotion = repo.prs.find(pr => pr.number === 170);
  Object.assign(promotion, {title: 'Promote ' + x, reason: 'ready ' + x});
  repo.promotions[0].branch = 'promote/' + x;
  repo.paused_reasons.refactors.reason = 'paused ' + x;
  repo.result.lanes.refactors.error = 'paused ' + x;
  const red = repo.prs.find(pr => pr.number === 152);
  red.klass = 'flaky' + x;
  red.attempts[0] = {...red.attempts[0], kind: 'rerun' + x, outcome: 'done' + x, klass: 'k' + x, summary: 's' + x};
  await openLanes(page, {fixture, setup: async page => {
    await page.route('**/api/lanes/attempts/*', route => route.fulfill({json: {...red.attempts[0], repo: REPO, log: 'log ' + x}}));
  }});
  await expect(lanePanel(page, 'refactors').locator('.lane-pause-notice')).toContainText('paused ' + x);
  await expect(panel(page).locator('.lane-promotion')).toContainText('promote/' + x);
  await panel(page).locator('.lane-attempts summary').click();
  await panel(page).locator('.lane-attempts [data-lane-attempt]').first().click();
  await expect(page.locator('#lane-inspector')).toContainText('s' + x);
  await lanePanel(page, 'refactors').getByRole('button', {name: `Resume lane refactors in ${REPO}`, exact: true}).click();
  await expect(page.locator('#confirmation-message')).toContainText('paused ' + x);
  await page.locator('#confirmation-cancel').click();
  await expect(page.locator('#lanes [data-xss], #lanes script, #lanes [onerror], #confirm-action [data-xss]')).toHaveCount(0);
  expect(await page.evaluate(() => window.__x)).toBeUndefined();
});

test('sync branches my-ci left alone are named in a notice on the lane panel', async ({page}) => {
  const fixture = makeLanesFixture();
  fixture.lanes.repos[0].left_branches = {deps: [
    {branch: 'lane-sync/dep_test-20261207-1202', at: Date.now() / 1000 - 60, why: 'left sync branch lane-sync/dep_test-20261207-1202 alone: the branch moved after my-ci created it'},
  ]};
  await openLanes(page, {fixture});
  const notice = panel(page).locator('.lane-notice');
  await expect(notice).toHaveCount(1);
  await expect(notice).toHaveText('my-ci left these sync branches alone because it could not prove it made their last commit; delete them when convenient: lane-sync/dep_test-20261207-1202');
});

// ------------------------------------------- the rules editor: templates, choices, hints

async function openLaneSection(page, {fixture = makeLanesFixture(), saves} = {}) {
  await openDashboard(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}`, route => {
      if (route.request().method() !== 'PUT') return route.fallback();
      saves?.push(route.request().postDataJSON());
      return route.fulfill({json: {ok: true}});
    });
  }});
  const settings = await openRepo(page, REPO);
  await settings.getByRole('button', {name: 'Lanes', exact: true}).click();
  return {fixture, settings, section: settings.locator('#lane-settings')};
}

test('Add lane offers templates; Dependency updates fills a lane that saves in the stored shape', async ({page}) => {
  const saves = [];
  const {fixture, settings, section} = await openLaneSection(page, {saves});
  const add = section.getByRole('button', {name: 'Add lane', exact: true});
  await expect(add).toHaveAttribute('aria-expanded', 'false');
  await add.click();
  await expect(add).toHaveAttribute('aria-expanded', 'true');
  const templates = section.getByRole('group', {name: 'Start the new lane from:'});
  await expect(templates.getByRole('button')).toHaveText([/^Hourly Dependabot/, /^Dependency updates/, /^Agent branches/, /^Blank lane/]);
  await expect(templates.getByRole('button', {name: 'Agent branches', exact: true})).toHaveAccessibleDescription(/factory\//);
  await templates.getByRole('button', {name: 'Dependency updates', exact: true}).click();
  await expect(templates).toBeHidden();
  // The example lane already uses the id deps; the template takes the next free one.
  await expect(section.getByLabel('Lane id', {exact: true})).toHaveValue('deps-2');
  await expect(section.getByLabel('Lane id', {exact: true})).toBeFocused();
  await expect(section.getByLabel('Staging branch', {exact: true})).toHaveValue('deps-staging');
  await expect(section.locator('#lane-staging-note')).toHaveText("deps-staging does not exist yet: my-ci creates it from main's tip when the lane first runs.");
  await expect(section.locator('#lane-summary')).toHaveText(
    'Pull requests by dependabot[bot] or renovate[bot] opened against main merge into deps-staging once their checks pass, then promote to main every 6 hours (you merge each promotion).');
  await expect(section.locator('#lane-editor-state')).toHaveText('Off');
  await expect(section.locator('#lane-advanced')).not.toHaveAttribute('open', /.*/);
  await section.getByLabel('Lane on', {exact: true}).check();
  await expect(section.locator('#lane-editor-state')).toHaveText('On');
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect(saves).toHaveLength(1);
  expect(saves[0].lanes).toEqual([exampleLane(), {
    id: 'deps-2', enabled: true, paused: false, staging_branch: 'deps-staging', target_branch: '', create_branch: true,
    match: [{authors: ['dependabot[bot]', 'renovate[bot]'], labels: [], title_regex: '', head_prefix: ''}],
    green: {ignore_checks: []}, merge: {method: 'squash', delete_branch: true},
    fix: {enabled: false, max_attempts: 3, max_usd_per_attempt: 2, daily_usd: 10, deny_paths: ['.github/workflows/'], max_files: 30, max_bytes: 200000, base_wide_threshold: 3, precedents: 'off'},
    promote: {enabled: true, every_hours: 6, method: 'merge', auto_merge: false},
  }]);
  expect(writes(fixture).map(r => r.method + ' ' + r.path)).toEqual([`PUT /api/repos/${REPO}`]);
});

test('the agent template pairs the factory/ prefix with the worker login', async ({page}) => {
  const {section} = await openLaneSection(page);
  await section.getByRole('button', {name: 'Add lane', exact: true}).click();
  await section.getByRole('button', {name: 'Agent branches', exact: true}).click();
  const matcher = section.getByRole('group', {name: 'Matcher 1', exact: true});
  await expect(matcher.getByRole('button', {name: 'Remove author example-operator', exact: true})).toBeVisible();
  await expect(matcher.getByLabel('Branch prefix', {exact: true})).toHaveValue('factory/');
  await expect(section.locator('#lane-summary')).toContainText('by example-operator and from a branch starting with "factory/"');
});

test('opening and closing a saved lane changes nothing, so its rule is not sent', async ({page}) => {
  const saves = [];
  const {settings, section} = await openLaneSection(page, {saves});
  await section.getByRole('button', {name: 'Edit lane deps', exact: true}).click();
  await expect(section.locator('#lane-target option')).toHaveText(['Default branch (main)', 'dep_test', 'dependabot/npm/lodash-4.17.21', 'factory/report-export', 'release']);
  await expect(section.getByLabel('Target branch', {exact: true})).toHaveValue('');
  await expect(section.locator('#lane-staging-note')).toHaveText('dep_test exists: pull requests will be merged into it as it is.');
  await expect(settings.locator('#repo-draft')).toHaveText('No pending changes.');
  await section.getByRole('button', {name: 'Close lane editor', exact: true}).click();
  await settings.locator('#repo-timeout').fill('100');
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect('lanes' in saves[0], 'an opened but unchanged lane is not sent').toBe(false);
});

test('branches, labels and authors are offered as choices and saved as the same lists', async ({page}) => {
  const saves = [];
  const {settings, section} = await openLaneSection(page, {saves});
  await section.getByRole('button', {name: 'Edit lane deps', exact: true}).click();
  await section.getByLabel('Target branch', {exact: true}).selectOption('release');
  await expect(section.locator('#lane-summary')).toContainText('opened against release');
  await expect(section.locator('#lane-branch-options option')).toHaveCount(5);
  const first = section.getByRole('group', {name: 'Matcher 1', exact: true});
  await expect(first.getByRole('button', {name: 'Remove author dependabot[bot]', exact: true})).toBeVisible();
  // A chosen author is not suggested again; the other common bot and recent authors are.
  await expect(first.getByRole('button', {name: 'Add author dependabot[bot]', exact: true})).toHaveCount(0);
  await first.getByRole('button', {name: 'Add author renovate[bot]', exact: true}).click();
  await expect(first.getByLabel('Authors', {exact: true})).toBeFocused();
  await first.getByLabel('Authors', {exact: true}).fill('octo-reviewer');
  await first.getByLabel('Authors', {exact: true}).press('Enter');
  await expect(settings).toBeVisible();
  await expect(first.getByRole('button', {name: 'Remove author octo-reviewer', exact: true})).toBeVisible();
  await first.getByRole('button', {name: 'Remove author dependabot[bot]', exact: true}).click();
  await first.getByRole('button', {name: 'Add label dependencies', exact: true}).click();
  await expect(first.locator('.lane-token')).toHaveText(['renovate[bot]×', 'octo-reviewer×', 'dependencies×']);
  await expect(section.locator('#lane-summary')).toContainText('by renovate[bot] or octo-reviewer and labelled dependencies');
  // Text left in a box is added when the box loses focus, before Save is handled.
  await section.getByRole('group', {name: 'Matcher 2', exact: true}).getByLabel('Labels', {exact: true}).fill('security');
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect(saves[0].lanes).toEqual([exampleLane({target_branch: 'release', match: [
    {authors: ['renovate[bot]', 'octo-reviewer'], labels: ['dependencies'], title_regex: '', head_prefix: ''},
    {authors: [], labels: ['refactor', 'security'], title_regex: '', head_prefix: ''},
  ]})]);
});

test('every section explains itself and every remaining text box shows an example', async ({page}) => {
  const {section} = await openLaneSection(page);
  await section.getByRole('button', {name: 'Edit lane deps', exact: true}).click();
  for (const name of ['Name and branches', 'Which pull requests', 'When a pull request is green', 'Merging into the staging branch',
    'Fixing failing pull requests', 'Promoting to the target']) {
    const step = section.getByRole('region', {name, exact: true});
    await expect(step.locator('.lane-why')).not.toBeEmpty();
  }
  const matcher = section.getByRole('group', {name: 'Matcher 1', exact: true});
  for (const [field, example] of [[matcher.getByLabel('Title pattern', {exact: true}), '^Bump '], [matcher.getByLabel('Branch prefix', {exact: true}), 'factory/'],
    [section.getByLabel('Checks not required (one per line)', {exact: true}), 'mergecraft review\nlicense/cla'],
    [section.getByLabel('Paths a fix may not change (one prefix per line)', {exact: true}), '.github/workflows/\ndeploy/'],
    [section.getByLabel('Staging branch', {exact: true}), 'deps-staging'], [section.getByLabel('Lane id', {exact: true}), 'deps']]) {
    await expect(field).toHaveAttribute('placeholder', example);
    await expect(field).toHaveAccessibleDescription(/\w/);
  }
  await expect(section.getByLabel('Merge method', {exact: true}).locator('option')).toHaveText(
    ['Squash: one commit per pull request', 'Merge commit: keep every commit', 'Rebase: replay the commits']);
  await expect(section.getByLabel('Promotion merge method', {exact: true}).locator('option')).toHaveText(['Merge commit (recommended)', 'Squash', 'Rebase']);
});

test('without GitHub the editor says so, keeps the stored target and accepts typed values', async ({page}) => {
  const fixture = makeLanesFixture({lane: exampleLane({target_branch: 'stable'})});
  fixture.laneChoices = {httpStatus: 502, json: {detail: 'GitHub returned HTTP 502 for GET repos/example/atlas/branches'}};
  const saves = [];
  const {settings, section} = await openLaneSection(page, {fixture, saves});
  await section.getByRole('button', {name: 'Edit lane deps', exact: true}).click();
  await expect(section.locator('#lane-choices-status')).toContainText('could not all be read from GitHub');
  await expect(section.getByLabel('Target branch', {exact: true})).toHaveValue('stable');
  await expect(section.locator('#lane-target option')).toHaveText(['Default branch (main)', 'stable (not found on GitHub)']);
  await expect(section.locator('#lane-staging-note')).toBeEmpty();
  const first = section.getByRole('group', {name: 'Matcher 1', exact: true});
  await first.getByLabel('Labels', {exact: true}).fill('deps, security,');
  await expect(first.locator('.lane-token')).toHaveText(['dependabot[bot]×', 'deps×', 'security×']);
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect(saves[0].lanes[0].target_branch).toBe('stable');
  expect(saves[0].lanes[0].match[0]).toEqual({authors: ['dependabot[bot]'], labels: ['deps', 'security'], title_regex: '', head_prefix: ''});
});

test('a refused staging branch and a refused author are shown beside their fields', async ({page}) => {
  const fixture = makeLanesFixture();
  await openDashboard(page, {fixture, setup: async page => {
    await page.route(`**/api/repos/${REPO}`, route => route.request().method() !== 'PUT' ? route.fallback() :
      route.fulfill({status: 422, json: {detail: [
        {type: 'value_error', loc: ['body', 'lanes', 0, 'staging_branch'], msg: 'Value error, Enter a valid git branch name'},
        {type: 'too_long', loc: ['body', 'lanes', 0, 'match', 1, 'authors'], msg: 'List should have at most 20 items after validation, not 21'},
      ]}}));
  }});
  const settings = await openRepo(page, REPO);
  await settings.getByRole('button', {name: 'Lanes', exact: true}).click();
  const section = settings.locator('#lane-settings');
  await section.getByRole('button', {name: 'Edit lane deps', exact: true}).click();
  await section.getByLabel('Staging branch', {exact: true}).fill('bad..name');
  await settings.locator('#repo-save').click();
  const staging = section.getByLabel('Staging branch', {exact: true});
  await expect(staging).toHaveAttribute('aria-invalid', 'true');
  await expect(staging).toHaveAccessibleDescription(/Enter a valid git branch name/);
  const authors = section.getByRole('group', {name: 'Matcher 2', exact: true}).getByLabel('Authors', {exact: true});
  await expect(authors).toHaveAttribute('aria-invalid', 'true');
  await expect(authors).toHaveAccessibleDescription(/at most 20 items/);
  await expect(settings).toBeVisible();
});

test('the lane editor fits the dialog without sideways scrolling and keeps its text readable', async ({page}) => {
  const {settings, section} = await openLaneSection(page);
  await section.getByRole('button', {name: 'Add lane', exact: true}).click();
  await expect(section.locator('.lane-template').first()).toBeVisible();
  const templates = await page.evaluate(lowestContrast, '#lane-templates');
  expect(templates.ratio, `lowest contrast "${templates.sample}"`).toBeGreaterThanOrEqual(4.5);
  await section.getByRole('button', {name: 'Dependency updates', exact: true}).click();
  await expect(section.locator('.lane-suggestion').first()).toBeVisible();
  expect(await settings.evaluate(dialog => dialog.scrollWidth - dialog.clientWidth)).toBeLessThanOrEqual(1);
  const editor = await page.evaluate(lowestContrast, '#lane-editor');
  expect(editor.ratio, `lowest contrast "${editor.sample}"`).toBeGreaterThanOrEqual(4.5);
});

test('hourly Dependabot repairs an existing base with merging separately opted in', async ({page}) => {
  const saves = [];
  const {settings, section} = await openLaneSection(page, {saves});
  await section.getByRole('button', {name:'Add lane', exact:true}).click();
  await section.getByRole('button', {name:'Hourly Dependabot', exact:true}).click();
  await expect(section.locator('#lane-enabled')).not.toBeChecked();
  await expect(section.locator('#lane-hourly-merge')).not.toBeChecked();
  await expect(section.locator('#lane-target')).toBeHidden();
  await expect(section.locator('#lane-ignore-checks')).toBeHidden();
  await section.getByLabel('Existing base branch', {exact:true}).fill('updates');
  await section.locator('#lane-enabled').check();
  await section.locator('#lane-hourly-merge').check();
  await expect(section.locator('#lane-summary')).toContainText('Merge into updates when checks pass');
  await settings.locator('#repo-save').click();
  await expect(settings).toBeHidden();
  expect(saves[0].lanes[1]).toMatchObject({hourly_dependabot:true, enabled:true, dependabot_auto_merge:true,
    staging_branch:'updates', create_branch:false, fix:{enabled:true}, match:[{authors:['dependabot[bot]']}]});
});

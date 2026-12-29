const { test: base, expect } = require('@playwright/test');
const { readFile } = require('node:fs/promises');
const path = require('node:path');

const unexpectedWrites = new WeakMap();
const test = base.extend({
  auditDashboard: [async ({ page }, use) => {
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    unexpectedWrites.set(page, []);
    await use();
    expect(errors, 'Uncaught dashboard errors').toEqual([]);
    expect(unexpectedWrites.get(page), 'Unhandled fixture mutations').toEqual([]);
  }, { auto: true }],
});

const origin = 'https://dashboard.example.com';
const staticDir = path.resolve(__dirname, '../../localci/static');
// Match the policy served by create_app so fixture rendering also exercises asset restrictions.
const dashboardPolicy = "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'";
const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.mjs': 'text/javascript', '.svg': 'image/svg+xml' };

function makeFixture() {
  const now = Math.floor(Date.now() / 1000);
  const repo = 'example/atlas';
  const titles = ['Fix invoice rounding', 'Raise the cache limit', 'Refresh parser fixtures', 'Update the lockfile', 'Normalize webhook events'];
  const states = ['failure', 'running', 'queued', 'blocked', 'success'];
  const runs = titles.map((title, index) => {
    const state = states[index];
    const started = ['queued', 'blocked'].includes(state) ? null : now - 130 * (index + 1);
    const finished = ['queued', 'running'].includes(state) ? null : now - 30 - index * 130;
    const checkStart = started && started + 3;
    const message = state === 'failure' ? 'Billing unit tests failed' : state === 'blocked' ? 'Awaiting operator approval' : '';
    return {
      id: String(index + 1).repeat(32), repo, pr: 148 - index, title, state, attempt: index === 0 ? 2 : 1,
      head: String(index + 1).repeat(40), base: 'a'.repeat(40), created: now - 135 * (index + 1),
      started, finished, message, branch: ['fix/invoice', 'perf/cache', 'test/parser', 'deps/lockfile', 'fix/events'][index],
      actor: 'contributor', event: 'pull_request', usage: started ? { samples: 4, cpu_seconds: 85, peak_memory_bytes: 2 ** 29 } : null,
      checks_summary: ['CI failed · review passed', 'CI running', 'Waiting for worker', 'Awaiting operator approval', 'All checks passed'][index],
      execution: { cpus_per_run: 2, memory_gb_per_run: 4 }, workflow_sources: [{ path: '.github/workflows/ci.yml', source_ref: 'a'.repeat(40) }],
      job_parallelism: 2, reporting: 'Commit status', review_timeout: 1800,
      max_attempts: 3, retries_remaining: 1, retry_limit_reached: false,
      steps: started ? [
        { name: 'Checkout', state: 'success', started, finished: checkStart },
        { name: 'ci.yml', state, started: checkStart, finished, message },
        { name: 'mergeCraft', state: 'success', started: checkStart, finished: started + 35 },
      ] : [],
    };
  });
  const prs = runs.map(r => ({
    repo, number: r.pr, title: r.title, author: r.actor, head: r.head, branch: r.branch, base_branch: 'main',
    state: 'open', draft: false, paused: false, merge_methods: ['squash', 'merge'], ci_eligibility: 'Local checks',
    created: new Date(1000 * r.created).toISOString(), updated: new Date(now * 1000).toISOString(),
    github: { state: 'none', current: true, checks: [], summary: '', mergeable: 'MERGEABLE', merge_state: 'CLEAN' },
    latest_run: { ...r, current: true },
  }));
  const capacity = { cpus: 12, memory_gb: 24 };
  const repos = [
    { name: repo, enabled: true, private: true, description: 'Billing and fulfilment', config: { workflows: ['.github/workflows/ci.yml'] }, prs, secrets: [] },
    { name: 'example/relay', enabled: false, private: false, description: 'Event processing', config: { watch_only: true }, prs: [], secrets: [] },
  ];
  const execution = { max_parallel_runs: 3, cpus_per_run: 2, memory_gb_per_run: 4, max_retries: 2, paused: false };
  const needs_decision = [
    {id: 'example/atlas#148:mergecraft_blocking', repo, pr: 148, title: titles[0], kind: 'mergecraft_blocking',
      reason: 'mergeCraft review has blocking findings', score: 1200, age_seconds: 1800,
      href: '/?view=overview&run=' + runs[0].id, run_id: runs[0].id},
    {id: 'example/atlas#147:approval_waiting', repo, pr: 147, title: titles[1], kind: 'approval_waiting',
      reason: 'GitHub is waiting for a required approval', score: 1000, age_seconds: 7200,
      href: 'https://github.com/' + repo + '/pull/147'},
  ];
  const state = { repos, runs, latest_runs: runs, needs_decision, host: 'build-01', login: 'example-operator', queue: { running: 1, queued: 1 },
    worker: { online: true }, integrations: { mergecraft: true, agent_access: false }, disk_free: 80 * 2 ** 30,
    retention_days: 14, last_poll: now, poll_seconds: 60, execution, capacity,
    dashboard_auth: { enabled: false, session: false } };
  const events = [{ timestamp: now - 30, source: 'run', level: 'error', phase: 'ci', job: 'unit',
    tag: 'workflow', repo, pr: 148, run: runs[0].id, attempt: 2, message: 'Expected invoice total 4.25, received 4.24.' }];
  const lanes = { settings: { interval_seconds: 60 }, repos: [] };
  const editor = {
    state: { state: 'ready', detail: '', contract: 2 },
    repos: [
      { repo, mode: 'run', review: true, reviewers: 'my-ci', threshold: 'minor',
        blockers: ['missing-credential: OPENAI_API_KEY'] },
      { repo: 'example/relay', mode: 'watch', review: false, reviewers: 'none', threshold: 'major', blockers: [] },
      { repo: 'example/off', mode: 'off', review: false, reviewers: 'none', threshold: 'major', blockers: [] },
    ],
    repo: {
      repo, revision: 'a4ff1559f95837bf',
      settings: { review: true, failureThreshold: 'minor', ciRequiresReview: false, timeoutSeconds: 3000,
        tokenCeiling: null, publishWorkflowReview: false, runBotPrs: false },
      pipeline: [], secretNames: ['OPENAI_API_KEY'],
      baseText: 'agents:\n  verifier: {role: verifier}\n',
      base: { branch: 'main', commit: 'c'.repeat(40), present: true, error: null },
    },
    effective: { config: {}, blockers: [], origins: { agents: {}, keys: {} }, fixed: [] },
    preview: {
      skip: null,
      pulls: [
        { number: 7, title: 'Add the reviewer panel', author: 'octocat', labels: ['review'] },
      ],
      pull: { author: 'octocat', labels: ['review'], bot: false },
    },
    tryReply: { run: '9'.repeat(32) },
    diff: '--- a/.mergecraft/config.yaml\n+++ b/.mergecraft/config.yaml\n@@ -1,2 +1,2 @@\n agents:\n-  verifier: {role: verifier}\n+  verifier: {role: verifier, model: openai/gpt-5}\n',
  };
  return { state, runs, prs, events, lanes, editor, requests: [] };
}

// A lane as GET /api/lanes returns it: the example lane of the lanes spec, every field.
function exampleLane(fields = {}) {
  return {
    id: 'deps', enabled: true, paused: false, staging_branch: 'dep_test', target_branch: '', create_branch: true,
    match: [{ authors: ['dependabot[bot]'], labels: [], title_regex: '', head_prefix: '' },
      { authors: [], labels: ['refactor'], title_regex: '', head_prefix: '' }],
    green: { ignore_checks: ['mergecraft review', 'mergecraft-approval'] },
    merge: { method: 'squash', delete_branch: true },
    fix: { enabled: true, max_attempts: 3, max_usd_per_attempt: 2.0, daily_usd: 10.0,
      deny_paths: ['.github/workflows/'], max_files: 30, max_bytes: 200000, base_wide_threshold: 3 },
    promote: { enabled: true, every_hours: 6, method: 'merge', auto_merge: false },
    ...fields,
  };
}

function lanePr(number, state, fields = {}) {
  const now = Date.now() / 1000;
  return {
    number, lane: 'deps', kind: 'routed', state, reason: '', klass: '', fix_attempts: 0, request: '',
    head: String(number % 10).repeat(40), base: 'dep_test', title: 'Bump package ' + number,
    author: 'dependabot[bot]', created: now - 3600, updated: now - 60, attempts: [], ...fields,
  };
}

// The Lanes screen's done-when scenario: one repository, one lane, one routed pull request
// in each live state, without attempts, promotions or a next promotion time (see
// makeLiveLanesFixture for those).
function makeLanesFixture({ lane = exampleLane(), prs, result } = {}) {
  const fixture = makeFixture();
  const repo = fixture.state.repos[0];
  repo.default_branch = 'main';
  repo.config.lanes = [lane];
  fixture.lanes.repos = [{
    name: repo.name,
    lanes: repo.config.lanes,
    result: result || { checked: fixture.state.last_poll, error: '', permission: '',
      lanes: { deps: { error: '', counts: { waiting: 1, red: 1, fixing: 1, green: 1, parked: 1 }, next_promotion: null, decisions: [] } } },
    prs: prs || [
      lanePr(151, 'waiting', { title: 'Bump lodash from 4.17.20 to 4.17.21', reason: 'checks pending or failing: unit pending' }),
      lanePr(152, 'red', { klass: 'base-wide', reason: 'waiting for the staging-branch fix #160' }),
      lanePr(153, 'fixing', { fix_attempts: 2, reason: 'fix attempt running' }),
      lanePr(154, 'green', { reason: 'ready to merge' }),
      lanePr(155, 'parked', { fix_attempts: 3, reason: 'fix budget spent' }),
    ],
    promotions: [],
  }];
  return fixture;
}

// The Lanes screen with the diagnoser and the promoter live: lane deps has a classed red
// pull request with a re-run and a branch update, and an open promotion pull request that
// is green and waits for the operator (so no next promotion time); lane tooling promotes
// next in 2 h 10 min; lane refactors is paused by the worker with its stored reason.
const PAUSE_REASON = 'staging branch ref_test conflicts with main; merge main into ref_test by hand; ' +
  'then resume the lane with Resume on the Lanes screen or POST /api/repos/example/atlas/lanes/refactors/resume';
function makeLiveLanesFixture() {
  const now = Date.now() / 1000;
  const refactors = exampleLane({ id: 'refactors', staging_branch: 'ref_test', paused: true,
    match: [{ authors: [], labels: ['refactor'], title_regex: '', head_prefix: '' }],
    fix: { ...exampleLane().fix, enabled: false }, promote: { enabled: true, every_hours: 24, method: 'squash', auto_merge: false } });
  const attempt = (id, kind, fields) => ({ id, number: 152, lane: 'deps', kind, head_before: '2'.repeat(40), head_after: '',
    klass: 'flaky', checks: ['e2e'], summary: '', outcome: 'done', cost_usd: 0, started: now - 900, finished: now - 840, ...fields });
  const fixture = makeLanesFixture({ prs: [
    lanePr(151, 'waiting', { title: 'Bump lodash from 4.17.20 to 4.17.21', reason: 'checks pending or failing: unit pending' }),
    lanePr(152, 'red', { klass: 'flaky', title: 'Bump axios from 1.7.2 to 1.7.4', reason: 'checks failing: e2e cancelled; re-run requested',
      attempts: [attempt('a1b2c3d4e5f60718293a4b5c6d7e8f90', 'rerun', { summary: 'Re-ran e2e (cancelled)' }),
        attempt('0f9e8d7c6b5a49382716f5e4d3c2b1a0', 'update', { klass: 'behind', outcome: 'running', started: now - 300, finished: null,
          summary: 'Updated the branch with dep_test' })] }),
    lanePr(154, 'green', { reason: 'ready to merge' }),
    lanePr(155, 'parked', { fix_attempts: 3, reason: 'fix budget spent' }),
    lanePr(170, 'green', { kind: 'promotion', base: 'main', author: '', head: '7'.repeat(40), title: 'Promote dep_test to main',
      reason: 'ready; waiting for the operator to merge' }),
    lanePr(171, 'waiting', { lane: 'refactors', base: 'ref_test', author: 'octo-dev', title: 'Split the invoice module',
      reason: 'checks pending or failing: unit pending' }),
  ] });
  const repo = fixture.lanes.repos[0];
  const tooling = exampleLane({ id: 'tooling', staging_branch: 'tooling_test',
    match: [{ authors: ['renovate[bot]'], labels: [], title_regex: '', head_prefix: '' }] });
  repo.lanes.push(tooling, refactors);
  repo.prs.push(lanePr(172, 'green', { lane: 'tooling', base: 'tooling_test', author: 'renovate[bot]',
    title: 'Update actions/checkout to v5', reason: 'ready to merge' }));
  repo.result.lanes.deps = { ...repo.result.lanes.deps, next_promotion: null, counts: { waiting: 1, red: 1, green: 2, parked: 1 } };
  repo.result.lanes.tooling = { error: '', counts: { green: 1 }, next_promotion: now + 2 * 3600 + 10 * 60 - 30, decisions: [] };
  repo.result.lanes.refactors = { error: PAUSE_REASON, counts: { waiting: 1 }, next_promotion: null, decisions: [] };
  repo.promotions = [{ id: 'p170', lane: 'deps', branch: 'promote/dep_test-20261208-0600', number: 170, head: '7'.repeat(40),
    state: 'open', included: [148, 149], reason: '', created: now - 1800, finished: null, paused: 0 }];
  repo.paused_reasons = { refactors: { reason: PAUSE_REASON, at: now - 3 * 3600 } };
  repo.promote_requested = { deps: false, tooling: false, refactors: false };
  return fixture;
}

function getResponse(fixture, url) {
  const { state, runs, prs, events } = fixture;
  const { pathname, searchParams } = url;
  const now = state.last_poll;
  switch (pathname) {
    case '/api/state': return state;
    case '/api/prs': return { prs: searchParams.get('state') === 'closed' ? [] : prs, errors: [], github_errors: [], last_poll: now };
    case '/api/execution': return { settings: state.execution, capacity: state.capacity };
    case '/api/auto-merge': return { settings: { interval_seconds: 60 }, results: {} };
    case '/api/lanes': return fixture.lanes;
    case '/api/lanes/settings': return fixture.lanes.settings;
    case '/api/editor/v1': return { contract: 2, editor: fixture.editor.state };
    case '/api/editor/v1/repos': return fixture.editor.repos;
    case '/api/update': return { current: 'b'.repeat(40), update: {}, latest: { sha: 'b'.repeat(40), branch: 'main' } };
    case '/api/analytics': {
      const totals = { runs: 5, success: 1, failure: 2, minutes: 11, cpu_minutes: 7, peak_memory_bytes: 2 ** 29, measured_runs: 3 };
      const timings = { window_days: Number(searchParams.get('days')), repo: searchParams.get('repo') || null, queue: { samples: 0, p50_seconds: null, p95_seconds: null, total_seconds: 0 },
        workflows: [], jobs: [], steps: [], slowest_gating: fixture.slowestGating || [], regressions: [], note: '' };
      return { days: Number(searchParams.get('days')), repo: searchParams.get('repo') || null, totals, daily: [{ day: new Date(now * 1000).toISOString().slice(0, 10), ...totals }],
        repositories: [{ repo: state.repos[0]?.name, ...totals }], timings, measurement: 'Measured by Docker samples. Daily buckets use UTC.' };
    }
    case '/api/logs/events': return { events, next: null };
    case '/api/logs/runs': return { runs, more: false };
    case '/api/logs': return { text: 'Worker ready', truncated: false };
    case '/api/agent-tokens': return [];
    case '/api/agent-access': return { http_base: origin + '/api/agent/v1', mcp_url: origin + '/agent/mcp', mcp_config_cursor: {}, mcp_config_claude: {}, tailscale: { summary: 'Fixture connection' } };
  }
  // The lane rules editor's choices: branches and labels as GitHub lists them, and the
  // authors of pull requests my-ci has seen.
  if (pathname.endsWith('/lane-choices')) return fixture.laneChoices || { default_branch: 'main', branches: ['dep_test', 'dependabot/npm/lodash-4.17.21', 'factory/report-export', 'main', 'release'], labels: ['dependencies', 'refactor', 'security'], authors: ['dependabot[bot]', 'octo-dev'], error: '' };
  if (pathname.endsWith('/workflows')) return [{ name: 'CI', path: '.github/workflows/ci.yml', pr: true, source: 'workflows', jobs: ['unit'], secrets: [], variables: [] }];
  if (pathname.endsWith('/workflow')) return { path: '.github/workflows/ci.yml', version: 0, versions: [], content: 'name: CI\non: pull_request\n', source_ref: 'a'.repeat(40) };
  const editorRepo = pathname.match(/^\/api\/editor\/v1\/repos\/([^/]+)\/([^/]+)$/);
  if (editorRepo) {
    return `${editorRepo[1]}/${editorRepo[2]}` === fixture.editor.repo.repo ? fixture.editor.repo : undefined;
  }
  const [, , kind, id, resource] = pathname.split('/');
  if (kind !== 'runs') return undefined;
  const run = runs.find(r => r.id === id);
  if (!run) return undefined;
  switch (resource) {
    case undefined: return run;
    case 'resources': return run.started ? [{ timestamp: run.started, cpu_percent: 30 }, { timestamp: run.started + 10, cpu_percent: 46 }] : [];
    case 'artifacts': return [];
    case 'events': return events.filter(event => event.run === id);
    case 'log':
    case 'download-log': return 'Output for ' + run.title;
    case 'reports':
      if (!run.started) return {};
      return { ci: { state: run.state, findings: [], jobs: [{ name: 'billing', state: run.state, checks: [{ name: 'unit', state: run.state, duration: '20s' }], summaries: [] }],
        diagnostics: run.state === 'failure' ? [events[0]?.message || 'Billing assertion failed'] : [] } };
  }
}

function editorWrite(fixture, url, request) {
  const method = request.method();
  const json = () => { try { return request.postDataJSON(); } catch { return null; } };
  if (method === 'PUT' && /^\/api\/repos\/[^/]+\/[^/]+\/secrets$/.test(url.pathname)) return { ok: true };
  const repoRoute = url.pathname.match(/^\/api\/editor\/v1\/repos\/([^/]+)\/([^/]+)\/(review|base-pull|key-audit|effective|preview|try)$/);
  if (!repoRoute) {
    if (method === 'POST' && /^\/api\/editor\/v1\/compute\/[a-z-]+$/.test(url.pathname)) return {};
    return undefined;
  }
  const action = repoRoute[3], body = json();
  if (action === 'review') return { revision: 'next-revision' };
  if (action === 'key-audit') return { ok: true };
  if (action === 'effective') return fixture.editor.effective;
  if (action === 'preview') {
    if (body?.pull === null) return { skip: null, pulls: fixture.editor.preview.pulls, pull: null };
    return fixture.editor.preview;
  }
  if (action === 'try') {
    if (fixture.editor.tryRefusal) {
      return { status: fixture.editor.tryRefusal.status, json: {
        detail: fixture.editor.tryRefusal.detail, code: fixture.editor.tryRefusal.code,
      } };
    }
    return fixture.editor.tryReply;
  }
  if (action === 'base-pull') {
    if (fixture.editor.basePullRefusal) {
      return {status: fixture.editor.basePullRefusal.status, json: {
        detail: fixture.editor.basePullRefusal.detail,
        code: fixture.editor.basePullRefusal.code,
      }};
    }
    return body?.dryRun ? { diff: fixture.editor.diff, branch: 'main' }
      : { url: 'https://github.com/example/atlas/pull/100', number: 100 };
  }
  return undefined;
}

async function openDashboard(page, { fixture = makeFixture(), query = '', setup } = {}) {
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.origin === origin && url.pathname.startsWith('/api/')) {
      fixture.requests.push({ method: request.method(), path: url.pathname, search: url.search, body: request.postData() });
    }
  });
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url());
    if (url.origin !== origin) return route.abort();
    if (url.pathname.startsWith('/mergecraft/static/') && ['/mergecraft/static/hosted.html', '/mergecraft/static/hosted.js', '/mergecraft/static/host-origin.js'].includes(url.pathname)) {
      const file = url.pathname.endsWith('.html') ? 'mergecraft-frame.html'
        : url.pathname.endsWith('host-origin.js') ? 'host-origin.js' : 'mergecraft-frame.js';
      const body = await readFile(path.join(__dirname, file));
      return route.fulfill({ contentType: types[path.extname(file)], headers: {
        'Content-Security-Policy': `default-src 'none'; script-src 'self'; connect-src 'none'; frame-ancestors ${origin}; base-uri 'none'`,
        'Access-Control-Allow-Origin': '*', 'X-Content-Type-Options': 'nosniff',
      }, body });
    }
    if (url.pathname === '/' || url.pathname.startsWith('/static/')) {
      const file = url.pathname === '/' ? 'index.html' : url.pathname.slice(8);
      if (file !== path.basename(file)) return route.fulfill({ status: 404 });
      const body = await readFile(path.join(staticDir, file)).catch(() => null);
      return body ? route.fulfill({ contentType: types[path.extname(file)], headers: { 'Content-Security-Policy': dashboardPolicy }, body }) : route.fulfill({ status: 404 });
    }
    const method = req.method();
    if (method !== 'GET') {
      const value = editorWrite(fixture, url, req);
      if (value !== undefined) {
        if (value.status) return route.fulfill({status: value.status, json: value.json});
        return route.fulfill({json: value});
      }
      unexpectedWrites.get(page)?.push(method + ' ' + url.pathname);
      return route.fulfill({ status: 405, json: { detail: 'Unexpected fixture mutation' } });
    }
    const value = getResponse(fixture, url);
    if (value === undefined) return route.fulfill({ status: 404, json: { detail: 'Resource unavailable' } });
    if (value?.httpStatus) return route.fulfill({ status: value.httpStatus, json: value.json });
    return typeof value === 'string' ? route.fulfill({ contentType: 'text/plain', body: value }) : route.fulfill({ json: value });
  });
  if (setup) await setup(page);
  await page.goto(origin + '/' + query);
  return fixture;
}

module.exports = { test, expect, makeFixture, makeLanesFixture, makeLiveLanesFixture, PAUSE_REASON, exampleLane, lanePr, openDashboard };

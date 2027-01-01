import { createWorkflows } from '../localci/static/dashboard-workflows.mjs';
import test from 'node:test';
import assert from 'node:assert/strict';
import { createAnalytics } from '../localci/static/dashboard-analytics.mjs';

function fixture() {
  const targets = new Map(),
    calls = [];
  function get(id) {
    if (!targets.has(id))
      targets.set(id, {
        value: '',
        listeners: {},
        addEventListener(event, callback) {
          assert.equal(this.listeners[event], undefined, id);
          this.listeners[event] = callback;
        },
      });
    return targets.get(id);
  }
  function api(path, options) {
    return new Promise((resolve, reject) => calls.push({ path, options, resolve, reject }));
  }
  return {
    api,
    get,
    calls,
    esc: (value) => String(value).replaceAll('<', '&lt;'),
    replaceHTML: (el, html) => {
      el.innerHTML = html;
    },
    fixed: String,
    memory: String,
    elapsed: String,
    date: String,
    dataTable: (_, body) => body,
    tableCells: (_, row) => Object.values(row).join('|'),
    repositories: () => [{ name: 'example/z' }, { name: 'example/a' }],
  };
}

function usage(repo) {
  return { repo, days: 1, totals: { runs: 0 }, repositories: [], daily: [], measurement: repo };
}

test('analytics ignores out-of-order results and keeps the selected repository on retry', async () => {
  const inputs = fixture();
  const { get, calls } = inputs;
  const analytics = createAnalytics(inputs);
  get('analytics-days').value = '1';
  const first = analytics.load();
  assert.equal(get('analytics-content').hidden, true);
  get('analytics-repo').value = 'example/a';
  const next = analytics.load();
  assert.equal(calls[1].path, '/analytics?days=1&repo=example%2Fa');
  calls[1].resolve({ ...usage('example/a'), timings: { slowest_gating: [{ label: '<img>' }] } });
  await next;
  calls[0].resolve(usage(''));
  await first;
  assert.equal(get('analytics-note').textContent, 'example/a');
  assert.match(get('analytics-repo').innerHTML, /example\/a.*example\/z/);
  assert.match(get('analytics-timing-slow').innerHTML, /&lt;img>/);
  assert.match(get('analytics-repos').innerHTML, /No retained runs/);
  const retry = analytics.load();
  calls[2].reject(new Error('Forbidden'));
  assert.equal(await retry, false);
  assert.match(get('analytics-status').textContent, /previously loaded.*Forbidden/);
  const recovery = analytics.load();
  calls[3].resolve(usage('example/a'));
  await recovery;
  assert.doesNotMatch(get('analytics-status').textContent, /Forbidden/);
  assert.doesNotMatch(get('analytics-timing-slow').innerHTML, /img/);
});

test('same filter shares one flight until navigation invalidates it', async () => {
  const inputs = fixture();
  const analytics = createAnalytics(inputs);
  inputs.get('analytics-days').value = '1';
  const old = analytics.load();
  assert.equal(analytics.load(), old);
  analytics.leave();
  const current = analytics.load();
  assert.equal(inputs.calls.length, 2);
  inputs.calls[0].reject(new Error('old'));
  await old;
  assert.equal(analytics.load(), current);
  inputs.calls[1].resolve(usage(''));
  await current;
  assert.match(inputs.get('analytics-status').textContent, /24 hours/);
});

function workflowFixture() {
  const inputs = fixture();
  const workflows = createWorkflows({
    ...inputs,
    root: { querySelectorAll: () => [] },
    credentialChoices() {},
    confirmPurge: () => true,
    notice() {},
  });
  function open(name) {
    const start = inputs.calls.length;
    const loaded = workflows.open({ name, config: { workflows: ['saved.yml'] } });
    const requests = inputs.calls.slice(start);
    const find = (action) => requests.find((call) => call.path === '/repos/' + name + '/' + action);
    assert.equal(requests.length, 3);
    return {
      loaded,
      cache: find('dependency-cache'),
      audit: find('workflow-audit'),
      choices: find('workflows'),
    };
  }
  return { ...inputs, workflows, open };
}

test('repository switches invalidate cache, audit and discovery, including late failures', async () => {
  const { get, open, workflows } = workflowFixture();
  const first = open('example/first');
  workflows.close();
  const next = open('example/next');
  assert.match(get('workflow-options').textContent, /Loading/);
  assert.deepEqual(workflows.selection(), ['saved.yml']);
  next.cache.resolve({ bytes: 2 ** 20 });
  next.audit.resolve(null);
  next.choices.resolve([{ path: 'saved.yml', name: '<test>', local_version: '<img>', pr: true }]);
  await next.loaded;
  first.cache.resolve({ bytes: 2 ** 24 });
  first.audit.reject(new Error('stale'));
  first.choices.resolve([]);
  await first.loaded;
  assert.match(get('repo-dependency-cache-size').textContent, /1.0 MiB/);
  assert.match(get('workflow-audit-status').textContent, /No workflow audit/);
  assert.match(get('workflow-options').innerHTML, /&lt;test>.*&lt;img>/);
});

test('one audit refresh supersedes discovery and a forbidden request can be retried', async () => {
  const { get, open, calls } = workflowFixture();
  const repo = open('example/repo');
  const button = get('workflow-audit-refresh');
  const refresh = button.listeners.click();
  await button.listeners.click();
  assert.equal(calls.length, 4);
  assert.equal(calls[3].options.method, 'POST');
  calls[3].reject(Object.assign(new Error('Forbidden'), { status: 403 }));
  await refresh;
  assert.equal(button.disabled, false);
  assert.equal(get('workflow-audit-status').textContent, 'Forbidden');
  const retry = button.listeners.click();
  calls[4].resolve({ ref: 'latest' });
  await retry;
  repo.audit.resolve({ ref: 'old' });
  repo.cache.resolve({});
  repo.choices.resolve([]);
  await repo.loaded;
  assert.match(get('workflow-audit-status').textContent, /latest/);
  assert.match(get('workflow-audit-checks').innerHTML, /No checks ran/);
});

test('purge rechecks the size once and the original size cannot overwrite it', async () => {
  const { get, open, calls } = workflowFixture();
  const repo = open('example/repo');
  const button = get('repo-dependency-cache-purge');
  const purge = button.listeners.click();
  await button.listeners.click();
  assert.equal(calls.length, 4);
  assert.equal(calls[3].options.method, 'DELETE');
  calls[3].resolve({});
  await Promise.resolve();
  calls[4].resolve({ purge_pending: true });
  await purge;
  repo.cache.resolve({ bytes: 2 ** 20 });
  repo.audit.resolve(null);
  repo.choices.resolve([]);
  await repo.loaded;
  assert.equal(get('repo-dependency-cache-size').textContent, ' (clearing)');
  assert.equal(button.disabled, false);
});

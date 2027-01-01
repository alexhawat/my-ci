import {readFileSync} from 'node:fs';
import assert from 'node:assert/strict';
import test from 'node:test';

const load = () => import('../localci/static/editor-shell.mjs');
let createShell;
test.before(async () => {
  ({createShell} = await load());
});

const REPO = 'example/atlas';
const REVISION = 'a4ff1559f95837bf';
const COMMIT = 'c'.repeat(40);
const SETTINGS = {
  review: true, failureThreshold: 'major', ciRequiresReview: false,
  timeoutSeconds: 3000, tokenCeiling: null, publishWorkflowReview: false, runBotPrs: false,
};
const PIPELINE = [];
const LOADED = {
  revision: REVISION, settings: SETTINGS, pipeline: PIPELINE, secretNames: [], baseText: null,
  base: {branch: 'main', commit: COMMIT, present: false, error: null},
};

function fakeFrame() {
  const messages = [];
  return {messages, postMessage(message, target) { messages.push({message, target}); }};
}

function makeShell({repo = REPO, readOnly = false, theme = 'dark', api, ui = {}} = {}) {
  const frame = fakeFrame();
  const calls = [];
  const apiFn = api || (async (path, options = {}) => {
    calls.push({path, options});
    return {};
  });
  const uiObject = {
    frameWindow: () => frame,
    theme: () => theme,
    readOnly: () => readOnly,
    confirm: async () => true,
    askKey: async () => null,
    openRun: () => {},
    configure: () => {},
    docs: () => {},
    ...ui,
  };
  const shell = createShell({repo, origin: 'null', api: apiFn, ui: uiObject});
  return {shell, frame, calls, ui: uiObject};
}

const data = (type, payload, id = 1) => ({friend: 1, id, type, payload});
const event = (source, origin, value) => ({source, origin, data: value});
const send = (harness, value, {source, origin = 'null'} = {}) =>
  harness.shell.handle(event(source ?? harness.frame, origin, value));

function reply(harness, index = 0) {
  assert.ok(harness.frame.messages[index], `no reply at ${index}`);
  return harness.frame.messages[index];
}

function replyFor(harness, id) {
  const found = harness.frame.messages.find(({message}) => message.id === id);
  assert.ok(found, `no reply for id ${id}`);
  return found;
}

function assertEnvelope(message, id) {
  assert.deepEqual(Object.keys(message).sort(), ['friend', 'id', 'ok', 'payload'].sort());
  assert.equal(message.friend, 1);
  assert.equal(message.id, id);
  assert.equal(message.ok, true);
}

function assertRefusal(message, id, code) {
  assert.deepEqual(Object.keys(message).sort(), ['error', 'friend', 'id', 'ok'].sort());
  assert.equal(message.friend, 1);
  assert.equal(message.id, id);
  assert.equal(message.ok, false);
  assert.deepEqual(Object.keys(message.error).sort(), ['code', 'message'].sort());
  assert.equal(message.error.code, code);
  assert.equal(typeof message.error.message, 'string');
}

// --------------------------------------------------------------- acceptance (W1.3)

test('another source, a foreign origin or a malformed envelope is dropped without a reply or a call', async () => {
  const harness = makeShell();
  const other = fakeFrame();
  const cases = [
    {source: other, origin: 'null', value: data('ready', {contract: 1})},
    {source: harness.frame, origin: 'https://dashboard.example.com', value: data('ready', {contract: 1})},
    {source: harness.frame, origin: '', value: data('ready', {contract: 1})},
    {source: harness.frame, origin: 'null', value: {friend: 1, id: 1, type: 'ready'}},
    {source: harness.frame, origin: 'null', value: {friend: 1, id: 1, type: 'ready', payload: {}, extra: 1}},
    {source: harness.frame, origin: 'null', value: {friend: 2, id: 1, type: 'ready', payload: {contract: 1}}},
    {source: harness.frame, origin: 'null', value: {friend: 1, id: '1', type: 'ready', payload: {contract: 1}}},
    {source: harness.frame, origin: 'null', value: {friend: 1, id: 1.5, type: 'ready', payload: {contract: 1}}},
    {source: harness.frame, origin: 'null', value: {friend: 1, id: 0, type: 'ready', payload: {contract: 1}}},
    {source: harness.frame, origin: 'null', value: {friend: 1, id: 1, type: 'ready', payload: []}},
    {source: harness.frame, origin: 'null', value: {friend: 1, id: 1, type: 7, payload: {contract: 1}}},
    {source: harness.frame, origin: 'null', value: null},
  ];
  for (const item of cases) {
    await send(harness, item.value, {source: item.source, origin: item.origin});
  }
  assert.deepEqual(harness.frame.messages, []);
  assert.deepEqual(harness.calls, []);
});

test('an unknown type is answered unknown-type', async () => {
  const harness = makeShell();
  await send(harness, data('nope', {}));
  const message = reply(harness).message;
  assertRefusal(message, 1, 'unknown-type');
});

test('preview forwards the draft to the opened repository', async () => {
  const answer = {
    skip: null,
    pulls: [{number: 7, title: 'Add the reviewer panel', author: 'octocat', labels: ['review']}],
    pull: {author: 'octocat', labels: ['review'], bot: false},
  };
  const harness = makeShell({api: async (path, options = {}) => {
    harness.calls.push({path, options});
    return answer;
  }});
  await send(harness, data('preview', {
    pull: 7, settings: SETTINGS, pipeline: PIPELINE, baseText: 'agents: {}\n',
  }, 2));
  assert.equal(harness.calls.length, 1);
  assert.equal(harness.calls[0].path, `/editor/v1/repos/${REPO}/preview`);
  assert.equal(harness.calls[0].options.method, 'POST');
  assert.deepEqual(JSON.parse(harness.calls[0].options.body), {
    pull: 7, settings: SETTINGS, pipeline: PIPELINE, baseText: 'agents: {}\n',
  });
  const message = reply(harness).message;
  assertEnvelope(message, 2);
  assert.deepEqual(message.payload, answer);
});

test('preview refuses a repository, an unlisted key or a non-integer pull before any request', async () => {
  const harness = makeShell();
  for (const payload of [
    {pull: null, settings: SETTINGS, pipeline: PIPELINE, baseText: null, repo: 'example/relay'},
    {pull: null, settings: SETTINGS, pipeline: PIPELINE, baseText: null, extra: 1},
    {pull: null, settings: SETTINGS, pipeline: PIPELINE},
    {pull: '7', settings: SETTINGS, pipeline: PIPELINE, baseText: null},
    {pull: 1.5, settings: SETTINGS, pipeline: PIPELINE, baseText: null},
    {pull: true, settings: SETTINGS, pipeline: PIPELINE, baseText: null},
  ]) {
    await send(harness, data('preview', payload));
  }
  assert.equal(harness.frame.messages.length, 6);
  for (const {message} of harness.frame.messages) assertRefusal(message, 1, 'bad-payload');
  assert.deepEqual(harness.calls, []);
});

test('ready answers the contract, theme, repository and read-only flag', async () => {
  const run = makeShell({readOnly: false, theme: 'dark'});
  await send(run, data('ready', {contract: 2}, 7));
  const message = reply(run).message;
  assertEnvelope(message, 7);
  assert.deepEqual(message.payload, {contract: 2, theme: 'dark', repo: REPO, readOnly: false});
  assert.equal(run.frame.messages[0].target, '*');

  const watched = makeShell({readOnly: true, theme: 'light'});
  await send(watched, data('ready', {contract: 2}, 8));
  assert.deepEqual(reply(watched).message.payload,
    {contract: 2, theme: 'light', repo: REPO, readOnly: true});
});

test('a contract-2 ready announces a working frame; a mismatch does not', async () => {
  let calls = 0;
  const harness = makeShell({ui: {ready: () => { calls += 1; }}});
  await send(harness, data('ready', {contract: 2}));
  assert.equal(calls, 1);
  await send(harness, data('ready', {contract: 1}));
  assert.equal(calls, 1);
});

test('another contract number is answered contract-mismatch and names both numbers', async () => {
  const harness = makeShell();
  await send(harness, data('ready', {contract: 1}));
  const message = reply(harness).message;
  assertRefusal(message, 1, 'contract-mismatch');
  assert.match(message.error.message, /\b1\b/);
  assert.match(message.error.message, /\b2\b/);
  assert.deepEqual(harness.calls, []);
});

test('ready refuses a payload that is not exactly {contract}', async () => {
  const harness = makeShell();
  for (const payload of [{}, {contract: 1, extra: true}, {contract: '1'}, {contract: 0}]) {
    await send(harness, data('ready', payload));
  }
  assert.equal(harness.frame.messages.length, 4);
  for (const {message} of harness.frame.messages) assertRefusal(message, 1, 'bad-payload');
});

// ---------------------------------------------------- binding and compute (W1.4)

test('load and effective name only the shell repository', async () => {
  const harness = makeShell({api: async (path, options = {}) => {
    harness.calls.push({path, options});
    return path.endsWith('/effective') ? {blockers: []} : {repo: REPO, ...LOADED};
  }});
  await send(harness, data('load', {}, 2));
  assert.equal(harness.calls[0].path, `/editor/v1/repos/${REPO}`);
  assert.equal(harness.calls[0].options.method || 'GET', 'GET');
  assert.deepEqual(reply(harness, 0).message.payload, LOADED);

  await send(harness, data('effective', {baseText: null, settings: SETTINGS, pipeline: PIPELINE}, 3));
  assert.equal(harness.calls[1].path, `/editor/v1/repos/${REPO}/effective`);
  assert.equal(harness.calls[1].options.method, 'POST');
  assert.deepEqual(JSON.parse(harness.calls[1].options.body),
    {baseText: null, settings: SETTINGS, pipeline: PIPELINE});
});

test('a repository, owner or any unlisted key in load or effective is bad-payload with no call', async () => {
  const harness = makeShell();
  for (const [type, payload] of [
    ['load', {repo: 'example/relay'}],
    ['load', {owner: 'example'}],
    ['load', {name: REPO}],
    ['effective', {baseText: null, settings: SETTINGS, pipeline: PIPELINE, repo: 'example/relay'}],
    ['effective', {baseText: null, settings: SETTINGS}],
  ]) {
    await send(harness, data(type, payload));
  }
  assert.equal(harness.frame.messages.length, 5);
  for (const {message} of harness.frame.messages) assertRefusal(message, 1, 'bad-payload');
  assert.deepEqual(harness.calls, []);
});

test('the seven compute names are POSTs to their own route with the body', async () => {
  const names = ['check', 'edit', 'view', 'route', 'stage-schema', 'stage-render', 'stage-parse'];
  for (const [index, name] of names.entries()) {
    const harness = makeShell({api: async (path, options = {}) => {
      harness.calls.push({path, options});
      return {name, echoed: true};
    }});
    const body = name === 'stage-schema' ? {id: 'my-ci'} : {probe: name};
    await send(harness, data('compute', {name, body}, index + 1));
    assert.equal(harness.calls.length, 1, name);
    assert.equal(harness.calls[0].path, `/editor/v1/compute/${name}`);
    assert.equal(harness.calls[0].options.method, 'POST');
    assert.deepEqual(JSON.parse(harness.calls[0].options.body), body);
    assert.deepEqual(reply(harness).message.payload, {name, echoed: true});
  }
});

test('compute refuses names outside the contract and a body that is not an object', async () => {
  const harness = makeShell();
  for (const [name, body] of [
    ['meta', {}], ['plan2', {}], ['../x', {}], ['CHECK', {}], ['check', []], ['check', 'x'],
    ['stage-schema', {}],
  ]) {
    await send(harness, data('compute', {name, body}));
  }
  assert.equal(harness.frame.messages.length, 7);
  for (const {message} of harness.frame.messages) assertRefusal(message, 1, 'bad-payload');
  assert.deepEqual(harness.calls, []);
});

test('compute forwards plan and catalog to their own routes', async () => {
  for (const [index, name] of ['plan', 'catalog'].entries()) {
    const harness = makeShell({api: async (path, options = {}) => {
      harness.calls.push({path, options});
      return {name, echoed: true};
    }});
    const body = name === 'plan' ? {effective: {}, pull: {}} : {configText: null};
    await send(harness, data('compute', {name, body}, index + 1));
    assert.equal(harness.calls.length, 1, name);
    assert.equal(harness.calls[0].path, `/editor/v1/compute/${name}`);
    assert.equal(harness.calls[0].options.method, 'POST');
    assert.deepEqual(JSON.parse(harness.calls[0].options.body), body);
    assert.deepEqual(reply(harness).message.payload, {name, echoed: true});
  }
});

// --------------------------------------------------------------- writes (W1.5)

test('save-my-ci confirms the repository and summary, then sends one review PUT', async () => {
  const confirmations = [];
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      return {revision: 'next-revision'};
    },
    ui: {confirm: async (action, explanation, options) => {
      confirmations.push({action, explanation, options});
      return true;
    }},
  });
  await send(harness, data('save-my-ci', {
    revision: REVISION, settings: SETTINGS, pipeline: PIPELINE,
    summary: ['Raise the review budget', 'Pin the model'],
  }, 4));
  assert.equal(confirmations.length, 1);
  assert.equal(typeof confirmations[0].options.details, 'string');
  assert.match(confirmations[0].options.details, new RegExp(REPO));
  assert.match(confirmations[0].options.details, /Raise the review budget/);
  assert.match(confirmations[0].options.details, /Pin the model/);
  assert.equal(harness.calls.length, 1);
  assert.equal(harness.calls[0].path, `/editor/v1/repos/${REPO}/review`);
  assert.equal(harness.calls[0].options.method, 'PUT');
  assert.deepEqual(JSON.parse(harness.calls[0].options.body),
    {revision: REVISION, settings: SETTINGS, pipeline: PIPELINE});
  assert.deepEqual(reply(harness).message.payload, {revision: 'next-revision'});
});

test('save-base shows the API dry-run branch and diff, then sends the same body for real', async () => {
  const confirmations = [];
  const serverDiff = '--- a/.mergecraft/config.yaml\n+++ b/.mergecraft/config.yaml\n+reviewer-2: {}\n';
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      const body = JSON.parse(options.body);
      if (body.dryRun) return {diff: serverDiff, branch: 'main'};
      return {url: 'https://github.com/example/atlas/pull/7', number: 7};
    },
    ui: {confirm: async (action, explanation, options) => {
      confirmations.push({action, explanation, options});
      return true;
    }},
  });
  await send(harness, data('save-base', {
    baseCommit: COMMIT, configText: 'agents: {}\n', summary: ['Add a reviewer'],
  }, 5));
  assert.equal(harness.calls.length, 2);
  const dry = JSON.parse(harness.calls[0].options.body);
  assert.deepEqual(dry, {baseCommit: COMMIT, configText: 'agents: {}\n', summary: ['Add a reviewer'], dryRun: true});
  assert.equal(confirmations.length, 1);
  assert.equal(typeof confirmations[0].options.details, 'string');
  assert.match(confirmations[0].options.details, new RegExp(REPO));
  assert.match(confirmations[0].options.details, /main/);
  assert.ok(confirmations[0].options.details.includes(serverDiff));
  const real = JSON.parse(harness.calls[1].options.body);
  assert.deepEqual(real, {...dry, dryRun: false});
  assert.deepEqual(reply(harness).message.payload,
    {url: 'https://github.com/example/atlas/pull/7', number: 7});
});

test('save-base refuses a diff key as bad-payload and never reads, shows or sends it', async () => {
  const confirmations = [];
  const harness = makeShell({
    ui: {confirm: async (...args) => { confirmations.push(args); return true; }},
  });
  await send(harness, data('save-base', {
    baseCommit: COMMIT, configText: 'agents: {}\n', summary: ['x'], diff: 'FRAME DIFF',
  }));
  assertRefusal(reply(harness).message, 1, 'bad-payload');
  assert.deepEqual(harness.calls, []);
  assert.deepEqual(confirmations, []);
});

test('cancelling the save-base confirmation sends nothing after the dry run and replies cancelled', async () => {
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      return {diff: 'SERVER DIFF', branch: 'main'};
    },
    ui: {confirm: async () => false},
  });
  await send(harness, data('save-base', {baseCommit: COMMIT, configText: 'agents: {}\n', summary: []}, 6));
  assert.equal(harness.calls.length, 1);
  assertRefusal(reply(harness).message, 6, 'cancelled');
});

test('a refused dry run is replied with its code and opens no dialog', async () => {
  for (const [code, status] of [['stale', 409], ['no-change', 422], ['invalid', 422]]) {
    const confirmations = [];
    const harness = makeShell({
      api: async () => {
        throw Object.assign(new Error(`refused: ${code}`), {status, code, detail: `detail: ${code}`});
      },
      ui: {confirm: async (...args) => { confirmations.push(args); return true; }},
    });
    await send(harness, data('save-base', {baseCommit: COMMIT, configText: 'agents: {}\n', summary: []}, 9));
    const message = reply(harness).message;
    assertRefusal(message, 9, code);
    assert.equal(message.error.message, `detail: ${code}`);
    assert.deepEqual(confirmations, []);
  }
});

test('a stale refusal of the real write is replied stale', async () => {
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      const body = JSON.parse(options.body);
      if (body.dryRun) return {diff: 'SERVER DIFF', branch: 'main'};
      throw Object.assign(new Error('The review settings changed'), {status: 409, code: 'stale', detail: 'The review settings changed'});
    },
    ui: {confirm: async () => true},
  });
  await send(harness, data('save-base', {baseCommit: COMMIT, configText: 'agents: {}\n', summary: []}, 10));
  assertRefusal(reply(harness).message, 10, 'stale');
  assert.equal(harness.calls.length, 2);
});

test('a second write while one is pending is busy, including during the dry run', async () => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const confirmations = [];
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      return {diff: 'SERVER DIFF', branch: 'main'};
    },
    ui: {confirm: async (...args) => { confirmations.push(args); await gate; return false; }},
  });
  const first = send(harness, data('save-base', {baseCommit: COMMIT, configText: 'a\n', summary: []}, 11));
  await new Promise(resolve => setImmediate(resolve));
  await send(harness, data('save-my-ci', {revision: REVISION, settings: SETTINGS, pipeline: PIPELINE, summary: []}, 12));
  assertRefusal(reply(harness).message, 12, 'busy');
  assert.equal(confirmations.length, 1);
  release();
  await first;
  assertRefusal(replyFor(harness, 11).message, 11, 'cancelled');

  // The dry run alone is a write: a second write before the dialog opens is busy too.
  let releaseDry;
  const dryGate = new Promise(resolve => { releaseDry = resolve; });
  const during = makeShell({
    api: async (path, options = {}) => {
      during.calls.push({path, options});
      if (JSON.parse(options.body).dryRun) await dryGate;
      return {diff: 'SERVER DIFF', branch: 'main'};
    },
    ui: {confirm: async () => false},
  });
  const dry = send(during, data('save-base', {baseCommit: COMMIT, configText: 'b\n', summary: []}, 13));
  await new Promise(resolve => setImmediate(resolve));
  await send(during, data('set-key', {name: 'OPENAI_API_KEY'}, 14));
  assertRefusal(reply(during).message, 14, 'busy');
  releaseDry();
  await dry;
});

test('a read-only shell answers read-only and requests nothing', async () => {
  const harness = makeShell({readOnly: true});
  for (const [type, payload] of [
    ['save-my-ci', {revision: REVISION, settings: SETTINGS, pipeline: PIPELINE, summary: []}],
    ['save-base', {baseCommit: COMMIT, configText: 'a\n', summary: []}],
    ['set-key', {name: 'OPENAI_API_KEY'}],
  ]) {
    await send(harness, data(type, payload));
  }
  assert.equal(harness.frame.messages.length, 3);
  for (const {message} of harness.frame.messages) assertRefusal(message, 1, 'read-only');
  assert.deepEqual(harness.calls, []);
});

test('try confirms the repository, pull number and title from the last preview reply', async () => {
  const confirmations = [];
  const runId = 'b'.repeat(32);
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      if (path.endsWith('/preview')) {
        return {
          skip: null,
          pulls: [{number: 7, title: 'Add the reviewer panel', author: 'octocat', labels: ['review']}],
          pull: {author: 'octocat', labels: ['review'], bot: false},
        };
      }
      return {run: runId};
    },
    ui: {confirm: async (action, explanation, options) => {
      confirmations.push({action, explanation, options});
      return true;
    }},
  });
  await send(harness, data('preview', {
    pull: 7, settings: SETTINGS, pipeline: PIPELINE, baseText: null,
  }, 20));
  await send(harness, data('try', {pull: 7}, 21));
  assert.equal(confirmations.length, 1);
  assert.equal(typeof confirmations[0].options.details, 'string');
  const details = confirmations[0].options.details;
  assert.match(details, new RegExp(REPO));
  assert.match(details, /#7/);
  assert.match(details, /Add the reviewer panel/);
  assert.match(details, /runs the saved pipeline as an ordinary retry/);
  assert.ok(!details.includes('unsaved changes are not used'));
  const tryCall = harness.calls.find(call => call.path.endsWith('/try'));
  assert.ok(tryCall);
  assert.equal(tryCall.path, `/editor/v1/repos/${REPO}/try`);
  assert.equal(tryCall.options.method, 'POST');
  assert.deepEqual(JSON.parse(tryCall.options.body), {pull: 7});
  assertEnvelope(reply(harness, 1).message, 21);
  assert.deepEqual(reply(harness, 1).message.payload, {run: runId});
});

test('try adds the unsaved-changes sentence when the shell is dirty', async () => {
  const confirmations = [];
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      if (path.endsWith('/preview')) {
        return {
          skip: null,
          pulls: [{number: 7, title: 'Add the reviewer panel', author: 'octocat', labels: ['review']}],
          pull: {author: 'octocat', labels: ['review'], bot: false},
        };
      }
      return {run: 'c'.repeat(32)};
    },
    ui: {confirm: async (action, explanation, options) => {
      confirmations.push({action, explanation, options});
      return true;
    }},
  });
  await send(harness, data('dirty', {dirty: true}, 30));
  await send(harness, data('preview', {
    pull: 7, settings: SETTINGS, pipeline: PIPELINE, baseText: null,
  }, 31));
  await send(harness, data('try', {pull: 7}, 32));
  assert.equal(confirmations.length, 1);
  const details = confirmations[0].options.details;
  assert.match(details, /unsaved changes are not used/);
  assert.match(details, /runs the saved pipeline as an ordinary retry/);
});

test('try without confirmation sends nothing and replies cancelled', async () => {
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      if (path.endsWith('/preview')) {
        return {
          skip: null,
          pulls: [{number: 7, title: 'Add the reviewer panel', author: 'octocat', labels: ['review']}],
          pull: {author: 'octocat', labels: ['review'], bot: false},
        };
      }
      return {run: 'd'.repeat(32)};
    },
    ui: {confirm: async () => false},
  });
  await send(harness, data('preview', {
    pull: 7, settings: SETTINGS, pipeline: PIPELINE, baseText: null,
  }, 40));
  await send(harness, data('try', {pull: 7}, 41));
  assertRefusal(reply(harness, 1).message, 41, 'cancelled');
  assert.ok(!harness.calls.some(call => call.path.endsWith('/try')));
});

test('try is busy during a pending write and read-only on a readOnly repository, without a dialog', async () => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const confirmations = [];
  const busy = makeShell({
    api: async (path, options = {}) => {
      busy.calls.push({path, options});
      return {diff: 'SERVER DIFF', branch: 'main'};
    },
    ui: {confirm: async (...args) => { confirmations.push(args); await gate; return false; }},
  });
  const first = send(busy, data('save-base', {baseCommit: COMMIT, configText: 'a\n', summary: []}, 50));
  await new Promise(resolve => setImmediate(resolve));
  await send(busy, data('try', {pull: 7}, 51));
  assertRefusal(reply(busy).message, 51, 'busy');
  assert.equal(confirmations.length, 1);
  release();
  await first;
  assert.ok(!busy.calls.some(call => call.path.endsWith('/try')));

  const readOnlyConfirmations = [];
  const watched = makeShell({
    readOnly: true,
    ui: {confirm: async (...args) => { readOnlyConfirmations.push(args); return true; }},
  });
  await send(watched, data('try', {pull: 7}, 52));
  assertRefusal(reply(watched).message, 52, 'read-only');
  assert.deepEqual(readOnlyConfirmations, []);
  assert.deepEqual(watched.calls, []);
});

test('try refuses a non-integer pull, an unlisted key or a repository before a dialog', async () => {
  const asked = [];
  const harness = makeShell({
    ui: {confirm: async (...args) => { asked.push(args); return true; }},
  });
  for (const payload of [
    {pull: '7'}, {pull: 1.5}, {pull: null}, {pull: true}, {pull: 0}, {pull: -1},
    {pull: 7, repo: 'example/relay'}, {pull: 7, settings: SETTINGS}, {},
  ]) {
    await send(harness, data('try', payload));
  }
  assert.equal(harness.frame.messages.length, 9);
  for (const {message} of harness.frame.messages) assertRefusal(message, 1, 'bad-payload');
  assert.deepEqual(asked, []);
  assert.deepEqual(harness.calls, []);
});

test('a new key stored from the frame never has its value in any reply', async () => {
  const value = 'fixture-only-new-key-value';
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      return {ok: true};
    },
    ui: {askKey: async name => { assert.equal(name, 'TEAM_B_API_KEY'); return value; }},
  });
  await send(harness, data('set-key', {name: 'TEAM_B_API_KEY'}, 60));
  assert.deepEqual(reply(harness).message.payload, {stored: true});
  assert.ok(!JSON.stringify(harness.frame.messages).includes(value));
  assert.deepEqual(JSON.parse(harness.calls[0].options.body),
    {name: 'TEAM_B_API_KEY', value, scope: 'review'});
  assert.deepEqual(JSON.parse(harness.calls[1].options.body), {name: 'TEAM_B_API_KEY'});
});

test('summary lines and the returned diff reach the UI as plain strings', async () => {
  let summaryDetails;
  const save = makeShell({ui: {confirm: async (action, explanation, options) => {
    summaryDetails = options.details; return false;
  }}});
  await send(save, data('save-my-ci', {
    revision: REVISION, settings: SETTINGS, pipeline: PIPELINE,
    summary: ['<img src=x onerror=alert(1)>'],
  }));
  assert.equal(typeof summaryDetails, 'string');
  assert.ok(summaryDetails.includes('<img src=x onerror=alert(1)>'));

  let diffDetails;
  const base = makeShell({
    api: async (path, options) => JSON.parse(options.body).dryRun
      ? {diff: 'line <b>one</b>\nline two', branch: 'main'}
      : {url: 'u', number: 1},
    ui: {confirm: async (action, explanation, options) => { diffDetails = options.details; return false; }},
  });
  await send(base, data('save-base', {baseCommit: COMMIT, configText: 'a\n', summary: ['plain']}));
  assert.equal(typeof diffDetails, 'string');
  assert.ok(diffDetails.includes('line <b>one</b>\nline two'));
});

// ---------------------------------------------------- keys, open, dirty (W1.6)

test('set-key refuses a lower-case name, GITHUB_TOKEN and a name without API_KEY before a dialog', async () => {
  const asked = [];
  const harness = makeShell({ui: {askKey: async name => { asked.push(name); return 'value'; }}});
  for (const name of ['openai_api_key', 'GITHUB_TOKEN', 'GH_TOKEN', 'OPENAI', 'TEAM-API_KEY']) {
    await send(harness, data('set-key', {name}));
  }
  assert.equal(harness.frame.messages.length, 5);
  for (const {message} of harness.frame.messages) assertRefusal(message, 1, 'bad-payload');
  assert.deepEqual(asked, []);
  assert.deepEqual(harness.calls, []);
});

test('set-key stores the typed value, audits the name and replies stored true', async () => {
  const harness = makeShell({
    api: async (path, options = {}) => {
      harness.calls.push({path, options});
      return path.endsWith('/key-audit') ? {ok: true} : {ok: true};
    },
    ui: {askKey: async name => { assert.equal(name, 'OPENAI_API_KEY'); return 'sk-live-secret'; }},
  });
  await send(harness, data('set-key', {name: 'OPENAI_API_KEY'}, 15));
  assert.equal(harness.calls.length, 2);
  assert.equal(harness.calls[0].path, `/repos/${REPO}/secrets`);
  assert.equal(harness.calls[0].options.method, 'PUT');
  assert.deepEqual(JSON.parse(harness.calls[0].options.body),
    {name: 'OPENAI_API_KEY', value: 'sk-live-secret', scope: 'review'});
  assert.equal(harness.calls[1].path, `/editor/v1/repos/${REPO}/key-audit`);
  assert.equal(harness.calls[1].options.method, 'POST');
  assert.deepEqual(JSON.parse(harness.calls[1].options.body), {name: 'OPENAI_API_KEY'});
  assert.deepEqual(reply(harness).message.payload, {stored: true});
  assert.ok(!JSON.stringify(harness.frame.messages).includes('sk-live-secret'));
});

test('cancelling the key dialog replies stored false and stores nothing', async () => {
  const harness = makeShell({ui: {askKey: async () => null}});
  await send(harness, data('set-key', {name: 'OPENAI_API_KEY'}, 16));
  assert.deepEqual(reply(harness).message.payload, {stored: false});
  assert.deepEqual(harness.calls, []);
});

test('open validates the run id and ignores an id for configure and docs', async () => {
  const opened = [];
  const harness = makeShell({ui: {
    openRun: id => opened.push(['run', id]),
    configure: repo => opened.push(['configure', repo]),
    docs: () => opened.push(['docs']),
  }});
  const runId = 'a'.repeat(32);
  await send(harness, data('open', {target: 'run', id: runId}, 17));
  await send(harness, data('open', {target: 'run', id: 'not-a-run'}, 18));
  await send(harness, data('open', {target: 'configure', id: 'ignored'}, 19));
  await send(harness, data('open', {target: 'docs', id: 'ignored'}, 20));
  await send(harness, data('open', {target: 'elsewhere'}, 21));
  assert.deepEqual(opened, [['run', runId], ['configure', REPO], ['docs']]);
  assertRefusal(reply(harness, 1).message, 18, 'bad-payload');
  assertRefusal(reply(harness, 4).message, 21, 'bad-payload');
});

test('dirty sets and clears the guard', async () => {
  const harness = makeShell();
  assert.equal(harness.shell.dirty, false);
  await send(harness, data('dirty', {dirty: true}, 22));
  assert.equal(harness.shell.dirty, true);
  assert.deepEqual(reply(harness).message.payload, {dirty: true});
  await send(harness, data('dirty', {dirty: false}, 23));
  assert.equal(harness.shell.dirty, false);
  assert.deepEqual(reply(harness, 1).message.payload, {dirty: false});
});

test('theme, reload and closing events go to the frame window with "*"', () => {
  const harness = makeShell();
  harness.shell.sendTheme('light');
  harness.shell.reload();
  harness.shell.closing();
  assert.deepEqual(harness.frame.messages.map(({message, target}) => ({message, target})), [
    {message: {friend: 1, type: 'theme', payload: {theme: 'light'}}, target: '*'},
    {message: {friend: 1, type: 'reload', payload: {}}, target: '*'},
    {message: {friend: 1, type: 'closing', payload: {}}, target: '*'},
  ]);
});

test('every reply goes to the frame window with "*" and only the D6 keys', async () => {
  const harness = makeShell();
  await send(harness, data('ready', {contract: 1}, 24));
  await send(harness, data('load', {}, 25));
  await send(harness, data('nope', {}, 26));
  for (const {message, target} of harness.frame.messages) {
    assert.equal(target, '*');
    assert.equal(message.friend, 1);
    if (message.ok) {
      assert.deepEqual(Object.keys(message).sort(), ['friend', 'id', 'ok', 'payload'].sort());
    } else {
      assert.deepEqual(Object.keys(message).sort(), ['error', 'friend', 'id', 'ok'].sort());
    }
  }
});

// --------------------------------------------------------------- the host's own words for a write

test('a compute refusal keeps the code and sentence of the editor service', async () => {
  const message = 'timeoutSeconds: Input should be less than or equal to 3000';
  const harness = makeShell({api: async () => {
    throw Object.assign(new Error(message), {status: 422, body: {error: {code: 'invalid', message}}});
  }});
  await send(harness, data('compute', {name: 'stage-parse', body: {stage: 'my-ci', text: '{}'}}, 9));
  const answer = replyFor(harness, 9).message;
  assertRefusal(answer, 9, 'invalid');
  assert.equal(answer.error.message, message);
});

test('each write reports what happened and posts no reload event to the frame that asked', async () => {
  const saved = [];
  const harness = makeShell({
    api: async () => ({revision: REVISION, number: 7, url: 'https://github.com/example/atlas/pull/7'}),
    ui: {saved: message => saved.push(message), askKey: async () => 'typed-in-the-test'},
  });
  await send(harness, data('save-my-ci', {revision: REVISION, settings: SETTINGS, pipeline: PIPELINE, summary: []}, 1));
  await send(harness, data('save-base', {baseCommit: COMMIT, configText: 'a: 1\n', summary: []}, 2));
  await send(harness, data('set-key', {name: 'OPENAI_API_KEY'}, 3));
  assert.equal(saved.length, 3);
  assert.match(saved[0], /Review settings saved for example\/atlas/);
  assert.match(saved[1], /example\/atlas#7/);
  assert.match(saved[2], /OPENAI_API_KEY stored/);
  assert.ok(saved.every(message => !message.includes('typed-in-the-test')));
  assert.deepEqual(harness.frame.messages.map(({message}) => message.id), [1, 2, 3]);
});

test('a cancelled key entry reports nothing', async () => {
  const saved = [];
  const harness = makeShell({ui: {saved: message => saved.push(message)}});
  await send(harness, data('set-key', {name: 'OPENAI_API_KEY'}, 1));
  assert.deepEqual(replyFor(harness, 1).message.payload, {stored: false});
  assert.deepEqual(saved, []);
});

test('only the first load after a write asks the page to read the list again', async () => {
  let reloads = 0;
  const harness = makeShell({api: async () => LOADED, ui: {reloaded: () => { reloads += 1; }}});
  await send(harness, data('load', {}, 1));
  assert.equal(reloads, 0);
  await send(harness, data('save-my-ci', {revision: REVISION, settings: SETTINGS, pipeline: PIPELINE, summary: []}, 2));
  await send(harness, data('load', {}, 3));
  await send(harness, data('load', {}, 4));
  assert.equal(reloads, 1);
});

test('retiring a frame suppresses late replies, saves and messages on its replacement', async () => {
  let finish;
  const saved = [];
  const h = makeShell({api: () => new Promise(resolve => { finish = resolve; }),
    ui: {saved: message => saved.push(message)}});
  const save = send(h, data('save-my-ci', {revision: REVISION, settings: SETTINGS, pipeline: [], summary: []}));
  await Promise.resolve();
  h.shell.dispose();
  const next = fakeFrame();
  h.ui.frameWindow = () => next;
  finish({});
  await save;
  await send(h, data('dirty', {dirty: true}), {source: next});
  assert.equal(h.shell.dirty, false);
  assert.deepEqual(next.messages, []);
  assert.deepEqual(saved, []);
});

test('retiring a frame during confirmation prevents the pending write', async () => {
  const h = makeShell();
  const save = send(h, data('save-my-ci', {revision: REVISION, settings: SETTINGS, pipeline: [], summary: []}));
  h.shell.dispose();
  await save;
  assert.deepEqual(h.calls, []);
});

test('structured validation exposes only supported fields and numeric bounds', async () => {
  for (const [field, expected] of [['timeoutSeconds', 'timeoutSeconds: Maximum 3000'], ['private', 'The request failed']]) {
    const detail = [{loc: ['body', 'settings', field], type: 'less_than_equal', ctx: {le: 3000},
      input: 'private value', msg: 'private value'}];
    const h = makeShell({api: async () => { throw {body: {detail, code: 'invalid'}}; }});
    await send(h, data('load', {}));
    assert.deepEqual(reply(h).message.error, {code: 'invalid', message: expected});
  }
});

test('unexpected compute diagnostics cannot expose input to the frame', async () => {
  const h = makeShell({api: async () => { throw {body: {error: {code: 'bad value', message: 'token=private'}}}; }});
  await send(h, data('compute', {name: 'edit', body: {}}));
  assert.deepEqual(reply(h).message.error, {code: 'request-failed', message: 'The request failed'});
});

test('credential storage refusals never relay server echoes to the editor', async () => {
  const value = 'synthetic-private-input';
  const h = makeShell({
    ui: {askKey: async () => value},
    api: async () => { throw {body: {code: value, detail: `Invalid input ${value}`}}; },
  });
  await send(h, data('set-key', {name: 'OPENAI_API_KEY'}, 41));
  assert.ok(!JSON.stringify(h.frame.messages).includes(value));
  assertRefusal(reply(h).message, 41, 'request-failed');
});

test('a late repository load cannot set the new revision or answer a reused request id', async () => {
  let resolveLoad;
  const revisions = [];
  const old = makeShell({api: () => new Promise(resolve => { resolveLoad = resolve; }),
    ui: {loaded: (_, revision) => revisions.push(revision)}});
  const pending = send(old, data('load', {}));
  old.shell.dispose();
  const next = makeShell({repo: 'example/relay', api: async () => LOADED,
    ui: {loaded: (_, revision) => revisions.push(revision)}});
  old.ui.frameWindow = () => next.frame;
  await send(next, data('load', {}));
  resolveLoad({...LOADED, revision: 'previous'});
  await pending;
  assert.deepEqual(revisions, [REVISION]);
  assert.equal(next.frame.messages.length, 1);
  assert.equal(reply(next).message.payload.revision, REVISION);
  assert.deepEqual(old.frame.messages, []);
});

test('malformed, foreign and retired dirty messages cannot change the active guard', async () => {
  const changes = [];
  const ui = {dirtyChanged: flag => changes.push(flag)};
  const old = makeShell({ui});
  await send(old, data('ready', {contract: 2}));
  old.shell.dispose();
  const current = makeShell({repo: 'example/relay', ui});
  await send(current, data('ready', {contract: 2}));
  await send(current, data('dirty', {dirty: true}, 2));
  for (const payload of [{}, {dirty: 0}, {dirty: 'false'}, {dirty: null}, {dirty: false, repo: REPO}]) {
    await send(current, data('dirty', payload, 3));
    assertRefusal(current.frame.messages.at(-1).message, 3, 'bad-payload');
  }
  const clear = data('dirty', {dirty: false}, 4);
  await send(old, clear);
  await send(current, clear, {source: old.frame});
  await send(current, clear, {origin: 'https://dashboard.example.com'});
  assert.equal(current.shell.dirty, true);
  assert.deepEqual(changes, [true]);
  await send(current, clear);
  await send(current, data('dirty', {dirty: true}, 5), {source: old.frame});
  assert.equal(current.shell.dirty, false);
  assert.deepEqual(changes, [true, false]);
});

test('a late settings save cannot mark a newer edit clean', async () => {
  let complete;
  const h = makeShell({api: path => path.endsWith('/review')
    ? new Promise(resolve => { complete = resolve; }) : Promise.resolve({})});
  await send(h, data('ready', {contract: 2}));
  await send(h, data('dirty', {dirty: true}, 2));
  const draft = {settings: SETTINGS, pipeline: PIPELINE};
  const save = send(h, data('save-my-ci', {...draft, revision: REVISION, summary: []}, 3));
  await Promise.resolve();
  await send(h, data('effective', {...draft, settings: {...SETTINGS, timeoutSeconds: 900}, baseText: null}, 4));
  complete({revision: 'new-revision'});
  await save;
  assert.equal(replyFor(h, 3).message.ok, true);
  assert.equal(h.shell.dirty, true);
  await send(h, data('dirty', {dirty: false}, 5));
  assert.equal(h.shell.dirty, false);
});

const workspace = JSON.parse(readFileSync(new URL('./fixtures/editor-contract/mergecraft/workspace.json', import.meta.url)));

test('workspace requires a live contract-2 handshake and only accepts the three recorded actions', async () => {
  const actions = [];
  const h = makeShell({ui: {workspace: action => actions.push(action)}});
  const [search] = workspace.requests;
  await send(h, search);
  assertRefusal(reply(h).message, search.id, 'not-ready');
  await send(h, data('ready', {contract: 1}));
  await send(h, search);
  assert.deepEqual(actions, []);
  await send(h, data('ready', {contract: 2}));
  for (const message of workspace.requests) {
    await send(h, message);
    assert.deepEqual(h.frame.messages.at(-1).message, {...workspace.success, id: message.id});
  }
  assert.deepEqual(actions, ['search', 'expand', 'restore']);
  assert.deepEqual(h.calls, []);
  assert.equal(h.shell.dirty, false);
});

test('workspace refuses extra fields and never acts on foreign, invalid or retired requests', async () => {
  const actions = [];
  const h = makeShell({ui: {workspace: action => actions.push(action)}});
  await send(h, data('ready', {contract: 2}));
  const [search] = workspace.requests;
  for (const payload of [{}, {action: 'open'}, {action: ['search']}, {action: 'search', text: 'repo'},
    {action: 'expand', selector: 'body'}, {action: 'restore', repo: REPO}]) {
    await send(h, {...search, payload});
    assertRefusal(h.frame.messages.at(-1).message, search.id, 'bad-payload');
  }
  const count = h.frame.messages.length;
  for (const id of [0, -1, 1.5, '2', Number.MAX_SAFE_INTEGER + 1]) await send(h, {...search, id});
  await send(h, {...search, extra: true});
  await send(h, search, {origin: 'https://dashboard.example.com'});
  await send(h, search, {source: fakeFrame()});
  h.shell.dispose();
  await send(h, search);
  assert.equal(h.frame.messages.length, count);
  assert.deepEqual(actions, []);
  assert.deepEqual(h.calls, []);
});

test('a shell without workspace support preserves the recorded refusal and existing session', async () => {
  const h = makeShell();
  await send(h, data('ready', {contract: 2}));
  await send(h, workspace.requests[0]);
  assert.deepEqual(reply(h, 1).message, workspace.refusal);
  await send(h, data('dirty', {dirty: true}, 3));
  assert.equal(h.shell.dirty, true);
});

test('workspace readiness cannot transfer to another window or a non-opaque origin', async () => {
  const calls = [];
  for (const origin of ['null', 'https://dashboard.example.com']) {
    let source = fakeFrame();
    const ui = {frameWindow: () => source, workspace: action => calls.push(action)};
    const shell = createShell({repo: REPO, origin, api: assert.fail, ui});
    await shell.handle(event(source, origin, data('ready', {contract: 2})));
    if (origin === 'null') source = fakeFrame();
    await shell.handle(event(source, origin, workspace.requests[0]));
  }
  assert.deepEqual(calls, []);
});

import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';

const IMPORT = 'import { Plugin } from "@opencode/plugin";';
const source = readFileSync(new URL('../patches/usage-plugin/index.js', import.meta.url), 'utf8');
assert.ok(source.includes(IMPORT), 'the plugin import changed; update this test');
let loads = 0;

// OpenCode evaluates the plugin file again for a reload, so each load is a separate module.
async function load() {
  const code = source.replace(IMPORT, 'const Plugin = { define: (plugin) => plugin };');
  return (await import(`data:text/javascript,${encodeURIComponent(`${code}\n// load ${++loads}`)}`)).default;
}

const tick = () => new Promise(resolve => setImmediate(resolve));

// One OpenCode server: usage events reach every plugin copy, request hooks only the copy of one location.
function server(t) {
  const directory = mkdtempSync(join(tmpdir(), 'usage-plugin-'));
  t.after(() => rmSync(directory, {recursive: true, force: true}));
  const listeners = new Set();
  let events = 0;
  return {
    async copy({journal = 'journal.jsonl', nonce = 'n', allowRateLimit = false} = {}) {
      const path = join(directory, journal);
      const hooks = {};
      const plugin = await load();
      const stop = await plugin.setup({
        options: {journal: path, nonce, allowRateLimit},
        session: {hook: async (name, callback) => { hooks[name] = callback; }},
        event: {subscribe: ({signal}) => subscribe(signal)},
      });
      const rows = () => readFileSync(path, 'utf8').trim().split('\n').map(line => JSON.parse(line));
      return {
        stop, rows,
        kinds: () => rows().map(row => row.kind),
        request: (sessionID, kind = 'primary') => hooks['http.request']({sessionID, kind}),
        response: (sessionID, status) => hooks['http.response']({sessionID, response: {ok: status < 400, status}}),
      };
    },
    async usage(sessionID, input) {
      const event = {id: `event-${++events}`, data: {sessionID, cost: 0, tokens: {input}}};
      for (const push of listeners) push(event);
      await tick();
    },
  };

  async function* subscribe(signal) {
    const queue = [];
    let wake = () => {};
    const push = event => { queue.push(event); wake(); };
    listeners.add(push);
    signal.addEventListener('abort', () => { listeners.delete(push); wake(); });
    while (!signal.aborted) {
      if (queue.length) yield queue.shift();
      else await new Promise(resolve => { wake = resolve; });
    }
  }
}

test('usage is matched to its request', async t => {
  const opencode = server(t);
  const plugin = await opencode.copy();
  plugin.request('s');
  await opencode.usage('s', 10);
  const [, request, usage] = plugin.rows();
  assert.deepEqual(plugin.kinds(), ['ready', 'request', 'usage']);
  assert.equal(usage.request, request.request);
  await plugin.stop();
});

test('a reload during a request still matches its usage', async t => {
  const opencode = server(t);
  const before = await opencode.copy();
  before.request('s');
  await before.stop();
  const after = await opencode.copy();
  await opencode.usage('s', 10);
  after.request('s');
  await opencode.usage('s', 20);
  assert.deepEqual(after.kinds(), ['ready', 'request', 'ready', 'usage', 'request', 'usage']);
  const [first, second] = after.rows().filter(row => row.kind === 'request');
  assert.notEqual(first.request, second.request);
  assert.deepEqual(after.rows().filter(row => row.kind === 'usage').map(row => row.request),
    [first.request, second.request]);
  await after.stop();
});

test('a copy in a second location does not report the first one\'s usage', async t => {
  const opencode = server(t);
  const first = await opencode.copy();
  const second = await opencode.copy();
  first.request('s');
  await opencode.usage('s', 10);
  assert.deepEqual(first.kinds(), ['ready', 'ready', 'request', 'usage']);
  await Promise.all([first.stop(), second.stop()]);
});

test('usage no copy saw a request for still stops the review, and says what ran', async t => {
  const opencode = server(t);
  const first = await opencode.copy();
  const second = await opencode.copy();
  first.request('s');
  await opencode.usage('s', 10);
  await opencode.usage('s', 20);
  await opencode.usage('other', 5);
  const errors = first.rows().filter(row => row.kind === 'error');
  assert.equal(errors.length, 2);
  assert.deepEqual(errors[0],
    {nonce: 'n', kind: 'error', reason: 'Usage arrived without a metered request', starts: 2, requests: 1});
  await Promise.all([first.stop(), second.stop()]);
});

test('journals of different attempts stay separate', async t => {
  const opencode = server(t);
  const first = await opencode.copy({journal: 'first.jsonl', nonce: 'first'});
  first.request('s');
  await first.stop();
  const second = await opencode.copy({journal: 'second.jsonl', nonce: 'second'});
  await opencode.usage('s', 10);
  assert.deepEqual(second.kinds(), ['ready', 'error']);
  await second.stop();
});

test('a refused request settles only when it is the only one outstanding', async t => {
  const opencode = server(t);
  const plugin = await opencode.copy({allowRateLimit: true});
  plugin.request('s');
  plugin.response('s', 429);
  plugin.request('s');
  plugin.request('s');
  plugin.response('s', 429);
  assert.deepEqual(plugin.kinds(), ['ready', 'request', 'rejected', 'request', 'request', 'error']);
  await plugin.stop();
});

import test from 'node:test';
import assert from 'node:assert/strict';
import {createPoller} from '../localci/static/polling.mjs';
import {createDashboardApi} from '../localci/static/dashboard-api.mjs';

test('one outage notice, capped exponential retry and recovery', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  let attempts = 0;
  const notices = [];
  const poll = createPoller(async () => {
    if (++attempts !== 6) throw new Error('offline');
  }, {onError: message => notices.push(message), onRecovery: () => notices.push('online')});
  await poll.refresh();
  for (const delay of [10000, 20000, 40000, 60000, 60000, 5000]) {
    const before = attempts;
    t.mock.timers.tick(delay - 1);
    assert.equal(attempts, before);
    t.mock.timers.tick(1);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(attempts, before + 1);
  }
  assert.deepEqual(notices, ['offline', 'online', 'offline']);
  poll.stop();
});

test('hidden tabs pause and a burst during an outstanding request queues one refresh', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  let calls = 0;
  const first = Promise.withResolvers();
  const poll = createPoller(async () => { if (++calls === 1) await first.promise; });
  const pending = poll.refresh();
  poll.setVisible(false);
  t.mock.timers.tick(90000);
  poll.setVisible(true);
  poll.setVisible(true);
  poll.refresh();
  assert.equal(calls, 1);
  first.resolve();
  await pending;
  assert.equal(calls, 2);
  poll.setVisible(false);
  t.mock.timers.tick(90000);
  assert.equal(calls, 2);
  await poll.setVisible(true);
  assert.equal(calls, 3);
  poll.stop();
  t.mock.timers.tick(90000);
  assert.equal(calls, 3);
});

test('403 preserves structured details and CSRF, simultaneous 401s expire once', async () => {
  let expired = 0;
  const client = createDashboardApi({
    csrfToken: () => 'fixture-only',
    onExpire: () => expired++,
    fetcher: async (url, options) => {
      if (url === '/api/save') {
        assert.equal(options.headers['X-CSRF-Token'], 'fixture-only');
        return Response.json({detail:'Forbidden', code:'denied'}, {status:403});
      }
      assert.equal(options.headers['X-CSRF-Token'], undefined);
      return Response.json({}, {status:401});
    },
  });
  await assert.rejects(client.api('/save', {method:'POST'}), {status:403, message:'Forbidden', code:'denied'});
  assert.equal(expired, 0);
  await Promise.all([1,2].map(() => assert.rejects(client.api('/state'), {status:401})));
  assert.equal(expired, 1);
});

test('logout invalidates pending body reads and stops further requests', async () => {
  const body = Promise.withResolvers();
  let calls = 0;
  const client = createDashboardApi({fetcher: async () => {
    calls++;
    return {ok:true, headers:new Headers(), text:() => body.promise};
  }});
  const pending = client.api('/state');
  await Promise.resolve();
  client.stop();
  body.resolve('obsolete state');
  await assert.rejects(pending, {status:401});
  await assert.rejects(client.api('/state'), {status:401});
  assert.equal(calls, 1);
});

import assert from 'node:assert/strict';
import test from 'node:test';
import {activitySource, runNotes} from '../localci/static/worklist.mjs';
import {routeFrom, routeHref} from '../localci/static/navigation.mjs';

const run = (id, pr, state, extra = {}) => ({id, repo:'example/atlas', pr, state, head:'a', ...extra});
const previous = run('old', 1, 'failure'), current = run('new', 1, 'success');
const active = run('active', 2, 'running'), stale = run('outdated', 3, 'failure', {head:'b'});
const paused = run('paused', 4, 'blocked', {pr_paused:true}), held = run('held', 5, 'blocked');
const report = run('report', 6, 'success', {publish_error:'delivery pending'});
const state = {runs:[current, previous, active, stale, paused, held, report],
  latest_runs:[current, active, stale, paused, held, report],
  repos:[{name:'example/atlas', prs:[{number:3,head:'a'}]}]};

test('attention and active use latest PR attempts, leaving history available in All', () => {
  assert.deepEqual(activitySource(state, 'attention', false), [held, report]);
  assert.deepEqual(activitySource(state, 'active', false), [active]);
  assert.equal(activitySource(state, 'all', false).length, 7);
  assert.equal(activitySource(state, 'all', true).length, 6);
  assert.deepEqual(runNotes(stale, state), ['Previous head']);
  assert.deepEqual(runNotes(previous, state), ['Earlier attempt']);
  assert.deepEqual(runNotes(report, state), ['Reporting needs attention']);
});

test('direct historical run links survive; navigation whitelists destinations', () => {
  assert.deepEqual(routeFrom('?run=abc'), {view:'overview', run:'abc'});
  assert.deepEqual(routeFrom('?view=constructor'), {view:'overview', run:null});
  assert.deepEqual(routeFrom('?view=logs'), {view:'logs', run:null});
  assert.equal(routeHref('prs', 'a b'), '?view=prs&run=a+b');
});

import assert from 'node:assert/strict';
import test from 'node:test';
import {historyRunActions} from '../localci/static/selection.mjs';

const repos = [{name: 'o/r', enabled: 1}, {name: 'o/off', enabled: 0}];
const run = (id, pr, state = 'success', fields = {}) => ({id, pr, state, repo: 'o/r', ...fields});
const actions = (runs, pendingPRs = new Set()) => historyRunActions(runs, repos, pendingPRs);

test('queued and running attempts can stop, including in a disabled repository', () => {
  const queued = run('queued', 1, 'queued');
  const running = run('running', 2, 'running', {repo: 'o/off', attempt: 3});
  const result = actions([queued, running]);

  assert.deepEqual(result.get('queued'), {
    kind: 'cancel', label: 'Stop run', disabled: false, title: 'Stop this run',
    ariaLabel: 'Stop run o/r #1 attempt 1',
  });
  assert.deepEqual(result.get('running'), {
    kind: 'cancel', label: 'Stop run', disabled: false, title: 'Stop this run',
    ariaLabel: 'Stop run o/off #2 attempt 3',
  });
});

test('a requested cancellation disables the Stop action and labels it Stopping', () => {
  const stopping = run('stopping', 1, 'running', {cancel: 1});
  assert.deepEqual(actions([stopping]).get('stopping'), {
    kind: 'cancel', label: 'Stopping…', disabled: true, title: 'Stop this run',
    ariaLabel: 'Stopping… o/r #1 attempt 1',
  });
});

test('completed attempts can start when eligible and show reason when disabled', () => {
  const runs = [
    run('ready', 1), run('busy', 2), run('running', 2, 'running'),
    run('disabled', 3, 'failure', {repo: 'o/off'}),
    run('exhausted', 4, 'success', {retry_limit_reached: true, attempt: 5}),
  ];
  const result = actions(runs);
  const eligibilityTitle = 'Requires an enabled repository with no active run for this PR';

  assert.deepEqual(result.get('ready'), {
    kind: 'retry', label: 'Start run', disabled: false, title: 'Start a new attempt for the latest PR revision',
    ariaLabel: 'Start run o/r #1 attempt 1',
  });
  for (const [id, title, ariaLabel] of [
    ['busy', eligibilityTitle, 'Start run o/r #2 attempt 1'],
    ['disabled', eligibilityTitle, 'Start run o/off #3 attempt 1'],
    ['exhausted', 'Retry limit reached for this revision', 'Start run o/r #4 attempt 5'],
  ]) {
    assert.deepEqual(result.get(id), {kind: 'retry', label: 'Start run', disabled: true, title, ariaLabel});
  }
});

test('pending PR actions disable every row of that PR and do not affect other PRs', () => {
  const runs = [
    run('attempt-one', 1), run('attempt-two', 1, 'failure', {attempt: 2}),
    run('active', 2, 'queued'), run('older', 2),
    run('unrelated', 3), run('other-repo', 1, 'running', {repo: 'o/off'}),
  ];
  const result = actions(runs, new Set(['o/r#1', 'o/r#2']));
  for (const id of ['attempt-one', 'attempt-two', 'active', 'older']) {
    assert.equal(result.get(id).disabled, true, id);
  }
  for (const id of ['unrelated', 'other-repo']) {
    assert.equal(result.get(id).disabled, false, id);
  }
});

test('a paused PR cannot start another run even with retry budget available', () => {
  const result = actions([run('paused', 1, 'cancelled', {pr_paused: true})]);
  assert.equal(result.get('paused').disabled, true);
  assert.match(result.get('paused').title, /Resume/);
});

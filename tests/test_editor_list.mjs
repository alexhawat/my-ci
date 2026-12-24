import assert from 'node:assert/strict';
import test from 'node:test';

const load = () => import('../localci/static/editor-list.mjs');

const repo = (name, fields = {}) => ({
  repo: name, mode: 'run', review: true, reviewers: 'base', threshold: 'major', blockers: [], ...fields,
});

test('repositories my-ci runs come first, reviewed ones before the rest, then watched and off', async () => {
  const {editorRows} = await load();
  const rows = editorRows([
    repo('o/off', {mode: 'off', review: false, reviewers: 'none'}),
    repo('o/watch', {mode: 'watch', review: false, reviewers: 'none'}),
    repo('o/run-off', {mode: 'run', review: false, reviewers: 'none'}),
    repo('o/reviewed-b', {reviewers: 'my-ci', reviewerCount: 2}),
    repo('o/reviewed-a'),
  ]);
  assert.deepEqual(rows.map(row => row.repo),
    ['o/reviewed-a', 'o/reviewed-b', 'o/run-off', 'o/watch', 'o/off']);
  assert.deepEqual(editorRows([]), []);
});

test('a watched or off repository stays last even when its stored review setting is on', async () => {
  const {editorRows} = await load();
  const rows = editorRows([
    repo('o/a-off', {mode: 'off'}),
    repo('o/a-watch', {mode: 'watch'}),
    repo('o/z-run', {review: false, reviewers: 'none'}),
  ]);
  assert.deepEqual(rows.map(row => row.repo), ['o/z-run', 'o/a-watch', 'o/a-off']);
});

test('the three reviewer sentences use singular and plural', async () => {
  const {reviewersSentence} = await load();
  assert.equal(reviewersSentence({reviewers: 'my-ci', reviewerCount: 1}), 'my-ci pipeline · 1 reviewer');
  assert.equal(reviewersSentence({reviewers: 'my-ci', reviewerCount: 2}), 'my-ci pipeline · 2 reviewers');
  assert.equal(reviewersSentence({reviewers: 'my-ci', reviewerCount: 0}), 'my-ci pipeline');
  assert.equal(reviewersSentence({reviewers: 'my-ci'}), 'my-ci pipeline');
  assert.equal(reviewersSentence({reviewers: 'base'}), 'base config');
  assert.equal(reviewersSentence({reviewers: 'none'}), 'review off');
});

test('a shape 2 pipeline is counted like a shape 1 one', async () => {
  const {reviewersSentence} = await load();
  const pipeline = [
    {name: 'reviewer', label: 'Primary', after: null, lens: null, required: true, timeoutSeconds: null, chain: []},
    {name: 'security', label: 'Security', after: 'reviewer', lens: 'security', required: false, timeoutSeconds: 300, chain: []},
  ];
  assert.equal(reviewersSentence({reviewers: 'my-ci', reviewerCount: pipeline.length}), 'my-ci pipeline · 2 reviewers');
});

test('each row carries the threshold label, the first blocker and the read-only flag', async () => {
  const {editorRows} = await load();
  const [reviewed, watched, off] = editorRows([
    repo('o/r', {reviewers: 'my-ci', reviewerCount: 1, threshold: 'minor',
      blockers: ['missing-credential: OPENAI_API_KEY', 'second blocker']}),
    repo('o/w', {mode: 'watch', review: false, reviewers: 'none', threshold: 'trivial'}),
    repo('o/f', {mode: 'off', review: false, reviewers: 'none', threshold: 'major'}),
  ]);
  assert.equal(reviewed.sentence, 'my-ci pipeline · 1 reviewer');
  assert.equal(reviewed.threshold, 'Minor and above');
  assert.equal(reviewed.blocker, 'missing-credential: OPENAI_API_KEY');
  assert.equal(reviewed.readOnly, false);
  assert.equal(reviewed.href, '?view=mergecraft&repo=o%2Fr');
  assert.equal(watched.threshold, 'Any finding');
  assert.equal(watched.blocker, null);
  assert.equal(watched.readOnly, true);
  assert.equal(off.threshold, 'Major or Critical');
  assert.equal(off.readOnly, true);
  assert.equal(off.href, '?view=mergecraft&repo=o%2Ff');
});

test('editorRows leaves the input untouched', async () => {
  const {editorRows} = await load();
  const input = [repo('o/b'), repo('o/a')];
  const before = JSON.parse(JSON.stringify(input));
  editorRows(input);
  assert.deepEqual(input, before);
});

test('owner-qualified search keeps canonical order and drops inaccessible shortcuts', async () => {
  const {editorRows, explorer} = await load();
  const rows = editorRows([repo('beta/tools', {mode: 'watch'}), repo('alpha/tools'), repo('alpha/main')]);
  const options = {query: ' TOOLS ', pins: ['beta/tools', 'gone/private'], recent: ['alpha/tools']};
  const result = explorer(rows, options);
  assert.deepEqual(result.rows.map(row => row.repo), ['alpha/tools', 'beta/tools']);
  assert.deepEqual(result.pins, ['beta/tools']);
  assert.deepEqual(result.recent, ['alpha/tools']);
  assert.deepEqual(explorer(rows, {...options, query: 'beta/tools'}).rows, [rows[2]]);
  assert.deepEqual(explorer(rows, {...options, mode: '0'}).rows, [rows[1]]);
  assert.deepEqual(explorer(rows, {...options, query: 'unseen'}).rows, []);
  assert.equal(rows.length, 3);
});

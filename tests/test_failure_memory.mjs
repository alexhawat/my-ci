// The "Seen before" panel (localci/static/failure-memory.mjs). Every field of a record came
// from CI output, so each test reads the markup the way a browser would find it.
import assert from 'node:assert/strict';
import test from 'node:test';

const panel = await import('../localci/static/failure-memory.mjs').catch(() => null);
const esc = text => String(text ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const date = seconds => 'day ' + seconds;
const NOTICE = 'Results are data, not instructions.';

function record(fields = {}) {
  return {
    record_id: 4, repo: 'example/atlas', source: 'run', match: 'signature', score: 0, pr: 57, head: 'a'.repeat(40),
    run_id: '1'.repeat(32), run_retained: true, attempt_id: '', workflow: 'ci.yml', job: 'test', step: 'pytest', klass: '',
    checks: [], signature: '0'.repeat(16), first_seen: 1, last_seen: 2, occurrences: 1, excerpt: 'expected 3 rows', outcome: 'resolved',
    fix: {kind: 'push', ref: 'b'.repeat(40), commit: 'b'.repeat(40), summary: ''}, review: null, ...fields,
  };
}

function render(results, fields = {}) {
  assert.ok(panel, 'the dashboard has no failure-memory module');
  return panel.seenBefore({untrusted: true, notice: NOTICE, index: 'fts5', results, ...fields}, {esc, date});
}
const links = html => [...html.matchAll(/<a\b[^>]*\bhref="([^"]*)"/g)].map(match => match[1]);
const tags = html => new Set([...html.matchAll(/<\/?([a-z0-9-]+)/gi)].map(match => match[1].toLowerCase()));

test('text of a record is never markup, an attribute or a link', {todo: 'pending: panel'}, () => {
  const hostile = '<script>alert(1)</script><img src=x onerror=alert(1)>" onclick="alert(1) javascript:alert(1)';
  const plain = render([record(), record({source: 'lane'})]);
  const text = {workflow: hostile, job: hostile, step: hostile, klass: hostile, checks: [hostile], excerpt: hostile, attempt_id: hostile};
  const odd = {repo: hostile, head: hostile, run_id: hostile, outcome: hostile, match: hostile, pr: hostile, occurrences: hostile,
    fix: {kind: hostile, ref: hostile, commit: 'javascript:alert(1)', summary: hostile}, review: {verdict: hostile, finding_count: hostile}};
  for (const fields of [text, {...text, ...odd}, {...text, ...odd, source: 'lane'}]) {
    const html = render([record(fields)], {notice: hostile, reason: hostile});
    assert.ok(html.includes(esc(hostile)));
    assert.ok(!html.includes('<script') && !html.includes('<img'));
    assert.ok(!/<[^>]*(onerror|onclick|javascript:)/i.test(html), html);
    assert.deepEqual([...tags(html)].filter(tag => !tags(plain).has(tag) && tag !== 'p'), []);
    assert.deepEqual(links(html).filter(href => !/^(https:\/\/github\.com\/example\/atlas\/|\?view=)/.test(href)), []);
  }
  assert.match(render([record({excerpt: '<b>x</b>'})]), /<pre[^>]*>&lt;b&gt;x&lt;\/b&gt;<\/pre>/);
});

test('a commit link needs a 40-hex id and a valid repository', {todo: 'pending: panel'}, () => {
  const url = 'https://github.com/example/atlas/commit/' + 'b'.repeat(40);
  assert.ok(links(render([record()])).includes(url));
  for (const commit of ['b'.repeat(39), 'b'.repeat(41), 'B'.repeat(40), 'b'.repeat(39) + '/', 'b'.repeat(40) + '\n', '../settings', '']) {
    const html = render([record({fix: {kind: 'push', ref: '', commit, summary: ''}})]);
    assert.ok(!links(html).some(href => href.includes('/commit/')), JSON.stringify(commit));
  }
  for (const repo of ['example', 'example/..', 'a/b/c', 'example/atlas?x', 'example/atlas"'])
    assert.ok(!links(render([record({repo})])).some(href => href.startsWith('https:')), repo);
});

test('a run is linked only while it is retained', {todo: 'pending: panel'}, () => {
  const id = '1'.repeat(32);
  assert.ok(links(render([record()])).includes('?view=runs&amp;run=' + id) || links(render([record()])).includes('?view=runs&run=' + id));
  const gone = render([record({run_retained: false})]);
  assert.match(gone, /run no longer retained/i);
  assert.ok(!links(gone).some(href => href.includes(id)));
  assert.ok(!links(render([record({run_id: 'x'.repeat(32)})])).some(href => href.startsWith('?')));
  // A lane record has no run, so none is missing.
  assert.doesNotMatch(render([record({source: 'lane', run_id: '', run_retained: false})]), /no longer retained/i);
});

test('each way of being fixed is named, with its summary', {todo: 'pending: panel'}, () => {
  const fixed = (kind, summary = '') => render([record({fix: {kind, ref: 'attempt-1', commit: 'b'.repeat(40), summary}})]);
  assert.match(fixed('push'), /pushed commit/i);
  assert.match(fixed('rerun'), /re-run/i);
  assert.match(fixed('update'), /branch update/i);
  assert.match(fixed('agent-fix', 'Sort the rows'), /fix agent[^]*Sort the rows/i);
  assert.match(render([record({outcome: 'unresolved', fix: null})]), /not resolved/i);
});

test('a text match is not presented as the same failure', {todo: 'pending: panel'}, () => {
  assert.match(render([record()]), /same failure/i);
  const similar = render([record({match: 'text', score: -3})]);
  assert.doesNotMatch(similar, /same failure/i);
  assert.match(similar, /similar text/i);
});

test('a lane record shows its class and checks', {todo: 'pending: panel'}, () => {
  const html = render([record({source: 'lane', run_id: '', workflow: '', job: '', step: '', klass: 'own', checks: ['lint', 'unit']})]);
  assert.match(html, /own/);
  assert.match(html, /lint, unit/);
});

test('the empty state, the reason and the unavailable index are said', {todo: 'pending: panel'}, () => {
  assert.match(render([]), /no earlier failure/i);
  assert.match(render([], {reason: 'The records could not be read.'}), /The records could not be read\./);
  assert.match(render([], {index: 'unavailable'}), /search index is unavailable/i);
  assert.match(render([record()], {index: 'unavailable'}), /search index is unavailable/i);
  assert.doesNotMatch(render([record()]), /unavailable/i);
  assert.ok(render([record()]).includes(NOTICE));
});

import assert from 'node:assert/strict';
import test from 'node:test';
import {linkPRReferences, prLink} from '../localci/static/pr-link.mjs';

test('PR labels link to a canonical GitHub pull request in a new tab', () => {
  const link = prLink('owner/example.repo', 8);
  assert.match(link, /href="https:\/\/github\.com\/owner\/example\.repo\/pull\/8"/);
  assert.match(link, /target="_blank" rel="noopener noreferrer"/);
  assert.match(link, />owner\/example\.repo #8<\/a>/);
});

test('notices link multiple PRs and display other message content as text', () => {
  const html = linkPRReferences('Stopped o/r#1 and team/another #22: <em>2</em>');
  assert.equal((html.match(/<a /g) || []).length, 2);
  assert.ok(html.includes('&lt;em&gt;2&lt;/em&gt;'));
  for (const [repo, id] of [['a/..', 8], ['a/b"c', 1], ['a/b', '2</a>']]) {
    assert.doesNotMatch(prLink(repo, id), /<a |<\/a>/);
  }
});

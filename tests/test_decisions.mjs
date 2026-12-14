import test from 'node:test';
import assert from 'node:assert/strict';
import {decisionLaneMarkup, formatDecisionAge, mountDecisionLane} from '../localci/static/decisions.mjs';

const esc = value => String(value ?? '');

test('formatDecisionAge uses compact units', () => {
  assert.equal(formatDecisionAge(45), '45s');
  assert.equal(formatDecisionAge(3600), '1h');
});

test('decisionLaneMarkup renders ranked rows', () => {
  const html = decisionLaneMarkup([
    {id: 'o/r#1:mergecraft_blocking', repo: 'o/r', pr: 1, title: 'Fix', kind: 'mergecraft_blocking',
      reason: 'mergeCraft review has blocking findings', age_seconds: 120, href: '/?view=overview&run=abc'},
  ], {esc});
  assert.match(html, /Needs a decision/);
  assert.match(html, /o\/r #1/);
  assert.match(html, /mergeCraft blocking/);
});

test('mountDecisionLane updates ages without rebuilding rows', () => {
  const panel = {hidden: false, innerHTML: '', animate: null};
  const row = {
    id: 'o/r#1:approval_waiting',
    repo: 'o/r',
    pr: 1,
    title: 'T',
    kind: 'approval_waiting',
    reason: 'wait',
    age_seconds: 10,
    href: 'https://github.com/o/r/pull/1',
  };
  mountDecisionLane(panel, [row], {esc, reducedMotion: true});
  const firstHtml = panel.innerHTML;
  row.age_seconds = 99;
  mountDecisionLane(panel, [row], {esc, reducedMotion: true});
  assert.equal(panel.innerHTML, firstHtml);
  assert.match(panel.innerHTML, /99s/);
});
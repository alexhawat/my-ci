import assert from 'node:assert/strict';
import test from 'node:test';
import {
  classifyFindingCounts,
  findingsSummaryText,
  hasMergecraftVerdict,
  mergecraftFromLatestRun,
  mergecraftPrSummary,
  verdictCardMarkup,
} from '../localci/static/mergecraft-ui.mjs';

const esc = value => String(value ?? '');
const badge = state => `<b class="${state}">${state}</b>`;

test('finding counts respect the repository failure threshold', () => {
  const findings = [{severity: 'minor'}, {severity: 'major'}, {severity: 'trivial'}];
  assert.deepEqual(classifyFindingCounts(findings, 'major'), {blocking: 1, nonBlocking: 2, total: 3});
  assert.deepEqual(classifyFindingCounts(findings, 'trivial'), {blocking: 3, nonBlocking: 0, total: 3});
});

test('verdict visibility follows real review payloads', () => {
  assert.equal(hasMergecraftVerdict(null), false);
  assert.equal(hasMergecraftVerdict({state: 'skipped', diagnostics: ['mergeCraft was not enabled for this run.']}), false);
  assert.equal(hasMergecraftVerdict({state: 'success', non_blocking_findings: 1, failure_threshold: 'Major or Critical'}), true);
});

test('latest-run mergecraft data prefers structured fields then checks summary', () => {
  assert.deepEqual(mergecraftFromLatestRun({mergecraft: {state: 'success', non_blocking_findings: 2}}),
    {state: 'success', non_blocking_findings: 2});
  assert.equal(mergecraftFromLatestRun({checks_summary: 'ci.yml: failure; mergeCraft: 3 non-blocking findings'}).non_blocking_findings, 3);
  assert.equal(mergecraftFromLatestRun(null).state, 'not run');
});

test('pull-request mergecraft column text reflects attempt state', () => {
  const pr = {latest_run: {mergecraft: {state: 'success', non_blocking_findings: 0}}};
  assert.deepEqual(mergecraftPrSummary(pr), {pill: 'passed', line: '0 findings'});
  const failed = {latest_run: {mergecraft: {state: 'failure', message: 'Blocking review findings'}}};
  assert.equal(mergecraftPrSummary(failed).pill, 'failed');
  // Cancelled or blocked before the review began reads as not run, like the run-detail reports.
  const neverStarted = {latest_run: {mergecraft: {state: 'cancelled', never_started: true, message: 'Cancelled by operator'}}};
  assert.deepEqual(mergecraftPrSummary(neverStarted), {pill: 'not run', line: 'Cancelled by operator'});
  const cutShort = {latest_run: {mergecraft: {state: 'cancelled', never_started: false, message: 'Cancelled by operator'}}};
  assert.equal(mergecraftPrSummary(cutShort).pill, 'failed');
});

test('verdict card includes threshold, findings and verified trail digest', () => {
  const review = {
    state: 'success',
    result_label: 'success with 2 non-blocking findings',
    failure_threshold: 'Major or Critical',
    non_blocking_findings: 2,
    findings: [{severity: 'minor', path: 'src/a.ts', start_line: 4, message: 'Narrow type'}],
    review_trail: {verified: true, digest: '9d4e2a1'},
  };
  assert.match(findingsSummaryText(review), /2 non-blocking/);
  const html = verdictCardMarkup(review, esc, badge);
  assert.match(html, /Major or Critical/);
  assert.match(html, /9d4e2a1/);
  assert.match(html, /src\/a\.ts:4/);
});
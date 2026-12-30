// The Lanes screen's pure view model (localci/static/lanes.mjs): grouping routed pull
// requests by state, the rule of a lane as a sentence, and when the next promotion is due.
// It returns plain text only; app.js escapes every value when it renders.
import assert from 'node:assert/strict';
import test from 'node:test';
import * as lanes from '../localci/static/lanes.mjs';
import {laneView, nextPromotionText, ruleSentence} from '../localci/static/lanes.mjs';

const NOW = Date.parse('2026-12-07T12:00:00Z');
const seconds = ms => ms / 1000;

// A lane as GET /api/lanes returns it: every field of spec §2 with its default.
function lane(fields = {}) {
  return {
    id: 'deps', enabled: true, paused: false, staging_branch: 'dep_test', target_branch: '', create_branch: true,
    match: [{authors: ['dependabot[bot]'], labels: [], title_regex: '', head_prefix: ''},
      {authors: [], labels: ['refactor'], title_regex: '', head_prefix: ''}],
    green: {ignore_checks: ['mergecraft review', 'mergecraft-approval']},
    merge: {method: 'squash', delete_branch: true},
    fix: {enabled: true, max_attempts: 3, max_usd_per_attempt: 2.0, daily_usd: 10.0,
      deny_paths: ['.github/workflows/'], max_files: 30, max_bytes: 200000, base_wide_threshold: 3},
    promote: {enabled: true, every_hours: 6, method: 'merge', auto_merge: false},
    ...fields,
  };
}

const matcher = (fields = {}) => ({authors: [], labels: [], title_regex: '', head_prefix: '', ...fields});

function pr(number, state, fields = {}) {
  return {
    number, lane: 'deps', kind: 'routed', state, reason: '', klass: '', fix_attempts: 0, request: '',
    head: String(number % 10).repeat(40), base: 'dep_test', title: `Bump thing ${number}`,
    author: 'dependabot[bot]', created: 1.0, updated: 2.0, attempts: [], ...fields,
  };
}

function laneResult(fields = {}) {
  return {error: '', counts: {}, next_promotion: null, decisions: [], ...fields};
}

function payload({lanes = [lane()], prs = [], result, promotions = [], name = 'example/atlas'} = {}) {
  return {
    settings: {interval_seconds: 60},
    repos: [{
      name, lanes, prs, promotions,
      result: result === undefined ? {checked: 1.0, error: '', permission: '', lanes: {deps: laneResult()}} : result,
    }],
  };
}

// The done-when scenario: one repository, one lane, a PR in each live state.
const scenario = [
  pr(155, 'parked', {fix_attempts: 3, reason: 'fix budget spent'}),
  pr(151, 'waiting', {reason: 'checks pending or failing: unit pending'}),
  pr(154, 'green', {reason: 'ready to merge'}),
  pr(152, 'red', {klass: 'base-wide', reason: 'waiting for the staging-branch fix #160'}),
  pr(153, 'fixing', {fix_attempts: 2, reason: 'fix attempt running'}),
];

const only = view => {
  assert.equal(view.length, 1);
  assert.equal(view[0].lanes.length, 1);
  return view[0].lanes[0];
};

// ---------------------------------------------------------------- laneView: groups

test('laneView groups routed pull requests by state in the order of spec §4 and omits empty groups', () => {
  const view = laneView(payload({prs: scenario}), {now: NOW, defaultBranches: {'example/atlas': 'main'}});
  assert.equal(view[0].name, 'example/atlas');
  const deps = only(view);
  assert.equal(deps.id, 'deps');
  assert.deepEqual(deps.groups.map(g => g.state), ['waiting', 'red', 'fixing', 'green', 'parked']);
  assert.deepEqual(deps.groups.map(g => g.label), ['Waiting', 'Red', 'Fixing', 'Green', 'Parked']);
  assert.deepEqual(deps.groups.map(g => g.prs.map(p => p.number)), [[151], [152], [153], [154], [155]]);
  assert.deepEqual(deps.groups.map(g => g.count), [1, 1, 1, 1, 1]);
});

test('every state has its group, finished ones after the live ones, and PRs sort by number inside a group', () => {
  const prs = ['released', 'merged', 'parked', 'green', 'fixing', 'red', 'waiting']
    .flatMap((state, index) => [pr(20 + index, state), pr(10 + index, state)]);
  const deps = only(laneView(payload({prs}), {now: NOW}));
  assert.deepEqual(deps.groups.map(g => g.state), ['waiting', 'red', 'fixing', 'green', 'merged', 'parked', 'released']);
  assert.deepEqual(deps.groups.map(g => g.label), ['Waiting', 'Red', 'Fixing', 'Green', 'Merged', 'Parked', 'Released']);
  for (const group of deps.groups) {
    const numbers = group.prs.map(p => p.number);
    assert.deepEqual(numbers, [...numbers].sort((a, b) => a - b), group.state);
    assert.equal(group.prs.length, 2, group.state);
  }
});

test('a state the view model does not know is shown in its own group at the end, never dropped', () => {
  const deps = only(laneView(payload({prs: [pr(1, 'waiting'), pr(2, 'mystery')]}), {now: NOW}));
  assert.deepEqual(deps.groups.map(g => g.state), ['waiting', 'mystery']);
  assert.equal(deps.groups[1].label, 'mystery');
  assert.deepEqual(deps.groups[1].prs.map(p => p.number), [2]);
});

test('PRs of another lane of the same repository are grouped under that lane', () => {
  const lanes = [lane(), lane({id: 'refactors', staging_branch: 'ref_test', match: [matcher({labels: ['refactor']})]})];
  const prs = [pr(1, 'waiting'), pr(2, 'green', {lane: 'refactors', base: 'ref_test'})];
  const result = {checked: 1, error: '', permission: '', lanes: {deps: laneResult(), refactors: laneResult()}};
  const [repo] = laneView(payload({lanes, prs, result}), {now: NOW});
  assert.deepEqual(repo.lanes.map(l => l.id), ['deps', 'refactors']);
  assert.deepEqual(repo.lanes.map(l => l.groups.flatMap(g => g.prs.map(p => p.number))), [[1], [2]]);
});

// ---------------------------------------------------------------- laneView: PR rows

test('a fixing PR reads "fixing N/M" from its attempts used and the lane limit', () => {
  const deps = only(laneView(payload({prs: scenario}), {now: NOW}));
  const row = deps.groups.find(g => g.state === 'fixing').prs[0];
  assert.equal(row.stateText, 'fixing 2/3');
  const five = only(laneView(payload({lanes: [lane({fix: {...lane().fix, max_attempts: 5}})],
    prs: [pr(7, 'fixing', {fix_attempts: 0})]}), {now: NOW}));
  assert.equal(five.groups[0].prs[0].stateText, 'fixing 0/5');
});

test('other states read as their name; a red PR names its class when it has one', () => {
  const deps = only(laneView(payload({prs: [...scenario, pr(156, 'red', {reason: 'checks failing: lint failure'})]}), {now: NOW}));
  const text = Object.fromEntries(deps.groups.flatMap(g => g.prs.map(p => [p.number, p.stateText])));
  assert.deepEqual(text, {151: 'waiting', 152: 'red (base-wide)', 153: 'fixing 2/3', 154: 'green', 155: 'parked', 156: 'red'});
});

test('reasons, titles, authors and branch names are carried verbatim as plain text', () => {
  const hostile = {
    title: '<img src=x onerror="window.__laneXss=1">Bump & "quote"',
    author: '<script>window.__laneXss=2</script>',
    reason: 'checks failing: <b>lint</b> failure & "e2e" timed_out',
    base: 'dep_<i>test</i>',
    klass: '<svg onload=1>',
  };
  const deps = only(laneView(payload({prs: [pr(9, 'red', hostile)]}), {now: NOW}));
  const row = deps.groups[0].prs[0];
  for (const [key, value] of Object.entries(hostile)) assert.equal(row[key], value, key);
  // Not escaped here (app.js escapes once when it renders), and no markup is produced.
  assert.ok(!JSON.stringify(row).includes('&lt;'));
  assert.ok(!JSON.stringify(row).includes('&amp;'));
  assert.ok(!Object.keys(row).some(key => /html/i.test(key)), 'the view model returns text, never HTML');
});

test('a PR row carries what the screen needs to render and act on it', () => {
  const deps = only(laneView(payload({prs: scenario}), {now: NOW}));
  const parked = deps.groups.find(g => g.state === 'parked').prs[0];
  assert.equal(parked.repo, 'example/atlas');
  assert.equal(parked.lane, 'deps');
  assert.equal(parked.number, 155);
  assert.equal(parked.kind, 'routed');
  assert.equal(parked.reason, 'fix budget spent');
  assert.equal(parked.request, '');
  assert.equal(parked.requestText, '');
  assert.deepEqual(parked.attempts, []);
});

test('Retry is offered on a parked PR only; Release on every PR still in the lane', () => {
  const prs = [...scenario, pr(156, 'merged'), pr(157, 'released')];
  const deps = only(laneView(payload({prs}), {now: NOW}));
  const actions = Object.fromEntries(deps.groups.flatMap(g => g.prs.map(p => [p.number, p.actions])));
  assert.deepEqual(actions, {
    151: ['release'], 152: ['release'], 153: ['release'], 154: ['release'],
    155: ['retry', 'release'], 156: [], 157: [],
  });
});

test('a request the worker has not consumed shows "requested; applies at the next pass" and offers nothing else', () => {
  const prs = [pr(155, 'parked', {request: 'retry'}), pr(151, 'waiting', {request: 'release'})];
  const deps = only(laneView(payload({prs}), {now: NOW}));
  const rows = Object.fromEntries(deps.groups.flatMap(g => g.prs.map(p => [p.number, p])));
  assert.equal(rows[155].requestText, 'Retry requested; applies at the next pass');
  assert.equal(rows[151].requestText, 'Release requested; applies at the next pass');
  assert.deepEqual(rows[155].actions, []);
  assert.deepEqual(rows[151].actions, []);
  // The state stays what the worker last recorded: nothing is reported done before it is.
  assert.equal(rows[155].state, 'parked');
  assert.equal(rows[151].state, 'waiting');
});

test('attempts are carried for the attempts panel when the payload has them', () => {
  const attempts = [{id: 'a'.repeat(32), kind: 'fix', outcome: 'pushed', summary: 'Pin <x>', cost_usd: 0.42,
    klass: 'own', started: 5.0, finished: 6.0, head_before: '1'.repeat(40), head_after: '2'.repeat(40), checks: ['lint']}];
  const deps = only(laneView(payload({prs: [pr(3, 'fixing', {attempts})]}), {now: NOW}));
  assert.deepEqual(deps.groups[0].prs[0].attempts, attempts);
});

// ---------------------------------------------------------------- laneView: lanes

test('an empty lane is listed with its rule and no groups', () => {
  const view = laneView(payload({prs: []}), {now: NOW, defaultBranches: {'example/atlas': 'main'}});
  const deps = only(view);
  assert.deepEqual(deps.groups, []);
  assert.equal(deps.sentence, ruleSentence(lane(), 'main'));
  assert.deepEqual(deps.notices, []);
});

test('a repository without lanes in the payload is not listed; an empty payload is an empty list', () => {
  assert.deepEqual(laneView({settings: {interval_seconds: 60}, repos: []}, {now: NOW}), []);
});

test('a lane carries its id, rule sentence, branches and switches', () => {
  const deps = only(laneView(payload({lanes: [lane({paused: true, enabled: false})]}),
    {now: NOW, defaultBranches: {'example/atlas': 'trunk'}}));
  assert.equal(deps.repo, 'example/atlas');
  assert.equal(deps.id, 'deps');
  assert.equal(deps.paused, true);
  assert.equal(deps.enabled, false);
  assert.equal(deps.staging, 'dep_test');
  assert.equal(deps.target, 'trunk');
  assert.equal(deps.sentence, ruleSentence(lane({paused: true, enabled: false}), 'trunk'));
});

test('a repository with lanes but a permission error shows the message in words on each lane, once', () => {
  const message = 'Lanes do nothing in example/atlas: the GitHub login cannot write to it. GitHub reports READ access.';
  const lanes = [lane(), lane({id: 'refactors', staging_branch: 'ref_test'})];
  const result = {checked: 1, error: message, permission: message, lanes: {deps: laneResult(), refactors: laneResult()}};
  const [repo] = laneView(payload({lanes, prs: scenario, result}), {now: NOW});
  for (const item of repo.lanes) assert.deepEqual(item.notices, [message], item.id);
  // The routed PRs stay visible with their last recorded states.
  assert.equal(repo.lanes[0].groups.length, 5);
});

test('a repository pass error and a lane error are both shown, the repository first', () => {
  const result = {checked: 1, error: 'Could not check pull requests: GitHub returned HTTP 502', permission: '',
    lanes: {deps: laneResult({error: 'staging branch dep_test does not exist'})}};
  const deps = only(laneView(payload({result}), {now: NOW}));
  assert.deepEqual(deps.notices, ['Could not check pull requests: GitHub returned HTTP 502', 'staging branch dep_test does not exist']);
});

test('a repository the worker has not checked yet has no notices', () => {
  const deps = only(laneView(payload({result: null}), {now: NOW}));
  assert.deepEqual(deps.notices, []);
  assert.equal(deps.canPromote, false);
});

test('Promote now is offered only when the lane payload carries next_promotion', () => {
  const at = seconds(NOW) + 3600;
  const result = next => ({checked: 1, error: '', permission: '', lanes: {deps: laneResult({next_promotion: next})}});
  assert.equal(only(laneView(payload({result: result(null)}), {now: NOW})).canPromote, false);
  assert.equal(only(laneView(payload({result: result(at)}), {now: NOW})).canPromote, true);
  const paused = payload({lanes: [lane({paused: true})], result: result(at)});
  assert.equal(only(laneView(paused, {now: NOW})).canPromote, false);
  const off = payload({lanes: [lane({promote: {...lane().promote, enabled: false}})], result: result(at)});
  assert.equal(only(laneView(off, {now: NOW})).canPromote, false);
});

test('the lane view carries the next-promotion text computed from the lane, its result and its promotions', () => {
  const at = seconds(NOW) + 2 * 3600 + 10 * 60;
  const result = {checked: 1, error: '', permission: '', lanes: {deps: laneResult({next_promotion: at})}};
  assert.equal(only(laneView(payload({result}), {now: NOW})).nextPromotion, 'Next promotion in 2 h 10 min');
  const promotions = [{id: 'p1', lane: 'deps', branch: 'promote/dep_test-20261207-0600', number: 57, head: 'e'.repeat(40),
    state: 'open', included: '[151]', reason: '', created: 1.0, finished: null}];
  assert.equal(only(laneView(payload({result, promotions}), {now: NOW})).nextPromotion, 'Promotion open (#57)');
});

// ---------------------------------------------------------------- ruleSentence

test('the example lane reads as its rule sentence', () => {
  assert.equal(ruleSentence(lane(), 'main'),
    'Pull requests by dependabot[bot], or labelled refactor, go to dep_test; promoted to main every 6 hours; fixing on, 3 attempts');
});

test('an author-only rule', () => {
  const rule = lane({match: [matcher({authors: ['dependabot[bot]']})], fix: {...lane().fix, enabled: false}});
  assert.equal(ruleSentence(rule, 'main'), 'Pull requests by dependabot[bot] go to dep_test; promoted to main every 6 hours; fixing off');
});

test('a label-only rule, several labels must all be present', () => {
  const rule = lane({match: [matcher({labels: ['refactor', 'safe']})], promote: {...lane().promote, every_hours: 1}});
  assert.equal(ruleSentence(rule, 'main'), 'Pull requests labelled refactor and safe go to dep_test; promoted to main every hour; fixing on, 3 attempts');
});

test('a combined matcher joins its conditions with "and"; several authors read as alternatives', () => {
  const rule = lane({match: [matcher({authors: ['dependabot[bot]', 'renovate[bot]'], labels: ['deps'],
    title_regex: '^Bump ', head_prefix: 'deps/'})], fix: {...lane().fix, max_attempts: 1}});
  assert.equal(ruleSentence(rule, 'main'),
    'Pull requests by dependabot[bot] or renovate[bot] and labelled deps and with a title matching "^Bump " and from a branch starting with "deps/" go to dep_test; promoted to main every 6 hours; fixing on, 1 attempt');
});

test('several matchers, three or more authors, any of them', () => {
  const rule = lane({match: [matcher({authors: ['a-bot[bot]', 'b-bot[bot]', 'c-bot[bot]']}), matcher({labels: ['refactor']}),
    matcher({authors: ['octo-cat'], title_regex: 'chore'})]});
  assert.equal(ruleSentence(rule, 'main'),
    'Pull requests by a-bot[bot], b-bot[bot] or c-bot[bot], or labelled refactor, or by octo-cat and with a title matching "chore", go to dep_test; promoted to main every 6 hours; fixing on, 3 attempts');
});

test('the target defaults to the repository default branch, and an explicit target wins', () => {
  assert.match(ruleSentence(lane(), 'trunk'), /; promoted to trunk every 6 hours;/);
  assert.match(ruleSentence(lane({target_branch: 'release'}), 'trunk'), /; promoted to release every 6 hours;/);
  // Without a known default branch the sentence still names where promotion goes.
  assert.match(ruleSentence(lane()), /; promoted to the default branch every 6 hours;/);
  assert.match(ruleSentence(lane(), ''), /; promoted to the default branch every 6 hours;/);
});

test('a lane without promotion says so and still names its target', () => {
  const rule = lane({promote: {...lane().promote, enabled: false}});
  assert.equal(ruleSentence(rule, 'main'), 'Pull requests by dependabot[bot], or labelled refactor, go to dep_test; not promoted to main; fixing on, 3 attempts');
});

test('the sentence carries operator text verbatim (it is escaped when rendered)', () => {
  const rule = lane({staging_branch: 'dep_<b>test</b>', match: [matcher({labels: ['<img src=x>']})]});
  assert.equal(ruleSentence(rule, 'main'),
    'Pull requests labelled <img src=x> go to dep_<b>test</b>; promoted to main every 6 hours; fixing on, 3 attempts');
});

// ---------------------------------------------------------------- nextPromotionText

const promoting = (fields = {}) => ({...lane(), next_promotion: null, promotions: [], ...fields});

test('promotion due now when the time has come or passed', () => {
  assert.equal(nextPromotionText(promoting({next_promotion: seconds(NOW)}), NOW), 'Promotion due now');
  assert.equal(nextPromotionText(promoting({next_promotion: seconds(NOW) - 600}), NOW), 'Promotion due now');
});

test('promotion in hours and minutes, rounded up to the minute', () => {
  const inSeconds = s => nextPromotionText(promoting({next_promotion: seconds(NOW) + s}), NOW);
  assert.equal(inSeconds(2 * 3600 + 10 * 60), 'Next promotion in 2 h 10 min');
  assert.equal(inSeconds(2 * 3600 + 9 * 60 + 1), 'Next promotion in 2 h 10 min');
  assert.equal(inSeconds(6 * 3600), 'Next promotion in 6 h');
  assert.equal(inSeconds(45 * 60), 'Next promotion in 45 min');
  assert.equal(inSeconds(30), 'Next promotion in 1 min');
  assert.equal(inSeconds(30 * 3600 + 5 * 60), 'Next promotion in 30 h 5 min');
});

test('no promotion configured', () => {
  const off = promoting({promote: {...lane().promote, enabled: false}, next_promotion: seconds(NOW) + 60});
  assert.equal(nextPromotionText(off, NOW), 'No promotion configured');
});

test('an open promotion is named by its pull request', () => {
  const promotions = [
    {id: 'old', lane: 'deps', number: 41, state: 'merged', created: 1.0},
    {id: 'new', lane: 'deps', number: 57, state: 'open', created: 2.0},
  ];
  assert.equal(nextPromotionText(promoting({promotions, next_promotion: seconds(NOW) - 60}), NOW), 'Promotion open (#57)');
});

test('a paused lane promotes nothing, whatever else holds', () => {
  const paused = promoting({paused: true, next_promotion: seconds(NOW) - 60,
    promotions: [{id: 'p', lane: 'deps', number: 57, state: 'open', created: 1.0}]});
  assert.equal(nextPromotionText(paused, NOW), 'Lane paused: nothing is promoted while it is paused');
});

test('promotion on, but no time reported yet', () => {
  assert.equal(nextPromotionText(promoting({next_promotion: null}), NOW), 'Next promotion time not known yet');
  assert.equal(nextPromotionText(promoting({next_promotion: undefined}), NOW), 'Next promotion time not known yet');
});

test('an Off lane promotes nothing, and says so rather than waiting for a time', () => {
  const off = promoting({enabled: false, next_promotion: null});
  assert.equal(nextPromotionText(off, NOW), 'Lane off: nothing is promoted until it is turned on');
  assert.equal(nextPromotionText({...off, paused: true}, NOW), 'Lane paused: nothing is promoted while it is paused');
});

// ---------------------------------------------------------------- live payload (diagnoser, promoter)

const promotingResult = next => ({checked: 1, error: '', permission: '', lanes: {deps: laneResult({next_promotion: next})}});

test('an Off lane never offers Promote now, even when its result carries a next promotion', () => {
  const off = payload({lanes: [lane({enabled: false})], result: promotingResult(seconds(NOW) + 60)});
  assert.equal(only(laneView(off, {now: NOW})).canPromote, false);
});

test('a promotion pull request is taken out of the state groups and shown as a promotion', () => {
  const promotions = [
    {id: 'p1', lane: 'deps', branch: 'promote/dep_test-old', number: 160, state: 'merged', included: [140], created: 1, finished: 2, paused: 0, reason: ''},
    {id: 'p2', lane: 'deps', branch: 'promote/dep_test-20261208', number: 170, state: 'open', included: [154], created: 3, finished: null, paused: 0, reason: ''},
  ];
  const prs = [
    ...scenario,
    pr(170, 'green', {kind: 'promotion', base: 'main', title: 'Promote dep_test to main', author: '', reason: 'ready; waiting for the operator to merge'}),
    pr(160, 'merged', {kind: 'promotion', base: 'main', reason: 'merged'}),
  ];
  const deps = only(laneView(payload({prs, promotions}), {now: NOW, defaultBranches: {'example/atlas': 'main'}}));
  assert.deepEqual(deps.groups.flatMap(g => g.prs.map(p => p.number)), [151, 152, 153, 154, 155]);
  assert.equal(deps.promotionRows.length, 1);
  const [row] = deps.promotionRows;
  assert.equal(row.number, 170);
  assert.equal(row.isPromotion, true);
  assert.equal(row.branch, 'promote/dep_test-20261208');
  assert.equal(row.target, 'main');
  assert.equal(row.stateText, 'green');
  assert.equal(row.reason, 'ready; waiting for the operator to merge');
  assert.deepEqual(row.actions, [], 'Retry and Release are for routed pull requests only');
});

test('a green promotion without a reason reads as waiting for the operator when my-ci does not merge it', () => {
  const prs = [pr(170, 'green', {kind: 'promotion', base: 'main', reason: ''})];
  const manual = only(laneView(payload({prs}), {now: NOW}));
  assert.equal(manual.promotionRows[0].reason, 'ready; waiting for the operator to merge');
  const auto = only(laneView(payload({prs, lanes: [lane({promote: {...lane().promote, auto_merge: true}})]}), {now: NOW}));
  assert.equal(auto.promotionRows[0].reason, '');
});

test('a paused lane carries its stored pause reason, shown once rather than also as an error', () => {
  const reason = 'staging branch dep_test conflicts with main; merge main into it by hand';
  const result = {checked: 1, error: '', permission: '', lanes: {deps: laneResult({error: reason})}};
  const view = payload({lanes: [lane({paused: true})], result});
  view.repos[0].paused_reasons = {deps: {reason, at: seconds(NOW) - 600}};
  const deps = only(laneView(view, {now: NOW}));
  assert.equal(deps.pauseReason, reason);
  assert.equal(deps.pausedAt, seconds(NOW) - 600);
  assert.deepEqual(deps.notices, []);
});

test('a lane that is not paused has no pause reason, whatever the payload still holds', () => {
  const view = payload({lanes: [lane()]});
  view.repos[0].paused_reasons = {deps: {reason: 'old', at: 1}};
  const deps = only(laneView(view, {now: NOW}));
  assert.equal(deps.pauseReason, '');
  assert.equal(deps.pausedAt, null);
  const missing = only(laneView(payload({lanes: [lane({paused: true})]}), {now: NOW}));
  assert.equal(missing.pauseReason, '');
});

test('a red PR with a class and attempts reads "red (class)" and keeps its attempts in order', () => {
  const attempts = [
    {id: 'r1', kind: 'rerun', outcome: 'done', klass: 'flaky', summary: 'Re-ran e2e', cost_usd: 0, started: 1, finished: 2, head_before: 'a', head_after: '', checks: ['e2e']},
    {id: 'u1', kind: 'update', outcome: 'running', klass: 'behind', summary: '', cost_usd: 0, started: 3, finished: null, head_before: 'a', head_after: '', checks: []},
  ];
  const deps = only(laneView(payload({prs: [pr(152, 'red', {klass: 'flaky', attempts})]}), {now: NOW}));
  const [row] = deps.groups[0].prs;
  assert.equal(row.stateText, 'red (flaky)');
  assert.deepEqual(row.attempts.map(a => a.id), ['r1', 'u1']);
});

test('a red PR with fix attempts used says how many of the lane allows; a fixing one counts the same way', () => {
  const deps = only(laneView(payload({prs: [pr(152, 'red', {klass: 'own', fix_attempts: 1}), pr(153, 'fixing', {fix_attempts: 2})]}), {now: NOW}));
  const rows = deps.groups.flatMap(g => g.prs);
  assert.equal(rows.find(r => r.number === 152).stateText, 'red (own), 1/3 fix attempts used');
  assert.equal(rows.find(r => r.number === 153).stateText, 'fixing 2/3');
});

test("my-ci's fix of the staging branch is shown apart, from its lane-fix branch, with no Retry or Release", () => {
  const pushed = {id: 'c0ffee12' + '0'.repeat(24), lane: 'deps', number: 180, kind: 'base-fix', outcome: 'pushed', klass: 'base-wide',
    summary: 'Fix the shared lint failure', cost_usd: 2, started: 5, finished: 6, head_before: 'a', head_after: 'b', checks: ['lint']};
  const prs = [
    pr(152, 'red', {klass: 'base-wide', reason: 'checks failing: lint; waiting for the staging-branch fix #180'}),
    pr(180, 'waiting', {kind: 'base-fix', author: '', title: 'fix(deps): Fix the shared lint failure', attempts: [pushed],
      reason: 'opened to fix the staging branch dep_test; checks are read at the next pass'}),
    pr(175, 'merged', {kind: 'base-fix', reason: 'merged'}),
  ];
  const deps = only(laneView(payload({prs}), {now: NOW}));
  assert.deepEqual(deps.groups.flatMap(g => g.prs.map(p => p.number)), [152], 'not grouped with the routed pull requests');
  assert.equal(deps.stagingFixRows.length, 1, 'a merged fix is no longer listed');
  const [row] = deps.stagingFixRows;
  assert.equal(row.number, 180);
  assert.equal(row.branch, 'lane-fix/deps-c0ffee12');
  assert.equal(row.target, 'dep_test');
  assert.equal(row.stateText, 'waiting');
  assert.deepEqual(row.actions, []);
  assert.deepEqual(deps.attempts.map(a => [a.number, a.attempt.id]), [[180, pushed.id]]);
});

test('a fix attempt on the staging branch that opened no pull request is listed with the lane, without a number', () => {
  const refused = {id: 'd1', lane: 'deps', number: 0, kind: 'base-fix', outcome: 'refused', klass: 'base-wide', summary: 'refused',
    cost_usd: 2, started: 4, finished: 5, head_before: 'a', head_after: '', checks: ['lint']};
  const other = {...refused, id: 'd2', lane: 'docs'};
  const fix = {id: 'f1', lane: 'deps', number: 152, kind: 'fix', outcome: 'pushed', klass: 'own', summary: 'x',
    cost_usd: 2, started: 6, finished: 7, head_before: 'a', head_after: 'b', checks: ['unit']};
  const view = payload({prs: [pr(152, 'fixing', {fix_attempts: 1, attempts: [fix]})]});
  view.repos[0].staging_attempts = [refused, other];
  const deps = only(laneView(view, {now: NOW}));
  assert.deepEqual(deps.attempts.map(a => [a.number, a.attempt.id]), [[null, 'd1'], [152, 'f1']], 'oldest first, this lane only');
});

test("a lane's fix spending today is shown against its daily budget, and not at all while fixing is off and nothing was spent", () => {
  const view = payload();
  view.repos[0].fix_spent_today = {deps: 4};
  assert.equal(only(laneView(view, {now: NOW})).budget, 'Fix spending today (UTC): $4.00 of $10.00');
  const off = payload({lanes: [lane({fix: {...lane().fix, enabled: false}})]});
  off.repos[0].fix_spent_today = {deps: 0};
  assert.equal(only(laneView(off, {now: NOW})).budget, '');
});

test("my-ci's sync pull request is shown apart, into the staging branch, with no Retry or Release", () => {
  const prs = [
    pr(152, 'waiting', {reason: 'checks pending or failing: unit pending'}),
    pr(190, 'red', {kind: 'sync', author: '', title: 'chore(deps): bring dep_test level with main',
      reason: 'checks failing: lint failure'}),
    pr(185, 'merged', {kind: 'sync', reason: 'merged into dep_test'}),
  ];
  const deps = only(laneView(payload({prs}), {now: NOW}));
  assert.deepEqual(deps.groups.flatMap(g => g.prs.map(p => p.number)), [152], 'not grouped with the routed pull requests');
  assert.equal(deps.syncRows.length, 1, 'a merged sync is no longer listed');
  const [row] = deps.syncRows;
  assert.equal(row.number, 190);
  assert.equal(row.target, 'dep_test');
  assert.equal(row.stateText, 'red');
  assert.deepEqual(row.actions, []);
});

test('a paused lane with a promotion or sync pull request says they are left until Resume', () => {
  const reason = 'paused by the operator';
  const result = {checked: 1, error: '', permission: '', lanes: {deps: laneResult({error: reason})}};
  const prs = [pr(170, 'waiting', {kind: 'promotion', base: 'main'}), pr(190, 'waiting', {kind: 'sync'})];
  for (const rows of [prs, prs.slice(0, 1), prs.slice(1)]) {
    const view = payload({lanes: [lane({paused: true})], prs: rows, result});
    view.repos[0].paused_reasons = {deps: {reason, at: seconds(NOW) - 600}};
    const deps = only(laneView(view, {now: NOW}));
    assert.match(String(lanes.pausedHolds), /promotion and sync pull requests .*settled at the first pass after Resume/);
    assert.deepEqual(deps.notices, [lanes.pausedHolds]);
  }
  // Only open or tracked ones count, and only while the lane is paused.
  const settled = payload({lanes: [lane({paused: true})], prs: [pr(190, 'merged', {kind: 'sync'})], result});
  assert.deepEqual(only(laneView(settled, {now: NOW})).notices, [reason]);
  const active = payload({prs});
  assert.deepEqual(only(laneView(active, {now: NOW})).notices, []);
});

test('sync branches my-ci left alone are listed in a notice until they are gone', () => {
  const view = payload();
  view.repos[0].left_branches = {deps: [
    {branch: 'lane-sync/dep_test-20261207-1202', at: seconds(NOW) - 3600, why: 'left sync branch lane-sync/dep_test-20261207-1202 alone: the branch moved after my-ci created it'},
    {branch: 'lane-sync/dep_test-20261207-1202-2', at: seconds(NOW) - 60, why: 'left sync branch lane-sync/dep_test-20261207-1202-2 alone: the branch moved after my-ci created it'},
  ], other: [{branch: 'lane-sync/other-1', at: 1, why: ''}]};
  const deps = only(laneView(view, {now: NOW}));
  assert.deepEqual(deps.notices, [
    lanes.leftBranchesText(['lane-sync/dep_test-20261207-1202', 'lane-sync/dep_test-20261207-1202-2']),
  ]);
  assert.equal(lanes.leftBranchesText(['lane-sync/a', 'lane-sync/b']),
    'my-ci left these sync branches alone because it could not prove it made their last commit; delete them when convenient: lane-sync/a, lane-sync/b');
  // Nothing listed, or nothing for this lane: no notice.
  for (const left of [undefined, {}, {deps: []}, {other: [{branch: 'lane-sync/x', at: 1, why: ''}]}]) {
    const plain = payload();
    plain.repos[0].left_branches = left;
    assert.deepEqual(only(laneView(plain, {now: NOW})).notices, []);
  }
});

test('an attempt says how many precedents it had, and whether the agent got them', {todo:'pending: precedents'}, () => {
  const text = value => String(lanes.precedentText?.(value));
  assert.equal(text({mode: 'on', count: 2}), '2 given to the agent');
  assert.equal(text({mode: 'on', count: 0}), 'None matched');
  assert.equal(text({mode: 'shadow', count: 1}), '1 found, not given to the agent (shadow)');
  assert.equal(text(undefined), '');
});

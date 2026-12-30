// The lane rules editor's pure helpers (localci/static/lane-editor.mjs): the templates
// "Add lane" offers, the live summary of a rule, and the choices offered beside free text.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {
  addValues, authorSuggestions, labelSuggestions, laneStatus, laneSummary, laneTemplates, newLane, prefixSuggestions,
  splitValues, stagingNote, targetOptions, templateLane, uniqueName,
} from '../localci/static/lane-editor.mjs';

const matcher = (fields = {}) => ({authors: [], labels: [], title_regex: '', head_prefix: '', ...fields});

test('a new lane has every field the server stores, with its defaults, in its order', {todo:'pending: precedents'}, () => {
  assert.deepEqual(Object.keys(newLane()), ['id', 'enabled', 'paused', 'staging_branch', 'target_branch', 'create_branch',
    'match', 'green', 'merge', 'fix', 'promote']);
  assert.deepEqual(newLane().fix, {enabled: false, max_attempts: 3, max_usd_per_attempt: 2, daily_usd: 10,
    deny_paths: ['.github/workflows/'], max_files: 30, max_bytes: 200000, base_wide_threshold: 3, precedents: 'off'});
  assert.deepEqual(newLane().promote, {enabled: false, every_hours: 6, method: 'merge', auto_merge: false});
  assert.notEqual(newLane().match, newLane().match, 'each lane gets its own matcher list');
});

test('the editor shows the precedent setting and keeps what a lane has', {todo:'pending: precedents'}, () => {
  const app = readFileSync(new URL('../localci/static/app.js', import.meta.url), 'utf8');
  const page = readFileSync(new URL('../localci/static/index.html', import.meta.url), 'utf8');
  assert.match(app, /\['lane-fix-precedents', \['fix', 'precedents'\], 'text'\]/);
  const [, select] = page.match(/<select id="lane-fix-precedents"[^>]*>(.*?)<\/select>/s) || [];
  assert.deepEqual([...(select || '').matchAll(/value="(\w+)"/g)].map(([, value]) => value), ['off', 'shadow', 'on']);
  for (const key of laneTemplates.map(template => template.key)) assert.equal(templateLane(key).fix.precedents, 'off');
});

test('Add lane offers the dependency, agent and blank templates', () => {
  assert.deepEqual(laneTemplates.map(template => template.key), ['hourly', 'deps', 'agents', 'blank']);
  assert.deepEqual(laneTemplates.map(template => template.title), ['Hourly Dependabot', 'Dependency updates', 'Agent branches', 'Blank lane']);
});

test('the dependency template routes Dependabot and Renovate and promotes every 6 hours, starting Off', () => {
  const lane = templateLane('deps');
  assert.equal(lane.id, 'deps');
  assert.equal(lane.staging_branch, 'deps-staging');
  assert.equal(lane.enabled, false);
  assert.deepEqual(lane.match, [matcher({authors: ['dependabot[bot]', 'renovate[bot]']})]);
  assert.deepEqual(lane.promote, {enabled: true, every_hours: 6, method: 'merge', auto_merge: false});
  assert.equal(lane.fix.enabled, false);
  assert.deepEqual(Object.keys(lane), Object.keys(newLane()));
});

test('the agent template pairs the factory/ prefix with the login, since a prefix alone is refused', () => {
  assert.deepEqual(templateLane('agents', {login: 'octo-agent'}).match, [matcher({authors: ['octo-agent'], head_prefix: 'factory/'})]);
  assert.deepEqual(templateLane('agents').match, [matcher({head_prefix: 'factory/'})]);
  assert.equal(templateLane('agents').staging_branch, 'agents-staging');
});

test('the blank template is a new lane', () => {
  assert.deepEqual(templateLane('blank'), newLane());
});

test('a template takes a free id and staging branch beside the lanes already there', () => {
  const lanes = [templateLane('deps'), {...templateLane('deps'), id: 'deps-2', staging_branch: 'deps-staging-2'}];
  const lane = templateLane('deps', {lanes});
  assert.equal(lane.id, 'deps-3');
  assert.equal(lane.staging_branch, 'deps-staging-3');
  assert.equal(uniqueName('x', []), 'x');
  assert.equal(uniqueName('x', ['x', 'x-3']), 'x-2');
});

test('the summary says who joins, where they merge and where that goes next', () => {
  const lane = {...templateLane('deps'), staging_branch: 'staging',
    match: [matcher({authors: ['dependabot[bot]'], labels: ['dependencies']})]};
  assert.equal(laneSummary(lane, 'main'),
    'Pull requests by dependabot[bot] and labelled dependencies opened against main merge into staging once their checks pass, then promote to main every 6 hours (you merge each promotion).');
});

test('the summary joins matchers with "or", names an explicit target and the fixer', () => {
  const lane = {...newLane(), staging_branch: 'ref_test', target_branch: 'release',
    match: [matcher({authors: ['dependabot[bot]', 'renovate[bot]']}), matcher({labels: ['refactor'], title_regex: '^Refactor'})],
    fix: {...newLane().fix, enabled: true, max_attempts: 1}, promote: {...newLane().promote, enabled: true, every_hours: 1, auto_merge: true}};
  assert.equal(laneSummary(lane, 'main'),
    'Pull requests by dependabot[bot] or renovate[bot], or labelled refactor and with a title matching "^Refactor", opened against release merge into ref_test once their checks pass, then promote to release every hour automatically. Failing ones get up to 1 agent fix attempt.');
});

test('the summary of an empty lane says what is still missing', () => {
  assert.equal(laneSummary(newLane()),
    'Pull requests (choose which ones below) opened against the default branch merge into the staging branch once their checks pass; nothing is promoted to the default branch.');
});

test('the lane status reads Off, Paused or On', () => {
  assert.equal(laneStatus(newLane()).key, 'off');
  assert.equal(laneStatus({...newLane(), enabled: true, paused: true}).key, 'paused');
  assert.equal(laneStatus({...newLane(), enabled: true}).key, 'active');
});

test('the staging note says whether the branch exists and who creates it', () => {
  const branches = ['main', 'dep_test'];
  assert.equal(stagingNote('dep_test', {branches, target: 'main'}), 'dep_test exists: pull requests will be merged into it as it is.');
  assert.equal(stagingNote('deps-staging', {branches, target: 'main'}),
    "deps-staging does not exist yet: my-ci creates it from main's tip when the lane first runs.");
  assert.match(stagingNote('deps-staging', {branches, target: 'main', create: false}), /create it on GitHub/);
  assert.equal(stagingNote('main', {branches, target: 'main'}), 'The staging branch must differ from the target branch.');
  assert.equal(stagingNote('deps-staging', {branches: null, target: 'main'}), '', 'unknown branches: no claim');
  assert.equal(stagingNote('', {branches, target: 'main'}), '');
});

test('the target choices keep the stored value, whatever GitHub lists', () => {
  const branches = ['dep_test', 'main', 'release'];
  assert.deepEqual(targetOptions('', {branches, defaultBranch: 'main'}),
    [{value: '', text: 'Default branch (main)'}, {value: 'dep_test', text: 'dep_test'}, {value: 'release', text: 'release'}]);
  assert.deepEqual(targetOptions('main', {branches, defaultBranch: 'main'}).map(option => option.value), ['', 'dep_test', 'main', 'release']);
  assert.deepEqual(targetOptions('gone', {branches, defaultBranch: 'main'}).at(-1), {value: 'gone', text: 'gone (not found on GitHub)'});
  assert.deepEqual(targetOptions('stable', {}), [{value: '', text: 'Default branch'}, {value: 'stable', text: 'stable (not found on GitHub)'}]);
});

test('author suggestions put the common bots first and leave out the chosen, ignoring case', () => {
  assert.deepEqual(authorSuggestions(['octo-dev', 'Dependabot[bot]', 'octo-dev']), ['dependabot[bot]', 'renovate[bot]', 'octo-dev']);
  assert.deepEqual(authorSuggestions(['octo-dev'], ['DEPENDABOT[bot]']), ['renovate[bot]', 'octo-dev']);
});

test('label suggestions are the repository labels not chosen yet', () => {
  assert.deepEqual(labelSuggestions(['dependencies', 'refactor'], ['refactor']), ['dependencies']);
});

test('prefix suggestions are the bot prefixes, then the repository\'s most used ones', () => {
  assert.deepEqual(prefixSuggestions(['main', 'factory/a', 'factory/b', 'feature/x', 'dependabot/npm/y']),
    ['dependabot/', 'renovate/', 'factory/', 'feature/']);
  assert.deepEqual(prefixSuggestions(), ['dependabot/', 'renovate/']);
});

test('typed authors split on spaces and commas, labels on commas only', () => {
  assert.deepEqual(splitValues(' dependabot[bot], renovate[bot]  octo ', 'authors'), ['dependabot[bot]', 'renovate[bot]', 'octo']);
  assert.deepEqual(splitValues('good first issue, deps,', 'labels'), ['good first issue', 'deps']);
});

test('adding values skips duplicates (authors without case) and stops at the server limits', () => {
  assert.deepEqual(addValues(['dependabot[bot]'], ['Dependabot[bot]', 'renovate[bot]'], 'authors'), ['dependabot[bot]', 'renovate[bot]']);
  assert.deepEqual(addValues(['Deps'], ['deps'], 'labels'), ['Deps', 'deps']);
  assert.equal(addValues(['a', 'b', 'c', 'd'], ['e', 'f'], 'labels').length, 5);
  assert.equal(addValues([], Array.from({length: 25}, (_, n) => `u${n}`), 'authors').length, 20);
  const values = ['a'];
  addValues(values, ['b'], 'labels');
  assert.deepEqual(values, ['a'], 'the given list is left as it is');
});

test('hourly Dependabot starts off, without automatic merging or branch creation', () => {
  const lane = templateLane('hourly');
  assert.equal(lane.enabled, false);
  assert.equal(lane.create_branch, false);
  assert.equal(lane.dependabot_auto_merge, false);
  assert.equal(lane.fix.enabled, true);
  assert.deepEqual(lane.match, [matcher({authors:['dependabot[bot]']})]);
  assert.match(laneSummary(lane), /every hour.*Leave merging to you/);
});

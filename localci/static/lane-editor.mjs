// The lane rules editor's pure helpers: a new lane and the templates "Add lane" offers, the
// live one-sentence summary of a rule, and the choices offered beside free-text fields.
// Plain text in, plain text out: app.js escapes every value once when it renders. Nothing
// here changes a lane it is given, so a lane opened and closed unchanged saves as it was.
import {matcherPhrase} from './lanes.mjs';

export const MAX_LANES = 4;
export const MAX_MATCHERS = 8;
export const MAX_AUTHORS = 20;
export const MAX_LABELS = 5;
// The bots most repositories route; offered first, before recent pull-request authors.
export const COMMON_BOTS = ['dependabot[bot]', 'renovate[bot]'];
const COMMON_PREFIXES = ['dependabot/', 'renovate/'];

export const emptyMatcher = () => ({authors:[], labels:[], title_regex:'', head_prefix:''});

// Every field of a lane, in the order the server stores it, with the server's defaults.
export const newLane = () => ({id:'', enabled:false, paused:false, staging_branch:'', target_branch:'', create_branch:true,
  match:[emptyMatcher()], green:{ignore_checks:[]}, merge:{method:'squash', delete_branch:true},
  fix:{enabled:false, max_attempts:3, max_usd_per_attempt:2, daily_usd:10, deny_paths:['.github/workflows/'], max_files:30, max_bytes:200000, base_wide_threshold:3, precedents:'off'},
  promote:{enabled:false, every_hours:6, method:'merge', auto_merge:false}});

// "deps", then "deps-2", "deps-3"… until one is free.
export function uniqueName(base, taken) {
  const used = new Set(taken);
  if (!used.has(base)) return base;
  for (let n = 2; ; n++) if (!used.has(`${base}-${n}`)) return `${base}-${n}`;
}

// The starting points "Add lane" offers. Every template starts Off, so saving one moves no
// pull request until the user has read its summary and turned it on.
export const laneTemplates = [
  {key:'hourly', title:'Hourly Dependabot', detail:'Check one existing branch every hour. Let an agent repair failed checks and optionally merge green pull requests in place.'},
  {key:'deps', title:'Dependency updates', detail:'Dependabot and Renovate pull requests collect on a staging branch and reach the target together, every 6 hours.'},
  {key:'agents', title:'Agent branches', detail:'Pull requests from branches starting with factory/, pushed by your agent login, collect on a staging branch.'},
  {key:'blank', title:'Blank lane', detail:'Start from empty fields and choose everything yourself.'},
];

// A new lane from a template, its id and staging branch made unique among `lanes`. `login`
// is the GitHub login my-ci reports with, the usual author of agent branches.
export function templateLane(key, {lanes = [], login = ''} = {}) {
  const lane = newLane();
  const ids = lanes.map(other => other.id), branches = lanes.map(other => other.staging_branch);
  if (key === 'hourly') {
    lane.id = uniqueName('dependabot', ids);
    lane.hourly_dependabot = true;
    lane.dependabot_auto_merge = false;
    lane.create_branch = false;
    lane.match = [{...emptyMatcher(), authors:['dependabot[bot]']}];
    lane.fix.enabled = true;
    lane.merge.delete_branch = false;
  } else if (key === 'deps') {
    lane.id = uniqueName('deps', ids);
    lane.staging_branch = uniqueName('deps-staging', branches);
    lane.match = [{...emptyMatcher(), authors:[...COMMON_BOTS]}];
    lane.promote = {...lane.promote, enabled:true, every_hours:6};
  } else if (key === 'agents') {
    lane.id = uniqueName('agents', ids);
    lane.staging_branch = uniqueName('agents-staging', branches);
    // The branch prefix alone is refused (the author writes it): pair it with the login.
    lane.match = [{...emptyMatcher(), authors:login ? [login] : [], head_prefix:'factory/'}];
    lane.promote = {...lane.promote, enabled:true, every_hours:6};
  }
  return lane;
}

const hours = n => n === 1 ? 'every hour' : `every ${n} hours`;

// The rule in one sentence, for the top of the editor: who joins, where they merge, where
// that goes next. "Pull requests by dependabot[bot] labelled dependencies merge into
// deps-staging once their checks pass, then promote to main every 6 hours."
export function laneSummary(lane, defaultBranch = '') {
  const phrases = (lane.match || []).map(matcherPhrase).filter(Boolean);
  const who = phrases.length ? 'Pull requests ' + phrases.join(', or ') + (phrases.length > 1 ? ',' : '') : 'Pull requests (choose which ones below)';
  const target = lane.target_branch || defaultBranch || 'the default branch';
  const staging = lane.staging_branch || 'the staging branch';
  const promote = lane.promote || {}, fix = lane.fix || {};
  if (lane.hourly_dependabot) {
    const base = lane.staging_branch || 'the selected base branch';
    const repair = fix.enabled ? `Try up to ${fix.max_attempts} agent fixes per pull request.` : 'Agent fixes are off.';
    return `Check Dependabot pull requests into ${base} every hour. ${repair} ` +
      (lane.dependabot_auto_merge ? `Merge into ${base} when checks pass.` : 'Leave merging to you.');
  }
  let text = `${who} opened against ${target} merge into ${staging} once their checks pass`;
  text += promote.enabled ? `, then promote to ${target} ${hours(promote.every_hours)}` +
    (promote.auto_merge ? ' automatically.' : ' (you merge each promotion).') : `; nothing is promoted to ${target}.`;
  if (fix.enabled) text += ` Failing ones get up to ${fix.max_attempts} agent fix attempt${fix.max_attempts === 1 ? '' : 's'}.`;
  return text;
}

// Whether the lane is On, Paused or Off, in words for the editor's header.
export function laneStatus(lane) {
  if (!lane.enabled) return {key:'off', text:'Off: saved, but does nothing until you turn it on'};
  if (lane.paused) return {key:'paused', text:'Paused: resume it on the Lanes screen'};
  return {key:'active', text:'On'};
}

// A word on the staging branch the user named, once the repository's branches are known.
export function stagingNote(name, {branches = null, target = '', create = true} = {}) {
  if (!name || !Array.isArray(branches)) return '';
  if (name === target) return 'The staging branch must differ from the target branch.';
  if (branches.includes(name)) return `${name} exists: pull requests will be merged into it as it is.`;
  return create ? `${name} does not exist yet: my-ci creates it from ${target || 'the target'}'s tip when the lane first runs.`
    : `${name} does not exist yet: create it on GitHub, or tick "Create the staging branch" below.`;
}

// The target choices: the default branch first (stored as ""), then every other branch, and
// the stored value even when GitHub does not list it, so loading never changes it. The
// default branch is listed by name too only when a lane names it, since "" and its name
// are stored differently.
export function targetOptions(current, {branches = [], defaultBranch = ''} = {}) {
  const options = [{value:'', text:defaultBranch ? `Default branch (${defaultBranch})` : 'Default branch'}];
  for (const name of branches) if (name !== defaultBranch || current === name) options.push({value:name, text:name});
  if (current && !options.some(option => option.value === current)) options.push({value:current, text:`${current} (not found on GitHub)`});
  return options;
}

const folded = values => new Set(values.map(value => value.toLowerCase()));

// Authors to offer: the common bots, then recent pull-request authors, minus those chosen.
export function authorSuggestions(recent = [], chosen = []) {
  const taken = folded(chosen), seen = new Set(), result = [];
  for (const login of [...COMMON_BOTS, ...recent]) {
    const key = login.toLowerCase();
    if (!login || taken.has(key) || seen.has(key)) continue;
    seen.add(key); result.push(login);
  }
  return result;
}

// Labels to offer: the repository's, minus those chosen.
export function labelSuggestions(labels = [], chosen = []) {
  const taken = new Set(chosen);
  return labels.filter(label => !taken.has(label));
}

// Branch-name prefixes worth offering: the common bot prefixes, then the first segment of
// the repository's branch names that have one, most used first.
export function prefixSuggestions(branches = []) {
  const counts = new Map();
  for (const name of branches) {
    const slash = name.indexOf('/');
    if (slash > 0) counts.set(name.slice(0, slash + 1), (counts.get(name.slice(0, slash + 1)) || 0) + 1);
  }
  const found = [...counts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([prefix]) => prefix);
  return [...new Set([...COMMON_PREFIXES, ...found])];
}

// Values typed into an author or label box: authors split on spaces and commas (a login has
// neither), labels on commas only (a label may contain spaces).
export function splitValues(text, kind) {
  return String(text).split(kind === 'authors' ? /[\s,]+/ : ',').map(value => value.trim()).filter(Boolean);
}

// `values` with `additions` appended, skipping duplicates (authors compare without case,
// as the server does) and stopping at `limit`.
export function addValues(values, additions, kind) {
  const limit = kind === 'authors' ? MAX_AUTHORS : MAX_LABELS;
  const result = [...values];
  const key = value => kind === 'authors' ? value.toLowerCase() : value;
  const seen = new Set(result.map(key));
  for (const value of additions) {
    if (result.length >= limit) break;
    if (seen.has(key(value))) continue;
    seen.add(key(value)); result.push(value);
  }
  return result;
}

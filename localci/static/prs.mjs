import {matchesPeriod} from './period.mjs';
export const prColumns = [
  ['repository', 'Repository / PR'], ['title', 'Title'], ['state', 'Author / state'],
  ['branch', 'Branch → base'], ['local', 'my-ci'], ['checks', 'Checks'],
  ['github', 'GitHub CI'], ['updated', 'Updated'], ['created', 'Opened'],
];

export const mergeMethods = {
  merge: {label: 'Create a merge commit', description: 'Keep every commit and add a merge commit.'},
  squash: {label: 'Squash and merge', description: 'Combine all commits into one commit.'},
  rebase: {label: 'Rebase and merge', description: 'Replay each commit on the base branch.'},
};

const compare = new Intl.Collator(undefined, {numeric: true, sensitivity: 'base'});

export function prState(pr) {
  if (pr.state === 'closed') return pr.merged ? 'Merged' : 'Closed';
  return pr.draft ? 'Draft' : 'Open';
}

export function localResult(pr) {
  const run = pr.latest_run;
  return run ? (run.current ? run.state : 'outdated') : 'not run';
}

export function githubNotes(github) {
  const merge = {CONFLICTING: 'Merge conflicts'}[github.mergeable] ||
    {BLOCKED: 'Merge blocked by branch rules', BEHIND: 'Behind base branch',
      UNSTABLE: 'Mergeable; checks not green', CLEAN: 'Ready to merge', DRAFT: 'Draft',
      HAS_HOOKS: 'Ready to merge'}[github.merge_state];
  const review = {APPROVED: 'Approved', CHANGES_REQUESTED: 'Changes requested',
    REVIEW_REQUIRED: 'Review required'}[github.review_decision];
  return [merge, review].filter(Boolean);
}

function timestamp(value) {
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function prValues(pr, date) {
  const run = pr.latest_run;
  const github = pr.github;
  const created = timestamp(pr.created);
  const updated = timestamp(pr.updated);
  const text = {
    repository: `${pr.repo} #${pr.number}`,
    title: pr.title,
    state: [pr.author, prState(pr), pr.fork ? 'Fork' : ''].join(' '),
    branch: `${pr.branch} → ${pr.base_branch} ${pr.head}`,
    local: [localResult(pr), pr.ci_eligibility, pr.sync_error ? 'Sync needs attention' : ''].join(' '),
    checks: run ? `${run.current ? '' : 'Previous revision: '}${run.checks_summary || run.state}` : '—',
    github: pr.state !== 'open' ? '—' : !github ? 'Unavailable' :
      [github.state === 'none' ? 'No GitHub checks' : github.state,
        github.current ? '' : 'Newer commit on GitHub', github.summary, ...githubNotes(github),
        ...github.checks.map(check => `${check.name} ${check.state}`)].join(' '),
    updated: date(updated / 1000),
    created: date(created / 1000),
  };
  return {text, sort: {...text, local: localResult(pr), github: github?.state ?? null, updated, created}};
}

export function prRows(prs, {query = '', repo = '', status = '', result = '', days = 0, from = '', through = '',
  sort = 'updated', direction = 'desc'} = {}, date, now = Date.now()) {
  const inPeriod = matchesPeriod({days, from, through}, now);
  const search = query.trim().toLocaleLowerCase();
  return prs
    .filter(pr => (!repo || repo === pr.repo) &&
      (!status || status === prState(pr).toLowerCase()) &&
      (!result || result === localResult(pr)) &&
      inPeriod(timestamp(pr.created)))
    .map(pr => ({pr, values: prValues(pr, date)}))
    .filter(({values}) => !search || Object.values(values.text).join(' ').toLocaleLowerCase().includes(search))
    .sort((a, b) => {
      const left = a.values.sort[sort], right = b.values.sort[sort];
      if (left == null || right == null) return (left == null) - (right == null);
      const order = typeof left === 'number' ? left - right : compare.compare(left, right);
      return direction === 'desc' ? -order : order;
    })
    .map(({pr}) => pr);
}

export function externalEvidence(github) {
  if (!github) return 'External GitHub checks unavailable';
  const checks = github.checks || [];
  let text;
  if (github.state === 'none') {
    text = github.truncated ? 'None found among the first 100 GitHub contexts' : 'No external GitHub checks reported';
  } else {
    const summary = github.summary || (github.state === 'success' && !checks.length ? 'No external checks listed' : github.state || 'Unknown');
    text = (checks.length ? checks.length + ' external ' + (checks.length === 1 ? 'check' : 'checks') + ' · ' : '') + summary;
    if (github.truncated) text += ' · first 100 GitHub contexts';
  }
  return text + (github.current === false ? ' · different head' : '');
}

export function localEvidence(pr) {
  const run = pr.latest_run;
  if (!run) return 'No local attempt';
  return (run.state || 'Unknown') + (run.current ? ' · this revision' : ' · previous revision');
}

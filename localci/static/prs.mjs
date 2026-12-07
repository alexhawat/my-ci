import {categoryPredicate} from './category-filter.mjs';
import {mergecraftPrSummary} from './mergecraft-ui.mjs';
import {matchesPeriod} from './period.mjs';
export const prColumns = [
  ['repository', 'Repository / PR'], ['title', 'Title'], ['state', 'Author / state'],
  ['branch', 'Branch → base'], ['local', 'my-ci'], ['mergecraft', 'mergeCraft review'],
  ['checks', 'Checks'], ['github', 'GitHub CI'], ['updated', 'Updated'], ['created', 'Opened'],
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
      UNSTABLE: 'Checks need attention', CLEAN: 'Branch rules clear', DRAFT: 'Draft',
      HAS_HOOKS: 'Pre-receive hooks apply'}[github.merge_state];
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
    mergecraft: (() => { const mc = mergecraftPrSummary(pr); return [mc.pill, mc.line].join(' '); })(),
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

export function prRows(prs, {query = '', repo = '', status = '', refreshFailed = false, result = '', days = 0, from = '', through = '',
  sort = 'updated', direction = 'desc'} = {}, date, now = Date.now()) {
  const inPeriod = matchesPeriod({days, from, through}, now);
  const search = query.trim().toLocaleLowerCase();
  const matchRepo = categoryPredicate(repo), matchResult = categoryPredicate(result), matchStatus = categoryPredicate(status);
  return prs
    .filter(pr => matchRepo(pr.repo) && matchResult(localResult(pr)) &&
      matchStatus(prState(pr).toLowerCase(), mergeReadiness(pr,refreshFailed)[0] === 'Ready to merge' ? 'ready to merge' : '') &&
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

// Read-only indicator. GitHub still decides whether a requested merge succeeds.
export function mergeReadiness(pr, refreshFailed = false) {
  if (pr.state !== 'open') return [pr.merged ? 'Merged' : 'Closed', 'This pull request is no longer open.'];
  const gh = pr.github, run = pr.latest_run;
  if (refreshFailed || pr.sync_error || !gh) return ['Status unavailable', 'The latest sync could not confirm this pull request’s status.'];
  if (pr.draft || gh.draft) return ['Draft', 'Mark the pull request ready for review on GitHub before merging.'];
  if (pr.paused || pr.github_actions_pending) return ['PR paused or syncing', 'Check the pause state and GitHub Actions sync before merging.'];
  if (!gh.current) return ['Revision changed', 'The checks are for a different head commit. Wait for the next sync.'];
  if (gh.head_checks === 'unverified') return ['Checks unverified', 'GitHub did not return a check list for the displayed head commit.'];
  if (gh.mergeable === 'CONFLICTING' || gh.merge_state === 'DIRTY') return ['Merge conflicts', 'Resolve the conflicts with the base branch.'];
  if (gh.head_checks === 'failed') return ['Checks need attention', 'A check on the current head failed, was cancelled, or requires action.'];
  if (gh.head_checks === 'pending') return ['Checks running', 'At least one check on this head is queued, running, or awaiting a result.'];
  if (gh.review_decision === 'CHANGES_REQUESTED') return ['Changes requested', 'A GitHub review requests changes on this pull request.'];
  if (gh.review_decision === 'REVIEW_REQUIRED') return ['Review required', 'GitHub is waiting for a required approval.'];
  if (gh.truncated || gh.head_checks === 'incomplete') return ['Partial checks', 'GitHub returned only part of the check list.'];
  if (!pr.watch_only) {
    if (!gh.base_current || !run?.current) return ['Awaiting local CI', 'A local result for the current head and base is needed.'];
    if (run.state !== 'success') return [run.state === 'running' || run.state === 'queued' ? 'Local CI pending' : 'Local CI needs attention',
      'The latest local attempt for this revision has not passed.'];
  }
  if (gh.head_checks !== 'passed') return ['No confirmed pass', 'At least one check must pass on this head before readiness can be confirmed.'];
  if (gh.merge_state === 'BEHIND') return ['Behind base', 'GitHub requires the head branch to be brought up to date.'];
  if (gh.merge_state === 'BLOCKED') return ['Merge blocked', 'GitHub reports that branch rules currently block merging.'];
  if (!pr.merge_methods?.length || gh.mergeable !== 'MERGEABLE' || gh.merge_state !== 'CLEAN' || gh.draft !== false) {
    return ['Merge unconfirmed', 'GitHub has not confirmed a clean, mergeable pull request with an available merge method.'];
  }
  return ['Ready to merge', 'The current head has a passing check and all reported checks passed, skipped, or were neutral. GitHub reports a clean merge.' +
    (pr.watch_only ? ' Watch mode does not require a local attempt.' : ' Local CI passed for this head and base.')];
}

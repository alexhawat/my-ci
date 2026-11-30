// The recent-attempt window and the latest-per-PR window have different limits.
const key = run => JSON.stringify([run.repo, run.pr]);
const active = run => run.state === 'queued' || run.state === 'running';

function latestRuns(state) {
  if (state.latest_runs) return state.latest_runs;
  const seen = new Set();
  return state.runs.filter(run => {
    const id = key(run);
    if (seen.has(id)) return false;
    seen.add(id);
    return true;
  });
}

export function worklistContext(state) {
  const heads = new Map();
  for (const repo of state.repos) {
    for (const pr of repo.prs || []) heads.set(key({repo:repo.name, pr:pr.number}), pr.head);
  }
  return {heads, latest:new Map(latestRuns(state).map(run => [key(run), run.id]))};
}

export function pullRequestForRun(run, context) {
  return {
    repo:run.repo, number:run.pr,
    state:!run.pr_merged && context.heads.has(key(run)) ? 'open' : 'closed',
    paused:run.pr_paused, github_actions_pending:run.pr_github_actions_pending,
  };
}

export function runNotes(run, state, context = worklistContext(state)) {
  const result = [], latest = context.latest.get(key(run)), head = context.heads.get(key(run));
  if (latest && latest !== run.id) result.push('Earlier attempt');
  if (head && run.head && head !== run.head) result.push('Previous head');
  if (run.pr_paused) result.push('PR paused');
  if (run.pr_merged) result.push('PR merged');
  if (run.publish_error) result.push('Reporting needs attention');
  return result;
}

export function activitySource(state, scope, latestOnly) {
  if (scope === 'all') return latestOnly ? latestRuns(state) : state.runs;
  const latest = latestRuns(state);
  if (scope === 'active') return latest.filter(active);
  const {heads} = worklistContext(state);
  return latest.filter(run => {
    const head = heads.get(key(run));
    return !run.pr_paused && !run.pr_merged && (!head || head === run.head) &&
      (['error','failure','blocked'].includes(run.state) || Boolean(run.publish_error));
  });
}

const stateNames = {failure:'Failed', success:'Passed', queued:'Queued', running:'Running',
  blocked:'Blocked', error:'Error', skipped:'Skipped', cancelled:'Cancelled'};
export const stateLabel = value => stateNames[value] || value || 'Unknown';

export function emptyActivity(state, filtered) {
  if (filtered) return ['No matching runs', 'Clear the filters or choose All to see more activity.', 'clear'];
  if (!state.queue) return ['Loading activity', 'Waiting for dashboard state.', null];
  if (!state.repos.length && !state.login) return ['Waiting for GitHub login', 'Connect the worker to GitHub to discover repositories.', 'preferences'];
  if (!state.repos.length) return ['No repositories discovered', 'Check GitHub for repositories accessible to the worker.', 'sync'];
  if (!state.repos.some(repo => repo.enabled)) {
    if (state.repos.some(repo => repo.config?.watch_only)) return ['Watching pull requests', 'Watched repositories report GitHub checks. Their pull requests are available now.', 'prs'];
    return ['No repositories enabled', 'Choose a repository and configure its first local workflow.', 'repositories'];
  }
  return ['Waiting for a first run', 'Eligible pull requests will appear here when their local runs are queued.', 'prs'];
}

const active = run => ['queued', 'running'].includes(run.state);
const key = run => `${run.repo}#${run.pr}`;
export function availableForRerun(runs, repos) {
  const enabled = new Set(repos.filter(repo => repo.enabled).map(repo => repo.name));
  const busy = new Set(runs.filter(active).map(key));
  return new Set(runs.filter(run => enabled.has(run.repo) && !run.pr_paused && !active(run) && !busy.has(key(run)) && !run.retry_limit_reached).map(run => run.id));
}
export function stoppableRuns(runs, selected) {
  return runs.filter(run => selected.has(run.id) && active(run) && !run.cancel);
}
export function selectedPRs(runs, selected) {
  const unique = new Map();
  for (const run of runs) if (selected.has(run.id) && !unique.has(key(run))) unique.set(key(run), run);
  return [...unique.values()];
}
export async function retrySelected(runs, selected, retry) {
  const results = [];
  for (const run of selectedPRs(runs, selected)) {
    if (run.pr_paused) {
      results.push({run, state: 'paused'});
      continue;
    }
    try {
      const result = await retry(run.id);
      results.push({run, id: result.id, state: result.id ? 'queued' : 'active'});
    } catch (error) {
      results.push({run, state: 'error', message: error.message});
    }
  }
  return results;
}

// The workflows a repository-settings save sends. Until the dialog's workflow list
// has loaded, the saved selection is kept: an empty list would be refused for a
// repository without review, or would silently clear a reviewed repository's CI.
// A saved workflow that could not be loaded this time (shown disabled with its
// error) stays selected rather than being dropped.
export function workflowsToSave({saved = [], choices = [], checked = [], loaded = false}) {
  if (!loaded) return [...saved];
  const unavailable = new Set(choices.filter(w => w.error).map(w => w.path));
  return [...checked, ...saved.filter(path => unavailable.has(path) && !checked.includes(path))];
}

export function historyRunActions(runs, repos, pendingPRs) {
  const ready = availableForRerun(runs, repos);
  return new Map(runs.map(run => {
    const pending = pendingPRs.has(key(run));
    if (active(run)) {
      const stopping = Boolean(run.cancel);
      const label = stopping ? 'Stopping…' : 'Stop run';
      return [run.id, {
        kind: 'cancel', label, disabled: stopping || pending, title: 'Stop this run',
        ariaLabel: `${label} ${run.repo} #${run.pr} attempt ${run.attempt || 1}`,
      }];
    }
    const canStart = ready.has(run.id);
    const title = run.pr_paused ? 'Resume this PR before starting another run' : canStart ? 'Start a new attempt for the latest PR revision' :
      run.retry_limit_reached ? 'Retry limit reached for this revision' :
      'Requires an enabled repository with no active run for this PR';
    return [run.id, {
      kind: 'retry', label: 'Start run', disabled: pending || !canStart, title,
      ariaLabel: `Start run ${run.repo} #${run.pr} attempt ${run.attempt || 1}`,
    }];
  }));
}

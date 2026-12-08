export const modeLabels = {off:'Off', watch:'Watch', backup:'Backup CI', run:'Run local checks'};

export function effectiveMode(repo) {
  if (repo.enabled) return repo.config?.backup_workflow ? 'backup' : 'run';
  return repo.config?.watch_only ? 'watch' : 'off';
}

export function runsLocally(mode) {
  return mode === 'run' || mode === 'backup';
}

export function modeFlags(mode) {
  return {enabled:runsLocally(mode), watch_only:mode === 'watch'};
}

export function automationState(mode, enabled) {
  if (!enabled) return 'Off';
  return mode === 'off' ? 'Dormant' : 'Active';
}

export function modeDescription(mode, previous, primary) {
  const text = {
    off:'PR monitoring and local checks are off.',
    watch:'PRs and GitHub checks sync. Local checks are off.',
    backup:`PRs and GitHub checks sync. Local CI waits for ${primary || 'the hosted workflow'} to start.`,
    run:'PRs sync and eligible open pull requests run checks on this worker.',
  };
  const effect = runsLocally(previous) && !runsLocally(mode)
    ? ' Saving requests cancellation of queued and running local attempts.'
    : ' New attempts use the saved settings.';
  return text[mode] + effect;
}

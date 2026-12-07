export const modeLabels = {off:'Off', watch:'Watch', run:'Run local checks'};

export function effectiveMode(repo) {
  if (repo.enabled) return 'run';
  return repo.config?.watch_only ? 'watch' : 'off';
}

export function modeFlags(mode) {
  return {enabled:mode === 'run', watch_only:mode === 'watch'};
}

export function automationState(mode, enabled) {
  if (!enabled) return 'Off';
  return mode === 'off' ? 'Dormant' : 'Active';
}

export function modeDescription(mode, previous, primary) {
  const text = {
    off:'PR monitoring and local checks are off.',
    watch:'PRs and GitHub checks sync. Local checks are off.',
    run:primary ? `Eligible PRs use this worker as backup for ${primary}.` : 'PRs sync and eligible open pull requests run checks on this worker.',
  };
  const effect = previous === 'run' && mode !== 'run'
    ? ' Saving requests cancellation of queued and running local attempts.'
    : ' New attempts use the saved settings.';
  return text[mode] + effect;
}

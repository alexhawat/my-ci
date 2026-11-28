const servicePaths = new Map([
  ['all', '/logs?source=all'],
  ['dashboard', '/logs?source=dashboard'],
  ['worker', '/logs?source=worker'],
  ['update', '/logs?source=update'],
]);

export function logPaths(source, runId) {
  if (source === 'run') {
    if (!/^[0-9a-f]{32}$/.test(runId)) return null;
    const runPath = '/runs/' + encodeURIComponent(runId);
    return {preview: runPath + '/log', download: '/api' + runPath + '/download-log'};
  }
  const preview = servicePaths.get(source);
  return preview ? {preview, download: '/api' + preview + '&download=true'} : null;
}

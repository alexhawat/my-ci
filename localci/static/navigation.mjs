export const destinations = {overview:'Build activity', repositories:'Repositories', prs:'Pull requests', lanes:'Lanes',
  mergecraft:'mergeCraft', runs:'Run history', analytics:'Usage & analytics', logs:'Logs', execution:'Execution settings',
  preferences:'Settings'};

// A repository is the GitHub owner/name shape; a path, a space or a second slash is not one.
const REPOSITORY = /^[A-Za-z0-9][A-Za-z0-9-]{0,38}\/[A-Za-z0-9._-]{1,100}$/;

function repository(value) {
  if (!value || !REPOSITORY.test(value)) return null;
  const name = value.slice(value.indexOf('/') + 1);
  return name === '.' || name === '..' ? null : value;
}

export function routeFrom(search) {
  const params = new URLSearchParams(search), requested = params.get('view');
  return {view:Object.hasOwn(destinations, requested) ? requested : 'overview', run:params.get('run') || null,
    repo:repository(params.get('repo'))};
}

export function routeHref(view, run, repo) {
  const query = new URLSearchParams({view});
  if (run) query.set('run', run);
  if (repo) query.set('repo', repo);
  return '?' + query;
}

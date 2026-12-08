export const destinations = {overview:'Build activity', repositories:'Repositories', prs:'Pull requests', lanes:'Lanes',
  runs:'Run history', analytics:'Usage & analytics', logs:'Logs', execution:'Execution settings', preferences:'Settings'};

export function routeFrom(search) {
  const params = new URLSearchParams(search), requested = params.get('view');
  return {view:Object.hasOwn(destinations, requested) ? requested : 'overview', run:params.get('run') || null};
}

export function routeHref(view, run) {
  const query = new URLSearchParams({view});
  if (run) query.set('run', run);
  return '?' + query;
}

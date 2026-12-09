import assert from 'node:assert/strict';
import test from 'node:test';
import {destinations, routeFrom, routeHref} from '../localci/static/navigation.mjs';

test('mergeCraft is a destination after Lanes and the other destinations are unchanged', () => {
  assert.equal(destinations.mergecraft, 'mergeCraft');
  assert.equal(destinations.lanes, 'Lanes');
  assert.equal(destinations.overview, 'Build activity');
  assert.equal(destinations.prs, 'Pull requests');
  assert.equal(destinations.runs, 'Run history');
  assert.equal(destinations.logs, 'Logs');
  assert.deepEqual(Object.keys(destinations), [
    'overview', 'repositories', 'prs', 'lanes', 'mergecraft', 'runs', 'analytics', 'logs',
    'execution', 'preferences',
  ]);
});

test('routeFrom returns a repository only for owner/name', () => {
  assert.deepEqual(routeFrom('?view=mergecraft&repo=example/atlas'),
    {view: 'mergecraft', run: null, repo: 'example/atlas'});
  assert.deepEqual(routeFrom('?view=mergecraft'), {view: 'mergecraft', run: null, repo: null});
  assert.deepEqual(routeFrom('?view=mergecraft&repo=Example-Org/repo.name'),
    {view: 'mergecraft', run: null, repo: 'Example-Org/repo.name'});
  assert.deepEqual(routeFrom('?view=mergecraft&repo=owner/repo_name'),
    {view: 'mergecraft', run: null, repo: 'owner/repo_name'});
  // A path, a space, a second slash and a traversal segment are not a repository.
  for (const repo of ['example/atlas/x', 'example /atlas', 'example', 'example/', '/atlas',
    '../x', 'owner/..', 'owner/.', 'owner/re po', 'owner/repo?x', 'owner/repo#x']) {
    assert.equal(routeFrom('?view=mergecraft&repo=' + encodeURIComponent(repo)).repo, null, repo);
  }
  assert.deepEqual(routeFrom('?view=mergecraft&repo=example%2Fatlas'),
    {view: 'mergecraft', run: null, repo: 'example/atlas'});
  // The repository is returned for every view, not only mergeCraft.
  assert.deepEqual(routeFrom('?view=lanes&repo=example/atlas'),
    {view: 'lanes', run: null, repo: 'example/atlas'});
});

test('routeHref round-trips the repository and keeps the run', () => {
  assert.equal(routeHref('mergecraft', null, 'example/atlas'), '?view=mergecraft&repo=example%2Fatlas');
  assert.deepEqual(routeFrom(routeHref('mergecraft', null, 'example/atlas')),
    {view: 'mergecraft', run: null, repo: 'example/atlas'});
  assert.deepEqual(routeFrom(routeHref('mergecraft', 'abc', 'example/atlas')),
    {view: 'mergecraft', run: 'abc', repo: 'example/atlas'});
  assert.equal(routeHref('lanes'), '?view=lanes');
  assert.equal(routeHref('prs', 'a b'), '?view=prs&run=a+b');
  assert.deepEqual(routeFrom(routeHref('overview')), {view: 'overview', run: null, repo: null});
});

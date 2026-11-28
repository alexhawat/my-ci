import assert from 'node:assert/strict';
import test from 'node:test';
import {logPaths} from '../localci/static/log-paths.mjs';

test('each service selection resolves to a fixed preview and attachment URL', () => {
  for (const source of ['all', 'dashboard', 'worker', 'update']) {
    assert.deepEqual(logPaths(source), {
      preview: '/logs?source=' + source,
      download: '/api/logs?source=' + source + '&download=true',
    });
  }
  assert.equal(logPaths('unknown'), null);
  assert.equal(logPaths('constructor'), null);
});

test('workflow URLs require a valid run ID', () => {
  const runId = 'a'.repeat(32);
  assert.deepEqual(logPaths('run', runId), {
    preview: '/runs/' + runId + '/log',
    download: '/api/runs/' + runId + '/download-log',
  });
  assert.equal(logPaths('run', ''), null);
  assert.equal(logPaths('run', runId + '?source=all'), null);
});

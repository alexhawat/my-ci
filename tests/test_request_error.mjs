import assert from 'node:assert/strict';
import test from 'node:test';

import {requestErrorMessage} from '../localci/static/request-error.mjs';

test('a refusal shows the sentence the server sent, in either body shape', () => {
  assert.equal(requestErrorMessage({detail: 'Unknown repository', code: 'unknown-repo'}, 404), 'Unknown repository');
  const message = 'timeoutSeconds: Input should be less than or equal to 3000';
  assert.equal(requestErrorMessage({error: {code: 'invalid', message}}, 422), message);
});

test('a structured detail is kept as JSON', () => {
  assert.equal(requestErrorMessage({detail: [{loc: ['x']}]}, 422), '[{"loc":["x"]}]');
});

test('a body without a sentence falls back to the status, without quotes', () => {
  for (const body of [{}, null, {detail: ''}, {error: {}}, {error: 'x'}]) {
    assert.equal(requestErrorMessage(body, 422), 'Request failed (422)');
  }
});

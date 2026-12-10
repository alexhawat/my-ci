import assert from 'node:assert/strict';
import test from 'node:test';
import {isV1Expressible, placeSlot, toChains} from '../localci/static/pipeline.mjs';

test('promote a backup, move a model to a new reviewer, and compact its former chain', () => {
  const original = [['one','two','three'], ['four']];
  const promoted = placeSlot(original, {row:0,column:2}, 0, 0, 'three edited');
  assert.deepEqual(promoted, [['three edited','one','two'],['four']]);
  const moved = placeSlot(promoted, {row:0,column:2}, 2, 0, 'two');
  assert.deepEqual(moved, [['three edited','one'],['four'],['two']]);
  assert.deepEqual(placeSlot(moved, {row:1,column:0}, 0, 1, 'four'), [['three edited','four','one'],['two']]);
  assert.deepEqual(original, [['one','two','three'], ['four']]);
});

const reviewer = (name, after, overrides = {}) => ({
  name, label: 'Primary', after, lens: null, required: true, timeoutSeconds: null,
  chain: [{label: 'Primary', model: 'openai/gpt-5', credential: 'OPENAI_API_KEY'}], ...overrides,
});

test('a shape 1 pipeline is always expressible and returns its chains', () => {
  const pipeline = [['a'], ['b']];
  assert.equal(isV1Expressible(pipeline), true);
  assert.deepEqual(toChains(pipeline), pipeline);
});

test('a sequential, lens-less, required shape 2 pipeline is expressible', () => {
  const pipeline = [reviewer('reviewer', null), reviewer('reviewer-2', 'reviewer')];
  assert.equal(isV1Expressible(pipeline), true);
  assert.deepEqual(toChains(pipeline), [pipeline[0].chain, pipeline[1].chain]);
});

test('parallel, lensed, optional or timed reviewers are not expressible as shape 1', () => {
  assert.equal(isV1Expressible([reviewer('reviewer', null), reviewer('other', null)]), false);
  assert.equal(isV1Expressible([reviewer('reviewer', null, {lens: 'security'})]), false);
  assert.equal(isV1Expressible([reviewer('reviewer', null, {required: false})]), false);
  assert.equal(isV1Expressible([reviewer('reviewer', null, {timeoutSeconds: 300})]), false);
  assert.equal(isV1Expressible([reviewer('custom', null)]), false);
  assert.equal(isV1Expressible([reviewer('reviewer-2', 'reviewer')]), false);
});

test('a reviewer label that differs from its first slot label is not expressible', () => {
  // The dialog sends shape 1 chains, where the reviewer label is chain[0].label;
  // a separate reviewer label would be silently rewritten on save.
  assert.equal(isV1Expressible([reviewer('reviewer', null, {label: 'Renamed reviewer'})]), false);
});

test('the chain editor omits the pipeline when it cannot express it', async () => {
  const {pipelineEditor} = await import('../localci/static/pipeline.mjs');
  const fields = new Map();
  const get = id => fields.get(id) || (fields.set(id, {
    innerHTML: '', value: '', disabled: false, hidden: false, addEventListener() {}, close() {},
  }), fields.get(id));
  const editor = pipelineEditor({get, escape: value => value});
  editor.reset([reviewer('reviewer', null), reviewer('other', null)], [], false);
  assert.deepEqual(editor.payload(), {});
  editor.reset([['a']], [], true);
  assert.deepEqual(editor.payload(), {review_pipeline: [['a']], review_key_updates: {}});
});

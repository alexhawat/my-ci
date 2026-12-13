import assert from 'node:assert/strict';
import test from 'node:test';
import {motionAllowed, reconcileListMotion, snapshotRows} from '../localci/static/motion.mjs';

test('snapshotRows records motion keys and states', () => {
  const root = {
    querySelectorAll() {
      return [
        {dataset: {motionKey: 'aaa', motionState: 'queued'}},
        {dataset: {motionKey: 'bbb', motionState: 'running'}},
      ];
    },
  };
  const snap = snapshotRows(root);
  assert.equal(snap.get('aaa'), 'queued');
  assert.equal(snap.get('bbb'), 'running');
});

test('reconcileListMotion marks a changed state on an existing row', () => {
  const original = globalThis.matchMedia;
  globalThis.matchMedia = () => ({matches: false});
  const row = {
    dataset: {motionKey: 'changed', motionState: 'success'},
    classList: {add() {}, remove() {}},
    querySelector: () => ({dataset: {}, animate: () => ({})}),
    addEventListener: () => {},
    animate: () => ({}),
  };
  reconcileListMotion({querySelectorAll: () => [row]}, new Map([['changed', 'running']]));
  assert.equal(row.dataset.motionStateChanged, '1');
  globalThis.matchMedia = original;
});

test('reconcileListMotion is a no-op when reduced motion is preferred', () => {
  const original = globalThis.matchMedia;
  globalThis.matchMedia = () => ({matches: true});
  const row = {
    dataset: {motionKey: 'x', motionState: 'success'},
    classList: {add() { throw new Error('should not animate'); }},
    querySelector: () => null,
    addEventListener: () => {},
    animate: () => { throw new Error('should not animate'); },
  };
  reconcileListMotion({querySelectorAll: () => [row]}, new Map([['x', 'running']]));
  assert.equal(row.dataset.motionStateChanged, undefined);
  assert.equal(motionAllowed(), false);
  globalThis.matchMedia = original;
});
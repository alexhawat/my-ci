// my-ci's recorded answers, sent through the real shell and read by the real page.
// `fixtures/editor-contract/page/hosted-model.mjs` is mergeCraft's own reply checks at the
// pinned revision, so a reply the page would refuse fails here and not on the dashboard.

import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

import {createShell} from '../localci/static/editor-shell.mjs';
import {checkReply} from './fixtures/editor-contract/page/hosted-model.mjs';

const read = path => readFileSync(new URL(path, import.meta.url), 'utf8');
const recorded = name => JSON.parse(read(`./fixtures/editor-contract/my-ci/${name}.json`));
const computed = name => JSON.parse(read(`./fixtures/editor-contract/mergecraft/compute/${name}.answer.json`));
const REPO = 'o/r';

/** The payload the page receives for one message, when my-ci's API answers `answer`. */
async function payloadFor(type, payload, answer) {
  const messages = [];
  const frame = {postMessage: message => messages.push(message)};
  const shell = createShell({
    repo: REPO,
    origin: 'null',
    api: async () => answer,
    ui: {frameWindow: () => frame, theme: () => 'light', readOnly: () => false, confirm: async () => true},
  });
  await shell.handle({source: frame, origin: 'null', data: {friend: 1, id: 1, type, payload}});
  assert.equal(messages.length, 1);
  assert.equal(messages[0].ok, true, JSON.stringify(messages[0].error));
  return messages[0].payload;
}

const draft = () => {
  const {baseText, settings, pipeline} = recorded('repo');
  return {baseText, settings, pipeline};
};

test('the page copy is the one the review image is built from', () => {
  const pinned = /^revision=([0-9a-f]{40})$/m.exec(read('../scripts/build_review.sh'))[1];
  assert.equal(JSON.parse(read('./fixtures/editor-contract/page/source.json')).revision, pinned);
});

test('the page accepts the ready reply', async () => {
  checkReply('ready', await payloadFor('ready', {contract: 2}, null));
});

test('the page accepts the recorded load answer', async () => {
  const answer = recorded('repo');
  const payload = checkReply('load', await payloadFor('load', {}, answer));
  const {repo, ...expected} = answer;
  assert.equal(repo, REPO);
  assert.deepEqual(payload, expected);
});

test('the page accepts the load answer of a repository with no base config', async () => {
  const answer = recorded('repo');
  answer.baseText = null;
  answer.base.present = false;
  checkReply('load', await payloadFor('load', {}, answer));
});

test('the page accepts the recorded effective, preview and try answers', async () => {
  checkReply('effective', await payloadFor('effective', draft(), recorded('effective')));
  checkReply('preview', await payloadFor('preview', {...draft(), pull: 7}, recorded('preview')));
  checkReply('try', await payloadFor('try', {pull: 7}, recorded('try')));
});

test('the page accepts the recorded compute answers', async () => {
  for (const [type, name] of [
    ['check', 'check-valid'], ['view', 'view-base-only'], ['view', 'view-shape-two'],
    ['plan', 'plan-two-levels'], ['catalog', 'catalog-null'], ['catalog', 'catalog-init'],
  ]) {
    const recording = computed(name);
    const payload = await payloadFor('compute', {name: type, body: {}}, recording.body ?? recording);
    checkReply(type, payload);
  }
});

test('one hosted session follows M2 actionlint edits, reset, undo and redo', async () => {
  const {analyzer} = JSON.parse(read('./fixtures/editor-contract/mergecraft/dirty.json'));
  const replies = [];
  const frame = {postMessage: message => replies.push(message)};
  const changes = [];
  const shell = createShell({repo: REPO, api: assert.fail,
    ui: {frameWindow: () => frame, dirtyChanged: flag => changes.push(flag)}});
  const states = [];
  for (const data of analyzer) {
    await shell.handle({source: frame, origin: 'null', data});
    const reply = replies.shift();
    assert.equal(reply.id, data.id);
    assert.equal(reply.ok, true);
    if (data.type === 'ready') checkReply('ready', reply.payload);
    else assert.deepEqual(reply.payload, data.payload);
    states.push(shell.dirty);
  }
  assert.deepEqual(states, [false, true, false, true, false]);
  assert.deepEqual(changes, [true, false, true, false]);
});

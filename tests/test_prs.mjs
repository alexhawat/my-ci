import assert from 'node:assert/strict';
import test from 'node:test';
import {prRows} from '../localci/static/prs.mjs';

const date = seconds => seconds ? new Date(seconds * 1000).toISOString().slice(0, 10) : '—';
const base = {repo: 'owner/project', number: 9, title: 'Build update', state: 'open',
  author: 'octocat', branch: 'feature', base_branch: 'staging', head: '12345678',
  created: '2026-11-26T00:00:00Z', updated: '2026-11-27T12:00:00Z',
  ci_eligibility: 'Automatic CI',
  latest_run: {current: true, state: 'success', checks_summary: 'Unit tests passed'},
  github: {current: true, state: 'running', summary: '1 check pending',
    checks: [{name: 'Browser compatibility', state: 'running'}], review_decision: 'REVIEW_REQUIRED'}};

test('PR search includes every data column and check detail', () => {
  for (const query of ['project #9', 'build UPDATE', 'octocat', 'staging', '12345678',
    'Automatic CI', 'Unit tests passed', '  Browser compatibility  ', 'Review required',
    '2026-11-26', '2026-11-27']) {
    assert.deepEqual(prRows([base], {query}, date), [base], query);
  }
  assert.deepEqual(prRows([base], {query: 'unrelated'}, date), []);
});

test('PR filters compose across repository, status, result and opening period', () => {
  const match = {...base, draft: true, latest_run: {...base.latest_run, current: false}};
  const prs = [base, match, {...match, repo: 'owner/other'}, {...match, created: '2026-11-10T00:00:00Z'},
    {...match, created: null}, {...match, state: 'closed', merged: true}];
  const filters = {repo: base.repo, status: 'draft', result: 'outdated', days: 7, query: 'build'};
  assert.deepEqual(prRows(prs, filters, date, Date.parse('2026-11-28')), [match]);
  assert.deepEqual(prRows(prs, {status: 'merged'}, date), [prs.at(-1)]);
});

test('PR rows sort by default update time and sort numbers naturally in both directions', () => {
  const newer = {...base, number: 11, updated: '2026-11-28T12:00:00Z'};
  const missing = {...base, number: 2, updated: null};
  const prs = [missing, base, newer];
  assert.deepEqual(prRows(prs, {}, date), [newer, base, missing]);
  assert.deepEqual(prRows(prs, {sort: 'updated', direction: 'asc'}, date), [base, newer, missing]);
  assert.deepEqual(prRows(prs, {sort: 'repository', direction: 'asc'}, date), [missing, base, newer]);
  assert.deepEqual(prRows(prs, {sort: 'repository', direction: 'desc'}, date), [newer, base, missing]);
});

test('custom opening dates filter by PR creation, including the last local minute', () => {
  const matches = {...base, created: new Date(2026, 10, 26, 23, 59).toISOString()};
  const older = {...base, created: new Date(2026, 10, 25, 23, 59).toISOString()};
  const newer = {...base, created: new Date(2026, 10, 27).toISOString()};
  assert.deepEqual(prRows([older, matches, newer], {from: '2026-11-26'}, date), [matches]);
  assert.deepEqual(prRows([older, matches, newer], {from: '2026-11-26', through: '2026-11-27'}, date), [matches, newer]);
});

test('external evidence preserves missing, truncated, none and earlier revision', async () => {
  const {externalEvidence, localEvidence} = await import('../localci/static/prs.mjs');
  assert.equal(externalEvidence(null), 'External GitHub checks unavailable');
  const none = {state:'none', current:true, checks:[], summary:''};
  assert.equal(externalEvidence(none), 'No external GitHub checks reported');
  assert.match(externalEvidence({...none,truncated:true}), /none.*first 100/i);
  const passed = {...none, state:'success', checks:[{state:'success'}], summary:'1 passed'};
  assert.match(externalEvidence(passed), /1 passed/);
  assert.match(externalEvidence({...passed,current:false}), /different head/i);
  assert.match(externalEvidence({...passed,state:'unknown',summary:''}), /unknown/i);
  assert.equal(localEvidence({}), 'No local attempt');
  assert.match(localEvidence({latest_run:{state:'failure',current:false}}), /previous revision/i);
});

test('ready requires confirmed head checks, mergeability and the applicable local revision',async()=>{
  const {mergeReadiness}=await import('../localci/static/prs.mjs');
  const github={head_checks:'passed',current:true,base_current:true,mergeable:'MERGEABLE',merge_state:'CLEAN',draft:false};
  const pr={...base,state:'open',draft:false,github,watch_only:true,latest_run:null,merge_methods:['squash']};
  const label=p=>mergeReadiness(p)[0];
  assert.equal(label(pr),'Ready to merge');
  for (const change of [{head_checks:'pending'},{head_checks:'failed'},{head_checks:'no_pass'},{head_checks:'incomplete'},
    {current:false},{truncated:true},{mergeable:'UNKNOWN'},{merge_state:'BLOCKED'},{merge_state:'BEHIND'},
    {review_decision:'CHANGES_REQUESTED'},{review_decision:'REVIEW_REQUIRED'},{draft:true}]) {
    assert.notEqual(label({...pr,github:{...github,...change}}),'Ready to merge',JSON.stringify(change));
  }
  for(const change of [{state:'closed'},{draft:true},{paused:true},{sync_error:'Offline'},{merge_methods:[]},{watch_only:false}])
    assert.notEqual(label({...pr,...change}),'Ready to merge');
  assert.notEqual(mergeReadiness(pr,true)[0],'Ready to merge');
  const local={...pr,watch_only:false,latest_run:{current:true,state:'success'}};
  assert.equal(label(local),'Ready to merge');
  assert.notEqual(label({...local,github:{...github,base_current:false}}),'Ready to merge');
  assert.notEqual(label({...local,latest_run:{current:false,state:'success'}}),'Ready to merge');
});

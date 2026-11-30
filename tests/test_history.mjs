import assert from 'node:assert/strict';
import test from 'node:test';
import {historyColumns,historyRows,historyValues} from '../localci/static/history.mjs';
const format={date:n=>n?new Date(n*1000).toLocaleString('en-GB'):'—',elapsed:n=>n==null?'—':`${Math.floor(n/60)}m ${Math.floor(n%60)}s`,fixed:n=>n.toFixed(1),memory:n=>n?`${n/2**30} GiB`:'—'};
const run=(id,pr,extra={})=>({id,pr,repo:'owner/project',state:'success',title:'Browser check',branch:'fix/browser',actor:'contributor',event:'pull_request',attempt:2,head:'abc1234',created:100,started:110,finished:230,checks_summary:'ci.yml: success',workflow_sources:[{path:'.github/workflows/ci.yml',version:3}],usage:{samples:1,cpu_seconds:7440,peak_memory_bytes:2**30},...extra});
test('search matches PR numbers, titles and every displayed data column',()=>{
  const r=run('run-identifier',124);
  assert.equal(historyRows([r],{query:'124'},format).length,1);
  const values=historyValues(r,format,500).text;
  for(const [column] of historyColumns)assert.equal(historyRows([r],{query:values[column]},format,500).length,1,column);
  assert.equal(historyRows([r],{query:'  BROWSER CHECK  '},format).length,1);
  assert.equal(historyRows([r],{query:'run-identifier'},format).length,1);
});
test('numeric PRs, durations and usage sort numerically; missing values stay last',()=>{
  const runs=[run('a',124,{finished:710}),run('b',9,{finished:230}),run('c',20,{started:null,finished:null,usage:null})];
  assert.deepEqual(historyRows(runs,{sort:'repository',direction:'asc'},format).map(r=>r.pr),[9,20,124]);
  assert.deepEqual(historyRows(runs,{sort:'duration',direction:'asc'},format).map(r=>r.id),['b','a','c']);
  assert.deepEqual(historyRows(runs,{sort:'duration',direction:'desc'},format).map(r=>r.id),['a','b','c']);
  assert.deepEqual(historyRows(runs,{sort:'memory',direction:'desc'},format).map(r=>r.id),['a','b','c']);
});
test('repository, result, created date and text filters combine',()=>{
  const runs=[run('match',124,{created:99999}),run('old',124),run('failed',124,{created:99999,state:'failure'}),run('other',124,{created:99999,repo:'other/repo'})];
  assert.deepEqual(historyRows(runs,{query:'124',repo:'owner/project',result:'success',days:1},format,100000).map(r=>r.id),['match']);
});
test('the Overview can search the displayed merge badge without changing Run history search',()=>{
  const runs=[run('a',124,{pr_merged:true}),run('b',9,{pr_merged:false})];
  assert.deepEqual(historyRows(runs,{query:'merged',includeMerge:true},format).map(r=>r.id),['a']);
  assert.deepEqual(historyRows(runs,{query:'merged'},format),[]);
});

test('run date filtering uses the local calendar and includes both selected days', () => {
  const start = new Date(2026, 2, 29).getTime() / 1000;
  const next = new Date(2026, 2, 30).getTime() / 1000;
  const afterRange = new Date(2026, 2, 31).getTime() / 1000;
  const runs = [
    run('before',1,{created:start-1}), run('start',2,{created:start}),
    run('end',3,{created:next-1}), run('next',4,{created:next}),
    run('after',5,{created:afterRange}),
  ];
  const ids = filters => historyRows(runs,filters,format).map(r=>r.id);
  assert.deepEqual(ids({from:'2026-03-29'}),['end','start']);
  assert.deepEqual(ids({through:'2026-03-29'}),['end','start']);
  assert.deepEqual(ids({from:'2026-03-29',through:'2026-03-30'}),['next','end','start']);
  assert.deepEqual(ids({from:'2026-03-30',through:'2026-03-29'}),[]);
});

test('incomplete terminal timings stay unmeasured while live waits and runs advance',()=>{
  const timed=fields=>historyValues(run('a',1,fields),format,500).sort;
  assert.equal(timed({finished:null}).duration,null);
  assert.equal(timed({started:90,finished:80}).queue,null);
  assert.equal(timed({started:90,finished:80}).duration,null);
  assert.equal(timed({started:null,finished:null}).queue,null);
  assert.equal(timed({state:'queued',started:null,finished:null}).queue,400);
  assert.equal(timed({state:'running',finished:null}).duration,390);
});

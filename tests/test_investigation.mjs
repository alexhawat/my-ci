import assert from 'node:assert/strict';
import test from 'node:test';
import {observedIntervals, runObservation} from '../localci/static/investigator.mjs';

test('recorded checkout, parallel review, and sequential workflows share one axis', () => {
  const step = (name, started, finished) => ({name,state:'success',started,finished});
  const rows = observedIntervals({state:'running',steps:[
    step('Checkout',100,110), step('build',110,125), step('test',125,150),
    step('mergeCraft',110,140), {name:'deploy',state:'running',started:150},
    {name:'queued',state:'queued',started:110}, step('reversed',150,100),
    {...step('held',100,110),never_started:true}, {name:'skipped',state:'skipped',started:100,finished:100},
  ]},160);
  assert.equal(rows[1].offset, rows[3].offset);
  assert.equal(rows[2].offset, (125 - 100)/60);
  assert.ok(rows[2].offset < rows[3].offset + rows[3].width);
  assert.equal(rows[4].end,160);
  assert.equal(rows[4].live,true);
  assert.ok(rows.slice(5).every(r => r.offset === undefined && r.end === null));
  assert.equal(observedIntervals({state:'failure',steps:[{state:'running',started:100}]},160)[0].start,null);
});

test('evidence identifies the check, source, provenance, and first usable diagnostic', () => {
  const run = {state:'failure',started:10,steps:[{name:'test.yml',state:'failure'}, {name:'mergeCraft',state:'success'}]};
  const ci = {state:'failure', jobs:[{name:'billing',state:'failure',checks:[{name:'Assertions',state:'failure',diagnostics:['Expected 5','Received 4']}]}]};
  const failure = runObservation(run,{ci,review:{state:'success'}});
  assert.deepEqual([failure.source, failure.title, failure.excerpt],['Local CI','Assertions','Expected 5\nReceived 4']);
  const review = {state:'failure',diagnostics:['Report incomplete'],findings_source:'evidence'};
  const reviewOnly = {state:'failure',started:10,steps:[{name:'mergeCraft',state:'failure'}]};
  const localReview = runObservation(reviewOnly,{review});
  assert.equal(localReview.source,'mergeCraft review');
  assert.match(localReview.qualification,/Recovered/);
  assert.equal(localReview.excerpt,'Report incomplete');
  assert.equal(runObservation({...reviewOnly,steps:[]},{ci:{state:'success'},review:{...review,source:'workflow'}}).source,'Workflow review');
  assert.equal(runObservation({state:'blocked',message:'Awaiting operator approval'}).source,'Operator approval');
  assert.equal(runObservation({state:'error',message:'Worker setup failed'}).excerpt,'Worker setup failed');
  assert.match(runObservation({state:'queued'}).title,/Waiting/);
  assert.match(runObservation({state:'success'},{review:{state:'success',findings_source:'unavailable'}}).excerpt,/unavailable/);
  assert.equal(runObservation({state:'cancelled',message:'Stopped by operator'}).excerpt,'Stopped by operator');
});

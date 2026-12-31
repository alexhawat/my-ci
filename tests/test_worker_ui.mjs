import test from 'node:test';
import assert from 'node:assert/strict';
import {allocation, usageDays, samplePeak} from '../localci/static/worker-ui.mjs';

test('host reserve, equality, overflowing budgets and small host floors',()=>{
  const settings={max_parallel_runs:2,cpus_per_run:5,memory_gb_per_run:10};
  const {cpu,ram}=allocation({cpus:12,memory_gb:24},settings);
  assert.deepEqual(cpu,{total:12,available:10,requested:10,reserved:2,remaining:0});
  assert.equal(ram.remaining,0);
  assert.equal(allocation({cpus:11,memory_gb:23},settings).cpu.remaining,-1);
  assert.equal(allocation({cpus:11,memory_gb:23},settings).ram.remaining,-1);
  assert.equal(allocation({cpus:1,memory_gb:2},settings).ram.available,2);
  assert.equal(allocation({cpus:1,memory_gb:2},settings).cpu.reserved,0);
  assert.equal(allocation({},settings),null);
  const shared=allocation({cpus:32,memory_gb:125,cpu_overcommit:2,job_memory_gb:4},{max_parallel_runs:10,cpus_per_run:6,memory_gb_per_run:8});
  assert.deepEqual([shared.cpu.available,shared.cpu.remaining,shared.cpu.reserved],[60,0,0]);
  assert.deepEqual([shared.ram.requested,shared.ram.remaining],[120,1]);
});
test('UTC buckets include partial endpoints and distinguish unmeasured runs from silent days',()=>{
  const result=usageDays([{day:'2026-05-03',runs:3,measured_runs:0,minutes:3}],2,Date.parse('2026-05-03T02:00:00Z'));
  assert.deepEqual(result.map(d=>[d.day,d.runs,d.measured_runs]),[
    ['2026-05-01',0,0],['2026-05-02',0,0],['2026-05-03',3,0],
  ]);
  assert.deepEqual(samplePeak([{cpu_percent:31},{cpu_percent:47}]),{peak:47,scale:100});
  assert.deepEqual(samplePeak([{cpu_percent:145}]),{peak:145,scale:145});
});

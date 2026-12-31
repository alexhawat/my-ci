export function allocation(capacity, settings) {
  if (!Number.isFinite(capacity?.cpus) || !Number.isFinite(capacity?.memory_gb)) return null;
  const budget = (total, reserve, floor, perRun, overcommit=1) => {
    const available=Math.max(floor,(total-reserve)*overcommit);
    const requested=settings.max_parallel_runs*perRun;
    return {total,available,requested,reserved:Math.max(0,total-available),remaining:available-requested};
  };
  return {
    cpu:budget(capacity.cpus,2,1,settings.cpus_per_run,capacity.cpu_overcommit),
    ram:budget(capacity.memory_gb,4,2,settings.memory_gb_per_run+(capacity.job_memory_gb||0)),
  };
}

export function usageDays(rows, days, now=Date.now()) {
  const dayLength=86_400_000, byDay=new Map(rows.map(row=>[row.day,row]));
  const start=Math.floor((now-days*dayLength)/dayLength), end=Math.floor(now/dayLength);
  return Array.from({length:end-start+1},(_,index)=>{
    const day=new Date((start+index)*dayLength).toISOString().slice(0,10);
    return byDay.get(day) || {day,runs:0,measured_runs:0,minutes:0,cpu_minutes:0,peak_memory_bytes:0,success:0,failure:0};
  });
}

export function samplePeak(samples) {
  const peak=Math.max(0,...samples.map(sample=>sample.cpu_percent));
  return {peak,scale:Math.max(100,peak)};
}

// The authoritative record and all its optional evidence belong to one opening of the dialog.
export function runInspector({get, api, paint, refreshDashboard, visiblePanels}) {
  const dialog = get('run-detail');
  let current = null;
  const pendingActions = new Set();

  const active = visit => current === visit && dialog.open;
  const status = text => { get('run-status').textContent = text; };
  function hideActions() {
    for (const name of ['retry', 'cancel', 'copy-log']) {
      get(name).disabled = true;
      get(name).hidden = true;
    }
    get('export-log').hidden = true;
    get('export-log').removeAttribute('href');
  }
  function showActions(visit) {
    if (!visit.confirmed) { hideActions(); return; }
    const run = visit.record;
    const running = ['queued', 'running'].includes(run.state);
    const other = get(running ? 'retry' : 'cancel');
    other.hidden = other.disabled = true;
    const action = get(running ? 'cancel' : 'retry');
    action.hidden = false;
    action.disabled = pendingActions.has(run.id) || (running ? !!run.cancel : !!(run.pr_paused || run.retry_limit_reached));
    action.textContent = running ? (run.cancel ? 'Stopping…' : 'Stop this attempt') :
      run.pr_paused ? 'PR paused' : run.retry_limit_reached ? 'Retry limit reached' : 'Retry latest PR';
    get('copy-log').hidden = get('copy-log').disabled = false;
    get('export-log').hidden = false;
    get('export-log').href = '/api/runs/' + encodeURIComponent(run.id) + '/download-log';
  }
  function panelStatus(name, text, retry = false) {
    const target = get('run-' + name + '-status');
    target.textContent = text;
    if (retry) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'text-button';
      button.dataset.retryPanel = name;
      button.textContent = 'Try again';
      target.append(' ', button);
    }
  }
  async function loadPanel(visit, name, force = false) {
    if (!active(visit) || !visit.confirmed || visit.pending.has(name)) return;
    if (visit.loaded.has(name) && !force) return;
    visit.pending.add(name);
    if (!visit.loaded.has(name)) panelStatus(name, 'Loading…');
    try {
      const result = await api(visit.path + '/' + name);
      if (!active(visit)) return;
      paint[name](result, visit.record);
      visit.loaded.set(name, new Date());
      panelStatus(name, '');
    } catch (error) {
      if (!active(visit)) return;
      const last = visit.loaded.get(name);
      panelStatus(name, 'Unable to refresh ' + name.replaceAll('-', ' ') + '. ' + error.message +
        (last ? ' Showing data from ' + last.toLocaleTimeString() + '.' : ''), true);
    } finally {
      visit.pending.delete(name);
    }
  }
  async function refresh({force = false} = {}) {
    const visit = current;
    if (!visit || !active(visit) || visit.loading) return;
    visit.loading = true;
    try {
      const run = await api(visit.path);
      if (!active(visit)) return;
      if (run.id !== visit.id) throw new Error('The server returned a different attempt.');
      const previous = visit.record;
      visit.record = run;
      visit.confirmed = true;
      visit.checkedAt = new Date();
      paint.record(run);
      showActions(visit);
      status('');
      get('run-reload').hidden = false;
      for (const name of visiblePanels()) {
        const wasActive = previous && ['queued','running'].includes(previous.state);
        const changedSteps = previous && (run.state !== previous.state ||
          JSON.stringify(run.steps) !== JSON.stringify(previous.steps));
        // Reports also feed the headline. Re-read them when their evidence can
        // change or the reader explicitly opens them.
        const liveRefresh = wasActive && (name !== 'reports' || changedSteps || get('run-reports-panel').open);
        void loadPanel(visit, name, force || liveRefresh);
      }
    } catch (error) {
      if (!active(visit)) return;
      visit.confirmed = false;
      hideActions();
      const last = visit.checkedAt ? ' Showing evidence from ' + visit.checkedAt.toLocaleTimeString() + '.' : '';
      status('Attempt unavailable. ' + error.message + last);
      get('run-reload').hidden = false;
    } finally {
      visit.loading = false;
    }
  }
  async function open(id) {
    const visit = {id, path:'/runs/' + encodeURIComponent(id), confirmed:false, pending:new Set(), loaded:new Map()};
    current = visit;
    paint.reset(id);
    hideActions();
    for (const name of ['reports','similar-failures','artifacts','resources','events','log']) panelStatus(name, '');
    get('run-reload').hidden = true;
    status('Loading attempt…');
    if (!dialog.open) dialog.showModal();
    await refresh();
  }
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    current = null;
    hideActions();
  });
  dialog.addEventListener('click', event => {
    const trigger = event.target.closest('[data-retry-panel]');
    if (trigger && current) void loadPanel(current, trigger.dataset.retryPanel, true);
  });
  get('run-reload').addEventListener('click', () => refresh({force:true}));
  for (const name of ['retry', 'cancel']) get(name).addEventListener('click', async () => {
    const visit = current;
    if (!visit || !active(visit) || !visit.confirmed || get(name).disabled || get(name).hidden) return;
    pendingActions.add(visit.id);
    showActions(visit);
    get('log-feedback').textContent = name === 'retry' ? 'Requesting a new attempt…' : 'Requesting stop…';
    try {
      await api(visit.path + '/' + name, {method:'POST'});
      if (active(visit)) {
        get('log-feedback').textContent = name === 'retry' ? 'New attempt requested for the latest PR revision.' : 'Stop requested for this attempt.';
        await refresh({force:true});
      }
      await refreshDashboard();
    } catch (error) {
      if (active(visit)) get('log-feedback').textContent = error.message;
    } finally {
      pendingActions.delete(visit.id);
      if (current?.id === visit.id && active(current)) showActions(current);
    }
  });
  get('copy-log').addEventListener('click', async () => {
    const visit = current;
    if (!visit || !active(visit) || !visit.confirmed) return;
    try {
      const text = await api(visit.path + '/download-log');
      if (!active(visit) || !visit.confirmed) return;
      await navigator.clipboard.writeText(text);
      if (active(visit)) get('log-feedback').textContent = 'Full retained run log copied.';
    } catch (error) {
      if (active(visit)) get('log-feedback').textContent = 'Copy failed. Use Download full run log. ' + error.message;
    }
  });
  return {open, refresh, panel(name, force = false) { if (current) void loadPanel(current, name, force); }};
}

const failures = new Set(['failure','error','blocked']);
export function runObservation(run, reports = {}) {
  const {ci, review} = reports;
  const steps = run.steps || [];
  const qualification = {
    evidence:'Recovered review evidence can overlap and does not establish that review completed.',
    unavailable:'Review findings are unavailable. Coverage is unconfirmed.',
  }[review?.findings_source] || '';
  const step = steps.find(s => failures.has(s.state) && !s.never_started);
  if (!run.started && run.message && /operator approval/i.test(run.message)) {
    return {source:'Operator approval', title:'Approval required for this revision', excerpt:run.message};
  }
  if (run.state === 'cancelled') {
    return {source:'Attempt', title:'Attempt cancelled', excerpt:run.message || 'Execution ended before completion.'};
  }
  if (step?.name === 'Checkout') {
    return {source:'Checkout', title:step.name + ' · ' + step.state, excerpt:step.message || run.message};
  }
  if (step?.name === 'mergeCraft' || (!step && failures.has(review?.state) && !failures.has(ci?.state))) {
    const finding = review?.findings?.[0];
    return {source:review?.source === 'workflow' ? 'Workflow review' : 'mergeCraft review',
      title:review?.result_label || step?.message || 'Review ' + (review?.state || step.state),
      excerpt:review?.diagnostics?.[0] || finding?.message || step?.message || run.message, qualification};
  }
  const job = ci?.jobs?.find(j => failures.has(j.state) || j.checks?.some(c => failures.has(c.state)));
  const check = job?.checks?.find(c => failures.has(c.state));
  if (job || step || (failures.has(ci?.state) && run.started && ci.jobs?.length)) {
    return {source:'Local CI', title:check?.name || job?.name || step?.name || 'CI ' + ci.state,
      excerpt:check?.diagnostics?.join('\n') || ci?.diagnostics?.[0] || step?.message || run.message, job:job?.name};
  }
  if (failures.has(run.state)) return {source:'Attempt', title:run.state === 'blocked' ? 'Attempt blocked' : 'Execution ' + run.state,
    excerpt:run.message || ci?.diagnostics?.[0] || review?.diagnostics?.[0], qualification};
  if (qualification) return {source:'Review evidence', title:review.result_label || review.state, excerpt:qualification};
  if (review?.source === 'workflow') return {source:'Workflow review', title:review.result_label || review.state, excerpt:review.diagnostics?.[0]};
  const title = {running:'Execution in progress', queued:'Waiting for a worker', success:'Attempt passed', skipped:'Execution skipped'}[run.state] || run.state;
  return {source:'Attempt', title, excerpt:run.message};
}

export function observedIntervals(run, now = Date.now()/1000) {
  const rows = (run.steps || []).map(step => {
    const start = Number.isFinite(step.started) && step.started > 0 ? step.started : null;
    const live = start !== null && step.state === 'running' && run.state === 'running' && !step.finished;
    const end = live ? now : step.finished;
    const measured = start !== null && Number.isFinite(end) && end >= start &&
      !step.never_started && !['queued','skipped','not run'].includes(step.state);
    return {step, live:!!live && measured, start:measured ? start : null, end:measured ? end : null};
  });
  const timed = rows.filter(row => row.start !== null);
  const first = Math.min(...timed.map(row => row.start));
  const last = Math.max(...timed.map(row => row.end));
  const span = last - first || 1;
  for (const row of timed) {
    row.offset = (row.start - first) / span;
    row.width = (row.end - row.start) / span;
  }
  return rows;
}

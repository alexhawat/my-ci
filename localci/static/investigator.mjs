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
    hideActions();
    if (!visit.confirmed) return;
    const run = visit.record;
    const running = ['queued', 'running'].includes(run.state);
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
      panelStatus(name, 'Unable to refresh ' + name + '. ' + error.message +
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
      visit.record = run;
      visit.confirmed = true;
      visit.checkedAt = new Date();
      paint.record(run);
      showActions(visit);
      status('');
      get('run-reload').hidden = false;
      for (const name of visiblePanels()) {
        void loadPanel(visit, name, force || ['queued','running'].includes(run.state));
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
    for (const name of ['reports','artifacts','resources','events','log']) panelStatus(name, '');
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
  return {open, refresh, panel(name) { if (current) void loadPanel(current, name); }};
}

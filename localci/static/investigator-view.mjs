import {dataTable, tableCells} from './table-columns.mjs';
import {samplePeak} from './worker-ui.mjs';
import {observedIntervals, runInspector, runObservation} from './investigator.mjs';
import {prLink} from './pr-link.mjs';
import {hasMergecraftVerdict, verdictCardMarkup} from './mergecraft-ui.mjs';
import {replaceHTML} from './render.mjs';
import {seenBefore} from './failure-memory.mjs';

export function investigationView({get, api, host, refreshDashboard, esc, badge, date, elapsed, fixed, memory,
  mergecraft = () => false, mergecraftHref = () => '?view=mergecraft'}) {
  let record, reports, events, observation;
  const htmlByPanel = new WeakMap();
  const show = (id, html) => {
    const panel = get(id);
    if (htmlByPanel.get(panel) === html) return;
    replaceHTML(panel, html);
    htmlByPanel.set(panel, html);
  };
  const field = (label, value) => '<div><dt>' + esc(label) + '</dt><dd>' + value + '</dd></div>';
  const fields = pairs => pairs.map(([label, value]) => field(label, esc(value ?? 'Not recorded'))).join('');
  const lines = values => (values || []).filter(Boolean).join('\n');

  function paintObservation() {
    observation = runObservation(record, reports);
    const excerpt = observation.excerpt || 'No diagnostic excerpt was recorded.';
    get('run-observation').parentElement.dataset.state = record.state;
    const source = [observation.source, observation.job].filter(Boolean).join(' / ');
    show('run-observation', `<div class="observation-label">${esc(source)}</div>
      <h3>${esc(observation.title)}</h3><pre>${esc(excerpt)}</pre>
      ${observation.qualification ? '<p>' + esc(observation.qualification) + '</p>' : ''}`);
    const review = reports.review;
    let timingNote = '';
    if (review?.source === 'workflow') timingNote = 'Review came from a CI workflow. A separate review interval was not recorded.';
    else if (review?.state === 'not run') timingNote = 'The configured review never started.';
    else if (review?.diagnostics?.includes('mergeCraft was not enabled for this run.')) timingNote = 'mergeCraft was disabled for this attempt.';
    else if (record.workflow_sources?.length === 0 && record.steps?.some(s => s.name === 'mergeCraft')) timingNote = 'Review-only attempt. No local CI workflows were selected.';
    get('run-timing-context').textContent = timingNote;
    get('open-run-output').textContent = observation.job ? 'View output for ' + observation.job : 'View run output';
  }

  function paintTiming(run) {
    const rows = observedIntervals(run);
    if (!rows.length) {
      show('run-steps', '<p class="muted">' + (run.state === 'queued' ? 'Queued. No check has started.' :
        'No check intervals were recorded for this attempt.') + '</p>');
      return;
    }
    const list = rows.map(row => {
      const {step, start, end, offset, width, live} = row;
      const duration = start === null ? (step.never_started ? 'Never started' :
        step.state === 'skipped' ? 'Skipped' : 'Duration not recorded') : elapsed(end - start);
      const bar = start === null ? '' : `<rect class="time-bar" x="${offset * 1000}" y="1" width="${width * 1000}" height="6" rx="2"/>`;
      const phase = step.name === 'Checkout' ? 'checkout' : step.name === 'mergeCraft' ? 'review' : 'ci';
      const cells = {
        name:esc(step.name), state:esc(step.state), start:start === null ? 'Unmeasured' : esc(date(start)),
        finish:live ? 'Live' : end === null ? 'Unmeasured' : esc(date(end)), duration:esc(duration) + (live ? ' · live' : ''),
        detail:esc(step.message || '—'), phase:esc(phase),
        timeline:`<svg class="check-timeline" aria-hidden="true" viewBox="0 0 1000 8" preserveAspectRatio="none"><rect class="time-track" width="1000" height="8" rx="2"/>${bar}</svg>`,
      };
      return `<tr data-phase="${phase}" data-state="${esc(step.state)}">${tableCells('steps',cells)}</tr>`;
    }).join('');
    show('run-steps',dataTable('steps','<tbody>' + list + '</tbody>'));
  }

  // The worker records a run that ended in failure or error, and no other.
  const recorded = run => run && ['failure','error'].includes(run.state);

  function paintRecord(run) {
    record = run;
    get('run-title').textContent = run.title || run.repo + ' #' + run.pr;
    const mergecraftLink = get('run-mergecraft-link');
    if (mergecraftLink) {
      const shown = mergecraft() && run.repo;
      mergecraftLink.hidden = !shown;
      mergecraftLink.innerHTML = shown
        ? `<a class="text-button" href="${esc(mergecraftHref(run.repo))}" data-view="mergecraft" data-mergecraft-repo="${esc(run.repo)}">Edit in mergeCraft</a>`
        : '';
    }
    show('run-summary', `<div class="attempt-identity">${badge(run.state)} ${prLink(run.repo,run.pr)}<span>Attempt ${esc(run.attempt || 1)}</span>
      <code title="${esc(run.head)}">${esc(run.head?.slice(0,8) || 'No head recorded')}</code></div>` +
      (run.publish_error ? '<p>GitHub reporting: ' + esc(run.publish_error) + '</p>' : ''));
    const retryBudget = run.retries_remaining == null ? null : run.retries_remaining + ' remaining of ' + run.max_attempts + ' attempts';
    const ended = run.finished || (run.state === 'running' ? Date.now() / 1000 : null);
    const queue = run.started && run.created && run.started >= run.created ? elapsed(run.started - run.created) : 'Unmeasured';
    const total = run.started && ended && ended >= run.started ? elapsed(ended - run.started) : 'Unmeasured';
    const limits = run.execution || {};
    const meta = fields([
      ['Run / attempt',run.id + ' / ' + (run.attempt || 1)], ['Retry budget',retryBudget],
      ['Branch / actor',[run.branch,run.actor].filter(Boolean).join(' / ') || null],
      ['Event / runner',(run.event || 'pull_request') + ' / ' + host() + ' · Docker'],
      ['Created',date(run.created)], ['Started',date(run.started)], ['Finished',date(run.finished)],
      ['Queue / elapsed',queue + ' / ' + total],
      ['CPU / peak memory',(run.usage?.samples ? fixed(run.usage.cpu_seconds/60) + ' core-min' : 'Not measured') + ' / ' + memory(run.usage?.peak_memory_bytes)],
      ['Parallel jobs / resource limit',(run.job_parallelism ?? '—') + ' / ' + (limits.cpus_per_run ?? '—') + ' CPUs · ' + (limits.memory_gb_per_run ?? '—') + ' GiB'],
      ['Review time limit',run.review_timeout ? run.review_timeout / 60 + ' minutes' : null],
      ['GitHub authentication',run.github_auth === 'gh' ? 'Host gh login (CI only)' : 'No token in CI'],
      ['Repository reporting method',run.reporting], ['Head commit',run.head], ['Base commit',run.base],
    ]) + field('Workflow definitions',(run.workflow_sources || []).map(w => esc(w.path) + '<br>' +
      (w.version ? 'Local v' + esc(w.version) : 'GitHub base') + ' · ' + esc(w.source_ref?.slice(0,12) || 'Source unrecorded')).join('<br>') || 'No workflow definitions recorded');
    show('run-metadata',meta);
    get('run-similar-failures-panel').hidden = !recorded(run);
    paintTiming(run);
    paintObservation();
  }

  function ciJobs(jobs) {
    return (jobs || []).map(job => `<details data-disclosure="${esc(JSON.stringify([job.workflow,job.name]))}"><summary>${esc(job.name)} · ${esc(job.state)}</summary>
      <p>${esc(job.workflow)} · Workflow-step exit statuses</p><ul>${(job.checks || []).map(check =>
      '<li>' + esc(check.name) + ' · ' + esc(check.state) + ' · ' + esc(check.duration || 'Duration unrecorded') +
      (check.diagnostics?.length ? '<pre>' + esc(lines(check.diagnostics)) + '</pre>' : '') + '</li>').join('')}</ul>
      ${job.summaries?.length ? '<pre>' + esc(lines(job.summaries)) + '</pre>' : ''}</details>`).join('');
  }

  function reviewDetails(report) {
    const r = report.record || {};
    const pairs = [['Failure threshold',report.failure_threshold],['CLI exit code',r.exit_code],['Findings source',report.findings_source],
      ['Provider',r.provider],['Model',r.model],['Agent verdict (diagnostic)',r.verdict],['Blast radius',r.blast_radius],
      ['Model attempts',r.attempts],['Tokens',r.tokens],['Cost',r.cost],['LLM timing',r.timing],['Container wall time',r.container_seconds == null ? null : r.container_seconds + 's'],
      ['Tool calls',r.tool_calls],['Tool retries',r.tool_retries],['Review image',r.image]];
    const p = r.profile;
    const profile = p ? `<details data-disclosure="profile"><summary>Agent timing profile${p.complete ? '' : ' · incomplete'}</summary>
      <p>Agent: ${esc(p.agent_seconds)}s · MCP tools: ${esc(p.mcp_busy_seconds)}s · outside MCP: ${esc(p.outside_mcp_seconds)}s</p><p>${esc(p.outside_mcp_explanation)}</p>
      <div class="column-toolbar"><column-picker for="profile"></column-picker></div>${dataTable('profile','<tbody>' + Object.entries(p.mcp || {}).map(([name,v]) =>
        '<tr>' + tableCells('profile',{name:esc(name),calls:esc(v.calls),seconds:esc(v.seconds),errors:esc(v.errors)}) + '</tr>').join('') + '</tbody>')}</details>` : '';
    return `<details><summary>Review run record and coverage</summary><dl>${fields(pairs)}</dl><p>File reads do not prove complete hunk coverage.</p>
      <h4>Changed files</h4><pre>${esc(lines(r.files_changed) || 'Not recorded')}</pre><h4>Files recorded as read</h4><pre>${esc(lines(r.files_read) || 'Not recorded')}</pre></details>
      ${profile}<details><summary>Analyzer results</summary>${(report.analyzers || []).map(a => '<p>' + esc(a.name) + ' · ' + esc(a.status) + '</p>').join('')}</details>
      <details data-disclosure="health"><summary>Run health · ${(report.run_health || []).length} advisories</summary>${(report.run_health || []).map(f =>
      '<p>' + esc(f.severity) + ' · ' + esc(f.path) + ': ' + esc(f.message) + ' ' + esc(f.remediation) + '</p>').join('')}</details>
      ${report.narrative ? '<details><summary>Agent review summary</summary><pre>' + esc(report.narrative) + '</pre></details>' : ''}`;
  }

  function paintVerdict() {
    const review = reports?.review;
    const panel = get('run-verdict');
    const html = hasMergecraftVerdict(review) ? verdictCardMarkup(review, esc, badge) : '';
    panel.hidden = !html;
    show('run-verdict', html);
  }

  function paintReports(data) {
    reports = data || {};
    paintVerdict();
    const sources = Object.entries(reports).map(([kind,report]) => {
      const name = kind === 'ci' ? 'Local CI' : report.source === 'workflow' ? 'Workflow review' : 'mergeCraft review';
      const qualifier = {evidence:'Recovered entries may overlap and do not establish review completion.',
        unavailable:'Findings unavailable. Missing evidence is not a clean review.'}[report.findings_source] ||
        (report.findings_source === 'primary' && !report.findings?.length ? 'No change-scoped findings in the available primary report. This alone is not an approval.' : '');
      const findings = (report.findings || []).map(f => `<article><h4>${esc(f.severity)} · ${esc(f.path)}:${esc(f.start_line)}</h4><p>${esc(f.message)}</p>
        ${(f.evidence || []).map(line => '<p>' + esc(line) + '</p>').join('')}${f.remediation ? '<p><strong>Suggested fix:</strong> ' + esc(f.remediation) + '</p>' : ''}</article>`).join('');
      return `<section data-report="${esc(kind)}"><h4>${name} · ${esc(report.result_label || report.state)}</h4>
        ${report.policy_adjustment ? '<p>This legacy result was re-evaluated from retained evidence. CI was not rerun.</p>' : ''}
        ${qualifier ? '<p>' + esc(qualifier) + '</p>' : ''}${findings}
        ${kind === 'ci' ? ciJobs(report.jobs) : reviewDetails(report)}
        ${report.diagnostics?.length ? '<details><summary>Diagnostic details</summary><pre>' + esc(lines(report.diagnostics)) + '</pre></details>' : ''}</section>`;
    });
    show('run-reports',sources.join('') || '<p>No reports have been published for this attempt.</p>');
    paintObservation();
  }

  function outputAtBottom(el) { return el.scrollTop + el.clientHeight >= el.scrollHeight - 10; }
  function paintEvents() {
    const raw = get('log-view').value === 'raw';
    const filter = get('log-filter');
    const needle = filter.value.trim().toLowerCase();
    get('run-log').hidden = !raw;
    get('run-log-status').hidden = !raw;
    get('run-events-status').hidden = raw;
    filter.closest('label').hidden = raw;
    const panel = get('run-events');
    panel.hidden = raw;
    get('event-columns').hidden = raw;
    if (raw || !events) return;
    const rows = events.filter(e => [e.phase,e.job,e.level,e.message].join(' ').toLowerCase().includes(needle));
    const body = rows.map(e => '<tr>' + tableCells('events',{
      time:esc(date(e.timestamp)), phase:esc(e.phase || '—'), job:esc(e.job || '—'),
      level:badge(e.level), message:esc(e.message),
    }) + '</tr>').join('');
    show('run-events',rows.length ? dataTable('events','<tbody>' + body + '</tbody>') :
      '<p>' + (events.length ? 'No structured events match this filter.' : 'No structured events retained. Check Raw output for older runs.') + '</p>');
    if (get('follow-output').checked) panel.scrollTop = panel.scrollHeight;
  }

  function resourceChart(samples) {
    const measured = samples.filter(s => Number.isFinite(s.cpu_percent) && Number.isFinite(s.timestamp));
    if (!measured.length) { show('run-resources','<p>Resource measurements are unavailable for this attempt.</p>'); return; }
    const {peak, scale:ceiling} = samplePeak(measured);
    const start = measured[0].timestamp, end = measured.at(-1).timestamp;
    const points = measured.map(s => `${20+(s.timestamp-start)/Math.max(1,end-start)*960},${105-s.cpu_percent/ceiling*90}`).join(' ');
    show('run-resources',`<p>Measured peak <strong>${esc(fixed(peak))}%</strong> · Chart maximum ${esc(fixed(ceiling))}% · ${measured.length} samples</p>
      <svg class="resource-chart" viewBox="0 0 1000 120" role="img" aria-label="Measured CPU peak ${esc(fixed(peak))} percent"><polyline points="${points}" fill="none" stroke="currentColor" stroke-width="2"/></svg>
      <p>${esc(date(start))} → ${esc(date(end))} · 100% equals one CPU core.</p>`);
  }

  function reset(id) {
    record = undefined; reports = {}; events = null; observation = null;
    get('run-title').textContent = 'Run ' + id.slice(0,8);
    get('run-verdict').hidden = true;
    for (const name of ['run-observation','run-summary','run-steps','run-timing-context','run-verdict','run-mergecraft-link','run-metadata','run-reports','run-similar-failures','run-artifacts','run-resources','run-log','run-events','log-feedback']) {
      const el = get(name);
      el.replaceChildren();
      htmlByPanel.delete(el);
    }
    get('run-mergecraft-link').hidden = true;
    get('run-similar-failures-panel').hidden = true;
    for (const panel of get('run-detail').querySelectorAll('details')) panel.open = false;
    get('run-content').hidden = true;
    get('run-detail').scrollTop = 0;
    get('log-view').value = 'structured';
    get('log-filter').value = '';
    get('follow-output').checked = true;
    paintEvents();
  }

  function visiblePanels() {
    // The reports endpoint also supplies the short diagnostic in the primary observation.
    const panels = ['reports'];
    if (recorded(record)) panels.push('similar-failures');
    for (const name of ['artifacts','resources']) if (get('run-' + name + '-panel').open) panels.push(name);
    if (get('run-output-panel').open) panels.push(get('log-view').value === 'raw' ? 'log' : 'events');
    return panels;
  }
  const inspector = runInspector({get, api, refreshDashboard, visiblePanels, paint:{
    reset, record(run) { paintRecord(run); get('run-content').hidden = false; },
    reports:paintReports, resources:resourceChart,
    'similar-failures':answer => show('run-similar-failures',seenBefore(answer,{esc,date})),
    events(rows) { events = rows; paintEvents(); },
    log(text) {
      const panel = get('run-log');
      const top = panel.scrollTop;
      if (panel.textContent !== text) panel.textContent = text;
      panel.scrollTop = get('follow-output').checked ? panel.scrollHeight : top;
    },
    artifacts(files, run) {
      show('run-artifacts',files.map(f => `<p><a class="text-button" href="/api/runs/${encodeURIComponent(run.id)}/artifact?path=${encodeURIComponent(f.path)}">${esc(f.path)} (${Math.ceil(f.bytes / 1024)} KB)</a></p>`).join('') || '<p>No retained artifacts.</p>');
    },
  }});
  function updateOutput() {
    paintEvents();
    if (get('run-output-panel').open) inspector.panel(get('log-view').value === 'raw' ? 'log' : 'events');
  }
  for (const panel of get('run-detail').querySelectorAll('[data-panel]')) {
    panel.addEventListener('toggle', () => { if (panel.open) inspector.panel(panel.dataset.panel); });
  }
  get('run-reports-panel').addEventListener('toggle',() => {
    if (get('run-reports-panel').open) inspector.panel('reports',true);
  });
  get('run-output-panel').addEventListener('toggle',updateOutput);
  get('log-view').addEventListener('change',updateOutput);
  get('log-filter').addEventListener('input',paintEvents);
  get('open-run-output').addEventListener('click',() => {
    get('run-output-panel').open = true;
    get('log-view').value = 'structured';
    get('log-filter').value = observation?.job || '';
    updateOutput();
    get('log-filter').focus();
  });
  for (const panel of [get('run-events'),get('run-log')]) {
    panel.addEventListener('scroll',() => { if (!panel.hidden && !outputAtBottom(panel)) get('follow-output').checked = false; });
  }
  get('follow-output').addEventListener('change',() => {
    if (get('follow-output').checked) {
      const panel = get(get('log-view').value === 'raw' ? 'run-log' : 'run-events');
      panel.scrollTop = panel.scrollHeight;
    }
  });
  return inspector;
}

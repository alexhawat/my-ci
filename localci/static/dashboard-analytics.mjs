import { usageDays } from './worker-ui.mjs';

export function createAnalytics({
  get: $,
  api,
  esc,
  fixed,
  memory,
  elapsed,
  dataTable,
  tableCells,
  replaceHTML,
  repositories,
}) {
  const timingSec = (value) => (value == null ? '—' : elapsed(value));
  let pending = null,
    analyticsData = null,
    analyticsLoadedAt = 0;
  function cardMarkup(cards) {
    return cards
      .map(
        ([label, value, detail]) =>
          `<article><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(detail)}</small></article>`,
      )
      .join('');
  }

  function timingStatsTable(id, rows, emptyText) {
    if (!rows?.length) return `<p class="muted">${emptyText}</p>`;
    const body = rows
      .map((row) => {
        const cells = {
          label: esc(row.label || row.workflow || row.step || '—'),
          level: esc(row.level || '—'),
          samples: esc(row.samples ?? 0),
          p50: timingSec(row.p50_seconds),
          p95: timingSec(row.p95_seconds),
          total: timingSec(row.total_seconds),
          previous: timingSec(row.previous_p95_seconds),
          current: timingSec(row.current_p95_seconds),
          delta: row.delta_seconds == null ? '—' : '+' + timingSec(row.delta_seconds),
        };
        return '<tr>' + tableCells(id, cells) + '</tr>';
      })
      .join('');
    return dataTable(id, '<tbody>' + body + '</tbody>');
  }
  function renderTimingAnalytics(timings) {
    timings ??= {};
    const queue = timings.queue || {};
    const cards = [
      ['Queue median', timingSec(queue.p50_seconds), 'Worker start − run created'],
      ['Queue p95', timingSec(queue.p95_seconds), `${queue.samples || 0} samples`],
      [
        'Slowest p95',
        timingSec(timings.slowest_gating?.[0]?.p95_seconds),
        timings.slowest_gating?.[0]?.label || 'No gating checks',
      ],
      ['Regressions', String(timings.regressions?.length || 0), 'vs equal prior window'],
    ];
    replaceHTML($('analytics-timing-metrics'), cardMarkup(cards));
    replaceHTML(
      $('analytics-timing-slow'),
      timingStatsTable('timing-slow', timings.slowest_gating, 'No gating check timings in this period.'),
    );
    replaceHTML(
      $('analytics-timing-regress'),
      timingStatsTable(
        'timing-regress',
        timings.regressions,
        'No significant slowdowns versus the prior window.',
      ),
    );
    replaceHTML(
      $('analytics-timing-workflows'),
      timingStatsTable('timing-workflow', timings.workflows, 'No workflow-level timings recorded.'),
    );
    replaceHTML(
      $('analytics-timing-jobs'),
      timingStatsTable('timing-job', timings.jobs, 'No job timings (act events may have been pruned).'),
    );
    replaceHTML(
      $('analytics-timing-steps'),
      timingStatsTable('timing-step', timings.steps, 'No step timings (act events may have been pruned).'),
    );
    $('analytics-timing-note').textContent = timings.note || '';
  }
  function syncRepoOptions(rows = [], selected) {
    const select = $('analytics-repo');
    const value = selected ?? select.value;
    // A filtered answer names only the selected repository; keep offering the others.
    const repos = [
      ...new Set(
        [...repositories().map((repo) => repo.name), ...rows.map((row) => row.repo), value].filter(Boolean),
      ),
    ].sort();
    select.innerHTML =
      '<option value="">All repositories</option>' +
      repos.map((repo) => `<option value="${esc(repo)}">${esc(repo)}</option>`).join('');
    if (value && repos.includes(value)) select.value = value;
  }
  function usageTable(rows, first) {
    if (!rows.length) return '<p class="muted">No retained runs in this period.</p>';
    const id = first === 'day' ? 'daily' : 'usage';
    const body = rows
      .map((r) => {
        const cells = {
          [first]: esc(r[first]),
          runs: esc(r.runs),
          success: esc(r.success),
          failure: esc(r.failure),
          minutes: fixed(r.minutes),
          cpu: r.runs && !r.measured_runs ? 'Unmeasured' : fixed(r.cpu_minutes),
          peak: r.measured_runs ? memory(r.peak_memory_bytes) : '—',
          coverage: esc(r.measured_runs) + ' / ' + esc(r.runs),
          unmeasured: esc(r.runs - r.measured_runs),
          average: r.runs ? fixed(r.minutes / r.runs) : '—',
        };
        return '<tr>' + tableCells(id, cells) + '</tr>';
      })
      .join('');
    return dataTable(id, '<tbody>' + body + '</tbody>');
  }
  function renderDailyUsage() {
    if (!analyticsData) return;
    const metric = $('analytics-measure').value,
      cpu = metric === 'cpu_minutes';
    const days = usageDays(analyticsData.daily, analyticsData.days, analyticsLoadedAt),
      max = Math.max(1, ...days.map((d) => d[metric]));
    const bars = days.map((d, i) => {
      const unknown = cpu && d.runs > 0 && !d.measured_runs,
        height = !d.runs || unknown ? 3 : Math.max(2, (d[metric] / max) * 90);
      const reading = !d.runs
        ? 'No retained runs'
        : unknown
          ? 'Unmeasured CPU'
          : fixed(d[metric]) + (cpu ? ' core-min' : ' min');
      return `<rect x="${i * 10 + 1}" y="${95 - height}" width="8" height="${height}" class="usage-${!d.runs ? 'empty' : unknown ? 'missing' : 'measured'}"><title>${esc(d.day)} · ${reading} · ${esc(d.measured_runs)} of ${esc(d.runs)} runs measured</title></rect>`;
    });
    const unit = cpu ? 'CPU core-minutes' : 'elapsed minutes';
    $('analytics-chart').innerHTML =
      `<svg class="usage-chart" role="img" aria-label="Daily ${unit} in UTC. Values are available in Daily measurements."
        viewBox="0 0 ${days.length * 10} 96" preserveAspectRatio="none">${bars.join('')}</svg>
        <div class="usage-axis"><span>${days[0].day}</span><span>${days.at(-1).day}</span></div>
        <p class="muted">Peak daily scale · ${fixed(max)} ${unit}. Grey marks days with no retained runs.${cpu ? ' Amber marks runs without CPU samples.' : ''}</p>`;
    replaceHTML($('analytics-daily'), usageTable(days, 'day'));
  }
  function load() {
    const days = Number($('analytics-days').value);
    const repo = $('analytics-repo').value;
    if (pending?.days === days && pending.repo === repo) return pending.promise;
    const request = { days, repo };
    pending = request;
    request.promise = refresh(request).finally(() => {
      if (pending === request) pending = null;
    });
    return request.promise;
  }

  async function refresh(request) {
    const { days, repo } = request;
    const live = () =>
      pending === request && Number($('analytics-days').value) === days && $('analytics-repo').value === repo;
    const cached = analyticsData?.days === days && (analyticsData.repo || '') === repo;
    $('analytics-content').hidden = !cached;
    if (!cached) $('analytics-status').textContent = 'Loading usage for the selected period…';
    try {
      const params = new URLSearchParams({ days: String(days) });
      if (repo) params.set('repo', repo);
      const data = await api('/analytics?' + params);
      if (!live() || data.days !== days || (data.repo || '') !== repo) return;
      analyticsData = data;
      analyticsLoadedAt = Date.now();
      syncRepoOptions(data.repositories, repo);
      const t = data.totals;
      const cards = [
        ['Runs', t.runs, `${t.success} passed · ${t.failure} failed / blocked`],
        ['Run minutes', fixed(t.minutes), 'Elapsed across runs'],
        [
          'CPU core-minutes',
          t.runs && !t.measured_runs ? 'Unmeasured' : fixed(t.cpu_minutes),
          `${t.measured_runs} of ${t.runs} runs sampled`,
        ],
        [
          'Peak memory',
          t.measured_runs ? memory(t.peak_memory_bytes) : '—',
          'Largest sampled single-run usage',
        ],
      ];
      replaceHTML($('analytics-metrics'), cardMarkup(cards));
      $('analytics-note').textContent = data.measurement;
      renderDailyUsage();
      renderTimingAnalytics(data.timings);
      replaceHTML($('analytics-repos'), usageTable(data.repositories, 'repo'));
      $('analytics-content').hidden = false;
      const repoLabel = repo ? ` · ${repo}` : '';
      $('analytics-status').textContent =
        `Last ${days === 1 ? '24 hours' : days + ' days'}${repoLabel} · UTC day buckets`;
    } catch (error) {
      if (!live()) return;
      $('analytics-status').textContent =
        `${cached ? 'Showing previously loaded ' + days + '-day usage. ' : ''}Could not refresh usage: ${error.message}`;
      return false;
    }
  }
  $('analytics-measure').addEventListener('change', renderDailyUsage);

  for (const id of ['analytics-days', 'analytics-repo']) $(id).addEventListener('change', load);
  return {
    load,
    syncRepoOptions,
    leave() {
      pending = null;
    },
  };
}

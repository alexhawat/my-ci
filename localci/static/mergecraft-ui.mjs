// mergeCraft presentation helpers shared by run detail and pull-request views.

export const REVIEW_THRESHOLDS = {
  major: 'Major or Critical',
  minor: 'Minor and above',
  trivial: 'Any finding',
};
const SEVERITY_RANK = {trivial: 0, minor: 1, major: 2, critical: 3};

export function reviewThresholdLabel(threshold) {
  if (!threshold) return null;
  return REVIEW_THRESHOLDS[threshold] || threshold;
}

export function classifyFindingCounts(findings, thresholdKey = 'major') {
  const threshold = SEVERITY_RANK[thresholdKey] ?? SEVERITY_RANK.major;
  let blocking = 0, nonBlocking = 0;
  for (const finding of findings || []) {
    const rank = SEVERITY_RANK[String(finding?.severity || '').toLowerCase()];
    if (rank == null) continue;
    if (rank >= threshold) blocking++;
    else nonBlocking++;
  }
  return {blocking, nonBlocking, total: blocking + nonBlocking};
}

/** Whether the reports endpoint carried a mergeCraft verdict worth the summary card. */
export function hasMergecraftVerdict(review) {
  if (!review) return false;
  if (['skipped', 'not run'].includes(review.state) && !(review.findings || []).length) return false;
  if (review.diagnostics?.length === 1 && review.diagnostics[0] === 'mergeCraft was not enabled for this run.') return false;
  return true;
}

export function mergecraftFromLatestRun(run) {
  if (!run) return {state: 'not run', detail: 'No local attempt'};
  if (run.mergecraft) return run.mergecraft;
  const part = (run.checks_summary || '').split(';').map(s => s.trim()).find(s => s.startsWith('mergeCraft:'));
  if (!part) return {state: 'not run', detail: 'mergeCraft did not run on this revision'};
  const body = part.slice('mergeCraft:'.length).trim();
  const findings = body.match(/^(\d+) non-blocking findings?$/);
  if (findings) return {state: 'success', non_blocking_findings: Number(findings[1]), detail: body};
  return {state: body, detail: body};
}

function outcomeState(review) {
  if (review.state === 'success' && review.non_blocking_findings) return 'success';
  return review.state || 'unknown';
}

export function mergecraftPrSummary(pr) {
  const mc = mergecraftFromLatestRun(pr.latest_run);
  const state = mc.state || 'not run';
  const nonBlocking = mc.non_blocking_findings || 0;
  if (state === 'not run') return {pill: 'not run', line: mc.detail || 'Not run'};
  // Cancelled or blocked before it began: not run, as in the run-detail reports.
  if (mc.never_started) return {pill: 'not run', line: mc.message || mc.detail || 'Not run'};
  if (['queued', 'running'].includes(state)) return {pill: state, line: mc.detail || state};
  if (state === 'blocked') return {pill: 'blocked', line: mc.message || mc.detail || 'Blocked'};
  if (['failure', 'error', 'cancelled'].includes(state)) return {pill: 'failed', line: mc.message || mc.detail || state};
  if (state === 'success') {
    const line = nonBlocking ? `${nonBlocking} non-blocking finding${nonBlocking === 1 ? '' : 's'}` : '0 findings';
    return {pill: 'passed', line};
  }
  if (state === 'skipped') return {pill: 'not run', line: 'Skipped'};
  return {pill: 'inconclusive', line: mc.detail || state};
}

export function findingsSummaryText(review) {
  const thresholdKey = Object.entries(REVIEW_THRESHOLDS).find(([, label]) => label === review.failure_threshold)?.[0] || 'major';
  const {blocking, nonBlocking} = classifyFindingCounts(review.findings, thresholdKey);
  const recorded = review.non_blocking_findings;
  const nonBlockingCount = recorded != null && review.state === 'success' ? recorded : nonBlocking;
  const blockingCount = blocking;
  if (blockingCount && nonBlockingCount) return `${nonBlockingCount} non-blocking (${blockingCount} blocking)`;
  if (nonBlockingCount) return `${nonBlockingCount} non-blocking`;
  if (blockingCount) return `${blockingCount} blocking`;
  return '0 findings';
}

export function verdictCardMarkup(review, esc, badge) {
  if (!hasMergecraftVerdict(review)) return '';
  const outcome = review.result_label || outcomeState(review);
  const threshold = review.failure_threshold || 'Not recorded';
  const findings = findingsSummaryText(review);
  const trail = review.review_trail;
  const trailHtml = trail?.verified && trail.digest
    ? `<p class="verdict-trail" title="Evidence digest matches the retained review packet">Review trail verified · <code>${esc(trail.digest)}</code></p>`
    : '';
  const preview = (review.findings || []).slice(0, 6).map(f => `<li class="verdict-finding">
    <span class="badge ${esc(String(f.severity || '').toLowerCase())}">${esc(f.severity || 'finding')}</span>
    <span class="verdict-finding-loc">${esc(f.path || '—')}${f.start_line ? ':' + esc(f.start_line) : ''}</span>
    <span class="verdict-finding-msg">${esc(f.message || '')}</span></li>`).join('');
  return `<section class="verdict-card" aria-labelledby="run-verdict-heading">
    <div class="verdict-head"><h3 id="run-verdict-heading">mergeCraft review verdict</h3></div>
    <dl class="verdict-metrics">
      <div><dt>Outcome</dt><dd>${badge(outcomeState(review))} <span class="verdict-outcome">${esc(outcome)}</span></dd></div>
      <div><dt>Severity threshold</dt><dd>${esc(threshold)}</dd></div>
      <div><dt>Findings</dt><dd>${esc(findings)}</dd></div>
    </dl>
    ${trailHtml}
    ${preview ? `<ul class="verdict-findings" aria-label="Review findings">${preview}</ul>` : ''}
  </section>`;
}
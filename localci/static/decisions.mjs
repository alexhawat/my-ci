/** Ranked "Needs a decision" lane for the Overview screen. */

const KIND_LABELS = {
  mergecraft_blocking: 'mergeCraft blocking',
  retry_exhausted: 'Retry cap reached',
  bot_approval: 'Bot PR approval',
  approval_waiting: 'Approval waiting',
  stale_changes_requested: 'Stale review',
};

export function formatDecisionAge(seconds) {
  if (seconds == null || !Number.isFinite(seconds)) return '—';
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  if (m < 60) return m + 'm';
  const h = Math.floor(m / 60);
  if (h < 48) return h + 'h';
  return Math.floor(h / 24) + 'd';
}

function decisionIds(rows) {
  return (rows || []).map(row => row.id).join('\0');
}

function escapeSelector(value) {
  return typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(value) : String(value);
}

export function decisionLaneMarkup(rows, {esc} = {}) {
  if (!rows?.length) return '';
  const body = rows.map(row => {
    const label = KIND_LABELS[row.kind] || row.kind || 'Decision';
    const href = row.href?.startsWith('http')
      ? row.href
      : (row.href || ('/?view=overview' + (row.run_id ? '&run=' + encodeURIComponent(row.run_id) : '')));
    const external = href.startsWith('http');
    const target = external ? ' target="_blank" rel="noreferrer"' : '';
    const linkAttrs = external ? '' : ' data-view="overview"';
    return `<li class="decision-row" data-decision="${esc(row.id)}">
      <div class="decision-main">
        <a class="decision-link" href="${esc(href)}"${linkAttrs}${target}>${esc(row.repo)} #${esc(row.pr)}</a>
        <span class="decision-title">${esc(row.title)}</span>
      </div>
      <div class="decision-meta">
        <span class="decision-kind">${esc(label)}</span>
        <span class="decision-reason">${esc(row.reason)}</span>
        <span class="decision-age" title="Time waiting">${esc(formatDecisionAge(row.age_seconds))}</span>
      </div>
    </li>`;
  }).join('');
  return `<section class="decisions-lane" aria-labelledby="needs-decision-heading">
    <div class="decisions-head">
      <h2 id="needs-decision-heading">Needs a decision</h2>
      <span class="decision-count">${rows.length}</span>
    </div>
    <ul class="decision-list">${body}</ul>
  </section>`;
}

export function mountDecisionLane(panel, rows, context) {
  if (!panel) return;
  const list = rows || [];
  if (!list.length) {
    panel.innerHTML = '';
    panel._lastDecisionIds = '';
    panel.hidden = true;
    return;
  }
  const ids = decisionIds(list);
  const idsChanged = panel._lastDecisionIds !== ids;
  if (idsChanged) {
    panel.innerHTML = decisionLaneMarkup(list, context);
    panel._lastDecisionIds = ids;
    panel.hidden = false;
    if (!context.reducedMotion && panel.animate) {
      panel.animate(
        [{opacity: 0, transform: 'translateY(-6px)'}, {opacity: 1, transform: 'translateY(0)'}],
        {duration: 220, easing: 'ease-out', fill: 'both'},
      );
    }
    return;
  }
  panel.hidden = false;
  for (const row of list) {
    const rowEl = panel.querySelector(`.decision-row[data-decision="${escapeSelector(row.id)}"]`);
    if (!rowEl) continue;
    const ageEl = rowEl.querySelector('.decision-age');
    if (ageEl) ageEl.textContent = formatDecisionAge(row.age_seconds);
  }
}
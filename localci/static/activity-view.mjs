import {routeHref} from './navigation.mjs';
import {emptyActivity, runNotes, stateLabel, worklistContext} from './worklist.mjs';
import {prLink} from './pr-link.mjs';
import {replaceHTML} from './render.mjs';

// Preserve the identity of a focused control when an updated row moves.
export function updatePanel(panel, html) {
  if (panel._lastMarkup === html) return;
  const focusKey = panel.contains(document.activeElement) && document.activeElement.closest('[data-focus]')?.dataset.focus;
  const disclosures = new Set(Array.from(panel.querySelectorAll('details[data-disclosure][open]'), d => d.dataset.disclosure));
  replaceHTML(panel, html);
  panel._lastMarkup = html;
  for (const d of panel.querySelectorAll('details[data-disclosure]')) d.open = disclosures.has(d.dataset.disclosure);
  if (focusKey) panel.querySelector('[data-focus="' + CSS.escape(focusKey) + '"]')?.focus({preventScroll:true});
}

export function renderActivity({state, rows, selected, selection, batching, pending, filtered, esc, elapsed, duration}) {
  const panel = document.getElementById('recent-runs'), detail = document.getElementById('overview-inspector');
  if (!rows.length) {
    const [title, body, action] = emptyActivity(state, filtered);
    const actions = {clear:'Clear filters', sync:'Check GitHub now', repositories:'Choose a repository', preferences:'Open settings', prs:'View pull requests'};
    const call = action === 'clear' || action === 'sync'
      ? '<button type="button" class="button" data-empty-action="' + action + '">' + actions[action] + '</button>'
      : action ? '<a class="button" data-view="' + action + '" href="' + routeHref(action) + '">' + actions[action] + '</a>' : '';
    updatePanel(panel, '<div class="empty"><strong>' + title + '</strong>' + body + '<div>' + call + '</div></div>');
    detail.hidden = true;
    return null;
  }
  const byPR = worklistContext(state), preview = rows.find(r => r.id === selected) || rows[0];
  const title = r => r.title || 'Pull request #' + r.pr;
  const link = (r, label, cls, key) => '<a class="' + cls + '" data-focus="' + key + ':' + esc(r.id) + '" data-run="' + esc(r.id) + '" href="' + esc(routeHref('overview',r.id)) + '">' + esc(label) + '</a>';
  updatePanel(panel, rows.map(r => {
    const id = esc(r.id), chosen = r.id === preview.id;
    const notes = runNotes(r,state,byPR);
    return '<article class="activity-row' + (chosen ? ' selected' : '') + '">' +
      (batching ? '<input class="run-select" type="checkbox" data-focus="select:' + id + '" data-select-run="' + id + '" aria-label="Select ' + esc(r.repo) + ' #' + esc(r.pr) + ' attempt ' + esc(r.attempt||1) + '" ' + (selection.has(r.id)?'checked ':'') + (pending?'disabled':'') + '>' : '') +
      '<i class="status-node status-' + esc(r.state) + '" aria-hidden="true"></i><div class="row-copy">' +
      link(r,title(r),'activity-title','title') + '<div class="row-meta">' + prLink(r.repo,r.pr) + ' · Attempt ' + esc(r.attempt || 1) + '</div>' +
      (r.checks_summary ? '<div class="check-summary">' + esc(r.checks_summary) + '</div>' : '') +
      (notes.length ? '<div class="row-meta">' + notes.map(esc).join(' · ') + '</div>' : '') + '</div>' +
      '<div class="row-end"><span class="state-label status-' + esc(r.state) + '">' + esc(stateLabel(r.state)) + '</span>' +
      '<button type="button" class="preview-button" data-preview="' + id + '" data-focus="preview:' + id + '" aria-label="Preview ' + esc(title(r)) + '" aria-pressed="' + chosen + '">Preview</button></div></article>';
  }).join(''));
  detail.hidden = false;
  const r = preview, steps = r.steps || [], timed = steps.filter(s => s.started && (s.finished || s.state === 'running'));
  const end = step => step.finished || Date.now()/1000;
  const origin = Math.min(...timed.map(s => s.started)), span = Math.max(...timed.map(end)) - origin;
  const timings = timed.map(s => {
    const seconds = Math.max(0,end(s)-s.started);
    return '<div class="timing-item"><span>' + esc(s.name) + '</span><svg viewBox="0 0 100 6" preserveAspectRatio="none" aria-hidden="true" class="timing-bar status-' + esc(s.state) + '"><rect x="' + (s.started-origin)/Math.max(1,span)*100 + '" y="0" height="6" width="' + Math.max(1,seconds/Math.max(1,span)*100) + '" fill="currentColor"/></svg><span class="timing-value">' + esc(elapsed(seconds)) + '</span></div>';
  }).join('');
  const problem = steps.find(s => ['failure','error','blocked'].includes(s.state));
  const evidence = problem || steps.find(s => s.state === 'running') || steps.at(-1);
  const notes = runNotes(r,state,byPR);
  updatePanel(detail, '<div class="evidence-top"><span class="evidence-kicker">Run preview</span><span class="state-label status-' + esc(r.state) + '">' + esc(stateLabel(r.state)) + '</span></div>' +
    '<h2>' + esc(title(r)) + '</h2><div class="evidence-identity"><span>' + prLink(r.repo,r.pr) + ' · Attempt ' + esc(r.attempt||1) + '</span></div>' +
    '<p class="evidence-meta">' + [r.branch,r.head?.slice(0,8)].filter(Boolean).map(esc).join(' · ') + '</p>' +
    (notes.length ? '<p class="evidence-note">' + notes.map(esc).join(' · ') + '</p>' : '') +
    '<div class="evidence-block"><div class="evidence-top"><h3>Check timings</h3><span class="evidence-meta">' + esc(r.started ? duration(r) : 'Awaiting start') + '</span></div>' +
    (timings || '<p class="evidence-note">No check timings recorded yet.</p>') + '</div>' +
    '<div class="evidence-block"><div class="observation status-' + esc(evidence?.state || r.state) + '"><strong>' + esc(evidence?.name || 'Run status') +
    '</strong><p>' + esc(evidence?.message || r.message || r.checks_summary || stateLabel(r.state)) + '</p></div></div>' +
    '<div class="evidence-foot">' + link(r,'Open full run','button primary','full') + '</div>');
  return r.id;
}

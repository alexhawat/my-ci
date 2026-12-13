import {runCells} from './attempt-ledger.mjs';
import {historyColumns} from './history.mjs';
import {dataTable, tableCells} from './table-columns.mjs';
import {observedIntervals} from './investigator.mjs';
import {routeHref} from './navigation.mjs';
import {emptyActivity, pullRequestForRun, runNotes, stateLabel, worklistContext} from './worklist.mjs';
import {prLink} from './pr-link.mjs';
import {replaceHTML} from './render.mjs';

// Preserve the identity of a focused control when an updated row moves.
export function updatePanel(panel, html) {
  if (panel._lastMarkup === html) return;
  replaceHTML(panel, html);
  panel._lastMarkup = html;
}

export function renderActivity({state, rows, selected, selection, batching, pending, filtered, esc, elapsed, duration, format, sort, pauseButton}) {
  const panel = document.getElementById('recent-runs'), detail = document.getElementById('overview-inspector');
  if (!rows.length) {
    const [title, body, action] = emptyActivity(state, filtered);
    const actions = {clear:'Clear filters', sync:'Check GitHub now', repositories:'Choose a repository', preferences:'Open settings', prs:'View pull requests'};
    const call = action === 'clear' || action === 'sync'
      ? '<button type="button" class="button" data-empty-action="' + action + '">' + actions[action] + '</button>'
      : action ? '<a class="button" data-view="' + action + '" href="' + routeHref(action) + '">' + actions[action] + '</a>' : '';
    const skeleton = title === 'Loading activity' ? ' loading-skeleton' : '';
    updatePanel(panel, '<div class="empty' + skeleton + '"><strong>' + title + '</strong>' + body + '<div>' + call + '</div></div>');
    detail.hidden = true;
    return null;
  }
  const byPR = worklistContext(state), preview = rows.find(r => r.id === selected) || rows[0];
  const title = r => r.title || 'Pull request #' + r.pr;
  const link = (r, label, cls, key) => '<a class="' + cls + '" data-focus="' + key + ':' + esc(r.id) + '" data-run="' + esc(r.id) + '" href="' + esc(routeHref('overview',r.id)) + '">' + esc(label) + '</a>';
  const body = rows.map(r => {
    const id = esc(r.id), chosen = r.id === preview.id;
    const notes = runNotes(r,state,byPR);
    const values = runCells(r,format,esc);
    const checkbox = batching ? `<input type="checkbox" class="run-select" data-focus="select:${id}" data-select-run="${id}"
      aria-label="Select ${esc(r.repo)} #${esc(r.pr)} attempt ${esc(r.attempt || 1)}" ${selection.has(r.id)?'checked':''} ${pending?'disabled':''}>` : '';
    values.repository = checkbox + link(r,title(r),'activity-title','title') + '<div class="row-meta">' + prLink(r.repo,r.pr) +
      ' · Attempt ' + esc(r.attempt || 1) + '</div>' + (notes.length ? '<small>' + notes.map(esc).join(' · ') + '</small>' : '');
    values.result = '<span class="state-label status-' + esc(r.state) + '" data-motion-status>' + esc(stateLabel(r.state)) + '</span>';
    values.repository += `<button type="button" class="preview-button" data-preview="${id}" data-focus="preview:${id}" aria-label="Preview ${esc(title(r))}" aria-pressed="${chosen}">Preview</button>`;
    values.actions = link(r,'Open run','text-button','open') + ' ' + pauseButton(pullRequestForRun(r, byPR), r.id);
    return '<tr class="activity-row' + (chosen ? ' selected' : '') + '" data-motion-row data-motion-key="' + id + '" data-motion-state="' + esc(r.state) + '">' + tableCells('overview',values) + '</tr>';
  }).join('');
  updatePanel(panel,dataTable('overview','<tbody>' + body + '</tbody>',{sort,sortable:historyColumns,busy:pending}));
  detail.hidden = false;
  const r = preview, steps = r.steps || [];
  const timings = observedIntervals(r).map(({step,start,end,offset,width,live}) => {
    const bar = start === null ? '' : `<rect x="${offset * 100}" y="0" height="6" width="${width * 100}" fill="currentColor"/>`;
    const reading = start === null ? 'Unmeasured' : elapsed(end - start) + (live ? ' · live' : '');
    return `<div class="timing-item"><span>${esc(step.name)}</span><svg viewBox="0 0 100 6" preserveAspectRatio="none"
      aria-hidden="true" class="timing-bar status-${esc(step.state)}">${bar}</svg><span class="timing-value">${esc(reading)}</span></div>`;
  }).join('');
  const problem = steps.find(s => ['failure','error','blocked'].includes(s.state));
  const evidence = problem || steps.find(s => s.state === 'running') || steps.at(-1);
  const notes = runNotes(r,state,byPR);
  updatePanel(detail, '<div class="evidence-top"><span class="evidence-kicker">Run preview</span><span class="state-label status-' + esc(r.state) + '">' + esc(stateLabel(r.state)) + '</span></div>' +
    '<h2>' + esc(title(r)) + '</h2><div class="evidence-identity"><span>' + prLink(r.repo,r.pr) + ' · Attempt ' + esc(r.attempt||1) + '</span></div>' +
    '<p class="evidence-meta">' + [r.branch,r.head?.slice(0,8)].filter(Boolean).map(esc).join(' · ') + '</p>' +
    (notes.length ? '<p class="evidence-note">' + notes.map(esc).join(' · ') + '</p>' : '') +
    '<div class="evidence-block"><div class="evidence-top"><h3>Check timings</h3><span class="evidence-meta">' + esc(duration(r)) + '</span></div>' +
    (timings || '<p class="evidence-note">No check timings recorded yet.</p>') + '</div>' +
    '<div class="evidence-block"><div class="observation status-' + esc(evidence?.state || r.state) + '"><strong>' + esc(evidence?.name || 'Run status') +
    '</strong><p>' + esc(evidence?.message || r.message || r.checks_summary || stateLabel(r.state)) + '</p></div></div>' +
    '<div class="evidence-foot">' + link(r,'Open full run','button primary','full') + '</div>');
  return r.id;
}

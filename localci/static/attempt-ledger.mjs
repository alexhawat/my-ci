import {historyColumns, historyValues} from './history.mjs';
import {routeHref} from './navigation.mjs';
import {prLink} from './pr-link.mjs';

import {columnCount, dataTable, tableCells} from './table-columns.mjs';

export function runCells(run, format, esc) {
  const {text} = historyValues(run,format);
  const fields = Object.fromEntries(Object.entries(text).map(([key,value]) => [key,esc(value)]));
  fields.commit = '<code>Head ' + esc(run.head || '—') + '</code><code>Base ' + esc(run.base || '—') + '</code>';
  fields.id = '<code>' + esc(run.id) + '</code>';
  return fields;
}

export function attemptLedger(runs, actions, {sort, group, esc, badge, format}) {
  if (!runs.length) return '<p class="empty">No matching attempts in the latest 100 runs.</p>';
  function row(run) {
    const action = actions.get(run.id);
    const values = runCells(run,format,esc);
    const id = esc(run.id), attempt = esc(run.attempt || 1), title = esc(run.title || 'Untitled run');
    values.repository = `<a class="attempt-link" href="${esc(routeHref('runs',run.id))}" data-run="${id}" aria-label="${title}, attempt ${attempt} of ${esc(run.repo)} #${esc(run.pr)}">${title}</a>
      <span class="ledger-pr">${prLink(run.repo, run.pr)} · Attempt ${attempt}</span><code>${esc(run.id.slice(0,8))}</code>`;
    values.result = badge(run.state) + (run.publish_error ? '<small>Reporting needs attention</small>' : '') + (run.pr_paused ? '<small>PR paused</small>' : '');
    const retry = action.kind === 'retry';
    const label = retry ? 'Retry latest PR' : action.label;
    const control = `<button type="button" class="button${retry ? '' : ' danger'}" data-history-action="${esc(action.kind)}"
      data-run-id="${id}" aria-label="${esc(label)} · ${esc(run.repo)} #${esc(run.pr)} attempt ${attempt}"
      title="${esc(action.title)}"${action.disabled ? ' disabled' : ''}>${esc(label)}</button>`;
    values.actions = control + (action.disabled ? '<small>' + esc(action.title) + '</small>' : '');
    return '<tr class="activity-row" data-motion-row data-motion-key="' + id + '" data-motion-state="' + esc(run.state) + '">' + tableCells('runs',values) + '</tr>';
  }
  const groups = new Map();
  for (const run of runs) {
    const key = group ? run.repo + ' #' + run.pr : '';
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(run);
  }
  const body = [...groups].map(([key,members]) => '<tbody>' + (group ?
    `<tr class="ledger-group"><th scope="rowgroup" data-span-columns colspan="${columnCount('runs')}">${esc(key)} · ${members.length} ${members.length === 1 ? 'attempt' : 'attempts'}</th></tr>` : '') +
    members.map(row).join('') + '</tbody>').join('');
  return dataTable('runs',body,{sort,sortable:historyColumns});
}

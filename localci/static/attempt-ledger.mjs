import {historyColumns, historyValues} from './history.mjs';
import {routeHref} from './navigation.mjs';
import {prLink} from './pr-link.mjs';

export function attemptLedger(runs, actions, {sort, group, detailed, esc, badge, format}) {
  if (!runs.length) return '<p class="empty">No matching attempts in the latest 100 runs.</p>';
  const standard = new Set(['repository','result','checks','created','duration']);
  const columns = historyColumns.filter(([key]) => detailed || standard.has(key));
  const headers = columns.map(([key,label]) => {
    const direction = sort.key === key ? (sort.direction === 'asc' ? 'ascending' : 'descending') : 'none';
    return `<th scope="col" aria-sort="${direction}"><button class="sort-column" data-sort="${key}">${esc(label)} ${direction === 'none' ? '↕' : direction === 'ascending' ? '↑' : '↓'}</button></th>`;
  }).join('');
  function row(run) {
    const action = actions.get(run.id);
    const values = historyValues(run,format).text;
    const id = esc(run.id), attempt = esc(run.attempt || 1);
    const cells = columns.map(([key,label]) => {
      let value;
      if (key === 'repository') {
        const title = esc(run.title || 'Untitled run');
        value = `<a class="attempt-link" href="${esc(routeHref('runs',run.id))}" data-run="${id}" aria-label="${title}, attempt ${attempt} of ${esc(run.repo)} #${esc(run.pr)}">${title}</a>
          <span class="ledger-pr">${prLink(run.repo, run.pr)} · Attempt ${attempt}</span><code>${esc(run.id.slice(0,8))}</code>`;
      } else if (key === 'result') {
        value = badge(run.state) + (run.publish_error ? '<small>Reporting needs attention</small>' : '') + (run.pr_paused ? '<small>PR paused</small>' : '');
      } else if (key === 'commit') {
        value = '<code>Head ' + esc(run.head || '—') + '</code><code>Base ' + esc(run.base || '—') + '</code>';
      } else {
        value = esc(values[key]);
      }
      return `<td data-column="${key}" data-label="${esc(label)}">${value}</td>`;
    }).join('');
    const retry = action.kind === 'retry';
    const label = retry ? 'Retry latest PR' : action.label;
    const control = `<button type="button" class="button${retry ? '' : ' danger'}" data-history-action="${esc(action.kind)}"
      data-run-id="${id}" aria-label="${esc(label)} · ${esc(run.repo)} #${esc(run.pr)} attempt ${attempt}"
      title="${esc(action.title)}"${action.disabled ? ' disabled' : ''}>${esc(label)}</button>`;
    return `<tr>${cells}<td class="attempt-actions">${control}${action.disabled ? '<small>' + esc(action.title) + '</small>' : ''}</td></tr>`;
  }
  const groups = new Map();
  for (const run of runs) {
    const key = group ? run.repo + ' #' + run.pr : '';
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(run);
  }
  const body = [...groups].map(([key,members]) => '<tbody>' + (group ?
    `<tr class="ledger-group"><th scope="rowgroup" colspan="${columns.length + 1}">${esc(key)} · ${members.length} ${members.length === 1 ? 'attempt' : 'attempts'}</th></tr>` : '') +
    members.map(row).join('') + '</tbody>').join('');
  return `<div class="table-wrap attempt-table${detailed ? ' detailed' : ''}" role="region" aria-label="Run attempts" tabindex="0">
    <table><thead><tr>${headers}<th scope="col">Actions</th></tr></thead>${body}</table></div>`;
}

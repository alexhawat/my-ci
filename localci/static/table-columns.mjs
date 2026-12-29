import {historyColumns} from './history.mjs';
import {prColumns} from './prs.mjs';

const runFields = [...historyColumns, ['actions','Actions']];
const runExtras = [['id','Run ID'], ['reporting','Reporting method']];
const usageFields = [['runs','Runs'], ['success','Passed'], ['failure','Failed / blocked'], ['minutes','Elapsed min'],
  ['cpu','CPU core-min'], ['peak','Sampled peak RAM'], ['coverage','Measured runs']];
const usageExtras = [['unmeasured','Unmeasured runs'], ['average','Average elapsed min']];

// The first field identifies the row and is always available for navigation.
function schema(name, defaults, extras = [], compact = []) {
  return {name, fields:[...defaults,...extras], defaults:defaults.map(([key]) => key), compact};
}
const tables = {
  overview:schema('Overview runs',runFields,runExtras,['repository','result','checks','actions']),
  runs:schema('Run history',runFields,runExtras,['repository','result','checks','created','duration','actions']),
  prs:schema('Pull requests',[prColumns[1],prColumns[0],...prColumns.slice(2),['actions','Actions']],
    [['head','Head SHA'],['review','Review decision']],['title','repository','local','mergecraft','github']),
  repos:schema('Repositories',[['name','Repository'],['mode','Mode'],['visibility','Visibility'],['description','Description'],['auto','Auto-merge'],['actions','Actions']],
    [['branch','Default branch'],['prs','Open PRs'],['workflows','Workflows'],['review','Local review']]),
  logs:schema('Log timeline',[['time','Time'],['level','Level'],['source','Source'],['tags','Tags'],['pr','PR'],['run','Run / merge'],['message','Message']],
    [['repo','Repository'],['phase','Phase'],['job','Job'],['merge','Merge commit'],['attempt','Attempt']]),
  capacity:schema('Host capacity',[['resource','Resource'],['budget','Usable'],['saved','Saved'],['proposed','Proposed'],['remaining','Remaining']],
    [['total','Host total'],['reserve','Host reserve']]),
  daily:schema('Daily measurements',[['day','UTC day'],...usageFields],usageExtras),
  usage:schema('Repository measurements',[['repo','Repository'],...usageFields],usageExtras),
  tokens:schema('Agent tokens',[['name','Token'],['scopes','Scopes'],['created','Created'],['expires','Expires'],['used','Last used'],['state','State'],['actions','Action']],
    [['id','Token ID']]),
  steps:schema('Check timings',[['name','Check'],['state','Status'],['start','Started'],['finish','Finished'],['duration','Duration'],['detail','Detail'],['timeline','Timeline']],
    [['phase','Phase']]),
  events:schema('Run events',[['time','Timestamp'],['phase','Phase'],['job','Job'],['level','Level'],['message','Message']]),
  profile:schema('Agent timing profile',[['name','Tool'],['calls','Calls'],['seconds','Seconds'],['errors','Errors']]),
  'timing-slow':schema('Slowest gating checks',[['label','Check'],['level','Level'],['samples','Samples'],['p50','Median'],['p95','p95'],['total','Total time']]),
  'timing-regress':schema('Timing regressions',[['label','Check'],['previous','Previous p95'],['current','Current p95'],['delta','Change']]),
  'timing-workflow':schema('Workflow timings',[['label','Workflow'],['samples','Samples'],['p50','Median'],['p95','p95'],['total','Total time']]),
  'timing-job':schema('Job timings',[['label','Job'],['samples','Samples'],['p50','Median'],['p95','p95'],['total','Total time']]),
  'timing-step':schema('Step timings',[['label','Step'],['samples','Samples'],['p50','Median'],['p95','p95'],['total','Total time']]),
};

const preferencePrefix = 'my-ci.columns.v1.';
const choices = new Map();

function visible(id) {
  if (choices.has(id)) return choices.get(id);
  const {fields,defaults} = tables[id];
  let saved;
  try { saved = JSON.parse(localStorage.getItem(preferencePrefix + id)); } catch {}
  const known = Array.isArray(saved) ? fields.map(([key]) => key).filter(key => saved.includes(key)) : [];
  const keys = new Set(known.length ? known : defaults);
  keys.add(fields[0][0]);
  choices.set(id,keys);
  return keys;
}

export function columnCount(id) { return visible(id).size; }

// Cell values are caller-escaped HTML. Field names and labels come only from the schema.
export function tableCells(id, values) {
  const selected = visible(id);
  return tables[id].fields.map(([key]) => {
    const tag = key === tables[id].fields[0][0] ? 'th' : 'td';
    return `<${tag}${tag === 'th' ? ' scope="row"' : ''} data-field="${key}"${selected.has(key) ? '' : ' hidden'}>${values[key] ?? '—'}</${tag}>`;
  }).join('');
}

export function dataTable(id, body, {sort, sortable, busy = false} = {}) {
  const {fields,name} = tables[id], selected = visible(id);
  const headers = fields.map(([key,label]) => {
    let title = label, ariaSort = '';
    if (sortable?.some(([field]) => field === key)) {
      const direction = sort.key === key ? (sort.direction === 'asc' ? 'ascending' : 'descending') : 'none';
      ariaSort = ' aria-sort="' + direction + '"';
      title = `<button type="button" class="sort-column" data-sort="${key}" aria-label="Sort by ${label}"${busy ? ' disabled' : ''}>${label} ${direction === 'none' ? '↕' : direction === 'ascending' ? '↑' : '↓'}</button>`;
    }
    return `<th scope="col" data-field="${key}"${ariaSort}${selected.has(key) ? '' : ' hidden'}>${title}</th>`;
  }).join('');
  return `<div class="table-wrap column-scroll" role="region" aria-label="${name}" tabindex="0"><table class="data-table" aria-label="${name}" data-column-table="${id}"><thead><tr>${headers}</tr></thead>${body}</table></div>`;
}

function apply(id) {
  const selected = visible(id);
  for (const table of document.querySelectorAll(`[data-column-table="${id}"]`)) {
    for (const cell of table.querySelectorAll('[data-field]')) cell.hidden = !selected.has(cell.dataset.field);
    for (const group of table.querySelectorAll('[data-span-columns]')) group.colSpan = selected.size;
  }
  for (const picker of document.querySelectorAll(`column-picker[for="${id}"]`)) {
    for (const field of picker.querySelectorAll('input')) field.checked = selected.has(field.value);
  }
}

window.addEventListener('storage',event => {
  const ids = event.key === null ? Object.keys(tables) :
    event.key.startsWith(preferencePrefix) ? [event.key.slice(preferencePrefix.length)] : [];
  for (const id of ids) {
    if (!Object.hasOwn(tables,id)) continue;
    choices.delete(id);
    apply(id);
  }
});

class ColumnPicker extends HTMLElement {
  connectedCallback() {
    if (this.firstElementChild) return;
    const id = this.getAttribute('for'), {name,fields,defaults,compact} = tables[id];
    const details = document.createElement('details');
    details.className = 'column-menu';
    details.dataset.disclosure = 'columns-' + id;
    details.innerHTML = `<summary aria-label="Columns for ${name}">Columns</summary><div class="column-options">
      <fieldset><legend>${name} columns</legend>${fields.map(([key,label],index) =>
        `<label><input type="checkbox" value="${key}" data-column-choice="${id}-${key}"${visible(id).has(key) ? ' checked' : ''}${index === 0 ? ' disabled' : ''}> ${label}</label>`).join('')}</fieldset>
      <div class="button-row"><button type="button" data-preset="all">Show all</button>${compact.length ? '<button type="button" data-preset="compact">Compact</button>' : ''}<button type="button" data-preset="default">Reset</button></div></div>`;
    this.append(details);
    const save = keys => {
      choices.set(id,new Set(keys));
      try { localStorage.setItem(preferencePrefix + id,JSON.stringify([...keys])); } catch {}
      apply(id);
    };
    details.addEventListener('change',() => save([...details.querySelectorAll('input:checked')].map(input => input.value)));
    details.addEventListener('click',event => {
      const preset = event.target.closest('[data-preset]')?.dataset.preset;
      if (preset) save(preset === 'all' ? fields.map(([key]) => key) : preset === 'compact' ? compact : defaults);
    });
    details.addEventListener('keydown',event => {
      if (event.key === 'Escape' && details.open) {
        event.preventDefault(); event.stopPropagation();
        details.open = false; details.querySelector('summary').focus();
      }
    });
  }
}
customElements.define('column-picker',ColumnPicker);
document.addEventListener('click',event => {
  for (const menu of document.querySelectorAll('.column-menu[open]')) if (!menu.contains(event.target)) menu.open = false;
});

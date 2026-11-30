import {activitySource} from './worklist.mjs';
import {renderActivity, updatePanel} from './activity-view.mjs';
import {destinations, routeFrom, routeHref} from './navigation.mjs';
import {externalEvidence, localEvidence} from './prs.mjs';
import {runInspector} from './investigator.mjs';
import {logPaths} from './log-paths.mjs';
import {historyColumns, historyRows} from './history.mjs';
import {availableForRerun, selectedPRs, retrySelected, stoppableRuns, workflowsToSave} from './selection.mjs';
import * as prLinks from './pr-link.mjs';
import {pipelineEditor} from './pipeline.mjs';
import {historyRunActions} from './selection.mjs';
import {controlSelector, replaceHTML} from './render.mjs';
import {githubNotes, localResult, mergeMethods, prColumns, prRows, prState} from './prs.mjs';
const $ = id => document.getElementById(id);
// Native dialogs restore their invoker while it remains connected. A polled list can
// replace that node, so recover the matching control in the original context.
for (const dialog of document.querySelectorAll('dialog')) {
  let invoker, selector, root;
  dialog.addEventListener('beforetoggle', event => {
    if (event.newState !== 'open') return;
    invoker = document.activeElement;
    selector = controlSelector(invoker);
    root = invoker?.closest('dialog, .view') || document;
  });
  dialog.addEventListener('close', () => {
    if (dialog.open || invoker?.isConnected || !selector) return;
    root?.querySelector(selector)?.focus({preventScroll:true});
  });
}

let state = {repos: [], runs: [], execution: {}}, selectedRepo = null, selectedRun = null;
let openPRs = [], prMode = 'open', prRequest = 0;
const defaultRunSort = {key:'created', direction:'desc'};
const historySort = {...defaultRunSort}, overviewSort = {...defaultRunSort};
const selectedRuns = new Set();
let selectionAction = '';
let loading = false, currentView = 'overview', workflowChoices = [], workflowsLoaded = false, editor = null, logEvents = [];
const esc = text => String(text ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const badge = s => `<span class="badge ${esc(s)}">${esc(s)}</span>`;
const date = t => t ? new Date(t*1000).toLocaleString(undefined, {dateStyle:'short',timeStyle:'medium'}) : '—';
const fixed = n => Number(n || 0).toLocaleString(undefined,{maximumFractionDigits:1});
const memory = n => n ? fixed(n / 2**30)+' GiB' : '—';
function elapsed(seconds) { if(seconds == null) return '—'; const s=Math.max(0,Math.floor(seconds)); return `${Math.floor(s/60)}m ${s%60}s`; }
function duration(r) {return r.started ? elapsed((r.finished||Date.now()/1000)-r.started) : '—';}
let workerError='';
let mergeTarget=null, mergeInFlight=false;
let prSynced = 0, prSort = 'updated', prDirection = 'desc';
const pipeline = pipelineEditor({get:$, escape:esc});
function notice(message) {if($('settings').open){$('settings-error').textContent=message;if(message)$('settings-error').scrollIntoView({block:'nearest'});} $('notice').innerHTML=prLinks.linkPRReferences(message); $('notice').hidden=!message;}
async function api(path, options={}) {
  const response=await fetch('/api'+path,{...options,headers:{'Content-Type':'application/json',...options.headers}});
  if(!response.ok) {const body=await response.json().catch(()=>({})); throw new Error(typeof body.detail==='string'?body.detail:JSON.stringify(body.detail||`Request failed (${response.status})`));}
  return response.headers.get('content-type')?.includes('json')?response.json():response.text();
}
function renderCurrentList() {
  if (currentView === 'overview') {
    renderOverviewRuns();
    renderWorkspaceSummary();
  } else if (currentView === 'runs') filterRuns();
  else if (currentView === 'repositories') filterRepos();
}
function renderWorkspaceSummary() {
  if (!document.querySelector('.system-summary').open) return;
  const repos = state.repos.filter(repo => repo.enabled || watchOnly(repo));
  updatePanel($('enabled-repos'), repoCards(repos));
}
document.querySelector('.system-summary').addEventListener('toggle',renderWorkspaceSummary);
function titlePage() {
  document.title = destinations[currentView] + ' · my-ci' + (state.host ? ' · ' + state.host : '');
}
function prepareView(name) {
  pendingRunLimit = null;
  renderRunLimit();
  currentView = name;
  document.querySelectorAll('.view').forEach(el => el.hidden = el.id !== name);
  document.querySelectorAll('#primary-nav a').forEach(el => {
    if (el.dataset.view === name) el.setAttribute('aria-current','page');
    else el.removeAttribute('aria-current');
  });
  $('admin-menu').classList.toggle('current', !!$('admin-menu').querySelector('[aria-current]'));
  $('section-label').textContent = 'Workspace / ' + (name === 'overview' ? 'Overview' : destinations[name]);
  $('heading').textContent = destinations[name];
  titlePage();
}
async function view(name) {
  prepareView(name);
  renderCurrentList();
  if (name === 'preferences') renderPreferences();
  if (name === 'logs') await loadLogs({reloadRuns:true});
  if (name === 'prs') await loadPRs();
  if (name === 'execution') await loadExecution();
  if (name === 'analytics') await loadAnalytics();
}
function runTable(runs, selectable=false, sortable=false) {
  const sort=selectable?overviewSort:historySort;
  if(!runs.length) return '<div class="empty"><strong>No matching runs.</strong>Enable a repository to check its open pull requests.</div>';
  return `<div class="table-wrap"><table class="history-table ${selectable?'selectable-table':''}"><thead><tr>${selectable?'<th class="select-column"><input id="select-visible-runs" type="checkbox" aria-label="Select all visible runs"></th>':''}${historyColumns.map(([key,label])=>sortable?`<th scope="col" aria-sort="${sort.key===key?(sort.direction==='asc'?'ascending':'descending'):'none'}"><button class="sort-column" data-sort="${key}" ${selectable&&selectionAction?'disabled':''} aria-label="Sort by ${label}">${label} ${sort.key===key?(sort.direction==='asc'?'↑':'↓'):'↕'}</button></th>`:`<th scope="col">${label}</th>`).join('')}<th scope="col">Actions</th></tr></thead><tbody>${runs.map(r=>`<tr>${selectable?`<td class="select-column"><input type="checkbox" data-select-run="${esc(r.id)}" aria-label="Select ${esc(r.repo)} #${r.pr} attempt ${r.attempt||1}" ${selectedRuns.has(r.id)?'checked':''} ${selectionAction?'disabled':''} title="Select this run"></td>`:''}<td><strong>${prLinks.prLink(r.repo, r.pr)}</strong>${r.pr_paused?'<span class="badge paused">Paused</span>':''}${selectable&&r.pr_merged?'<span class="badge merged">Merged</span>':''}<small>${esc(r.title)}</small><small>${esc(r.id.slice(0,8))}</small></td><td>${badge(r.state)}${r.publish_error?'<small>Reporting needs attention</small>':''}</td><td>${esc(r.checks_summary||'Waiting for checks')}</td><td>${esc(r.branch||'—')}<small>${esc(r.actor)}</small></td><td>${esc(r.event)}<small>Attempt ${r.attempt||1}</small></td><td>${(r.workflow_sources||[]).map(w=>`<small>${esc(w.path.split('/').pop())} · ${w.version?'local v'+w.version:'GitHub base'}</small>`).join('')||'Review only'}</td><td>${date(r.created)}</td><td>${date(r.started)}</td><td>${date(r.finished)}</td><td>${elapsed((r.started||r.finished||Date.now()/1000)-r.created)}</td><td>${duration(r)}</td><td>${r.usage?.samples?fixed(r.usage.cpu_seconds/60):'—'}</td><td>${memory(r.usage?.peak_memory_bytes)}</td><td><code>${esc(r.head.slice(0,8))}</code></td><td><button class="button" data-run="${r.id}">View run ↗</button></td></tr>`).join('')}</tbody></table></div>`;
}
async function loadPRs() {
  if (mergePopover.matches(':popover-open')) return;
  const mode=prMode, request=++prRequest;
  try {
    const data=await api(`/prs?state=${mode}`);
    if(request!==prRequest || mode!==prMode || mergePopover.matches(':popover-open'))return;
    openPRs=data.prs;
    if (currentView !== 'prs') return;
    prSynced=data.last_poll;
    $('pr-errors').textContent=[...(data.errors||[]).map(r=>`${r.name}: sync failed; the list may be incomplete. ${r.error}`),...(data.github_errors||[]).map(r=>`${r.name}: GitHub checks unavailable. ${r.error}`)].join(' · ');
    filterPRs();
  } catch(e) {if(request===prRequest){$('pr-errors').textContent=e.message;$('pr-summary').textContent='Unable to load PRs';}}
}
function mergeUnavailable(p) {
  if (p.draft) return 'Draft pull requests cannot be merged';
  if (!p.github) return 'GitHub status unavailable';
  if (!p.github.current) return 'Waiting for the next GitHub sync';
  if (p.github.mergeable === 'CONFLICTING') return 'Resolve merge conflicts first';
  return p.merge_methods.length ? '' : 'No merge method available';
}
const changingPRs = new Set();
function pauseButton(pr) {
  if (pr.state !== 'open' && !pr.paused && !pr.github_actions_pending) return '';
  const key = `${pr.repo}#${pr.number}`;
  const disabled = changingPRs.has(key) ? 'disabled' : '';
  const action = pr.paused ? 'Resume' : 'Pause';
  const title = pr.paused ? 'Allow checks to run again' : 'Stop active checks and pause future checks for this PR';
  const control = (kind, label, hint) => `<button type="button" class="button" data-focus="pause:${esc(key)}:${esc(label)}" data-pr-action="${kind}" data-pr-key="${esc(key)}" aria-label="${label} for ${esc(pr.repo)} #${pr.number}" title="${hint}" ${disabled}>${label}</button>`;
  return control(action.toLowerCase(), action+' PR', title) + (pr.github_actions_pending
    ? control(pr.paused ? 'pause' : 'resume', 'Retry GitHub sync', 'Apply the current pause setting to GitHub Actions again') : '');
}

function pauseMessage(pr, result) {
  const text = [`${result.paused ? 'Paused' : 'Resumed'} local CI and mergeCraft for ${pr.repo} #${pr.number}.`];
  const hosted = result.github_actions;
  if (hosted) {
    if (hosted.label_synced) text.push(result.paused ? 'GitHub pause label applied.' : 'GitHub pause label removed.');
    if (hosted.cancellation_requests) text.push(`Requested cancellation of ${hosted.cancellation_requests} GitHub Actions run(s).`);
    if (hosted.unverified_runs) text.push(`GitHub could not confirm the PR for ${hosted.unverified_runs} run(s). Check those in GitHub Actions.`);
    if (hosted.errors.length) text.push(...hosted.errors);
    if (result.github_actions_pending) text.push('GitHub sync is pending. Use Retry GitHub sync to try again.');
  }
  return text.join(' ');
}
async function changePRPause(button) {
  const key = button.dataset.prKey, action = button.dataset.prAction;
  const pr = openPRs.find(row => `${row.repo}#${row.number}` === key);
  if (!pr || changingPRs.has(key)) return;
  changingPRs.add(key);
  button.disabled = true;
  try {
    const result = await api(`/repos/${pr.repo}/prs/${pr.number}/${action}`, {method:'POST'});
    ++prRequest; // Ignore a PR list fetched before the action completed.
    const current = openPRs.find(row => row.repo === pr.repo && row.number === pr.number);
    if (current) {
      current.paused = result.paused;
      current.github_actions_pending = result.github_actions_pending;
    }
    for (const run of [...state.runs, ...(state.latest_runs || [])]) {
      if (run.repo === pr.repo && run.pr === pr.number) run.pr_paused = result.paused;
    }
    renderCurrentList();
    notice(pauseMessage(pr, result));
  } catch (error) {
    notice(error.message);
  } finally {
    changingPRs.delete(key);
    filterPRs();
    await loadPRs();
  }
}
function mergeButton(p) {
  if (p.state !== 'open') return '';
  const reason = mergeUnavailable(p);
  return `<button type="button" class="button primary merge-toggle" data-focus="merge:${esc(p.repo)}#${p.number}" data-merge="${esc(p.repo)}#${p.number}" aria-controls="pr-merge-options" aria-expanded="false" ${reason ? `disabled title="${esc(reason)}"` : ''}>Merge <span aria-hidden="true">▾</span></button>`;
}
const mergePopover = $('pr-merge-options');
let mergeTrigger = null;
function showMergeMethods(button) {
  const p = openPRs.find(pr => `${pr.repo}#${pr.number}` === button.dataset.merge);
  if (!p || p.state !== 'open' || mergeUnavailable(p)) return;
  const wasOpen = mergePopover.matches(':popover-open') && mergeTrigger === button;
  mergePopover.hidePopover();
  if (wasOpen) return;
  mergeTrigger?.setAttribute('aria-expanded', 'false');
  mergeTrigger = button;
  const bounds = button.getBoundingClientRect();
  const methodOrder = [...new Set([...p.merge_methods, ...Object.keys(mergeMethods)])];
  mergePopover.innerHTML = methodOrder.map(method => {
    const enabled = p.merge_methods.includes(method);
    const {label, description} = mergeMethods[method];
    return `<button type="button" data-method="${method}" ${enabled ? '' : 'disabled'}><strong>${label}</strong><small>${enabled ? description : 'Disabled in repository settings.'}</small></button>`;
  }).join('');
  mergePopover.showPopover({source: button});
  button.setAttribute('aria-expanded', 'true');
  const {width, height} = mergePopover.getBoundingClientRect();
  mergePopover.style.left = `${Math.max(8, Math.min(bounds.right, window.innerWidth - 8) - width)}px`;
  mergePopover.style.top = `${Math.max(8, bounds.bottom + height + 12 <= window.innerHeight ? bounds.bottom + 4 : bounds.top - height - 4)}px`;
  mergePopover.querySelector('button:not(:disabled)').focus({preventScroll: true});
}
function openMerge(key, method) {
  const p = openPRs.find(pr => `${pr.repo}#${pr.number}` === key);
  if (!p || p.state !== 'open' || mergeUnavailable(p) || !p.merge_methods.includes(method) || mergeInFlight) return;
  mergeTarget = {pr: p, method};
  const g = p.github;
  $('merge-title').innerHTML=prLinks.prLink(p.repo, p.number);
  $('merge-summary').innerHTML=`<strong>${esc(p.title)}</strong><br>${esc(p.branch)} → ${esc(p.base_branch)} · <code>${esc(p.head.slice(0,8))}</code>`;
  const fields = [
    ['Method', mergeMethods[method].label],
    ['Head commit', p.head],
    ['Local result', localEvidence(p)],
    ['External GitHub checks', externalEvidence(g)],
    ['Branch rules and review', githubNotes(g).join(' · ') || 'No decision reported'],
  ];
  $('merge-warnings').innerHTML = '<dl class="merge-evidence">' + fields.map(([label,value]) =>
    '<div><dt>' + esc(label) + '</dt><dd>' + esc(value) + '</dd></div>').join('') + '</dl>';
  $('merge-confirm').textContent=mergeMethods[method].label;
  $('merge-result').textContent='';$('merge-confirm').disabled=false;
  $('merge-dialog').showModal();
}
function setFilterOptions(select, values, placeholder) {
  const selected = select.value;
  const options = `<option value="">${placeholder}</option>` + values.map(([key, label]) =>
    `<option value="${esc(key)}">${esc(label)}</option>`).join('');
  if (select.dataset.options === options) return;
  select.innerHTML = options;
  select.value = values.some(([key]) => key === selected) ? selected : '';
  select.dataset.options = options;
}
let selectedPRKey = '';
const prKey = pr => pr.repo + '#' + pr.number;
function renderPullRequests(prs) {
  const selected = prs.find(pr => prKey(pr) === selectedPRKey) || prs[0];
  const panel = $('pr-inspector');
  panel.hidden = !selected;
  if (!selected) {
    const hint = openPRs.length ? 'Clear the filters to see more pull requests.' : 'Only repositories running local checks or in Watch mode appear here.';
    updatePanel($('pr-list'), '<div class="empty"><strong>No matching ' + esc(prMode) + ' pull requests</strong>' + hint + '</div>');
    selectedPRKey = '';
    return;
  }
  selectedPRKey = prKey(selected);
  updatePanel($('pr-list'), prs.map(pr => {
    const key = esc(prKey(pr)), chosen = prKey(pr) === selectedPRKey;
    const notes = [prState(pr), pr.fork && 'Fork', pr.paused && 'Paused', pr.watch_only && 'Watch only'].filter(Boolean);
    return '<article class="pr-row' + (chosen ? ' selected' : '') + '"><button class="pr-choice" data-pull="' + key +
      '" data-focus="pr:' + key + '" aria-pressed="' + chosen + '">' + esc(pr.title || 'Pull request #' + pr.number) + '</button>' +
      '<div class="pr-meta">' + prLinks.prLink(pr.repo,pr.number) + ' · ' + notes.map(esc).join(' · ') + '</div>' +
      '<div class="source-results"><span>Local · ' + esc(localEvidence(pr)) + '</span><span>' +
      esc(pr.state === 'open' ? externalEvidence(pr.github) : 'External checks unavailable for closed PRs') + '</span></div></article>';
  }).join(''));
  const p = selected, r = p.latest_run, repo = state.repos.find(repo => repo.name === p.repo), config = repo?.config || {};
  const key = esc(prKey(p)), localLink = r ? ' <a class="text-button" data-focus="run:' + esc(r.id) + '" href="' + esc(routeHref('prs',r.id)) + '" data-run="' + esc(r.id) + '">Inspect local attempt</a>' : '';
  const fact = (name, html) => '<div><dt>' + esc(name) + '</dt><dd>' + html + '</dd></div>';
  const status = [prState(p),p.fork && 'Fork',p.watch_only && 'Watch only',p.paused && 'Paused'].filter(Boolean).join(' · ');
  const gb = p.github, remote = p.state === 'open' ? externalEvidence(gb) : 'Unavailable for closed pull requests';
  const checks = p.state === 'open' && gb?.checks?.length ? '<details data-disclosure="checks:' + key + '"><summary>Reported checks (' +
    gb.checks.length + ')</summary><ul>' + gb.checks.map(c => '<li>' + badge(c.state) + ' ' + (c.url ? '<a class="text-button" href="' + esc(c.url) +
    '" target="_blank" rel="noopener noreferrer">' + esc(c.name) + '</a>' : esc(c.name)) + '</li>').join('') + '</ul></details>' : '';
  const policy = config.auto_merge, lastPass = repo?.auto_merge_result;
  const decision = lastPass?.decisions?.find(d => d.pr === p.number);
  const auto = policy?.enabled ? fact('Auto-merge policy', 'Enabled for label ' + esc(policy.label) +
    (policy.path_prefix ? ' · path ' + esc(policy.path_prefix) : '') +
    '<br>Last recorded decision: ' + esc(decision ? (decision.merged ? 'Merged' : decision.reason) : 'No decision recorded for this PR') +
    (decision && lastPass.checked ? ' · ' + esc(date(lastPass.checked)) : '')) : '';
  updatePanel(panel, '<div class="evidence-top"><span class="evidence-kicker">Pull request evidence</span>' + prLinks.prLink(p.repo,p.number) + '</div>' +
    '<h2 tabindex="-1" class="pr-evidence-title">' + esc(p.title || 'Pull request #' + p.number) + '</h2><p class="evidence-meta">' + esc(p.branch) + ' → ' + esc(p.base_branch) + ' · ' + esc(p.head?.slice(0,8)) + '</p>' +
    '<dl>' + fact('State',esc(status)) + fact('Local checks',esc(localEvidence(p)) + (r?.checks_summary ? '<br>' + esc(r.checks_summary) : '') + localLink) +
    fact('External GitHub checks',esc(remote) + checks) + fact('Branch rules and review',esc(githubNotes(gb || {}).join(' · ') || 'No decision reported')) +
    fact('Scheduling',esc(p.ci_eligibility)) + auto + '</dl>' +
    '<details data-disclosure="revision:' + key + '"><summary>Revision and dates</summary><dl>' + fact('Head','<code>' + esc(p.head) + '</code>') +
    fact('Author',esc(p.author || 'Unknown')) + fact('Opened',esc(date(Date.parse(p.created)/1000))) + fact('Updated',esc(date(Date.parse(p.updated)/1000))) + '</dl></details>' +
    (p.sync_error ? '<p class="evidence-note">Repository sync issue: ' + esc(p.sync_error) + '</p>' : '') +
    (p.state === 'open' || p.paused || p.github_actions_pending ? '<div class="evidence-block"><h3>Pull request controls</h3><p class="evidence-note">Pause stops active local checks and prevents future local CI and mergeCraft attempts for this PR.' +
      (config.github_actions_pause ? ' GitHub Actions pause synchronization is enabled for this repository.' : ' Hosted GitHub Actions remain independent.') +
      '</p>' + (p.github_actions_pending ? '<p class="evidence-note">Local state saved · GitHub synchronization pending.</p>' : '') +
      '<div class="button-row">' + pauseButton(p) + mergeButton(p) + '</div></div>' : ''));
}
function filterPRs() {
  mergePopover.hidePopover();
  const repos = [...new Set(openPRs.map(p => p.repo))].sort();
  setFilterOptions($('pr-repo'), repos.map(name => [name, name]), 'All repositories');
  const statuses = prMode === 'open' ? ['Open', 'Draft'] : ['Closed', 'Merged'];
  setFilterOptions($('pr-status'), statuses.map(status => [status.toLowerCase(), status]), 'All statuses');
  const prs = prRows(openPRs, {query: $('pr-search').value, repo: $('pr-repo').value,
    status: $('pr-status').value, result: $('pr-result').value, ...periodFilter('pr'),
    sort: prSort, direction: prDirection}, date);
  $('pr-summary').textContent = `${prs.length} of ${openPRs.length} ${prMode === 'closed' ? 'closed / merged' : 'open'} · ${prSynced ? 'synced ' + date(prSynced) : 'waiting for first sync'}`;
  renderPullRequests(prs);
}
function selectionRuns() {return [...new Map([...state.runs,...(state.latest_runs||[])].map(r=>[r.id,r])).values()].sort((a,b)=>b.created-a.created);}
let overviewScope = 'all', previewId = null, batchMode = false;
function overviewSource() {
  return activitySource(state, overviewScope, $('overview-latest').checked);
}
function overviewRuns() {
  return filteredRuns(overviewSource(),'overview',overviewSort).slice(0,Number($('overview-limit').value));
}
function renderOverviewRuns() {
  const source=overviewSource();
  updateRunRepositories('overview-repo',source);
  const matching=filteredRuns(source,'overview',overviewSort);
  const rows=matching.slice(0,Number($('overview-limit').value)), visible=new Set(rows.map(r=>r.id));
  if(!selectionAction)for(const id of selectedRuns)if(!visible.has(id))selectedRuns.delete(id);
  const filterCount = ['overview-search','overview-repo','overview-result'].filter(id => !!$(id).value).length +
    Number($('overview-period').value !== '0');
  $('overview-filter-count').textContent = filterCount ? '(' + filterCount + ')' : '';
  $('overview-sort').disabled = $('overview-order').disabled = !!selectionAction;
  $('overview-latest').disabled = !!selectionAction || overviewScope !== 'all';
  $('overview-count').textContent = rows.length + ' of ' + matching.length + ' matching · ' +
    (overviewScope !== 'all' || $('overview-latest').checked ? 'Latest attempt per PR' : 'Recent attempts') + ' · up to 100 returned';
  document.querySelectorAll('[data-scope]').forEach(b => {
    b.setAttribute('aria-pressed', String(b.dataset.scope === overviewScope)); b.disabled = !!selectionAction;
  });
  $('selection-mode').setAttribute('aria-pressed', String(batchMode));
  $('selection-mode').disabled = !!selectionAction;
  $('selection-mode').textContent = batchMode ? 'Done selecting' : 'Select runs';
  $('batch-controls').hidden = !batchMode;
  previewId = renderActivity({state, rows, selected:previewId, selection:selectedRuns, batching:batchMode, pending:selectionAction,
    filtered:Boolean(filterCount || overviewScope !== 'all'), esc, elapsed, duration});
  updateRunSelection(rows);
}
function updateRunSelection(visible=overviewRuns()) {
  const runs=selectionRuns(),prs=selectedPRs(runs,selectedRuns),count=prs.length;
  const ready=availableForRerun(runs,state.repos);
  const stoppable=stoppableRuns(runs,selectedRuns).length;
  const retry=$('run-selected'),stop=$('stop-selected');
  retry.disabled=!!selectionAction||!prs.some(run=>!run.pr_paused);
  stop.disabled=!!selectionAction||!stoppable;
  for(const id of ['clear-selection','overview-limit','overview-latest','overview-search','overview-repo','overview-result','overview-period','overview-dates','overview-reset'])$(id).disabled=!!selectionAction;
  $('overview-latest').disabled = !!selectionAction || overviewScope !== 'all';
  retry.textContent=selectionAction==='retry'?'Creating new runs…':`Run selected as new runs${count?' ('+count+')':''}`;
  stop.textContent=selectionAction==='stop'?'Stopping runs…':`Stop selected${stoppable?' ('+stoppable+')':''}`;
  $('selection-count').textContent=`${selectedRuns.size} selected · ${count} unique PR${count===1?'':'s'} · ${prs.filter(r=>ready.has(r.id)).length} ready to rerun`;
  const all=$('select-visible-runs');
  if(all){all.disabled=!!selectionAction||!visible.length;all.checked=!!visible.length&&visible.every(r=>selectedRuns.has(r.id));all.indeterminate=visible.some(r=>selectedRuns.has(r.id))&&!all.checked;}
}
$('overview').addEventListener('change',e=>{
  if(selectionAction)return;
  if(e.target.id==='select-visible-runs'){
    for(const r of overviewRuns()){if(e.target.checked)selectedRuns.add(r.id);else selectedRuns.delete(r.id);}
    renderOverviewRuns();
  }else if(e.target.dataset.selectRun){const id=e.target.dataset.selectRun;if(e.target.checked)selectedRuns.add(id);else selectedRuns.delete(id);updateRunSelection();}
});
$('overview-limit').addEventListener('change',renderOverviewRuns);
$('overview-latest').addEventListener('change',renderOverviewRuns);
$('clear-selection').addEventListener('click',()=>{if(selectionAction)return;selectedRuns.clear();renderOverviewRuns();});
$('run-selected').addEventListener('click',async()=>{
  if(selectionAction||!selectedRuns.size)return;
  selectionAction='retry';const runs=selectionRuns(),selection=new Set(selectedRuns);renderOverviewRuns();
  try{
    const results=await retrySelected(runs,selection,id=>api(`/runs/${id}/retry`,{method:'POST'}));
    const queued=results.filter(r=>r.state==='queued'),active=results.filter(r=>r.state==='active'),errors=results.filter(r=>r.state==='error');
    for(const result of results)if(result.state!=='error')for(const r of runs)if(r.repo===result.run.repo&&r.pr===result.run.pr)selectedRuns.delete(r.id);
    $('selection-result').innerHTML=prLinks.linkPRReferences(`Created ${queued.length} new run${queued.length===1?'':'s'}.${active.length?' '+active.length+' PRs already have an active run.':''}${results.some(r=>r.state==='paused')?' Paused PRs were skipped.':''}${errors.length?' '+errors.map(r=>`${r.run.repo} #${r.run.pr}: ${r.message}`).join(' · '):''}`);
  }finally{await refresh();selectionAction='';renderOverviewRuns();}
});
$('stop-selected').addEventListener('click',async()=>{
  if(selectionAction)return;
  const runs=stoppableRuns(selectionRuns(),selectedRuns);
  if(!runs.length)return;
  selectionAction='stop';renderOverviewRuns();
  try{
    const results=await Promise.allSettled(runs.map(r=>api(`/runs/${r.id}/cancel`,{method:'POST'})));
    const errors=[];
    results.forEach((result,index)=>{
      const run=runs[index];
      if(result.status==='fulfilled')selectedRuns.delete(run.id);
      else errors.push(`${run.repo} #${run.pr}, attempt ${run.attempt||1}: ${result.reason.message}`);
    });
    const accepted=runs.length-errors.length;
    $('selection-result').innerHTML=prLinks.linkPRReferences(`Requested cancellation for ${accepted} run${accepted===1?'':'s'}.${errors.length?' '+errors.join(' · '):''}`);
  }finally{await refresh();selectionAction='';renderOverviewRuns();}
});
// The last auto-merge pass of a repository, in one line.
function autoMergeSummary(result) {
  if(!result)return 'Auto-merge: no pass yet';
  const when=`Auto-merge checked ${date(result.checked)}`;
  if(result.error)return `${when}: ${result.error}`;
  const decisions=(result.decisions||[]).map(d=>`#${d.pr} ${d.merged?'merged'+(d.branch?` (${d.branch})`:''):d.reason}`);
  if(result.permission&&!decisions.length)decisions.push(result.permission);
  if(!decisions.length)decisions.push(`no open pull request carries the label${result.unlabelled?` (${result.unlabelled} without it)`:''}`);
  return `${when}: ${decisions.join(' · ')}`;
}
function repoCards(repos) {return repos.length?`<div class="repo-grid">${repos.map(r=>`<article class="repo-card"><div class="eyebrow">${r.private?'PRIVATE':'PUBLIC'}</div><h3>${esc(r.name)}</h3><p>${esc(r.description||'No description')}</p><div class="bottom"><span>${badge(r.enabled?'enabled':watchOnly(r)?'watching':'disabled')}${r.config.auto_merge?.enabled?badge('auto-merge'):''}</span><button class="button" data-repo="${esc(r.name)}">Configure</button></div>${r.config.auto_merge?.enabled?`<p class="auto-merge-line">${esc(autoMergeSummary(r.auto_merge_result))}</p>`:''}${r.error?`<p>${esc(r.error)}</p>`:''}</article>`).join('')}</div>`:'<div class="empty"><strong>No repositories here yet.</strong>Choose a repository to start.</div>';}
function filterRepos() {const q=$('search').value.toLowerCase(); replaceHTML($('repo-list'),repoCards(state.repos.filter(r=>r.name.toLowerCase().includes(q))));}
const watchOnly=r=>!r.enabled&&!!r.config?.watch_only;
const mergecraft=()=>!!state.integrations?.mergecraft;
const agentAccess=()=>!!state.integrations?.agent_access;
const dateHint = 'Choose one date for a single day, or both for a date range.';
function periodFilter(prefix) {
  const period = $(prefix+'-period').value;
  if (period !== 'custom') return {days: Number(period)};
  return {from: $(prefix+'-from').value, through: $(prefix+'-through').value};
}
function updatePeriodFields(prefix) {
  const custom = $(prefix+'-period').value === 'custom';
  const from = $(prefix+'-from'), through = $(prefix+'-through');
  const reversed = custom && from.value && through.value && from.valueAsNumber > through.valueAsNumber;
  $(prefix+'-dates').hidden = !custom;
  through.setAttribute('aria-invalid', String(Boolean(reversed)));
  $(prefix+'-date-hint').textContent = reversed ? 'Choose a Through date on or after the From date.' : dateHint;
}
function bindPeriodFilter(prefix, renderTable) {
  const update = () => {
    updatePeriodFields(prefix);
    renderTable();
  };
  $(prefix+'-period').addEventListener('change', update);
  for (const key of ['from', 'through']) $(prefix+'-'+key).addEventListener('input', update);
  updatePeriodFields(prefix);
}
function resetPeriodFilter(prefix) {
  $(prefix+'-period').value = '0';
  for (const key of ['from', 'through']) $(prefix+'-'+key).value = '';
  updatePeriodFields(prefix);
}
function bindRunFilters(prefix,resetId,tableId,sort,renderTable,isBusy=()=>false) {
  for(const key of ['repo','result'])$(prefix+'-'+key).addEventListener('change',renderTable);
  bindPeriodFilter(prefix,renderTable);
  $(prefix+'-search').addEventListener('input',renderTable);
  $(resetId).addEventListener('click',()=>{
    for(const key of ['search','repo','result'])$(prefix+'-'+key).value='';
    resetPeriodFilter(prefix);Object.assign(sort,defaultRunSort);renderTable();
  });
  $(tableId).addEventListener('click',e=>{
    const button=e.target.closest('[data-sort]');
    if(!button||isBusy())return;
    sort.direction=sort.key===button.dataset.sort && sort.direction==='asc'?'desc':'asc';
    sort.key=button.dataset.sort;renderTable();
  });
}
function updateRunRepositories(id,runs) {
  const repo=$(id), selected=repo.value;
  const names=[...new Set(runs.map(r=>r.repo))].sort();
  if(repo.dataset.names!==JSON.stringify(names)){
    repo.innerHTML='<option value="">All repositories</option>'+names.map(name=>`<option value="${esc(name)}">${esc(name)}</option>`).join('');
    repo.value=names.includes(selected)?selected:'';repo.dataset.names=JSON.stringify(names);
  }
}
function filteredRuns(runs,prefix,sort) {
  return historyRows(runs,{query:$(prefix+'-search').value,repo:$(prefix+'-repo').value,result:$(prefix+'-result').value,...periodFilter(prefix),sort:sort.key,direction:sort.direction,includeMerge:prefix==='overview'},{date,elapsed,fixed,memory});
}
function filterRuns() {
  updateRunRepositories('run-repo',state.runs);
  const runs=filteredRuns(state.runs,'run',historySort);
  $('history-count').textContent=`${runs.length} of ${state.runs.length} recent runs (latest 100)`;
  replaceHTML($('all-runs'),runTable(runs,false,true));
  renderHistoryActions();
}
function render() {
  const enabled=state.repos.filter(r=>r.enabled), watched=state.repos.filter(watchOnly), done=state.runs.filter(r=>['success','failure','error','blocked'].includes(r.state));
  $('host-label').textContent=state.host || 'Worker'; titlePage();
  const health = state.worker?.online;
  $('worker-state').textContent = health == null ? 'Unknown' : health ? 'Online' : 'Offline';
  $('worker-state').parentElement.dataset.state = health == null ? 'unknown' : health ? 'online' : 'offline';
  $('enabled').textContent=enabled.length; $('discovered').textContent=`${state.repos.length} repositories available${watched.length?` · ${watched.length} watched`:''}`;
  $('queue').textContent=`${state.queue.running} running · ${state.queue.queued} queued`;
  renderRunLimit();
  $('pass').textContent=done.length?Math.round(done.filter(r=>r.state==='success').length/done.length*100)+'%':'—';
  $('disk').textContent=state.disk_free == null ? '—' : Math.floor(state.disk_free/2**30)+' GiB';
  $('pass-window').textContent='Across ' + done.length + ' passed, failed, errored or blocked records in the recent ' + state.runs.length + ' attempts.';
  $('retention').textContent=state.retention_days == null ? '' : 'Run evidence retained ' + state.retention_days + ' days.';
  $('account').textContent=state.login?`● ${state.login} · GitHub connected`:'Waiting for GitHub login';
  $('updated').textContent=state.last_poll?'Synced '+date(state.last_poll):'Waiting for first sync';
  if (state.last_poll && Date.now()/1000 - state.last_poll > 3 * (state.poll_seconds || 60)) $('updated').textContent += ' · sync overdue';
  renderCurrentList();
  showIntegrations(); if(currentView==='preferences') renderPreferences();
  // The worker's own error is shown while it lasts and cleared when it ends, without
  // replacing a message from an action the operator has just taken in a dialog.
  if(state.error){if(state.error!==workerError){workerError=state.error;$('notice').textContent=workerError;$('notice').hidden=false;}}
  else if(workerError){if($('notice').textContent===workerError)$('notice').hidden=true;workerError='';}
  $('worker-notice').hidden=!state.worker || state.worker.online;
}
async function refresh({shellOnly = false} = {}) {
  if (loading) return;
  loading = true;
  try {
    const revision = executionRevision;
    const next = await api('/state');
    // A poll started before a successful save can carry the previous limit.
    if (revision !== executionRevision) next.execution = state.execution;
    state = next;
    render();
    if (shellOnly) return;
    if (selectedRun && $('run-detail').open) await refreshRun();
    if (currentView === 'analytics') await loadAnalytics();
    if (currentView === 'prs' && prMode === 'open') await loadPRs();
  } catch (error) {
    notice(error.message);
  } finally {
    loading = false;
  }
}
function variableRows(values) {
  $('variable-rows').innerHTML=''; for(const [name,value] of Object.entries(values)) addVariable(name,value);
  $('repo-vars').value=JSON.stringify(values,null,2);
}
function addVariable(name='',value='') {
  const row=document.createElement('div');row.className='variable-row';
  row.innerHTML=`<input class="variable-name" list="variable-names" aria-label="Variable name" placeholder="RUN_CODEQL" value="${esc(name)}" pattern="[A-Z][A-Z0-9_]*"><input class="variable-value" aria-label="Variable value" placeholder="false" value="${esc(value)}"><button type="button" class="button" data-remove-variable="true" aria-label="Remove variable">×</button>`;
  $('variable-rows').append(row);
  row.addEventListener('input',()=>{try{$('repo-vars').value=JSON.stringify(variables(),null,2);}catch{}});
}
function variables() {
  const result={};for(const row of document.querySelectorAll('.variable-row')) {const name=row.querySelector('.variable-name').value.trim(),value=row.querySelector('.variable-value').value;if(!name&&!value)continue;if(!/^[A-Z][A-Z0-9_]*$/.test(name))throw new Error('Variable names use uppercase letters, numbers and underscores.');if(Object.hasOwn(result,name))throw new Error('Duplicate variable: '+name);result[name]=value;}return result;
}
async function configure(name) {
  selectedRepo=state.repos.find(r=>r.name===name);const r=selectedRepo;addedPaths.clear();
  $('settings-error').textContent='';$('settings-title').textContent=name;$('repo-watch-only').checked=watchOnly(r);$('repo-enabled').checked=!!r.enabled;$('repo-hosted-pause').checked=!!r.config.github_actions_pause;showLocalSettings();$('repo-run-bot-prs').checked=!!r.config.run_bot_prs;$('repo-publish-workflow-review').checked=!!r.config.publish_workflow_review;$('repo-review').checked=!!r.config.review;$('repo-review-threshold').value=r.config.review_failure_threshold||'major';
  const merge=r.config.auto_merge||{};$('repo-auto-merge').checked=!!merge.enabled;$('repo-auto-merge-label').value=merge.label||'execution-files';$('repo-auto-merge-prefix').value=merge.path_prefix||'';$('repo-auto-merge-method').value=merge.method||'merge';$('repo-auto-merge-delete-branch').checked=merge.delete_branch??true;$('auto-merge-options').open=!!merge.enabled;$('repo-auto-merge-result').textContent=merge.enabled||r.auto_merge_result?autoMergeSummary(r.auto_merge_result):'';
  $('repo-github-auth').value=r.config.github_auth||'none';$('repo-parallel').value=r.config.job_parallelism||1;$('repo-timeout').value=(r.config.timeout||7200)/60;$('repo-review-timeout').value=(r.config.review_timeout||3000)/60;$('repo-review-token-ceiling').value=r.config.review_token_ceiling??'';
  variableRows(r.config.variables||{});$('workflow-options').textContent='Loading workflows…';workflowChoices=[];workflowsLoaded=false;
  $('add-workflow').open=false;for(const id of ['add-path','add-name','add-yaml','add-file'])$(id).value='';$('add-workflow-result').textContent='';
  pipeline.reset(r.config.review_pipeline);$('base-credentials').open=false;
  renderSecrets();credentialChoices();$('settings').showModal();
  await loadWorkflowChoices(r.config.workflows||[]);
}
// Files outside .github/workflows/ added in this dialog, listed until it closes.
const addedPaths=new Set();
const sourceLabel={workflows:'GITHUB BASE → LOCAL DOCKER',repository:'REPOSITORY FILE · BASE → LOCAL DOCKER',local:'LOCAL ONLY'};
async function loadWorkflowChoices(selected) {
  const name=selectedRepo.name, include=[...addedPaths].map(p=>'include='+encodeURIComponent(p)).join('&');
  try {const choices=await api(`/repos/${name}/workflows${include?'?'+include:''}`);if(selectedRepo.name!==name)return;workflowChoices=choices.filter(w=>!w.review);workflowsLoaded=true;
    replaceHTML($('workflow-options'),workflowChoices.length?workflowChoices.map(w=>{
      const off=!w.pr||!!w.error, why=w.error?` · ${w.error}`:!w.pr?' · not a PR workflow':'';
      const version=w.local_version?`${w.source==='local'?'LOCAL ONLY':'LOCAL'} v${w.local_version}`:sourceLabel[w.source]||sourceLabel.workflows;
      return `<div class="workflow-row"><label class="workflow ${off?'workflow-disabled':''}"><input type="checkbox" name="workflow" value="${esc(w.path)}" ${off?'disabled':''} ${selected.includes(w.path)&&!off?'checked':''}><span>${esc(w.name)}<small>${esc(w.path)} · ${version}${esc(why)}</small><small>${esc((w.jobs||[]).join(' · '))}</small></span></label>${w.error?'':`<button type="button" class="button" data-edit-workflow="${esc(w.path)}">Edit local copy</button>`}</div>`;
    }).join(''):'<p class="muted">No CI workflows found. Add one from a YAML file below.</p>');
    $('variable-names').innerHTML=[...new Set(choices.flatMap(w=>w.variables||[]))].map(v=>`<option value="${esc(v)}"></option>`).join('');credentialChoices();
  }catch(e){$('workflow-options').textContent=e.message;}
}
function showLocalSettings() {
  // Hidden, not cleared: unticking it again restores the settings as they were.
  const watch=$('repo-watch-only').checked;$('local-settings').hidden=watch;$('repo-secrets').hidden=watch;showIntegrations();
}
function showIntegrations() {
  $('repo-mergecraft').hidden=!mergecraft()||$('repo-watch-only').checked;
  if($('repo-mergecraft').hidden && $('slot-editor').open)$('slot-editor').close();
}
function workflowSource() {return document.querySelector('input[name=workflow-source]:checked').value;}
function showWorkflowSource() {
  const source=workflowSource();
  document.querySelectorAll('[data-workflow-source]').forEach(el=>el.hidden=!el.dataset.workflowSource.split(' ').includes(source));
  $('add-workflow-result').textContent='';
}
function localName(value) {
  const name=value.trim().split(/[\\/]/).pop().replace(/[^A-Za-z0-9_.-]+/g,'-').replace(/^-+|-+$/g,'');
  return !name?'':/\.ya?ml$/i.test(name)?name.replace(/\.YA?ML$/i,m=>m.toLowerCase()):name+'.yml';
}
async function addWorkflow() {
  const result=$('add-workflow-result'),source=workflowSource(),selected=selectedWorkflows();
  let path;
  if(source==='repository'){
    path=$('add-path').value.trim().replace(/^\/+/,'');
    if(!/^(?:[A-Za-z0-9_.-]+\/){0,20}[A-Za-z0-9_.-]+\.ya?ml$/.test(path)||path.split('/').some(part=>part==='.'||part==='..')){
      result.textContent='Enter the path of a .yml or .yaml file in this repository, such as ci/pipeline.yml.';return;
    }
    addedPaths.add(path);
  }else{
    const file=$('add-file').files[0];
    if(source==='file'&&!file){result.textContent='Choose a .yml or .yaml file.';return;}
    if(file&&file.size>200000){result.textContent='Workflow files are limited to 200 KB.';return;}
    const content=source==='file'?await file.text():$('add-yaml').value;
    const name=localName($('add-name').value||(file?.name??''));
    if(!content.trim()){result.textContent='Paste the workflow YAML first.';return;}
    if(!name||name.length>100){result.textContent='Give the workflow a name of up to 100 characters, such as my-checks.yml.';return;}
    path='local:'+name;
    await api(`/repos/${selectedRepo.name}/workflow`,{method:'PUT',body:JSON.stringify({path,content,source_ref:source==='file'?`uploaded file ${file.name}`.slice(0,200):'pasted YAML',expected_version:0})});
  }
  await loadWorkflowChoices([...selected,path]);
  const added=workflowChoices.find(w=>w.path===path);
  if(!added){addedPaths.delete(path);await loadWorkflowChoices(selected);result.textContent=`${path} could not be listed.`;return;}
  result.textContent=added.error||!added.pr?`${path} was added but cannot run: ${added.error||'it has no on: pull_request trigger'}.`:`Added and selected ${path}. Save repository settings to use it in new runs.`;
  if(source==='repository'&&!added.error)$('add-path').value='';
  if(source!=='repository'){for(const id of ['add-name','add-yaml','add-file'])$(id).value='';}
}
function selectedWorkflows(){return [...document.querySelectorAll('input[name=workflow]:checked:not(:disabled)')].map(x=>x.value);}
function renderSecrets() {
  const names=(selectedRepo.secrets||[]);
  for (const [scope, id] of [['ci','secret-list'], ['review','review-secret-list']]) {
    const scoped=names.filter(key=>key.startsWith(scope+':'));
    $(id).innerHTML=scoped.map(key=>`<button type="button" class="secret-chip" data-delete-secret="${esc(key)}" title="Delete saved credential">${esc(key.split(':')[1])} ×</button>`).join('')||'<span class="muted">No saved credentials</span>';
  }
  const keys=names.filter(k=>k.startsWith('review:')).map(k=>k.split(':')[1]);
  pipeline.setKeys(keys);
  $('review-key-names').innerHTML=[...new Set([...keys,'LLM_PROVIDER_1_API_KEY','OPENAI_API_KEY','ANTHROPIC_API_KEY','OPENCODE_GO_API_KEY'])].map(k=>`<option value="${esc(k)}"></option>`).join('');
}
function credentialChoices() {
  const old=$('secret-choice').value;
  const detected=workflowChoices.filter(w=>selectedWorkflows().includes(w.path)).flatMap(w=>w.secrets||[]);
  const saved=(selectedRepo?.secrets||[]).filter(k=>k.startsWith('ci:')).map(k=>k.split(':')[1]);
  const keys=[...new Set([...detected,...saved])].filter(k=>!['GITHUB_TOKEN','GH_TOKEN'].includes(k));
  $('secret-choice').innerHTML=keys.map(k=>`<option value="${esc(k)}">${esc(k)}</option>`).join('')+'<option value="custom">Custom credential name…</option>';
  if(keys.includes(old))$('secret-choice').value=old;credentialHelp();
}
function credentialHelp() {
  const custom=$('secret-choice').value==='custom';
  $('custom-secret-label').hidden=!custom;$('secret-name').required=custom;
}
async function openEditor(path) {
  $('editor-result').textContent='';$('editor-title').textContent=path;$('workflow-yaml').value='Loading…';$('workflow-editor').showModal();
  const data=await api(`/repos/${selectedRepo.name}/workflow?path=${encodeURIComponent(path)}`);
  editor={...data,repo:selectedRepo.name,expected_version:data.version};renderEditor(data);
  $('editor-version').innerHTML=`<option value="current">${data.version?'Active local v'+data.version:'Imported GitHub version'}</option>`+data.versions.filter(v=>v.version!==data.version).map(v=>`<option value="${v.version}">Local v${v.version} · ${date(v.created)}</option>`).join('');
}
function renderEditor(data) {
  const local=data.path?.startsWith('local:');$('workflow-yaml').value=data.content;
  $('editor-source').textContent=local?`Local-only workflow, version ${data.version} · ${data.source_ref}. It exists only on this worker; saving creates a new version for future runs.`:`${data.version?'Local version '+data.version:'GitHub import'} · source commit/ref ${data.source_ref}. Saving creates a new local version for future runs.`;
  $('workflow-reset').textContent=local?'Delete local workflow':'Use GitHub version again';$('workflow-reset').classList.toggle('danger',local);
}
async function openRun(id) {
  selectedRun = id;
  await investigator.open(id);
}
$('run-detail').addEventListener('close', () => { if (!$('run-detail').open) selectedRun = null; });
const meta=(name,value)=>`<div><dt>${esc(name)}</dt><dd>${value}</dd></div>`;
function ciJobs(report) {
  return (report.jobs||[]).map(j=>`<details data-disclosure="job-${esc(j.name)}"><summary>${esc(j.name)} · ${esc(j.state)}</summary><p>Workflow-step exit statuses; optional subchecks may skip.</p><ul>${j.checks.map(c=>`<li>${esc(c.name)}: ${esc(c.state)} · ${esc(c.duration)}</li>`).join('')}</ul><pre>${esc(j.summaries.join('\n'))}</pre></details>`).join('');
}
function reviewProfile(p) {
  if(!p)return '';
  return `<details><summary>Agent timing profile${p.complete?'':' · incomplete'}</summary><p>Agent: ${esc(p.agent_seconds)}s · MCP tools: ${esc(p.mcp_busy_seconds)}s · outside MCP: ${esc(p.outside_mcp_seconds)}s</p><p>${esc(p.outside_mcp_explanation)}</p><table><thead><tr><th>Tool</th><th>Calls</th><th>Seconds</th><th>Errors</th></tr></thead><tbody>${Object.entries(p.mcp||{}).map(([name,v])=>`<tr><td>${esc(name)}</td><td>${esc(v.calls)}</td><td>${esc(v.seconds)}</td><td>${esc(v.errors)}</td></tr>`).join('')}</tbody></table></details>`;
}
function reviewRecord(report) {
  const r=report.record||{}, fields=[['Failure threshold',report.failure_threshold],['CLI exit code',r.exit_code],['Findings source',report.findings_source],['Provider',r.provider],['Model',r.model],['Agent verdict (diagnostic)',r.verdict],['Blast radius',r.blast_radius],['Model attempts',r.attempts],['Tokens',r.tokens],['Cost',r.cost],['LLM timing',r.timing],['Container wall time',r.container_seconds?`${r.container_seconds}s`:null],['Tool calls',r.tool_calls],['Tool retries',r.tool_retries],['Review image',r.image]];
  return `<details><summary>Review run record and coverage</summary><dl>${fields.map(([name,value])=>meta(name,esc(value??'Not recorded'))).join('')}</dl><p>File reads do not prove complete hunk coverage.</p><h4>Changed files</h4><pre>${esc((r.files_changed||[]).join('\n')||'Not recorded')}</pre><h4>Files recorded as read</h4><pre>${esc((r.files_read||[]).join('\n')||'Not recorded')}</pre></details>`;
}
function paintRun(r) {
  $('run-title').textContent = r.title || r.repo + ' #' + r.pr;
  replaceHTML($('run-summary'), prLinks.prLink(r.repo, r.pr) + ' · Attempt ' + esc(r.attempt || 1) +
    ' · <code>' + esc(r.head?.slice(0,8) || 'Unrecorded commit') + '</code> ' + badge(r.state) +
    (r.message ? '<p>' + esc(r.message) + '</p>' : '') +
    (r.publish_error ? '<p>GitHub reporting: ' + esc(r.publish_error) + '</p>' : ''));
  replaceHTML($('run-metadata'),meta('Run / attempt',`${esc(r.id)} / ${r.attempt}`)+meta('Retry budget',`${r.retries_remaining} left · ${r.max_attempts} total attempts per PR revision`)+meta('Branch / actor',`${esc(r.branch||'—')} / ${esc(r.actor||'—')}`)+meta('Event / runner',`pull_request / ${esc(state.host||'configured worker')} · Docker`)+meta('Created',date(r.created))+meta('Started',date(r.started))+meta('Finished',date(r.finished))+meta('Queue / elapsed',`${r.started?elapsed(r.started-r.created):'Waiting'} / ${duration(r)}`)+meta('CPU / peak memory',`${r.usage?.samples?fixed(r.usage.cpu_seconds/60)+' core-min':'Not measured'} / ${memory(r.usage?.peak_memory_bytes)}`)+meta('Parallel jobs / resource limit',`${r.job_parallelism} / ${r.execution?.cpus_per_run||'—'} CPUs · ${r.execution?.memory_gb_per_run||'—'} GiB`)+meta('Review time limit',`${(r.review_timeout || 0)/60} minutes`)+meta('GitHub authentication',r.github_auth==='gh'?'Host gh login (CI only)':'No token in CI')+meta('Repository reporting method',esc(r.reporting))+meta('Head commit',esc(r.head))+meta('Base commit',esc(r.base))+meta('Workflow definitions',(r.workflow_sources||[]).map(w=>`${esc(w.path)}<br>${w.version?'Local v'+w.version:'GitHub base'} · ${esc(w.source_ref.slice(0,12))}`).join('<br>')||'Review only'));
  replaceHTML($('run-steps'),`<div class="table-wrap"><table><thead><tr><th>Check</th><th>Status</th><th>Started</th><th>Finished</th><th>Duration</th><th>Detail</th></tr></thead><tbody>${(r.steps||[]).map(s=>`<tr><td>${esc(s.name)}</td><td>${badge(s.state)}</td><td>${date(s.started)}</td><td>${date(s.finished)}</td><td>${s.started?elapsed((s.finished||Date.now()/1000)-s.started):'—'}</td><td>${esc(s.message)}</td></tr>`).join('')}</tbody></table></div>`);
}
function paintReports(reports) {
  replaceHTML($('run-reports'),Object.entries(reports).map(([kind,report])=>`<section data-report="${esc(kind)}"><h3>${kind==='ci'?'CI result':'mergeCraft review'} · ${esc(report.result_label||report.state)}</h3>${report.policy_adjustment?'<p>This legacy result was re-evaluated from retained evidence; CI was not rerun.</p>':''}${kind==='ci'?ciJobs(report):report.findings_source==='evidence'?'<p>Recovered entries from retained evidence; draft/final entries may overlap. Recovery does not establish review completion.</p>':report.findings_source==='unavailable'?'<p>Findings unavailable; missing evidence is not a clean review.</p>':report.findings_source==='primary'&&!report.findings.length?'<p>No change-scoped findings in the available primary report. This alone is not an approval.</p>':''}${report.findings.map(f=>`<article><h4>${esc(f.severity)} · ${esc(f.path)}:${esc(f.start_line)}</h4><p>${esc(f.message)}</p>${f.evidence.map(e=>`<p>${esc(e)}</p>`).join('')}${f.remediation?`<p><strong>Suggested fix:</strong> ${esc(f.remediation)}</p>`:''}</article>`).join('')}${kind==='review'?`${reviewRecord(report)}${reviewProfile(report.record?.profile)}<details><summary>Analyzer results</summary>${(report.analyzers||[]).map(a=>`<p>${esc(a.name)}: ${esc(a.status)}</p>`).join('')}</details><details><summary>Run health · ${(report.run_health||[]).length} advisories</summary>${(report.run_health||[]).map(f=>`<p><strong>${esc(f.severity)}</strong> · ${esc(f.path)}: ${esc(f.message)} ${esc(f.remediation)}</p>`).join('')}</details>${report.narrative?`<details open><summary>Agent review summary</summary><pre>${esc(report.narrative)}</pre></details>`:''}`:''}${report.diagnostics.length?`<details open><summary>Diagnostic details</summary><pre>${esc(report.diagnostics.join('\n'))}</pre></details>`:''}</section>`).join(''));
}
function visibleRunPanels() {
  const panels = ['reports'];
  for (const name of ['artifacts','resources']) if ($('run-' + name + '-panel').open) panels.push(name);
  if ($('run-output-panel').open) panels.push($('log-view').value === 'raw' ? 'log' : 'events');
  return panels;
}
function resetRun(id) {
  $('run-title').textContent = 'Run ' + id.slice(0,8);
  for (const name of ['run-summary','run-metadata','run-steps','run-reports','run-artifacts','run-resources','run-log','run-events','log-feedback']) $(name).replaceChildren();
  for (const panel of $('run-detail').querySelectorAll('details')) panel.open = false;
  $('run-detail').scrollTop = 0;
  $('log-view').value = 'structured';
  $('log-filter').value = '';
  logEvents = [];
  renderEvents();
}
function updateRunOutput() {
  renderEvents();
  if ($('run-output-panel').open) investigator.panel($('log-view').value === 'raw' ? 'log' : 'events');
}
const investigator = runInspector({get:$, api, refreshDashboard:refresh, visiblePanels:visibleRunPanels, paint:{
  reset:resetRun, record:paintRun, reports:paintReports, resources:resourceChart,
  artifacts(files, r) {
    replaceHTML($('run-artifacts'), files.map(f => `<p><a class="text-button" href="/api/runs/${encodeURIComponent(r.id)}/artifact?path=${encodeURIComponent(f.path)}">${esc(f.path)} (${Math.ceil(f.bytes/1024)} KB)</a></p>`).join('') || '<p>No retained artifacts.</p>');
  },
  events(rows) { logEvents = rows; renderEvents(); },
  log(text) {
    const pre = $('run-log'), bottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
    if (pre.textContent !== text) pre.textContent = text;
    if (bottom) pre.scrollTop = pre.scrollHeight;
  },
}});
function refreshRun() { return investigator.refresh(); }
for (const panel of $('run-detail').querySelectorAll('[data-panel]')) {
  panel.addEventListener('toggle', () => { if (panel.open) investigator.panel(panel.dataset.panel); });
}
$('run-output-panel').addEventListener('toggle', updateRunOutput);
function renderEvents() {
  const raw=$('log-view').value==='raw',q=$('log-filter').value.toLowerCase();$('run-log').hidden=!raw;$('run-events').hidden=raw;
  const rows=logEvents.filter(e=>[e.phase,e.job,e.level,e.message].join(' ').toLowerCase().includes(q));
  const el=$('run-events'),bottom=el.scrollTop+el.clientHeight>=el.scrollHeight-40;
  replaceHTML(el,rows.length?`<table><thead><tr><th>Timestamp</th><th>Phase</th><th>Job</th><th>Level</th><th>Message</th></tr></thead><tbody>${rows.map(e=>`<tr><td>${date(e.timestamp)}</td><td>${esc(e.phase)}</td><td>${esc(e.job||'—')}</td><td>${badge(e.level)}</td><td>${esc(e.message)}</td></tr>`).join('')}</tbody></table>`:'<p class="muted">No structured lines yet. Historical runs are available in Raw output and Export.</p>');
  if(bottom)el.scrollTop=el.scrollHeight;
}
function resourceChart(samples) {
  if(!samples.length){replaceHTML($('run-resources'),'<p class="muted">Resource sampling begins when a worker container starts. Older runs have no resource measurements.</p>');return;}
  const max=Math.max(100,...samples.map(s=>s.cpu_percent)),start=samples[0].timestamp,end=samples.at(-1).timestamp;
  const points=samples.map(s=>`${20+(s.timestamp-start)/Math.max(1,end-start)*960},${105-s.cpu_percent/max*90}`).join(' ');
  replaceHTML($('run-resources'),`<h3>CPU over time · ${samples.length} samples</h3><svg class="resource-chart" viewBox="0 0 1000 120" role="img" aria-label="Sampled CPU usage, peak ${fixed(max)} percent; 100 percent is one CPU core"><polyline points="${points}" fill="none" stroke="currentColor" stroke-width="2"/><line x1="20" x2="980" y1="105" y2="105" stroke="#344259"/></svg><p class="muted">${date(start)} → ${date(end)} · ${fixed(max)}% chart maximum (100% = 1 CPU core). Samples about every 5 seconds.</p>`);
}
async function loadExecution() {
  loadUpdate();
  api('/auto-merge').then(data=>{$('auto-merge-interval').value=data.settings.interval_seconds;}).catch(e=>{$('auto-merge-saved').textContent=e.message;});
  const data=await api('/execution'),s=data.settings,c=data.capacity;
  $('max-runs').value=s.max_parallel_runs;$('max-retries').value=s.max_retries;$('run-cpus').value=s.cpus_per_run;$('run-memory').value=s.memory_gb_per_run;$('queue-paused').checked=s.paused;
  $('host-capacity').textContent=c.cpus?`${state.host||'Configured worker'}: ${c.cpus} logical CPUs · ${c.memory_gb} GiB RAM. The scheduler reserves up to 2 CPUs and 4 GiB for the host where capacity permits. CI and review share each run’s total limit. Parallel review reserves up to 2 CPUs / 4 GiB (at most one quarter of each limit); CI gets the rest.`:'Reading host capacity…';capacityPlan();
}
let updateTimer=null;
const shortSha = sha => sha ? sha.slice(0,7) : 'unknown';
async function loadUpdate() {
  clearTimeout(updateTimer); updateTimer=null;
  let data;
  try {data=await api('/update');}
  catch(error) {
    $('update-status').textContent=`Waiting for my-ci to respond: ${error.message}`; $('update-now').disabled=true;
    if(currentView==='execution') updateTimer=setTimeout(loadUpdate,5000);
    return;
  }
  const u=data.update||{}, latest=data.latest||{}, active=['requested','running'].includes(u.state);
  const current=data.current?`<code>${esc(shortSha(data.current))}</code>`:'an unrecorded build';
  const upstream=latest.sha?`<a href="${esc(latest.url)}" target="_blank" rel="noreferrer"><code>${esc(shortSha(latest.sha))}</code></a> ${esc(latest.message)} · ${date(latest.date)}`:esc(latest.error||'unknown');
  const upToDate=Boolean(data.current&&latest.sha&&data.current===latest.sha);
  $('update-versions').innerHTML=`Running ${current}. Latest on ${esc(latest.repo||'upstream')}@${esc(latest.branch||'main')}: ${upstream}.${upToDate?' This deployment is up to date.':''}`;
  const status={
    requested:`Update requested ${date(u.requested)}. New runs are paused until it finishes; waiting for ${data.active_runs} active run${data.active_runs===1?'':'s'} to finish.`,
    running:`Updating since ${date(u.started)}: pulling, rebuilding and restarting my-ci. The dashboard disconnects for about a minute.`,
    succeeded:`Last update finished ${date(u.finished)}${u.to?`: now at ${esc(shortSha(u.to))}`:''}.`,
    failed:`Last update failed ${date(u.finished)}: ${esc(u.error||'see the log')}. Runs have resumed.`,
    cancelled:`Update cancelled ${date(u.finished)}.`,
  }[u.state];
  $('update-status').innerHTML=[status,data.unavailable&&!active?esc(data.unavailable):''].filter(Boolean).join(' ');
  $('update-now').disabled=active||Boolean(data.unavailable)||upToDate;
  $('update-now').textContent=upToDate?'Up to date':'Update to latest';
  $('update-cancel').hidden=u.state!=='requested';
  $('update-log-box').hidden=!u.log; $('update-log').textContent=u.log||'';
  if(active&&currentView==='execution') updateTimer=setTimeout(loadUpdate,5000);
}
let executionRevision = 0, pendingRunLimit = null;
function renderRunLimit() {
  const {max_parallel_runs: limit, paused} = state.execution;
  if (limit == null) return;
  const pending = pendingRunLimit != null && pendingRunLimit !== limit;
  $('parallel-summary').textContent = [
    `Limit: ${limit} simultaneous PR run${limit === 1 ? '' : 's'}`,
    paused && 'queue paused',
    pending && `unsaved limit: ${pendingRunLimit}`,
  ].filter(Boolean).join(' · ');
}
function capacityPlan() {$('capacity-plan').textContent=`At full concurrency: up to ${Number($('max-runs').value)*Number($('run-cpus').value)} CPU cores and ${Number($('max-runs').value)*Number($('run-memory').value)} GiB allocated across workers. These are limits, not measured usage.`;}
async function loadAnalytics() {
  const data=await api(`/analytics?days=${$('analytics-days').value}`),t=data.totals;
  replaceHTML($('analytics-metrics'),[['Runs',t.runs,`${t.success} passed · ${t.failure} failed/blocked`],['Run minutes',fixed(t.minutes),'Elapsed time summed across runs'],['CPU core-minutes',fixed(t.cpu_minutes),`${t.measured_runs} runs measured`],['Peak memory',memory(t.peak_memory_bytes),'Largest sampled single-run usage']].map(([label,value,detail])=>`<article><span>${label}</span><strong>${value}</strong><small>${detail}</small></article>`).join(''));
  $('analytics-note').textContent=data.measurement;
  const max=Math.max(1,...data.daily.map(d=>d.minutes));
  replaceHTML($('analytics-chart'),data.daily.length?data.daily.map(d=>`<div class="chart-row"><span>${d.day}</span><meter min="0" max="${max}" value="${d.minutes}" aria-label="${d.day}: ${fixed(d.minutes)} run minutes"></meter><span>${fixed(d.minutes)} min</span></div>`).join(''):'<p class="muted">Usage appears as new runs execute. Historical compute usage cannot be reconstructed.</p>');
  replaceHTML($('analytics-repos'),`<div class="table-wrap"><table><thead><tr><th>Repository</th><th>Runs</th><th>Passed</th><th>Failed / blocked</th><th>Run minutes</th><th>CPU core-minutes</th><th>Peak memory</th><th>Measured runs</th></tr></thead><tbody>${data.repositories.map(r=>`<tr><td>${esc(r.repo)}</td><td>${r.runs}</td><td>${r.success}</td><td>${r.failure}</td><td>${fixed(r.minutes)}</td><td>${fixed(r.cpu_minutes)}</td><td>${memory(r.peak_memory_bytes)}</td><td>${r.measured_runs}</td></tr>`).join('')}</tbody></table></div>`);
}
let timelineRequest = 0, logCursors = [''], logNextPage = null;
const logSourceLabels = {run:'Workflow', dashboard:'Dashboard', worker:'Worker', update:'Update'};
const logLevelClasses = {debug:'', info:'running', success:'success', warning:'blocked', error:'error'};

async function loadTimeline({resetPage = false} = {}) {
  if (resetPage) logCursors = [''];
  const request = ++timelineRequest;
  const status = $('logs-page-status'), table = $('logs-event-table'), controls = $('logs-page-controls');
  logNextPage = null;
  controls.hidden = table.hidden = true;
  status.textContent = 'Loading log events…';
  try {
    const params = new URLSearchParams();
    const source = $('logs-source').value;
    const run = $('logs-run').value;
    params.set('source', source);
    if (source === 'run' && run) params.set('run', run);
    if (logCursors.at(-1)) params.set('before', logCursors.at(-1));
    for (const [key,value] of new FormData($('logs-filters'))) {
      if (value.trim()) params.set(key, value.trim());
    }
    const data = await api('/logs/events?' + params);
    if (request !== timelineRequest || $('logs-mode').value !== 'structured') return;
    const {events, next} = data;
    logNextPage = next;
    $('logs-newer-events').disabled = logCursors.length < 2;
    $('logs-older-events').disabled = !next;
    controls.hidden = !next && logCursors.length === 1;
    status.textContent = events.length ? `${events.length} log event${events.length === 1 ? '' : 's'}` :
      next ? 'No matches in this range. Search older events to continue.' : 'No matching log events.';
    if (!events.length) return;
    replaceHTML(table, `<table><thead><tr><th scope="col">Time</th><th scope="col">Level</th><th scope="col">Source</th><th scope="col">Tags</th><th scope="col">PR</th><th scope="col">Run / merge</th><th scope="col">Message</th></tr></thead><tbody>${events.map(entry => {
      const tags = [entry.tag, entry.phase, entry.job].filter(Boolean);
      const pr = entry.pr && entry.repo ? prLinks.prLink(entry.repo, entry.pr) : esc(entry.repo || '—');
      const run = entry.run ? `${entry.attempt ? 'Attempt ' + esc(entry.attempt) : 'Run'} <code title="${esc(entry.run)}">${esc(entry.run.slice(0,8))}</code>` :
        entry.tag === 'merge' && entry.pr ? `Merge #${esc(entry.pr)}${entry.merge ? ` <code title="${esc(entry.merge)}">${esc(entry.merge.slice(0,12))}</code>` : ''}` : '—';
      return `<tr><td>${esc(date(entry.timestamp))}</td><td><span class="badge ${esc(logLevelClasses[entry.level] || '')}">${esc(entry.level)}</span></td><td>${esc(logSourceLabels[entry.source] || entry.source)}</td><td>${tags.map(tag => `<span class="log-tag">${esc(tag)}</span>`).join(' ')}</td><td>${pr}</td><td>${run}</td><td class="log-message">${esc(entry.message)}</td></tr>`;
    }).join('')}</tbody></table>`);
    table.hidden = false;
  } catch (error) {
    if (request === timelineRequest) status.textContent = `Unable to load log events. ${error.message}`;
  }
}

let logsRequest = 0, logsOffset = 0, logDownloadPath = null;
async function loadLogs({reloadRuns = false} = {}) {
  const request = ++logsRequest, source = $('logs-source').value;
  const runPicker = $('logs-run'), download = $('logs-download'), status = $('logs-status');
  const output = $('logs-output'), copy = $('logs-copy'), structured = $('logs-mode').value === 'structured';
  $('logs-filters').hidden = $('logs-timeline').hidden = !structured;
  $('logs-runs').hidden = source !== 'run';
  $('logs-pr-link').replaceChildren();
  logDownloadPath = null;
  copy.disabled = true;
  download.hidden = output.hidden = true;
  status.textContent = structured ? '' : 'Loading logs…';
  try {
    if (source === 'run' && reloadRuns) {
      $('logs-prev').disabled = $('logs-next').disabled = true;
      runPicker.disabled = true;
      const selected = runPicker.value;
      const page = await api(`/logs/runs?offset=${logsOffset}`);
      if (request !== logsRequest) return;
      runPicker.replaceChildren(new Option('All workflow runs', ''), ...page.runs.map(run => {
        const option = new Option(`${run.repo} #${run.pr} · attempt ${run.attempt} · ${date(run.created)}`, run.id);
        option.dataset.repo = run.repo;
        option.dataset.pr = run.pr;
        return option;
      }));
      if (page.runs.some(run => run.id === selected)) runPicker.value = selected;
      runPicker.disabled = !page.runs.length;
      $('logs-prev').disabled = !logsOffset;
      $('logs-next').disabled = !page.more;
    }
    if (structured) await loadTimeline({resetPage:true});
    if (request !== logsRequest) return;
    if (source === 'run' && !runPicker.value) {
      if (!structured) status.textContent = 'Select an individual workflow run to view its raw output.';
      return;
    }
    if (source === 'run') {
      const {repo, pr} = runPicker.selectedOptions[0].dataset;
      $('logs-pr-link').innerHTML = prLinks.prLink(repo, pr);
    }
    const paths = logPaths(source === 'service' ? 'all' : source, runPicker.value);
    if (!paths) throw new Error('Invalid log source');
    if (structured) {
      logDownloadPath = paths.download;
      download.href = logDownloadPath;
      download.hidden = copy.disabled = false;
      return;
    }
    const preview = await api(paths.preview);
    if (request !== logsRequest) return;
    const log = source === 'run' ? preview : preview.text;
    if (!log || log === 'Waiting for worker…') {
      status.textContent = 'No retained log output for this source.';
      return;
    }
    output.textContent = log;
    output.hidden = false;
    output.scrollTop = source === 'all' ? 0 : output.scrollHeight;
    logDownloadPath = paths.download;
    download.href = logDownloadPath;
    download.hidden = copy.disabled = false;
    status.textContent = preview.truncated ? 'Older output is available in the full log.' : '';
  } catch (error) {
    if (request === logsRequest) status.textContent = `Unable to load logs. ${error.message}`;
  }
}
$('logs-mode').addEventListener('change', () => loadLogs());
$('logs-filters').addEventListener('submit', event => { event.preventDefault(); loadTimeline({resetPage:true}); });
$('logs-filters').addEventListener('reset', () => setTimeout(() => loadTimeline({resetPage:true}),0));
$('logs-newer-events').addEventListener('click', () => { if (logCursors.length > 1) {logCursors.pop(); loadTimeline();} });
$('logs-older-events').addEventListener('click', () => { if (logNextPage) {logCursors.push(logNextPage); loadTimeline();} });
$('logs-refresh').addEventListener('click', () => loadLogs({reloadRuns:true}));
$('logs-source').addEventListener('change', () => { logsOffset = 0; loadLogs({reloadRuns:true}); });
$('logs-run').addEventListener('change', () => loadLogs());
$('logs-prev').addEventListener('click', () => { logsOffset -= 50; loadLogs({reloadRuns:true}); });
$('logs-next').addEventListener('click', () => { logsOffset += 50; loadLogs({reloadRuns:true}); });
$('logs-copy').addEventListener('click', async () => {
  const request = logsRequest, path = logDownloadPath;
  if (!path) return;
  try {
    const readLog = async () => {
      const response = await fetch(path);
      if (!response.ok) throw new Error(`Request failed (${response.status})`);
      return response.text();
    };
    if (navigator.clipboard?.write && typeof ClipboardItem !== 'undefined') {
      await navigator.clipboard.write([new ClipboardItem({'text/plain':readLog().then(
        value => new Blob([value], {type:'text/plain'})
      )})]);
    } else {
      await navigator.clipboard.writeText(await readLog());
    }
    if (request === logsRequest) $('logs-status').textContent = 'Full retained log copied.';
  } catch (error) {
    if (request === logsRequest) $('logs-status').textContent = `Copy failed. ${error.message}. Use Download .log.`;
  }
});
document.addEventListener('click',async e=>{const target=e.target.closest('button');if(!target)return;try{
  if(target.dataset.view)await navigate(target.dataset.view);
  if(target.dataset.close)$(target.dataset.close).close();
  if(target.dataset.repo)await configure(target.dataset.repo);
  if(target.dataset.run)await navigate(currentView,target.dataset.run,target);
  if(target.dataset.editWorkflow)await openEditor(target.dataset.editWorkflow);
  if(target.dataset.removeVariable)target.closest('.variable-row').remove();
  if(target.dataset.deleteSecret){const[scope,name]=target.dataset.deleteSecret.split(':');await api(`/repos/${selectedRepo.name}/secrets/${scope}/${name}`,{method:'DELETE'});selectedRepo.secrets=selectedRepo.secrets.filter(s=>s!==target.dataset.deleteSecret);renderSecrets();credentialChoices();}
}catch(e){notice(e.message);}});
$('menu-toggle').addEventListener('click', () => {
  const open = $('primary-nav').classList.toggle('open');
  $('menu-toggle').setAttribute('aria-expanded',String(open));
});
bindRunFilters('run','history-reset','all-runs',historySort,filterRuns);
bindRunFilters('overview','overview-reset','recent-runs',overviewSort,renderOverviewRuns,()=>!!selectionAction);
for(const mode of ['open','closed'])$('prs-'+mode).addEventListener('click',async()=>{
  if(prMode===mode)return;
  mergePopover.hidePopover();
  prMode=mode;openPRs=[];prSynced=0;
  updatePRMode();
  await loadPRs();
});
function updatePRMode() {
  for (const mode of ['open','closed']) $('prs-'+mode).setAttribute('aria-pressed',String(mode === prMode));
  $('pr-title').textContent=prMode === 'open' ? 'Open pull requests' : 'Closed & merged pull requests';
  $('pr-summary').textContent='Loading…';
  $('pr-errors').textContent='';
  updatePanel($('pr-list'),'');
  $('pr-inspector').hidden=true;
}
for (const id of ['pr-repo', 'pr-status', 'pr-result']) $(id).addEventListener('change', filterPRs);
bindPeriodFilter('pr', filterPRs);
$('pr-reset').addEventListener('click', () => {
  for (const id of ['pr-search', 'pr-repo', 'pr-status', 'pr-result']) $(id).value = '';
  resetPeriodFilter('pr');
  prSort = 'updated';
  prDirection = 'desc';
  filterPRs();
});
$('pr-list').addEventListener('click', event => {
  const button = event.target.closest('[data-pull]');
  if (!button) return;
  selectedPRKey = button.dataset.pull;
  filterPRs();
  if (matchMedia('(max-width:760px)').matches) $('pr-inspector').querySelector('h2').focus();
});
$('pr-inspector').addEventListener('click', event => {
  const pause = event.target.closest('[data-pr-action]'), merge = event.target.closest('[data-merge]');
  if (pause) changePRPause(pause);
  if (merge) showMergeMethods(merge);
});
mergePopover.addEventListener('toggle', () => {
  if (!mergePopover.matches(':popover-open')) mergeTrigger?.setAttribute('aria-expanded', 'false');
});
mergePopover.addEventListener('click', e => {
  const method = e.target.closest('[data-method]')?.dataset.method;
  if (!method || !mergeTrigger) return;
  mergePopover.hidePopover();
  mergeTrigger.focus();
  openMerge(mergeTrigger.dataset.merge, method);
});
$('merge-confirm').addEventListener('click', async () => {
  if (!mergeTarget || mergeInFlight) return;
  const {pr, method} = mergeTarget;
  mergeInFlight = true;
  $('merge-confirm').disabled = true;
  $('merge-result').textContent = 'Merging…';
  try {
    await api(`/repos/${pr.repo}/prs/${pr.number}/merge`, {method: 'POST', body: JSON.stringify({sha: pr.head, method})});
    $('merge-dialog').close();
    notice(`Merged ${pr.repo} #${pr.number}.`);
    await loadPRs();
  } catch (e) {
    if ($('merge-dialog').open) $('merge-result').textContent = e.message;
    else notice(e.message);
  } finally {
    mergeInFlight = false;
    $('merge-confirm').disabled = false;
  }
});
$('search').addEventListener('input',filterRepos);$('pr-search').addEventListener('input',filterPRs);
$('add-variable').addEventListener('click',()=>addVariable());
$('apply-vars').addEventListener('click',()=>{try{const v=JSON.parse($('repo-vars').value);if(!v||Array.isArray(v)||typeof v!=='object'||Object.values(v).some(x=>typeof x!=='string'))throw new Error('Use a JSON object with string values, for example {"RUN_CODEQL":"false"}.');variableRows(v);}catch(e){notice(e.message);}});
$('settings-form').addEventListener('submit',async e=>{e.preventDefault();try{const watch=$('repo-watch-only').checked,config={watch_only:watch,github_actions_pause:$('repo-hosted-pause').checked,enabled:!watch&&$('repo-enabled').checked,run_bot_prs:$('repo-run-bot-prs').checked,publish_workflow_review:$('repo-publish-workflow-review').checked,review:mergecraft()&&$('repo-review').checked,review_failure_threshold:$('repo-review-threshold').value,auto_merge:{enabled:$('repo-auto-merge').checked,label:$('repo-auto-merge-label').value.trim()||'execution-files',path_prefix:$('repo-auto-merge-prefix').value.trim(),method:$('repo-auto-merge-method').value,delete_branch:$('repo-auto-merge-delete-branch').checked},github_auth:$('repo-github-auth').value,workflows:workflowsToSave({saved:selectedRepo.config.workflows||[],choices:workflowChoices,checked:selectedWorkflows(),loaded:workflowsLoaded}),variables:variables(),timeout:Number($('repo-timeout').value)*60,review_timeout:Number($('repo-review-timeout').value)*60,review_token_ceiling:$('repo-review-token-ceiling').value===''?null:Number($('repo-review-token-ceiling').value),job_parallelism:Number($('repo-parallel').value),...(mergecraft()&&!watch?pipeline.payload():{})};await api(`/repos/${selectedRepo.name}`,{method:'PUT',body:JSON.stringify(config)});$('settings').close();notice(watch?`Watching ${selectedRepo.name}. Its PRs and GitHub CI appear on the PRs page after the next sync, within a few seconds; nothing runs on this worker.`:'Settings saved. Existing runs keep their snapshot; Retry uses your latest configuration.');await refresh();}catch(e){notice(e.message);}});
$('secret-choice').addEventListener('change',credentialHelp);$('workflow-options').addEventListener('change',credentialChoices);
async function saveCredential(scope,name,valueInput) {
  const repo=selectedRepo;
  await api(`/repos/${repo.name}/secrets`,{method:'PUT',body:JSON.stringify({scope,name,value:valueInput.value})});
  if(repo!==selectedRepo)return;
  valueInput.value='';repo.secrets=[...new Set([...repo.secrets,`${scope}:${name}`])];
  renderSecrets();credentialChoices();notice('Credential saved.');
}
$('secret-form').addEventListener('submit',async e=>{e.preventDefault();try{await saveCredential('ci',$('secret-choice').value==='custom'?$('secret-name').value:$('secret-choice').value,$('secret-value'));}catch(err){notice(err.message);}});
$('base-secret-form').addEventListener('submit',async e=>{e.preventDefault();try{await saveCredential('review',$('base-secret-name').value,$('base-secret-value'));}catch(err){notice(err.message);}});
$('settings').addEventListener('close',()=>{pipeline.reset();$('secret-value').value='';$('base-secret-value').value='';$('base-secret-name').value='';});
$('workflow-save').addEventListener('click',async()=>{try{const result=await api(`/repos/${editor.repo}/workflow`,{method:'PUT',body:JSON.stringify({path:editor.path,content:$('workflow-yaml').value,source_ref:editor.source_ref,expected_version:editor.expected_version})});editor.expected_version=result.version;editor.version=result.version;editor.content=$('workflow-yaml').value;renderEditor(editor);$('editor-version').options[0].textContent='Active local v'+result.version;$('editor-version').value='current';$('editor-result').textContent=`Saved local v${result.version}. GitHub is unchanged. New runs will use this version when the workflow is selected.`;await loadWorkflowChoices(selectedWorkflows());}catch(e){$('editor-result').textContent=e.message;}});
$('workflow-reset').addEventListener('click',async()=>{try{
  const local=editor.path.startsWith('local:');
  if(local&&!confirm(`Delete ${editor.path}? It is unselected in this repository's saved settings. Runs that already used it keep their copy.`))return;
  await api(`/repos/${editor.repo}/workflow?path=${encodeURIComponent(editor.path)}`,{method:'DELETE'});$('workflow-editor').close();
  if(local&&selectedRepo)selectedRepo.config.workflows=(selectedRepo.config.workflows||[]).filter(p=>p!==editor.path);
  await loadWorkflowChoices(selectedWorkflows().filter(p=>p!==editor.path));
  notice(local?`Deleted ${editor.path}.`:'Future runs use the GitHub base workflow again. Local revision history is retained.');
}catch(e){$('editor-result').textContent=e.message;}});
$('editor-version').addEventListener('change',async()=>{try{const v=$('editor-version').value;if(v==='current'){renderEditor(editor);return;}const data=await api(`/repos/${editor.repo}/workflow?path=${encodeURIComponent(editor.path)}&version=${v}`);renderEditor(data);}catch(e){$('editor-result').textContent=e.message;}});
$('log-view').addEventListener('change',updateRunOutput);$('log-filter').addEventListener('input',renderEvents);
$('sync').addEventListener('click',async()=>{try{await api('/sync',{method:'POST'});notice('Checking GitHub now: new repositories and pull requests appear within a few seconds. This happens on its own every 60 seconds for PRs and every 10 minutes for repositories.');}catch(e){notice(e.message);}});
const pendingHistoryPRs = new Set();
function renderHistoryActions() {
  const actions = historyRunActions(selectionRuns(), state.repos, pendingHistoryPRs);
  for (const view of $('all-runs').querySelectorAll('button[data-run]')) {
    const runId = view.dataset.run;
    const {kind, label, disabled, title, ariaLabel} = actions.get(runId);
    const action = document.createElement('button');
    action.type = 'button';
    action.className = kind === 'cancel' ? 'button danger' : 'button';
    action.textContent = label;
    action.setAttribute('aria-label', ariaLabel);
    action.dataset.historyAction = kind;
    action.dataset.runId = runId;
    action.disabled = disabled;
    action.title = title;
    const group = document.createElement('div');
    group.className = 'button-row';
    view.replaceWith(group);
    group.append(view, action);
  }
}
$('all-runs').addEventListener('click', async event => {
  const button = event.target.closest('[data-history-action]');
  if (!button || button.disabled) return;
  const run = state.runs.find(item => item.id === button.dataset.runId);
  if (!run) return;
  const key = `${run.repo}#${run.pr}`;
  if (pendingHistoryPRs.has(key)) return;
  const action = button.dataset.historyAction;
  pendingHistoryPRs.add(key);
  filterRuns();
  try {
    await api(`/runs/${run.id}/${action}`, {method:'POST'});
    notice(action === 'cancel' ? `Stop requested for ${key} (attempt ${run.attempt || 1}).` : `Queued a new run for ${key}.`);
    await refresh();
  } catch (error) {
    notice(error.message);
  } finally {
    pendingHistoryPRs.delete(key);
    filterRuns();
  }
});
$('execution-form').addEventListener('input',capacityPlan);
$('update-now').addEventListener('click',async()=>{
  if(!confirm('Update my-ci to the latest upstream commit? New runs pause, active runs finish first, then the dashboard and worker rebuild and restart.')) return;
  try {await api('/update',{method:'POST'}); notice('');} catch(error) {notice(error.message);}
  await loadUpdate();
});
$('update-cancel').addEventListener('click',async()=>{
  try {await api('/update',{method:'DELETE'}); notice('');} catch(error) {notice(error.message);}
  await loadUpdate();
});
$('max-runs').addEventListener('change', () => {
  pendingRunLimit = Number($('max-runs').value);
  renderRunLimit();
});
$('execution-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.currentTarget.querySelector('button');
  if (button.disabled) return;
  const settings = {
    max_parallel_runs: Number($('max-runs').value),
    max_retries: Number($('max-retries').value),
    cpus_per_run: Number($('run-cpus').value),
    memory_gb_per_run: Number($('run-memory').value),
    paused: $('queue-paused').checked,
  };
  button.disabled = true;
  try {
    const saved = await api('/execution', {method:'PUT', body:JSON.stringify(settings)});
    executionRevision++;
    state.execution = saved.settings;
    if (pendingRunLimit === saved.settings.max_parallel_runs) pendingRunLimit = null;
    renderRunLimit();
    $('execution-result').textContent = 'Saved. New containers start on demand within these limits.';
  } catch (error) {
    $('execution-result').textContent = error.message;
  } finally {
    button.disabled = false;
  }
});
$('auto-merge-form').addEventListener('submit', async event => {
  event.preventDefault();
  try {
    const saved = await api('/auto-merge', {method:'PUT', body:JSON.stringify({interval_seconds:Number($('auto-merge-interval').value)})});
    $('auto-merge-interval').value = saved.settings.interval_seconds;
    $('auto-merge-saved').textContent = `Saved. The worker checks every ${saved.settings.interval_seconds} seconds.`;
  } catch (error) {
    $('auto-merge-saved').textContent = error.message;
  }
});
$('analytics-days').addEventListener('change',()=>loadAnalytics().catch(e=>notice(e.message)));
$('app-form').addEventListener('submit',async e=>{e.preventDefault();try{const file=$('app-key').files[0];if(!file||file.size>20000)throw new Error('Choose a PEM key under 20 KB');const result=await api('/github-app',{method:'PUT',body:JSON.stringify({app_id:$('app-id').value,private_key:await file.text()})});$('app-key').value='';$('app-id').value='';$('app-result').textContent=`Connected ${result.name}. New results are published as Check Runs.`;await refresh();}catch(e){$('app-result').textContent=e.message;}});
function renderPreferences() {
  const app=state.github_app;
  $('reporting-status').innerHTML=app?`<strong>Check Runs via GitHub App ${esc(app.name||'')}</strong> (App ID ${esc(app.app_id)}). Repositories the App is not installed on get a commit status from ${esc(state.login||'the worker\u2019s GitHub login')} instead.`:`<strong>Commit statuses via ${esc(state.login||'the worker\u2019s GitHub login')}.</strong> Each PR gets a <code>my-ci</code> status. No GitHub App is connected, and none is required.`;
  $('app-heading').textContent=app?'Replace or disconnect the GitHub App':'Optional: publish Check Runs with a GitHub App';
  $('app-connect').textContent=app?'Validate & replace App':'Validate & connect App';$('app-disconnect').hidden=!app;
  if(document.activeElement!==$('integration-mergecraft'))$('integration-mergecraft').checked=mergecraft();
  if(document.activeElement!==$('integration-agent-access'))$('integration-agent-access').checked=agentAccess();
  $('agent-access-panel').hidden=!agentAccess();
  if(agentAccess())renderAgentAccess();
}
async function renderAgentAccess(){
  try{
    const info=await api('/agent-access');
    $('agent-access-status').innerHTML=`<strong>HTTP API:</strong> <code>${esc(info.http_base)}</code><br><strong>MCP URL:</strong> <code>${esc(info.mcp_url)}</code><br><span class="muted">${esc(info.tailscale?.summary||'')}</span>`;
    $('agent-mcp-cursor').textContent=JSON.stringify(info.mcp_config_cursor,null,2);
    $('agent-mcp-claude').textContent=JSON.stringify(info.mcp_config_claude,null,2);
    const tokens=await api('/agent-tokens');
    $('agent-token-list').innerHTML=tokens.length?`<table><thead><tr><th>Name</th><th>Scopes</th><th>Created</th><th>Last used</th><th></th></tr></thead><tbody>${tokens.map(t=>`<tr><td>${esc(t.name)}</td><td>${esc((t.scopes||[]).join(', '))}</td><td>${date(t.created)}</td><td>${t.last_used_at?date(t.last_used_at):'—'}</td><td>${t.revoked?'revoked':`<button type="button" class="button danger agent-revoke" data-id="${esc(t.id)}">Revoke</button>`}</td></tr>`).join('')}</tbody></table>`:'<p class="muted">No tokens yet.</p>';
    document.querySelectorAll('.agent-revoke').forEach(b=>b.addEventListener('click',async()=>{if(!confirm('Revoke this token? Agents using it get 401 immediately.'))return;await api('/agent-tokens/'+b.dataset.id,{method:'DELETE'});await renderAgentAccess();}));
  }catch(e){$('agent-access-status').textContent=e.message;}
}
$('integration-agent-access').addEventListener('change',async e=>{
  const on=e.target.checked;e.target.disabled=true;
  try{await api('/integrations',{method:'PUT',body:JSON.stringify({agent_access:on})});
    $('integration-agent-result').textContent=on?'Agent access enabled. Create a token and share the MCP URL only over your tailnet.':'Agent access disabled. API and MCP return 404 for agents.';await refresh();renderPreferences();}
  catch(err){e.target.checked=!on;$('integration-agent-result').textContent=err.message;}
  finally{e.target.disabled=false;}
});
$('agent-token-form').addEventListener('submit',async e=>{
  e.preventDefault();
  const scopes=[...document.querySelectorAll('input[name=agent-scope]:checked')].map(el=>el.value);
  const expires=$('agent-token-expiry').value;
  try{
    const result=await api('/agent-tokens',{method:'POST',body:JSON.stringify({name:$('agent-token-name').value,scopes,expires_days:expires===''?null:Number(expires)})});
    $('agent-token-once').hidden=false;
    $('agent-token-once').innerHTML=`<strong>Copy this token now.</strong> It will not be shown again.<pre>${esc(result.token)}</pre>`;
    $('agent-token-result').textContent='Token created.';
    $('agent-token-name').value='';$('agent-token-expiry').value='';
    await renderAgentAccess();
  }catch(err){$('agent-token-result').textContent=err.message;}
});
$('app-disconnect').addEventListener('click',async()=>{
  if(!confirm('Disconnect the GitHub App? New results are posted as commit statuses with the worker\u2019s GitHub login. Check Runs already published stay on GitHub.'))return;
  try{await api('/github-app',{method:'DELETE'});$('app-result').textContent='Disconnected. New results are posted as commit statuses.';await refresh();}catch(e){$('app-result').textContent=e.message;}
});
$('integration-mergecraft').addEventListener('change',async e=>{
  const on=e.target.checked,using=state.repos.filter(r=>r.config?.review).map(r=>r.name);
  if(!on&&using.length&&!confirm(`Remove mergeCraft? Review is turned off in ${using.join(', ')}. Runs already queued keep their settings.`)){e.target.checked=true;return;}
  e.target.disabled=true;
  try{const result=await api('/integrations',{method:'PUT',body:JSON.stringify({mergecraft:on})});
    $('integration-result').textContent=on?'mergeCraft added. Turn review on per repository in Repositories → Configure.':`mergeCraft removed.${result.review_turned_off.length?' Review turned off in '+result.review_turned_off.join(', ')+'.':''}`;await refresh();}
  catch(err){e.target.checked=!on;$('integration-result').textContent=err.message;}
  finally{e.target.disabled=false;}
});
$('repo-watch-only').addEventListener('change',showLocalSettings);
document.querySelectorAll('input[name=workflow-source]').forEach(el=>el.addEventListener('change',showWorkflowSource));
$('add-file').addEventListener('change',()=>{const file=$('add-file').files[0];if(file&&!$('add-name').value)$('add-name').value=localName(file.name);});
$('add-path').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();$('add-workflow-button').click();}});
$('add-name').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();$('add-workflow-button').click();}});
$('add-workflow-button').addEventListener('click',async()=>{const button=$('add-workflow-button');button.disabled=true;try{await addWorkflow();}catch(e){$('add-workflow-result').textContent=e.message;}finally{button.disabled=false;}});
// Logical run and view navigation. Only investigation filters enter history state.
const filterIds = {
  overview: ['overview-search','overview-repo','overview-result','overview-period','overview-from','overview-through','overview-limit','overview-latest','overview-sort','overview-order'],
  runs: ['run-search','run-repo','run-result','run-period','run-from','run-through'],
  prs: ['pr-search','pr-repo','pr-status','pr-result','pr-period','pr-from','pr-through','pr-sort','pr-order'],
  repositories:['search'], analytics:['analytics-days'],
};
function snapshot(invoker = document.activeElement) {
  const filters = {};
  for (const id of filterIds[currentView] || []) {
    const control = $(id);
    filters[id] = control.type === 'checkbox' ? control.checked : control.value;
  }
  const focus = invoker?.dataset?.focus || '', run = invoker?.dataset?.run || '';
  return {filters, overviewScope, previewId, selectedPRKey, prMode, historySort:{...historySort}, overviewSort:{...overviewSort},
    prSort, prDirection, batchMode, selection:[...selectedRuns], focus, run, scroll:window.scrollY,
    disclosure:!!document.querySelector('#' + currentView + ' .filter-panel[open]')};
}
function saveFilterContext(event) {
  if (routeFrom(location.search).run || !$(currentView).contains(event.target)) return;
  if (!filterIds[currentView]?.includes(event.target.id) &&
      !event.target.closest('[data-scope], [data-preview], [data-pull], [data-sort], .filter-panel, [data-select-run], #batch-controls, #selection-mode')) return;
  history.replaceState({...history.state,dashboardContext:snapshot()},'');
}
for (const event of ['input','change','click']) document.addEventListener(event,saveFilterContext);
function restoreContext(saved) {
  if (!saved) return;
  for (const [id,value] of Object.entries(saved.filters || {})) {
    const control = $(id);
    if (!control) continue;
    if (control.type === 'checkbox') control.checked = value;
    else control.value = value;
  }
  if (currentView === 'overview') {
    overviewScope = saved.overviewScope || 'all'; previewId = saved.previewId;
    batchMode = !!saved.batchMode;
    selectedRuns.clear(); for (const id of saved.selection || []) selectedRuns.add(id);
    Object.assign(overviewSort,saved.overviewSort); updatePeriodFields('overview'); renderOverviewRuns();
  } else if (currentView === 'runs') {
    Object.assign(historySort,saved.historySort); updatePeriodFields('run'); filterRuns();
  } else if (currentView === 'prs') {
    selectedPRKey = saved.selectedPRKey; prSort = saved.prSort; prDirection = saved.prDirection;
    updatePeriodFields('pr'); filterPRs();
  } else if (currentView === 'repositories') filterRepos();
  const filters = document.querySelector('#' + currentView + ' .filter-panel');
  if (filters) filters.open = !!saved.disclosure;
  const container = $(currentView);
  const target = saved.focus && container.querySelector('[data-focus="' + CSS.escape(saved.focus) + '"]') ||
    saved.run && container.querySelector('[data-run="' + CSS.escape(saved.run) + '"]');
  (target || $('heading')).focus({preventScroll:true});
  window.scrollTo(0,saved.scroll || 0);
}
function closeMenus() {
  $('admin-menu').open = false;
  $('primary-nav').classList.remove('open');
  $('menu-toggle').setAttribute('aria-expanded','false');
}
async function applyRoute({initial = false, restore = false} = {}) {
  const {view:name,run} = routeFrom(location.search);
  const saved = history.state?.dashboardContext;
  closeMenus();
  if (!run && $('run-detail').open) $('run-detail').close();
  const change = currentView !== name || initial;
  if (change) {
    if (restore && name === 'prs' && saved?.prMode) {
      prMode = saved.prMode; updatePRMode();
    }
    if (restore && name === 'analytics' && saved?.filters?.['analytics-days']) $('analytics-days').value = saved.filters['analytics-days'];
    await view(name);
    if (routeFrom(location.search).view !== name || routeFrom(location.search).run !== run) return;
  }
  if (run) {
    if (!$('run-detail').open || selectedRun !== run) await openRun(run);
    return;
  }
  if (restore && saved) restoreContext(saved);
  else if (!initial) { $('heading').focus({preventScroll:true}); window.scrollTo(0,0); }
}
async function navigate(name,run = null,invoker) {
  if (!Object.hasOwn(destinations,name)) return;
  const current = routeFrom(location.search);
  if (current.view === name && current.run === run) { closeMenus(); if (!run) $('heading').focus(); return; }
  history.replaceState({...history.state,dashboardContext:snapshot(invoker)},'');
  history.pushState({dashboardRunEntry:!!run},'',routeHref(name,run));
  await applyRoute();
}
document.addEventListener('click', event => {
  const link = event.target.closest('a[data-view],a[data-run]');
  if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  navigate(link.dataset.view || currentView,link.dataset.run || null,link).catch(error => notice(error.message));
});
window.addEventListener('popstate', () => applyRoute({restore:true}).catch(error => notice(error.message)));
$('run-detail').addEventListener('close', () => {
  if ($('run-detail').open || !routeFrom(location.search).run) return;
  if (history.state?.dashboardRunEntry) history.back();
  else {
    history.replaceState({},'',routeHref(currentView));
    applyRoute().catch(error => notice(error.message));
  }
});
$('primary-nav').addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  const mobile = $('primary-nav').classList.contains('open');
  closeMenus();
  (mobile ? $('menu-toggle') : $('admin-menu').querySelector('summary')).focus();
});
document.addEventListener('keydown', event => {
  const disclosure = event.target.closest('.filter-panel[open]');
  if (event.key === 'Escape' && disclosure) {
    disclosure.open = false;
    disclosure.querySelector('summary').focus();
  }
});
document.addEventListener('click', event => {
  const disclosure = document.querySelector('.filter-panel[open]');
  if (disclosure && !disclosure.contains(event.target)) disclosure.open = false;
  if (!$('primary-nav').contains(event.target) && !$('menu-toggle').contains(event.target)) closeMenus();
});
function populateSort(id,columns,value) {
  $(id).replaceChildren(...columns.map(([key,label]) => new Option(label,key)));
  $(id).value = value;
}
populateSort('pr-sort',prColumns,prSort);
populateSort('overview-sort',historyColumns,overviewSort.key);
for (const id of ['pr-sort','pr-order']) $(id).addEventListener('change', () => {
  prSort = $('pr-sort').value; prDirection = $('pr-order').value; filterPRs();
});
for (const id of ['overview-sort','overview-order']) $(id).addEventListener('change', () => {
  Object.assign(overviewSort,{key:$('overview-sort').value,direction:$('overview-order').value}); renderOverviewRuns();
});
$('overview-reset').addEventListener('click', () => {
  overviewScope='all'; $('overview-sort').value=defaultRunSort.key; $('overview-order').value=defaultRunSort.direction;
  renderOverviewRuns();
});
$('pr-reset').addEventListener('click', () => { $('pr-sort').value=prSort; $('pr-order').value=prDirection; });
$('selection-mode').addEventListener('click', () => {
  batchMode=!batchMode; if (!batchMode) selectedRuns.clear(); renderOverviewRuns();
});
$('overview').addEventListener('click',event => {
  const button = event.target.closest('button');
  if (!button) return;
  if (button.dataset.scope && !selectionAction) { overviewScope=button.dataset.scope; renderOverviewRuns(); }
  if (button.dataset.preview) { previewId=button.dataset.preview; renderOverviewRuns(); }
  if (button.dataset.emptyAction === 'clear') $('overview-reset').click();
  if (button.dataset.emptyAction === 'sync') $('sync').click();
});
setInterval(refresh,5000);
try {
  // Fetch shell data once before applying destination-specific filters.
  prepareView(routeFrom(location.search).view);
  await refresh({shellOnly:true});
  await applyRoute({initial:true,restore:true});
} catch (error) { notice(error.message); }

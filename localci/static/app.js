import {helpButton} from './context-help.mjs';
import {confirmAction} from './confirmation.mjs';
import {dataTable, tableCells} from './table-columns.mjs';
import {attemptLedger} from './attempt-ledger.mjs';
import {investigationView} from './investigator-view.mjs';
import {activitySource} from './worklist.mjs';
import {renderActivity, updatePanel} from './activity-view.mjs';
import {mountDecisionLane} from './decisions.mjs';
import {destinations, routeFrom, routeHref} from './navigation.mjs';
import {agentConnections} from './connections.mjs';
import {allocation, usageDays} from './worker-ui.mjs';
import {effectiveMode, modeFlags, runsLocally, modeLabels, automationState, modeDescription} from './repository-ui.mjs';
import {logPaths} from './log-paths.mjs';
import {historyColumns, historyRows} from './history.mjs';
import {availableForRerun, selectedPRs, retrySelected, stoppableRuns, workflowsToSave} from './selection.mjs';
import * as prLinks from './pr-link.mjs';
import {createDashboardApi} from './dashboard-api.mjs';
import {createPoller} from './polling.mjs';
import {historyRunActions} from './selection.mjs';
import {controlSelector, replaceHTML} from './render.mjs';
import {seenBefore} from './failure-memory.mjs';
import {laneView, precedentText, ruleSentence} from './lanes.mjs';
import {MAX_LANES, MAX_MATCHERS, addValues, authorSuggestions, emptyMatcher, labelSuggestions, laneStatus, laneSummary, laneTemplates, prefixSuggestions, splitValues, stagingNote, targetOptions, templateLane} from './lane-editor.mjs';
import {mergecraftPrSummary, reviewThresholdLabel} from './mergecraft-ui.mjs';
import {editorRows, explorer, groupName, reviewersSentence} from './editor-list.mjs';
import {createShell, EDITOR_CONTRACT} from './editor-shell.mjs';
import {externalEvidence, githubNotes, localEvidence, localResult, mergeMethods, mergeReadiness, prColumns, prRows, prState} from './prs.mjs';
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
let mergecraftData = {editor: null, repos: [], rows: [], routeRepo: null, entry: null, selected: null, error: '', request: 0,
  shell: null, frame: null, ready: false, readyTimer: null, frameRepo: null, panelMode: null};
let openPRs = [], prMode = 'open', prRequest = 0;
const defaultRunSort = {key:'created', direction:'desc'};
const historySort = {...defaultRunSort}, overviewSort = {...defaultRunSort};
const selectedRuns = new Set();
let selectionAction = '';
let currentView = 'overview', workflowChoices = [], workflowsLoaded = false, editor = null;
const esc = text => String(text ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const badge = s => `<span class="badge ${esc(s)}">${esc(s)}</span>`;
const date = t => t ? new Date(t*1000).toLocaleString(undefined, {dateStyle:'short',timeStyle:'medium'}) : '—';
const fixed = n => Number(n || 0).toLocaleString(undefined,{maximumFractionDigits:1});
const memory = n => n ? fixed(n / 2**30)+' GiB' : '—';
function elapsed(seconds) { if(seconds == null) return '—'; const s=Math.max(0,Math.floor(seconds)); return `${Math.floor(s/60)}m ${s%60}s`; }
const timingSec = value => value == null ? '—' : elapsed(value);
function duration(run) {
  if (!run.started) return run.state === 'queued' ? 'Awaiting start' : 'Unmeasured';
  const end = run.finished || (run.state === 'running' ? Date.now()/1000 : null);
  return end >= run.started ? elapsed(end - run.started) : 'Unmeasured';
}
let workerError='';
let mergeTarget=null, mergeInFlight=false;
let prSynced = 0, prSort = 'updated', prDirection = 'desc';
function notice(message) {if($('settings').open){$('settings-error').textContent=message;if(message)$('settings-error').scrollIntoView({block:'nearest'});} $('notice').innerHTML=prLinks.linkPRReferences(message); $('notice').hidden=!message;}
function csrfToken(){const match=document.cookie.match(/(?:^|; )myci_csrf=([^;]+)/);return match?decodeURIComponent(match[1]):'';}
const client = createDashboardApi({csrfToken, onExpire: endSession});
const {api} = client;
async function endSession() {
  client.stop();
  dashboardPoll.stop();
  updatePoll.stop();
  const confirmation = $('confirm-action');
  if (confirmation.open) {
    // Cancel the previous action before reusing its modal for the draft warning.
    await new Promise(resolve => {
      confirmation.addEventListener('close', resolve, {once:true});
      confirmation.close('cancel');
    });
  }
  if (mergecraftData.shell?.dirty || pendingRunLimit !== null ||
      (editor && $('workflow-yaml').value !== editor.content) ||
      ($('settings').open && (savingRepo || changedGroups().length))) {
    notice('Session ended. Copy your changes before signing in again.');
    if (!await confirmAction('Discard changes and sign in', 'Your session ended. Leaving this tab will discard unsaved changes.')) return;
    mergecraftDirty(false);
  }
  location.assign('/auth/login');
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
  if(currentView==='preferences' && name!=='preferences') {connections.setActive(false);$('app-key').value='';}
  currentView = name;
  document.querySelectorAll('.view').forEach(el => el.hidden = el.id !== name);
  document.querySelectorAll('#primary-nav a').forEach(el => {
    if (el.dataset.view === name) el.setAttribute('aria-current','page');
    else el.removeAttribute('aria-current');
  });
  $('admin-menu').classList.toggle('current', !!$('admin-menu').querySelector('[aria-current]'));
  $('section-label').textContent = 'Workspace / ' + (name === 'overview' ? 'Overview' : destinations[name]);
  $('heading').textContent = destinations[name];
  showMergecraftLink();
  titlePage();
}
async function view(name, repo = null) {
  if (currentView === 'mergecraft' && name !== 'mergecraft') mergecraftLeave();
  prepareView(name);
  renderCurrentList();
  if (name === 'preferences') renderPreferences();
  if (name === 'logs') await loadLogs({reloadRuns:true});
  if (name === 'prs') return loadPRs();
  if (name === 'lanes') return loadLanes();
  if (name === 'mergecraft') await loadMergecraft(repo);
  if (name === 'execution') await loadExecution();
  if (name === 'analytics') return loadAnalytics();
}
let prRefreshFailed = false;
async function loadPRs() {
  if (mergePopover.matches(':popover-open')) return;
  const mode=prMode, request=++prRequest;
  try {
    const data=await api(`/prs?state=${mode}`);
    if(request!==prRequest || mode!==prMode || mergePopover.matches(':popover-open'))return;
    openPRs=data.prs;
    prRefreshFailed = false;
    if (currentView !== 'prs') return;
    prSynced=data.last_poll;
    $('pr-errors').textContent=[...(data.errors||[]).map(r=>`${r.name}: sync failed; the list may be incomplete. ${r.error}`),...(data.github_errors||[]).map(r=>`${r.name}: GitHub checks unavailable. ${r.error}`)].join(' · ');
    filterPRs();
  } catch (error) {
    if (request !== prRequest || mode !== prMode) return;
    prRefreshFailed = true;
    filterPRs();
    $('pr-errors').textContent = error.message;
    $('pr-summary').textContent = 'Unable to load PRs';
    return false;
  }
}
// ------------------------------------------------------------------ Lanes
// The worker applies every lane request at its next pass, so a control never reports
// success from its POST: the screen says "requested; applies at the next pass" until the
// payload shows the change.
let lanesPayload = null, lanesError = '', lanesRequest = 0, laneAttemptId = '', laneAttemptRequest = 0;
// lanePending: a request the payload does not show yet. laneRefusals: a refused request,
// shown in its row or lane panel until that row or lane changes or the operator dismisses it.
const lanePending = new Map(), laneBusy = new Set(), laneRefusals = new Map();
const laneStateClass = {waiting:'status-queued', red:'status-failure', fixing:'status-running', green:'status-success', merged:'status-success', parked:'status-blocked'};
const repoPath = name => name.split('/').map(encodeURIComponent).join('/');
const laneKey = (repo, id, number = '') => repo + '\n' + id + '\n' + number;
async function loadLanes() {
  const request = ++lanesRequest;
  try {
    const data = await api('/lanes');
    if (request !== lanesRequest) return;
    lanesPayload = data; lanesError = '';
    // A pull request's request, and a promote-now request, are in the payload itself from
    // the first read after the POST.
    for (const [key, item] of lanePending) if (item.seq !== undefined && item.seq < request) lanePending.delete(key);
  } catch (error) {
    if (request !== lanesRequest) return;
    lanesError = error.message;
    if (currentView === 'lanes') renderLanes();
    return false;
  }
  if (currentView === 'lanes') renderLanes();
}
function settleLanePending() {
  for (const [key, item] of lanePending) {
    if (item.kind !== 'pause') continue;
    const repo = lanesPayload?.repos?.find(r => r.name === item.repo);
    const lane = repo?.lanes?.find(l => l.id === item.id);
    if (!lane || lane.paused === item.want) lanePending.delete(key);
  }
  for (const [key, item] of laneRefusals) if (laneSignature(item) !== item.signature) laneRefusals.delete(key);
}
// What a refusal is about: the pull request's row or the lane as the payload shows it.
// When that changes, the refusal no longer describes the screen and is cleared.
function laneSignature({repo, id, number}) {
  const entry = lanesPayload?.repos?.find(r => r.name === repo);
  const lane = entry?.lanes?.find(l => l.id === id);
  if (!lane) return null;
  if (number) {
    const row = entry.prs?.find(pr => String(pr.number) === String(number) && pr.lane === id);
    return row ? JSON.stringify([row.state, row.request, row.reason, row.fix_attempts]) : null;
  }
  return JSON.stringify([lane.enabled, lane.paused, lane.promote?.enabled, !!entry.promote_requested?.[id],
    entry.result?.lanes?.[id]?.next_promotion ?? null]);
}
const promoteRequested = lane => !!lanesPayload?.repos?.find(r => r.name === lane.repo)?.promote_requested?.[lane.id];
function laneRefusal(repo, id, number = '') {
  const refusal = laneRefusals.get(laneKey(repo, id, number));
  if (!refusal) return '';
  const what = number ? `${repo} #${number}` : `lane ${id} in ${repo}`;
  return `<div class="lane-refusal"><p>${esc(refusal.text)}</p>` +
    `<button type="button" class="text-button" data-lane-dismiss="${esc(laneKey(repo, id, number))}" aria-label="Dismiss the message for ${esc(what)}">Dismiss</button></div>`;
}
function laneButton(action, label, name, data) {
  const attributes = Object.entries(data).map(([key, value]) => ` data-${key}="${esc(value)}"`).join('');
  const busy = laneBusy.has(laneKey(data['lane-repo'], data['lane-id'], data['lane-number'] || '') + action);
  return `<button type="button" class="button" data-lane-action="${action}"${attributes} aria-label="${esc(name)}"${busy ? ' disabled' : ''}>${esc(label)}</button>`;
}
function lanePrRow(pr, lane) {
  const overlay = lanePending.get(laneKey(pr.repo, lane.id, pr.number));
  const pending = pr.requestText || overlay?.text || '';
  const data = {'lane-repo':pr.repo, 'lane-id':lane.id, 'lane-number':pr.number};
  const buttons = pending ? [] : pr.actions.map(action => action === 'retry' ?
    laneButton('retry', 'Retry', `Retry for ${pr.repo} #${pr.number}`, data) :
    laneButton('release', 'Release', `Release for ${pr.repo} #${pr.number}`, data));
  const meta = [prLinks.prLink(pr.repo, pr.number), esc(pr.author || 'unknown author'), pr.base ? 'into ' + esc(pr.base) : ''].filter(Boolean).join(' · ');
  const kind = pr.kind && pr.kind !== 'routed' ? `<span class="lane-kind">${esc(pr.kind)}</span> ` : '';
  return `<li class="lane-pr" data-number="${esc(pr.number)}"><div class="row-copy"><strong class="lane-pr-title">${kind}${esc(pr.title || 'Pull request #' + pr.number)}</strong>` +
    `<div class="row-meta">${meta}</div><p class="lane-reason"><span class="state-label ${laneStateClass[pr.state] || ''}">${esc(pr.stateText)}</span>${pr.reason ? ' · ' + esc(pr.reason) : ''}</p>` +
    (pending ? `<p class="lane-request" role="status">${esc(pending)}</p>` : '') + laneRefusal(pr.repo, lane.id, pr.number) + '</div>' +
    (buttons.length ? `<div class="button-row">${buttons.join('')}</div>` : '') + '</li>';
}
// A promotion pull request: the staging branch's snapshot on its way to the target. It has
// no Retry or Release; it is merged by the operator unless the lane merges it itself.
function lanePromotionRow(pr) {
  const route = pr.branch ? `from <code>${esc(pr.branch)}</code> into <code>${esc(pr.target)}</code>` : `into <code>${esc(pr.target)}</code>`;
  return `<li class="lane-pr lane-promotion" data-number="${esc(pr.number)}"><div class="row-copy"><strong class="lane-pr-title"><span class="lane-kind">Promotion</span> ${esc(pr.title || 'Promotion #' + pr.number)}</strong>` +
    `<div class="row-meta">${prLinks.prLink(pr.repo, pr.number)} · ${route}</div><p class="lane-reason"><span class="state-label ${laneStateClass[pr.state] || ''}">${esc(pr.stateText)}</span>${pr.reason ? ' · ' + esc(pr.reason) : ''}</p></div></li>`;
}
function lanePromotions(lane) {
  if (!lane.promotionRows.length) return '';
  return `<section class="lane-promotions" aria-label="Promotion: ${lane.promotionRows.length}">` +
    `<h4><span class="state-label status-running">Promotion</span> <span class="lane-count">${lane.promotionRows.length}</span></h4>` +
    `<ul class="lane-prs">${lane.promotionRows.map(lanePromotionRow).join('')}</ul></section>`;
}
// my-ci's fix of the staging branch: a lane-fix/ pull request into the staging branch. It
// has no Retry or Release; the lane gates and merges it like a routed pull request.
function laneStagingFixRow(pr) {
  const route = pr.branch ? `from <code>${esc(pr.branch)}</code> into <code>${esc(pr.target)}</code>` : `into <code>${esc(pr.target)}</code>`;
  return `<li class="lane-pr lane-staging-fix" data-number="${esc(pr.number)}"><div class="row-copy"><strong class="lane-pr-title"><span class="lane-kind">Staging-branch fix</span> ${esc(pr.title || 'Fix #' + pr.number)}</strong>` +
    `<div class="row-meta">${prLinks.prLink(pr.repo, pr.number)} · ${route}</div><p class="lane-reason"><span class="state-label ${laneStateClass[pr.state] || ''}">${esc(pr.stateText)}</span>${pr.reason ? ' · ' + esc(pr.reason) : ''}</p></div></li>`;
}
function laneStagingFixes(lane) {
  if (!lane.stagingFixRows.length) return '';
  return `<section class="lane-staging-fixes" aria-label="Staging-branch fix: ${lane.stagingFixRows.length}">` +
    `<h4><span class="state-label status-running">Staging-branch fix</span> <span class="lane-count">${lane.stagingFixRows.length}</span></h4>` +
    `<ul class="lane-prs">${lane.stagingFixRows.map(laneStagingFixRow).join('')}</ul></section>`;
}
// my-ci's sync pull request: a lane-sync/ copy of the target into the staging branch. It has
// no Retry or Release; the lane gates it and merges it with a merge commit.
function laneSyncs(lane) {
  if (!lane.syncRows?.length) return '';
  const row = pr => `<li class="lane-pr lane-sync" data-number="${esc(pr.number)}"><div class="row-copy"><strong class="lane-pr-title"><span class="lane-kind">Sync</span> ${esc(pr.title || 'Sync #' + pr.number)}</strong>` +
    `<div class="row-meta">${prLinks.prLink(pr.repo, pr.number)} · into <code>${esc(pr.target)}</code></div><p class="lane-reason"><span class="state-label ${laneStateClass[pr.state] || ''}">${esc(pr.stateText)}</span>${pr.reason ? ' · ' + esc(pr.reason) : ''}</p></div></li>`;
  return `<section class="lane-syncs" aria-label="Sync with the target: ${lane.syncRows.length}">` +
    `<h4><span class="state-label status-running">Sync with the target</span> <span class="lane-count">${lane.syncRows.length}</span></h4>` +
    `<ul class="lane-prs">${lane.syncRows.map(row).join('')}</ul></section>`;
}
function lanePauseNotice(lane) {
  if (!lane.paused || !lane.pauseReason) return '';
  const since = lane.pausedAt ? ` since ${date(lane.pausedAt)}` : '';
  return `<p class="lane-notice lane-pause-notice"><strong>Paused${esc(since)}:</strong> ${esc(lane.pauseReason)}</p>`;
}
function laneAttempts(lane) {
  const rows = lane.attempts;
  if (!rows.length) return '';
  // An attempt on the staging branch that opened no pull request has no number.
  const body = rows.map(({repo, number, attempt}) => {
    const where = number ? prLinks.prLink(repo, number) : `staging branch <code>${esc(lane.staging)}</code>`;
    const on = number ? `${repo} #${number}` : `the staging branch ${lane.staging}`;
    return `<tr><td>${where}</td><td>${esc(attempt.kind)}</td><td>${esc(attempt.outcome)}</td>` +
      `<td>${esc(attempt.klass || '—')}</td><td>${esc(laneCost(attempt.cost_usd))}</td><td>${esc(date(attempt.started))}</td>` +
      `<td><button type="button" class="text-button" data-lane-attempt="${esc(attempt.id)}" aria-label="View ${esc(attempt.kind)} attempt on ${esc(on)}">View attempt</button></td></tr>`;
  }).join('');
  return `<details class="lane-attempts" data-disclosure="attempts:${esc(lane.repo)}/${esc(lane.id)}"><summary>Attempts (${rows.length})</summary>` +
    `<div class="table-wrap"><table><thead><tr><th>Pull request</th><th>Kind</th><th>Outcome</th><th>Class</th><th>Cost</th><th>Started</th><th aria-label="Actions"></th></tr></thead><tbody>${body}</tbody></table></div></details>`;
}
const laneCost = value => value == null ? '—' : '$' + Number(value).toFixed(2);
function lanePanel(lane) {
  const data = {'lane-repo':lane.repo, 'lane-id':lane.id};
  const pausing = lanePending.get(laneKey(lane.repo, lane.id, 'pause'));
  const promoting = lanePending.has(laneKey(lane.repo, lane.id, 'promote')) || promoteRequested(lane);
  const pending = [pausing?.text, promoting && 'Promotion requested; applies at the next pass'].filter(Boolean);
  const switchText = !lane.enabled ? 'Off' : lane.paused ? 'Paused' : 'Active';
  const controls = [];
  // An Off lane does nothing, so there is nothing to pause; Edit rules turns it on.
  if (lane.enabled && !pausing) controls.push(lane.paused ?
    laneButton('resume', 'Resume', `Resume lane ${lane.id} in ${lane.repo}`, data) :
    laneButton('pause', 'Pause', `Pause lane ${lane.id} in ${lane.repo}`, data));
  if (lane.canPromote && !promoting) controls.push(laneButton('promote', 'Promote now', `Promote lane ${lane.id} in ${lane.repo} now`, data));
  controls.push(`<button type="button" class="button" data-lane-edit="${esc(lane.repo)}" data-lane-edit-id="${esc(lane.id)}" aria-label="Edit lane rules for ${esc(lane.repo)}">Edit rules</button>`);
  const groups = lane.groups.map(group => `<section class="lane-group" data-state="${esc(group.state)}" aria-label="${esc(group.label)}: ${group.count}">` +
    `<h4><span class="state-label ${laneStateClass[group.state] || ''}">${esc(group.label)}</span> <span class="lane-count">${group.count}</span></h4>` +
    `<ul class="lane-prs">${group.prs.map(pr => lanePrRow(pr, lane)).join('')}</ul></section>`).join('');
  return `<article class="lane-panel" data-repo="${esc(lane.repo)}" data-lane="${esc(lane.id)}" aria-label="Lane ${esc(lane.id)} in ${esc(lane.repo)}">` +
    lanePauseNotice(lane) + lane.notices.map(text => `<p class="lane-notice">${esc(text)}</p>`).join('') +
    `<div class="lane-head"><div class="row-copy"><h3 tabindex="-1" data-lane-heading="${esc(lane.repo)}/${esc(lane.id)}">Lane ${esc(lane.id)} <span class="lane-switch" data-switch="${switchText.toLowerCase()}">${switchText}</span></h3>` +
    `<p class="lane-rule">${esc(lane.sentence)}</p><p class="lane-next-promotion">${esc(lane.nextPromotion)}</p>` +
    (lane.budget ? `<p class="lane-budget">${esc(lane.budget)}</p>` : '') + '</div>' +
    (controls.length ? `<div class="button-row">${controls.join('')}</div>` : '') + '</div>' +
    pending.map(text => `<p class="lane-request" role="status">${esc(text)}</p>`).join('') + laneRefusal(lane.repo, lane.id) +
    lanePromotions(lane) + laneSyncs(lane) + laneStagingFixes(lane) + (groups || '<p class="lane-empty muted">No pull requests are routed to this lane right now.</p>') + laneAttempts(lane) + '</article>';
}
function renderLanes() {
  settleLanePending();
  const defaultBranches = Object.fromEntries(state.repos.map(repo => [repo.name, repo.default_branch || '']));
  const repos = laneView(lanesPayload || {repos:[]}, {defaultBranches});
  $('lanes-status').textContent = lanesError ? 'Could not load the lanes: ' + lanesError : lanesPayload ? '' : 'Loading lanes…';
  const html = repos.map(repo => `<section class="lane-repo" aria-label="Lanes of ${esc(repo.name)}"><div class="work-heading"><h2>${esc(repo.name)}</h2>` +
    '</div>' +
    repo.lanes.map(lanePanel).join('') + '</section>').join('');
  updatePanel($('lanes-list'), html || (lanesPayload ? '<div class="empty"><strong>No lanes yet</strong>Add one in Repositories → Configure → Lanes. A lane moves matching pull requests to a staging branch and merges the green ones there.</div>' : ''));
}
function laneConfirmation(action, lane, pr) {
  const where = `lane ${lane.id} in ${lane.repo}`, target = lane.target || 'the default branch';
  return {
    retry:['Retry', `Retry ${pr?.repo} #${pr?.number} in ${where}. Its fix attempts start again from 0 of ${laneMax(lane)}, and the worker takes it out of Parked and judges it again at the lane's next pass.`],
    release:['Release', `Release ${pr?.repo} #${pr?.number} from ${where}. The pull request stays on ${lane.staging} as its base and my-ci stops tracking it: it is not merged, fixed or moved back to ${target}. Applies at the lane's next pass.`],
    pause:['Pause lane', `Pause ${where}. While it is paused, nothing is routed, fixed, merged or promoted; its pull requests keep their states and requests wait until you resume it.`],
    resume:['Resume lane', `Resume ${where}.${lane.pauseReason ? ` It was paused because: ${lane.pauseReason}.` : ''} my-ci does not check ${lane.staging} again before resuming, so fix what caused the pause first. From the next pass the worker routes, tracks, merges and promotes again, and applies the requests waiting on it.`],
    promote:['Promote now', `Promote ${where} now. At the lane's next pass the worker snapshots ${lane.staging} and opens a pull request from it to ${target}, if ${lane.staging} is ahead. Only the interval is skipped: the promotion pull request still needs its checks and review.`],
  }[action];
}
function laneMax(lane) {
  const rule = lanesPayload.repos.find(repo => repo.name === lane.repo)?.lanes.find(item => item.id === lane.id);
  return rule?.fix?.max_attempts ?? 'the lane limit';
}
// Focus after a lane control: the control itself while it is shown and enabled, otherwise
// its pull request's link or the lane's heading. Only when focus was lost to the list or the
// page, or still rests where this function put it while the control was busy, so it moves
// back to the control once it is enabled again (a refused request) and a reader who moved
// on keeps their place.
function laneFocus(place) {
  const {repo, id, number = '', selector = ''} = place;
  const list = $('lanes-list'), active = document.activeElement;
  const parked = place.parked && active && controlSelector(active) === place.parked;
  if (active && active !== document.body && active !== list && !parked) return;
  const control = selector && list.querySelector(selector);
  if (control && !control.disabled) {
    control.focus({preventScroll:true});
    place.parked = '';
    return;
  }
  if (parked) return;
  const panel = [...list.querySelectorAll('.lane-panel')].find(item => item.dataset.repo === repo && item.dataset.lane === id);
  const row = !number ? null : panel?.querySelector(`.lane-pr[data-number="${CSS.escape(String(number))}"]`);
  const target = row?.querySelector('a[href]') || panel?.querySelector('[data-lane-heading]');
  target?.focus({preventScroll:true});
  place.parked = target ? controlSelector(target) : '';
}
// Says a refusal through a live region that is in the page before the text arrives, so
// screen readers announce it; the message also stays in place under its row or lane.
function announceLane(text) {
  const live = $('lanes-announce');
  if (!live) return;
  if (live.textContent === text) live.textContent = '';
  live.textContent = text;
}
async function laneAction(button) {
  const {laneAction:action, laneRepo:repo, laneId:id, laneNumber:number = ''} = button.dataset;
  const lane = laneView(lanesPayload || {repos:[]}, {defaultBranches:Object.fromEntries(state.repos.map(r => [r.name, r.default_branch || '']))})
    .find(item => item.name === repo)?.lanes.find(item => item.id === id);
  if (!lane) return;
  const place = {repo, id, number, selector:controlSelector(button)};
  const pr = number ? lane.groups.flatMap(group => group.prs).find(item => String(item.number) === number) : null;
  const [title, explanation] = laneConfirmation(action, lane, pr);
  // Release is the one lane request that cannot be taken back.
  if (!await confirmAction(title, explanation, {danger:action === 'release'})) { laneFocus(place); return; }
  const busy = laneKey(repo, id, number) + action;
  if (laneBusy.has(busy)) return;
  laneBusy.add(busy);
  renderLanes();
  laneFocus(place);
  const path = `/repos/${repoPath(repo)}/lanes/${encodeURIComponent(id)}/` + (number ? `prs/${encodeURIComponent(number)}/` : '') + action;
  const refusalKey = laneKey(repo, id, number);
  try {
    await api(path, {method:'POST'});
    laneRefusals.delete(refusalKey);
    const label = {retry:'Retry', release:'Release', pause:'Pause', resume:'Resume', promote:'Promotion'}[action];
    const text = label + ' requested; applies at the next pass';
    if (number) lanePending.set(laneKey(repo, id, number), {kind:'pr', text, seq:lanesRequest});
    else if (action === 'promote') lanePending.set(laneKey(repo, id, 'promote'), {kind:'promote', text, seq:lanesRequest});
    else lanePending.set(laneKey(repo, id, 'pause'), {kind:'pause', repo, id, want:action === 'pause', text});
  } catch (error) {
    const item = {repo, id, number, selector:place.selector, text:`${title} was not recorded: ${error.message}`};
    laneRefusals.set(refusalKey, {...item, signature:laneSignature(item)});
    announceLane(item.text);
  } finally {
    laneBusy.delete(busy);
  }
  renderLanes();
  laneFocus(place);
  await loadLanes();
  laneFocus(place);
}
let laneAttemptOpener = '';
async function openLaneAttempt(id) {
  laneAttemptId = laneAttemptOpener = id;
  const request = ++laneAttemptRequest, panel = $('lane-inspector');
  panel.hidden = false;
  updatePanel(panel, '<p class="muted" role="status">Loading the attempt…</p>');
  let html;
  try {
    const a = await api('/lanes/attempts/' + encodeURIComponent(id));
    if (request !== laneAttemptRequest) return;
    const fact = (name, value) => '<div><dt>' + esc(name) + '</dt><dd>' + value + '</dd></div>';
    const checks = Array.isArray(a.checks) && a.checks.length ? a.checks.map(esc).join(', ') : 'None recorded';
    const where = a.number ? prLinks.prLink(a.repo, a.number) : esc(a.repo) + ' · staging branch';
    html = '<div class="evidence-top"><span class="evidence-kicker">Lane attempt</span>' + where + '</div>' +
      '<h2 tabindex="-1">' + esc(a.kind) + ' attempt · ' + esc(a.outcome) + '</h2><p class="evidence-meta">' + esc(a.id) + '</p>' +
      '<dl>' + fact('Summary', esc(a.summary || 'No summary recorded')) + fact('Lane', esc(a.lane)) + fact('Outcome', esc(a.outcome)) +
      fact('Class', esc(a.klass || '—')) + fact('Failing checks', checks) + fact('Cost', esc(laneCost(a.cost_usd))) +
      (a.precedents ? fact('Earlier failures', esc(precedentText(a.precedents))) : '') +
      fact('Head before', '<code>' + esc(a.head_before || '—') + '</code>') + fact('Head after', '<code>' + esc(a.head_after || '—') + '</code>') +
      fact('Started', esc(date(a.started))) + fact('Finished', esc(a.finished ? date(a.finished) : 'Not finished')) + '</dl>' +
      '<div class="evidence-block"><h3>Agent log</h3><p class="evidence-note">The end of the log, with this repository’s credentials redacted.</p>' +
      '<pre class="lane-log" tabindex="0" aria-label="Agent log of this attempt">' + esc(a.log || 'No log was kept for this attempt.') + '</pre></div>' +
      '<div class="evidence-block" id="lane-similar-failures"><h3>Seen before</h3><p class="muted">Loading…</p></div>';
  } catch (error) {
    if (request !== laneAttemptRequest) return;
    html = '<h2 tabindex="-1">Attempt unavailable</h2><p class="evidence-note">' + esc(error.message) + '</p>';
  }
  updatePanel(panel, html + '<div class="button-row"><button type="button" class="button" data-lane-inspector-close>Close attempt</button></div>');
  panel.querySelector('h2').focus();
  const seen = panel.querySelector('#lane-similar-failures');
  if (!seen) return;
  try { html = seenBefore(await api('/lanes/attempts/' + encodeURIComponent(id) + '/similar-failures'), {esc, date}); }
  catch (error) { html = '<p class="muted">Unable to look for earlier failures. ' + esc(error.message) + '</p>'; }
  if (request === laneAttemptRequest) replaceHTML(seen, '<h3>Seen before</h3>' + html);
}
function showLaneSection() {
  const section = $('lane-settings');
  if (!section) return;
  section.tabIndex = -1;
  section.focus({preventScroll:true});
  section.scrollIntoView({block:'start'});
}
async function editLaneRules(repo, id) {
  const loaded = configure(repo);
  const index = laneDraft.findIndex(lane => lane.id === id);
  if (index >= 0) { laneEditing = index; renderLaneRules(); renderLaneEditor(); }
  showLaneSection();
  await loaded;
}
$('lanes').addEventListener('click', event => {
  const action = event.target.closest('[data-lane-action]'), edit = event.target.closest('[data-lane-edit]');
  const attempt = event.target.closest('[data-lane-attempt]'), close = event.target.closest('[data-lane-inspector-close]');
  const dismiss = event.target.closest('[data-lane-dismiss]');
  if (dismiss) {
    const refusal = laneRefusals.get(dismiss.dataset.laneDismiss);
    laneRefusals.delete(dismiss.dataset.laneDismiss);
    renderLanes();
    if (refusal) laneFocus(refusal);
  }
  if (action) laneAction(action).catch(error => notice(error.message));
  if (edit) editLaneRules(edit.dataset.laneEdit, edit.dataset.laneEditId).catch(error => notice(error.message));
  if (attempt) openLaneAttempt(attempt.dataset.laneAttempt).catch(error => notice(error.message));
  if (close) {
    laneAttemptId = ''; laneAttemptRequest++;
    $('lane-inspector').hidden = true;
    // Back to the button that opened it; the first attempt only if that one is gone.
    const opener = laneAttemptOpener && $('lanes').querySelector(`[data-lane-attempt="${CSS.escape(laneAttemptOpener)}"]`);
    (opener || $('lanes').querySelector('[data-lane-attempt]'))?.focus();
  }
});
function mergeUnavailable(p) {
  if (p.draft) return 'Draft pull requests cannot be merged';
  if (!p.github) return 'GitHub status unavailable';
  if (!p.github.current) return 'Waiting for the next GitHub sync';
  if (p.github.mergeable === 'CONFLICTING') return 'Resolve merge conflicts first';
  return p.merge_methods.length ? '' : 'No merge method available';
}
const changingPRs = new Set();
let prPauseRevision = 0;
function pauseButton(pr, runId) {
  if (pr.state !== 'open' && !pr.paused && !pr.github_actions_pending) return '';
  const key = `${pr.repo}#${pr.number}`;
  const disabled = changingPRs.has(key) || (runId && selectionAction) ? 'disabled' : '';
  const action = pr.paused ? 'Resume' : 'Pause';
  const title = pr.paused ? 'Allow checks to run again on the current PR revision' : 'Stop active checks and pause future checks for this PR until resumed';
  const control = (kind, label, hint) => `<button type="button" class="button" data-focus="pause:${esc(runId || key)}:${esc(label)}" data-pr-action="${kind}" data-pr-repo="${esc(pr.repo)}" data-pr-number="${esc(pr.number)}" aria-label="${label} for ${esc(pr.repo)} #${esc(pr.number)}" title="${hint}" ${disabled}>${label}</button>`;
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
  const pr = {repo:button.dataset.prRepo, number:Number(button.dataset.prNumber)};
  const key = prKey(pr), action = button.dataset.prAction;
  if (button.disabled || changingPRs.has(key)) return;
  changingPRs.add(key);
  if (currentView === 'prs') filterPRs();
  else renderOverviewRuns();
  try {
    const result = await api(`/repos/${pr.repo}/prs/${pr.number}/${action}`, {method:'POST'});
    ++prRequest; // Ignore a PR list fetched before the action completed.
    ++prPauseRevision;
    const current = openPRs.find(row => row.repo === pr.repo && row.number === pr.number);
    if (current) {
      current.paused = result.paused;
      current.github_actions_pending = result.github_actions_pending;
    }
    const open = state.repos.find(repo => repo.name === pr.repo)?.prs?.find(row => row.number === pr.number);
    if (open) open.paused = result.paused;
    for (const run of [...state.runs, ...(state.latest_runs || [])]) {
      if (run.repo === pr.repo && run.pr === pr.number) {
        run.pr_paused = result.paused;
        run.pr_github_actions_pending = result.github_actions_pending;
      }
    }
    notice(pauseMessage(pr, result));
  } catch (error) {
    notice(error.message);
  } finally {
    changingPRs.delete(key);
    if (currentView === 'prs') {
      filterPRs();
      await loadPRs();
    } else renderCurrentList();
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
  mergePopover.append(helpButton());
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
function categoryValues(field) {
  return Array.from(field.querySelectorAll('button[aria-pressed="true"]'), button => button.value);
}
function restoreCategory(field, selection) {
  const values = new Set(Array.isArray(selection) ? selection : [selection]);
  for (const row of field.querySelectorAll('.category-row')) {
    const [plus, minus] = row.querySelectorAll('button');
    const excluded = values.has(minus.value);
    plus.setAttribute('aria-pressed', values.has(plus.value) && !excluded);
    minus.setAttribute('aria-pressed', excluded);
  }
}
function setFilterOptions(field, values) {
  const signature = JSON.stringify(values);
  if (field.dataset.options === signature) return;
  const selected = categoryValues(field);
  const rows = values.map(([key, title]) => {
    const row = document.createElement('div');
    row.className = 'category-row';
    const label = document.createElement('span');
    label.textContent = title;
    row.append(label);
    for (const [symbol, action, value] of [['+', 'Include', key], ['−', 'Exclude', '!' + key]]) {
      const button = document.createElement('button');
      button.type = 'button';
      button.value = value;
      button.textContent = symbol;
      button.title = action + ' ' + title;
      button.setAttribute('aria-label', button.title);
      row.append(button);
    }
    return row;
  });
  field.querySelector('.category-rows').replaceChildren(...rows);
  restoreCategory(field, selected);
  field.dataset.options = signature;
}
for (const field of document.querySelectorAll('.category-filter')) {
  const labels = field.dataset.categories.split(', ').filter(Boolean);
  setFilterOptions(field, labels.map(label => [label.toLowerCase(), label]));
  field.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || field.disabled) return;
    const active = button.getAttribute('aria-pressed') === 'true';
    for (const toggle of button.parentElement.querySelectorAll('button')) {
      toggle.setAttribute('aria-pressed', !active && toggle === button);
    }
    field.dispatchEvent(new Event('change', {bubbles:true}));
  });
}
let selectedPRKey = '';
const prKey = pr => pr.repo + '#' + pr.number;
function reportedChecks(pr) {
  const checks = pr.github?.checks;
  if (pr.state !== 'open' || !checks?.length) return '';
  return '<details data-disclosure="checks:' + esc(prKey(pr)) + '"><summary>Reported checks (' + checks.length +
    ')</summary><ul>' + checks.map(check => '<li>' + badge(check.state) + ' ' + (check.url ?
      '<a class="text-button" href="' + esc(check.url) + '" target="_blank" rel="noopener noreferrer">' + esc(check.name) + '</a>' :
      esc(check.name)) + '</li>').join('') + '</ul></details>';
}
function readinessBadge(pr) {
  const [label, reason] = mergeReadiness(pr,prRefreshFailed);
  const ready = label === 'Ready to merge';
  const reasonLine = reason ? `<small class="pr-readiness-reason">${esc(reason)}</small>` : '';
  return `<span class="pr-readiness-wrap"><span class="pr-readiness${ready ? ' ready' : ''}" data-focus="readiness:${esc(prKey(pr))}" data-help-title="${esc(label)}" data-help-detail="${esc(reason)}" tabindex="0">${ready ? '<b aria-hidden="true">✓</b> ' : ''}${esc(label)}</span>${reasonLine}</span>`;
}

function renderPullRequests(prs) {
  const selected = prs.find(pr => prKey(pr) === selectedPRKey) || prs[0];
  const panel = $('pr-inspector');
  panel.hidden = !selected;
  if (!selected) {
    updatePanel(panel,'');
    const hint = openPRs.length ? 'Clear the filters to see more pull requests.' : 'Only repositories running local checks or in Watch mode appear here.';
    updatePanel($('pr-list'), '<div class="empty"><strong>No matching ' + esc(prMode) + ' pull requests</strong>' + hint + '</div>');
    selectedPRKey = '';
    return;
  }
  selectedPRKey = prKey(selected);
  const body = prs.map(pr => {
    const key = esc(prKey(pr)), chosen = prKey(pr) === selectedPRKey, run = pr.latest_run;
    const notes = [prState(pr), pr.fork && 'Fork', pr.paused && 'Paused', pr.watch_only && 'Watch only'].filter(Boolean);
    const checks = run ? (run.current ? '' : 'Previous revision: ') + (run.checks_summary || run.state) : '—';
    const github = pr.state === 'open' ? externalEvidence(pr.github) : 'External checks unavailable for closed PRs';
    const mc = mergecraftPrSummary(pr);
    const mcBadge = {passed:'success', failed:'failure', 'not run':'skipped'}[mc.pill] || mc.pill;
    const cells = {
      title:`<button type="button" class="pr-choice" data-pull="${key}" data-focus="pr:${key}" aria-pressed="${chosen}">${esc(pr.title || 'Pull request #' + pr.number)}</button>${readinessBadge(pr)}`,
      repository:prLinks.prLink(pr.repo,pr.number), state:esc(pr.author || '—') + '<small>' + notes.map(esc).join(' · ') + '</small>',
      branch:esc(pr.branch || '—') + ' → ' + esc(pr.base_branch || '—') + '<small>' + esc(pr.head?.slice(0,8)) + '</small>',
      local:esc(localEvidence(pr)) + '<small>' + esc(pr.ci_eligibility || '') + '</small>' + (pr.sync_error ? '<small>Sync needs attention</small>' : ''),
      mergecraft:`${badge(mcBadge)}<small>${esc(mc.line)}</small>` + (mergecraft() ? ` <a class="text-button" href="${esc(routeHref('mergecraft', null, pr.repo))}" data-view="mergecraft" data-mergecraft-repo="${esc(pr.repo)}">Edit in mergeCraft</a>` : ''),
      checks:esc(checks), github:esc(github) + incidentNotes(pr) + (pr.state === 'open' && pr.github ? '<small>' + githubNotes(pr.github).map(esc).join(' · ') + '</small>' : '') + reportedChecks(pr),
      updated:esc(date(Date.parse(pr.updated)/1000)), created:esc(date(Date.parse(pr.created)/1000)),
      head:esc(pr.head || '—'), review:esc(pr.github?.review_decision || '—'),
      actions:`<button type="button" class="text-button" data-pull="${key}" data-focus="details:${key}" data-inspect-pr>View details</button>` +
        (run ? ` <a class="text-button" href="${esc(routeHref('prs',run.id))}" data-run="${esc(run.id)}">Open run</a>` : '') + ' ' + pauseButton(pr) + ' ' + mergeButton(pr),
    };
    const motionState = run?.state || 'none';
    return '<tr class="pr-row' + (chosen ? ' selected' : '') + '" data-motion-row data-motion-key="' + key + '" data-motion-state="' + esc(motionState) + '">' + tableCells('prs',cells) + '</tr>';
  }).join('');
  updatePanel($('pr-list'),dataTable('prs','<tbody>' + body + '</tbody>',{sort:{key:prSort,direction:prDirection},sortable:prColumns}));
  const p = selected, r = p.latest_run, repo = state.repos.find(repo => repo.name === p.repo), config = repo?.config || {};
  const key = esc(prKey(p)), localLink = r ? ' <a class="text-button" data-focus="run:' + esc(r.id) + '" href="' + esc(routeHref('prs',r.id)) + '" data-run="' + esc(r.id) + '">Inspect local attempt</a>' : '';
  const fact = (name, html) => '<div><dt>' + esc(name) + '</dt><dd>' + html + '</dd></div>';
  const status = [prState(p),p.fork && 'Fork',p.watch_only && 'Watch only',p.paused && 'Paused'].filter(Boolean).join(' · ');
  const gb = p.github, remote = p.state === 'open' ? externalEvidence(gb) : 'Unavailable for closed pull requests';
  const policy = config.auto_merge, lastPass = repo?.auto_merge_result;
  const decision = lastPass?.decisions?.find(d => d.pr === p.number);
  const auto = policy?.enabled ? fact('Auto-merge policy', 'Enabled for label ' + esc(policy.label) +
    (policy.path_prefix ? ' · path ' + esc(policy.path_prefix) : '') +
    '<br>Last recorded decision: ' + esc(decision ? (decision.merged ? 'Merged' : decision.reason) : 'No decision recorded for this PR') +
    (decision && lastPass.checked ? ' · ' + esc(date(lastPass.checked)) : '')) : '';
  updatePanel(panel, '<div class="evidence-top"><span class="evidence-kicker">Pull request evidence</span>' + prLinks.prLink(p.repo,p.number) + '</div>' +
    '<h2 tabindex="-1" class="pr-evidence-title">' + esc(p.title || 'Pull request #' + p.number) + '</h2><p class="evidence-meta">' + esc(p.branch) + ' → ' + esc(p.base_branch) + ' · ' + esc(p.head?.slice(0,8)) + '</p>' +
    '<dl>' + fact('State',esc(status)) + (p.state === 'open' ? fact('Merge readiness',readinessBadge(p)) : '') + fact('Local checks',esc(localEvidence(p)) + (r?.checks_summary ? '<br>' + esc(r.checks_summary) : '') + localLink) +
    fact('External GitHub checks',esc(remote) + incidentNotes(p) + reportedChecks(p)) + fact('Branch rules and review',esc(githubNotes(gb || {}).join(' · ') || 'No decision reported')) +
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
  setFilterOptions($('pr-repo'), repos.map(name => [name, name]));
  const statuses = prMode === 'open' ? ['Open', 'Draft', 'Ready to merge'] : ['Closed', 'Merged'];
  setFilterOptions($('pr-status'), statuses.map(status => [status.toLowerCase(), status]));
  const prs = prRows(openPRs, {query: $('pr-search').value, repo: categoryValues($('pr-repo')),
    status: categoryValues($('pr-status')), refreshFailed:prRefreshFailed, result: categoryValues($('pr-result')), ...periodFilter('pr'),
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
function renderDecisionsLane() {
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  mountDecisionLane($('needs-decision'), state.needs_decision || [], {esc, reducedMotion});
}
function renderOverviewRuns() {
  renderDecisionsLane();
  const source=overviewSource();
  updateRunRepositories('overview-repo',source);
  const matching=filteredRuns(source,'overview',overviewSort);
  const rows=matching.slice(0,Number($('overview-limit').value)), visible=new Set(rows.map(r=>r.id));
  if(!selectionAction)for(const id of selectedRuns)if(!visible.has(id))selectedRuns.delete(id);
  const filterCount = Number(!!$('overview-search').value) +
    ['overview-repo','overview-result'].filter(id => categoryValues($(id)).length).length +
    Number($('overview-period').value !== '0');
  $('overview-filter-count').textContent = filterCount ? '(' + filterCount + ')' : '';
  $('overview-sort').value = overviewSort.key;
  $('overview-order').value = overviewSort.direction;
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
    filtered:Boolean(filterCount || overviewScope !== 'all'), esc, elapsed, duration, format:{date,elapsed,fixed,memory}, sort:overviewSort, pauseButton});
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
function repoCards(repos) {
  if (!repos.length) return '<div class="empty"><strong>No repositories monitored.</strong><button class="button" data-view="repositories">Choose a repository</button></div>';
  return `<div class="repo-grid">${repos.map(r => {
    const mode = effectiveMode(r);
    const auto = automationState(mode, r.config.auto_merge?.enabled);
    return `<article class="repo-card"><small>${r.private?'Private':'Public'}</small><h3>${esc(r.name)}</h3>
      ${r.description?`<p>${esc(r.description)}</p>`:''}<div class="bottom"><span>${esc(modeLabels[mode])}</span>
      <button class="button" data-repo="${esc(r.name)}" aria-label="Configure ${esc(r.name)}">Configure</button></div>
      ${auto !== 'Off'?`<p>Auto-merge · ${auto}</p><small>${esc(autoMergeSummary(r.auto_merge_result))}</small>`:''}
      ${r.error?`<p>${esc(r.error)}</p>`:''}</article>`;
  }).join('')}</div>`;
}
function repoTable(repos) {
  const rows = repos.map(repo => {
    const mode = effectiveMode(repo);
    const auto = automationState(mode,repo.config.auto_merge?.enabled);
    const cells = {
      name:esc(repo.name) + incidentNotes(repo) + (repo.error ? '<small>' + esc(repo.error) + '</small>' : ''), mode:esc(modeLabels[mode]),
      visibility:repo.private ? 'Private' : 'Public', description:esc(repo.description || '—'),
      auto:esc(auto) + (auto !== 'Off' ? '<small>' + esc(autoMergeSummary(repo.auto_merge_result)) + '</small>' : ''),
      actions:`<button class="button" data-repo="${esc(repo.name)}" aria-label="Configure ${esc(repo.name)}">Configure</button>`,
      branch:esc(repo.default_branch || '—'), prs:esc(repo.prs?.length ?? '—'),
      workflows:esc(repo.config.workflows?.join(', ') || '—'), review:repo.config.review ? 'Enabled' : 'Off',
    };
    return '<tr>' + tableCells('repos',cells) + '</tr>';
  });
  return dataTable('repos','<tbody>' + rows.join('') + '</tbody>');
}
let repoListHTML;
function filterRepos() {
  const query = $('search').value.trim().toLowerCase();
  const matches = state.repos.filter(r => r.name.toLowerCase().includes(query));
  const active = state.repos.filter(r => effectiveMode(r) !== 'off').length;
  $('repo-directory-summary').textContent = state.repos.length ? `${active} monitored · ${state.repos.length} discovered` : '';
  let empty;
  if (query) empty = '<strong>No matching repositories</strong><button class="button" id="clear-repo-search">Clear search</button>';
  else if (state.error) empty = `<strong>Repository discovery needs attention</strong><p>${esc(state.error)}</p>`;
  else if (state.worker?.online === false) empty = '<strong>Worker offline</strong><p>Start the execution worker to discover repositories.</p>';
  else if (!state.login) empty = '<strong>Connect the worker to GitHub</strong><p>Run <code>./login.sh</code> on the worker host, then check GitHub.</p>';
  else if (!state.last_poll) empty = '<strong>Waiting for repository discovery</strong><p>The first sync will populate this list.</p>';
  else empty = '<strong>No repositories discovered</strong><p>Check which repositories the worker’s GitHub login can access.</p>';
  const html = matches.length ? repoTable(matches) : `<div class="empty">${empty}${query?'':'<button class="button" data-discover>Check GitHub now</button>'}</div>`;
  if (repoListHTML !== html) {repoListHTML=html;replaceHTML($('repo-list'), html);}
}
const watchOnly = r => effectiveMode(r) === 'watch';
const mergecraft=()=>!!state.integrations?.mergecraft;
const agentAccess=()=>!!state.integrations?.agent_access;
function showMergecraftLink() {
  const link = $('primary-nav').querySelector('[data-view="mergecraft"]');
  if (link) link.hidden = !mergecraft();
}
function mergecraftReviewerCount(name) {
  const config = state.repos.find(repo => repo.name === name)?.config;
  return Array.isArray(config?.review_pipeline) ? config.review_pipeline.length : 0;
}
function mergecraftRow() {
  return mergecraftData.rows.find(row => row.repo === mergecraftData.selected) || null;
}
async function loadMergecraft(repo = null) {
  if (!mergecraft()) return;
  if (mergecraftData.frame && repo !== mergecraftData.frameRepo) mergecraftLeave();
  const request = ++mergecraftData.request;
  try {
    const [editor, repos] = await Promise.all([api('/editor/v1'), api('/editor/v1/repos')]);
    if (request !== mergecraftData.request || currentView !== 'mergecraft') return;
    mergecraftData.editor = editor;
    mergecraftData.repos = repos;
    mergecraftData.rows = editorRows(repos.map(row => ({...row, reviewerCount: mergecraftReviewerCount(row.repo)})));
    mergecraftData.error = '';
  } catch (error) {
    if (request !== mergecraftData.request || currentView !== 'mergecraft') return;
    mergecraftData.error = error.message;
  }
  mergecraftData.routeRepo = repo;
  mergecraftData.selected = repo || null;
  renderMergecraft();
}
const narrowEditor = matchMedia('(max-width: 760px)');
// Scoped to this dashboard page. Never retain a repository after it disappears.
let pins = [], recent = [];
let searchFromEditor = false;
let explorerBeforeFocus = null;
function showExplorer(open, fromEditor = false) {
  searchFromEditor = open && fromEditor;
  $('mergecraft-nav').hidden = !open;
  $('mergecraft-toggle').setAttribute('aria-expanded', String(open));
}
function searchRepositories(fromEditor = false) {
  showExplorer(true, fromEditor);
  $('mergecraft-search').focus();
}
function setEditorFocus(expanded) {
  if (expanded === (explorerBeforeFocus !== null)) return;
  $('mergecraft').classList.toggle('editor-focus', expanded);
  $('mergecraft-focus').textContent = expanded ? 'Exit focus' : 'Expand editor';
  if (expanded) {
    explorerBeforeFocus = !$('mergecraft-nav').hidden;
    showExplorer(false);
  } else {
    showExplorer(explorerBeforeFocus);
    explorerBeforeFocus = null;
  }
}
$('mergecraft-tools').append(helpButton());
$('mergecraft-focus').addEventListener('click', () => {
  setEditorFocus(explorerBeforeFocus === null);
  mergecraftData.frame?.focus();
});
function renderExplorer() {
  const result = explorer(mergecraftData.rows, {
    query: $('mergecraft-search').value, mode: $('mergecraft-filter').value, pins, recent,
  });
  const selected = mergecraftData.selected;
  $('mergecraft-count').textContent = `${result.rows.length} of ${mergecraftData.rows.length} repositories`;
  const shortcut = (title, names) => names.length ? `<h3>${title}</h3>` + names.map(id =>
    `<button class="text-button" type="button" data-shortcut="${esc(id)}" data-help-title="${title}" data-help-detail="Open ${esc(id)} from this page’s shortcuts.">${esc(id)}</button>`).join('') : '';
  let last = '';
  const list = result.rows.map(row => {
    const group = groupName(row);
    const heading = last === group ? '' : `<h3>${group}</h3>`;
    last = group;
    const pinned = pins.includes(row.repo);
    const help = row.blocker ? `Next review blocked by ${row.blocker}` :
      row.readOnly ? 'Open this read-only pipeline.' : 'Open this repository’s pipeline in the editor.';
    return `${heading}<div class="editor-choice">
      <button type="button" class="button${row.repo === selected ? ' primary' : ''}" data-mergecraft-repo="${esc(row.repo)}"
        data-help-title="${esc(row.repo)}" data-help-detail="${esc(help)}" aria-pressed="${row.repo === selected}">
      <strong>${esc(row.repo)}</strong><small>${esc(row.sentence)} · ${esc(row.threshold || 'No threshold')}${row.blocker ? ' · ' + esc(row.blocker) : ''}</small></button>
      <button type="button" class="text-button" data-pin="${esc(row.repo)}"
        data-help-title="Pinned repositories" data-help-detail="Add or remove a shortcut for this page only." aria-pressed="${pinned}" aria-label="Pin ${esc(row.repo)}">${pinned ? '★' : '☆'}</button></div>`;
  }).join('');
  replaceHTML($('mergecraft-list'), shortcut('Pinned', result.pins) + shortcut('Recent', result.recent) +
    (list || '<p class="muted">No matching repositories.</p>'));
}
$('mergecraft-search').addEventListener('input', () => {
  // The keyboard hint sits over Clear and the first search result.
  document.querySelector('#context-help-tip:popover-open')?.hidePopover();
  renderExplorer();
});
$('mergecraft-filter').addEventListener('change', renderExplorer);
$('mergecraft-clear').addEventListener('click', () => {
  $('mergecraft-search').value = $('mergecraft-filter').value = '';
  renderExplorer();
  $('mergecraft-search').focus();
});
$('mergecraft-toggle').addEventListener('click', () => {
  showExplorer($('mergecraft-nav').hidden);
  if (!$('mergecraft-nav').hidden) $('mergecraft-search').focus();
});
document.addEventListener('keydown', event => {
  if (currentView !== 'mergecraft' || !mergecraft() || document.querySelector('dialog[open]') || event.isComposing) return;
  if (event.defaultPrevented) return;
  if (event.ctrlKey !== event.metaKey && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    if (!event.repeat) searchRepositories();
    return;
  }
  if (!$('mergecraft-nav').contains(event.target)) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    const target = searchFromEditor && mergecraftData.frame ? mergecraftData.frame : $('mergecraft-toggle');
    showExplorer(false);
    target.focus();
    return;
  }
  const buttons = [...$('mergecraft-list').querySelectorAll('[data-mergecraft-repo]')];
  const index = buttons.indexOf(event.target);
  if (index < 0 && event.target !== $('mergecraft-search')) return;
  if (event.key === 'Enter' && index < 0) {
    event.preventDefault();
    buttons[0]?.click();
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    const next = index + (event.key === 'ArrowDown' ? 1 : -1);
    (buttons[next] || $('mergecraft-search')).focus();
  }
});
function renderMergecraft() {
  if (!mergecraft()) return;
  $('mergecraft-status').textContent = mergecraftData.error;
  const available = explorer(mergecraftData.rows, {pins, recent});
  pins = available.pins;
  recent = available.recent;
  const selected = mergecraftRow()?.repo;
  if (selected) recent = [selected, ...recent.filter(id => id !== selected)].slice(0, 5);
  $('mergecraft-current').textContent = selected || 'Choose a repository';
  if (!$('mergecraft-toggle').hasAttribute('aria-expanded') || !selected) showExplorer(!selected || !narrowEditor.matches);
  renderExplorer();
  $('mergecraft-banner').hidden = !mergecraftRow()?.readOnly;
  renderMergecraftPanel();
}
const MERGECRAFT_DOCS = 'https://github.com/alexhawat/my-ci/blob/main/docs/mergecraft-tab.md';
function mergecraftPanelMarkup(state, editor) {
  if (state === 'not-running') {
    return '<p>The editor service is not running. Start it on the my-ci host: <code>docker compose --profile mergecraft up -d editor</code></p>';
  }
  if (state === 'image-too-old') {
    return '<p>The review image is older than the editor. Rebuild it with <code>scripts/build_review.sh</code>, then start the editor service.</p>';
  }
  if (state === 'contract-mismatch') {
    const theirs = editor?.contract ?? 'another';
    return `<p>my-ci speaks editor contract ${EDITOR_CONTRACT} and the review image speaks ${esc(theirs)}. <code>Update my-ci, or rebuild the review image, so that they match.</code></p>`;
  }
  return '';
}
function mergecraftDropFrame() {
  setEditorFocus(false);
  searchFromEditor = false;
  mergecraftDirty(false);
  if (mergecraftData.readyTimer) { clearTimeout(mergecraftData.readyTimer); mergecraftData.readyTimer = null; }
  mergecraftData.ready = false;
  $('mergecraft-revision').textContent = '';
  $('mergecraft-connection').textContent = '';
  $('mergecraft-reload').hidden = true;
  $('mergecraft-focus').hidden = true;
  $('mergecraft-return').hidden = true;
  mergecraftData.shell?.dispose();
  mergecraftData.shell = null;
  mergecraftData.frameRepo = null;
  mergecraftData.panelMode = null;
  if (mergecraftData.frame) { mergecraftData.frame.remove(); mergecraftData.frame = null; }
}
function mergecraftDirty(flag) {
  if (mergecraftData.ready) $('mergecraft-connection').textContent = flag ? 'Connected · Unsaved changes' : 'Connected';
  if (flag) window.addEventListener('beforeunload', mergecraftBeforeUnload);
  else window.removeEventListener('beforeunload', mergecraftBeforeUnload);
}
function mergecraftBeforeUnload(event) { event.preventDefault(); event.returnValue = ''; }
function mergecraftLeave() {
  if (mergecraftData.shell) mergecraftData.shell.closing();
  mergecraftDropFrame();
}
async function mergecraftCanLeave(nextRepo = null, leavingView = false) {
  if (currentView !== 'mergecraft' || !mergecraftData.shell?.dirty) return true;
  const switching = leavingView || (nextRepo !== null && nextRepo !== mergecraftData.selected);
  if (!switching) return true;
  return confirmAction('Leave the editor',
    'Leave the mergeCraft editor? Changes in the editor that were not saved are lost.');
}
function mergecraftAskKey(name) {
  const dialog = $('mergecraft-key-dialog');
  $('mergecraft-key-name').textContent = `Credential: ${name}`;
  $('mergecraft-key-value').value = '';
  $('mergecraft-key-error').textContent = '';
  return new Promise(resolve => {
    let settled = false;
    const finish = value => {
      if (settled) return;
      settled = true;
      $('mergecraft-key-save').removeEventListener('click', save);
      $('mergecraft-key-cancel').removeEventListener('click', cancel);
      dialog.removeEventListener('close', close);
      $('mergecraft-key-value').value = '';
      if (dialog.open) dialog.close();
      resolve(value);
    };
    const save = () => {
      const value = $('mergecraft-key-value').value;
      if (!value) { $('mergecraft-key-error').textContent = 'Enter a private value.'; return; }
      finish(value);
    };
    const cancel = () => finish(null);
    const close = () => finish(null);
    $('mergecraft-key-save').addEventListener('click', save);
    $('mergecraft-key-cancel').addEventListener('click', cancel);
    dialog.addEventListener('close', close);
    dialog.showModal();
    $('mergecraft-key-value').focus();
  });
}
function mergecraftUi() {
  let base = '';
  return {
    frameWindow: () => mergecraftData.frame?.contentWindow || null,
    theme: () => document.documentElement.dataset.theme || 'light',
    readOnly: () => !mergecraftRow() || mergecraftRow().readOnly || mergecraftData.editor?.editor?.state !== 'ready',
    loaded: (name, revision, commit) => {
      // A settings-only acknowledgement has no new base revision.
      if (typeof name === 'string') base = 'Base ' + name + (typeof commit === 'string' ? ' · ' + commit.slice(0, 8) : '');
      const settings = typeof revision === 'string' && 'Settings ' + revision.slice(0, 8);
      $('mergecraft-revision').textContent = [settings, base].filter(Boolean).join(' · ');
    },
    confirm: (action, explanation, options) => confirmAction(action, explanation, options),
    askKey: name => mergecraftAskKey(name),
    openRun: id => {
      history.pushState({dashboardRunEntry: true}, '', routeHref('mergecraft', id, mergecraftData.selected));
      applyRoute().catch(error => notice(error.message));
    },
    configure: name => { configure(name).catch(error => notice(error.message)); },
    docs: () => window.open(MERGECRAFT_DOCS, '_blank', 'noopener,noreferrer'),
    workspace: action => {
      if (currentView !== 'mergecraft' || !mergecraftData.frame?.isConnected ||
          !mergecraftData.ready || document.querySelector('dialog[open]')) return false;
      if (action === 'search') searchRepositories(true);
      else setEditorFocus(action === 'expand');
      return true;
    },
    lost: mergecraftLostFrame,
    ready: () => {
      if (mergecraftData.readyTimer) { clearTimeout(mergecraftData.readyTimer); mergecraftData.readyTimer = null; }
      mergecraftData.ready = true;
      $('mergecraft-connection').textContent = 'Connected';
      $('mergecraft-reload').hidden = false;
      $('mergecraft-focus').hidden = false;
    },
    // The frame that asked for the write gets its reply and reloads by itself; a `reload`
    // event is only for a change made outside it (the Configure dialog).
    saved: message => {
      notice(message);
      loadMergecraft(mergecraftData.selected).catch(error => notice(error.message));
    },
    reloaded: () => { loadMergecraft(mergecraftData.selected).catch(error => notice(error.message)); },
    dirtyChanged: flag => mergecraftDirty(flag),
  };
}
function renderMergecraftPanel() {
  const panel = $('mergecraft-panel');
  const row = mergecraftRow();
  const state = mergecraftData.editor?.editor?.state;
  const live = mergecraftData.frame && mergecraftData.frameRepo === mergecraftData.selected;
  if (live && mergecraftData.shell?.dirty && (!row || state !== 'ready' || mergecraftData.error)) {
    $('mergecraft-status').textContent = 'Refresh failed. The draft is still open in this tab. Reloading will discard unsaved changes.';
    $('mergecraft-connection').textContent = 'Interrupted · Unsaved changes';
    $('mergecraft-return').hidden = false;
    return;
  }
  $('mergecraft-return').hidden = true;
  if (live && mergecraftData.ready) mergecraftDirty(mergecraftData.shell.dirty);
  if (!row || state !== 'ready') {
    mergecraftDropFrame();
    if (!row) replaceHTML(panel, '<p class="muted">Choose a repository to open its review pipeline.</p>');
    else if (mergecraftData.editor) replaceHTML(panel, mergecraftPanelMarkup(state, mergecraftData.editor.editor));
    else replaceHTML(panel, '<p class="muted">Loading the editor state…</p>');
    return;
  }
  if (mergecraftData.frame && mergecraftData.frameRepo === row.repo && mergecraftData.panelMode === 'frame') return;
  mergecraftDropFrame();
  mergecraftData.frameRepo = row.repo;
  mergecraftData.panelMode = 'frame';
  $('mergecraft-connection').textContent = 'Connecting…';
  panel.replaceChildren();
  const frame = document.createElement('iframe');
  frame.setAttribute('sandbox', 'allow-scripts');
  frame.setAttribute('referrerpolicy', 'no-referrer');
  frame.setAttribute('src', '/mergecraft/static/hosted.html');
  frame.setAttribute('title', 'mergeCraft pipeline editor');
  // Child hash traversal keeps the document. A second document load
  // ends the session even when the replacement never sends ready.
  let loaded = false;
  frame.addEventListener('load', () => {
    if (loaded && mergecraftData.frame === frame) mergecraftLostFrame();
    loaded = true;
  });
  panel.append(frame);
  mergecraftData.frame = frame;
  mergecraftData.shell = createShell({repo: row.repo, origin: 'null', api, ui: mergecraftUi()});
  mergecraftData.readyTimer = setTimeout(() => {
    if (mergecraftData.ready || mergecraftData.frame !== frame) return;
    mergecraftDropFrame();
    replaceHTML(panel, `<p>The editor did not answer. It may still be starting, or the connection was interrupted.</p>
      <button type="button" class="button" data-mergecraft-retry>Try again</button>
      <p class="muted">If it keeps failing, check the address: the editor can be framed only from the address in <code>LOCALCI_URL</code>.</p>`);
  }, 10000);
}
function mergecraftLostFrame() {
  ++mergecraftData.request;
  $('mergecraft-status').textContent = '';
  const warning = mergecraftData.shell?.dirty ? ' Unsaved changes cannot be recovered.' : '';
  mergecraftDropFrame();
  replaceHTML($('mergecraft-panel'), `<p>The editor session ended.${warning}</p>
    <button type="button" class="button" data-mergecraft-retry>Try again</button>`);
}
new MutationObserver(() => {
  if (mergecraftData.frame && !mergecraftData.frame.isConnected) mergecraftLostFrame();
}).observe($('mergecraft-panel'), {childList: true});
$('mergecraft-return').addEventListener('click', () => mergecraftData.frame?.focus());
$('mergecraft-reload').addEventListener('click', async () => {
  const frame = mergecraftData.frame;
  if (!frame || !await mergecraftCanLeave(null, true) || frame !== mergecraftData.frame) return;
  mergecraftLeave();
  await loadMergecraft(mergecraftData.selected);
});
$('mergecraft-list').addEventListener('click', async event => {
  const button = event.target.closest('[data-mergecraft-repo],[data-pin],[data-shortcut]');
  if (!button) return;
  const {pin, shortcut, mergecraftRepo} = button.dataset;
  if (pin) {
    pins = pins.includes(pin) ? pins.filter(id => id !== pin) : [...pins, pin];
    renderExplorer();
    $('mergecraft-list').querySelector(`[data-pin="${CSS.escape(pin)}"]`)?.focus();
    return;
  }
  const repo = mergecraftRepo || shortcut;
  if (!await mergecraftCanLeave(repo)) { button.focus(); return; }
  if (narrowEditor.matches) showExplorer(false);
  // The route does not change for the selected repository, so ask again for a missing frame.
  if (repo === mergecraftData.selected) {
    if (!mergecraftData.frame) await loadMergecraft(repo);
    return;
  }
  history.pushState({}, '', routeHref('mergecraft', null, repo));
  applyRoute().catch(error => notice(error.message));
});
$('mergecraft-panel').addEventListener('click', event => {
  const button = event.target.closest('[data-mergecraft-retry]');
  if (!button) return;
  button.disabled = true;
  loadMergecraft(mergecraftData.selected).catch(error => notice(error.message));
});
async function goMergecraft(repo) {
  if (!await mergecraftCanLeave(repo)) return;
  history.pushState({}, '', routeHref('mergecraft', null, repo));
  applyRoute().catch(error => notice(error.message));
}
window.addEventListener('message', event => {
  // The shell checks the same pair; repeat it here so the handler never hands an
  // event from another window or origin to the contract code.
  if (!mergecraftData.shell || event.origin !== 'null'
    || event.source !== mergecraftData.frame?.contentWindow) return;
  mergecraftData.shell.handle(event).catch(error => notice(error.message));
});
let observedTheme = document.documentElement.dataset.theme;
new MutationObserver(() => {
  const theme = document.documentElement.dataset.theme;
  if (theme === observedTheme) return;
  observedTheme = theme;
  mergecraftData.shell?.sendTheme(theme);
}).observe(document.documentElement, {attributes: true, attributeFilter: ['data-theme']});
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
    $(prefix+'-search').value='';
    for(const key of ['repo','result'])restoreCategory($(prefix+'-'+key), []);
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
  const names=[...new Set(runs.map(r=>r.repo))].sort();
  setFilterOptions($(id), names.map(name => [name, name]));
}
function filteredRuns(runs,prefix,sort) {
  return historyRows(runs,{query:$(prefix+'-search').value,repo:categoryValues($(prefix+'-repo')),result:categoryValues($(prefix+'-result')),...periodFilter(prefix),sort:sort.key,direction:sort.direction,includeMerge:prefix==='overview'},{date,elapsed,fixed,memory});
}
function filterRuns() {
  updateRunRepositories('run-repo',state.runs);
  const runs=filteredRuns(state.runs,'run',historySort);
  $('history-count').textContent=`${runs.length} of ${state.runs.length} recent runs (latest 100)`;
  const actions = historyRunActions(selectionRuns(), state.repos, pendingHistoryPRs);
  replaceHTML($('all-runs'),attemptLedger(runs,actions,{sort:historySort,group:$('history-group').checked,
    esc,badge,format:{date,elapsed,fixed,memory}}));
  $('history-order').value = historySort.key;
  $('history-direction').textContent = historySort.direction === 'desc' ? 'Descending ↓' : 'Ascending ↑';
}
function incidentNotes(record) {
  return (record.github_incident_notes || []).map(note=>'<small>'+esc(note)+'</small>').join('');
}
function renderIncidents(feed) {
  const panel=$('github-incidents');
  panel.hidden=!feed || (!feed.incidents.length && !feed.stale);
  if(panel.hidden)return;
  const age=feed.checked ? 'Last checked '+date(feed.checked) : 'Awaiting first successful check';
  const heading=feed.stale ? 'GitHub Status · current status unavailable' : 'GitHub incidents';
  const rows=feed.incidents.map(item=>`<li><a href="https://www.githubstatus.com/incidents/${encodeURIComponent(item.id)}" target="_blank" rel="noreferrer">${esc(item.name)}</a> · ${esc(item.status)} · ${esc(item.components.join(', '))}</li>`);
  updatePanel(panel,'<strong>'+heading+'</strong> · '+esc(age)+(rows.length?'<ul>'+rows.join('')+'</ul>':''));
}
function render() {
  renderIncidents(state.github_status);
  const enabled=state.repos.filter(r=>r.enabled), watched=state.repos.filter(watchOnly), done=state.runs.filter(r=>['success','failure','error','blocked'].includes(r.state));
  $('host-label').textContent=state.host || 'Worker'; titlePage();
  const health = state.worker?.online;
  $('worker-state').textContent = health == null ? 'Unknown' : health ? 'Online' : 'Offline';
  $('worker-state').parentElement.dataset.state = health == null ? 'unknown' : health ? 'online' : 'offline';
  $('enabled').textContent=enabled.length; $('discovered').textContent=`${state.repos.length} repositories available${watched.length?` · ${watched.length} watched`:''}`;
  $('queue').textContent = state.queue ? `${state.queue.running} running · ${state.queue.queued} queued` : 'Waiting for queue';
  renderRunLimit();
  $('pass').textContent=done.length?Math.round(done.filter(r=>r.state==='success').length/done.length*100)+'%':'—';
  $('disk').textContent=state.disk_free == null ? '—' : Math.floor(state.disk_free/2**30)+' GiB';
  $('pass-window').textContent='Across ' + done.length + ' passed, failed, errored or blocked records in the recent ' + state.runs.length + ' attempts.';
  $('retention').textContent=state.retention_days == null ? '' : 'Run evidence retained ' + state.retention_days + ' days.';
  $('account').textContent=state.login?`● ${state.login} · GitHub connected`:'Waiting for GitHub login';
  if ($('logout-dashboard')) $('logout-dashboard').hidden = !state.dashboard_auth?.session;
  $('updated').textContent=state.last_poll?'Synced '+date(state.last_poll):'Waiting for first sync';
  if (state.last_poll && Date.now()/1000 - state.last_poll > 3 * (state.poll_seconds || 60)) $('updated').textContent += ' · sync overdue';
  renderCurrentList();
  showIntegrations(); showMergecraftLink(); if(currentView==='preferences') renderPreferences();
  // The worker's own error is shown while it lasts and cleared when it ends, without
  // replacing a message from an action the operator has just taken in a dialog.
  if(state.error){if(state.error!==workerError){workerError=state.error;$('notice').textContent=workerError;$('notice').hidden=false;}}
  else if(workerError){if($('notice').textContent===workerError)$('notice').hidden=true;workerError='';}
  $('worker-notice').hidden=!state.worker || state.worker.online;
}
async function readDashboard(shellOnly) {
  const revision = executionRevision, connectionsAtStart = connectionsRevision, pauseAtStart = prPauseRevision;
  const next = await api('/state');
  // A snapshot taken before Pause or Resume could offer the previous action again.
  if (pauseAtStart !== prPauseRevision) return;
  // A poll started before a successful save can carry the previous limit.
  if (revision !== executionRevision) next.execution = state.execution;
  if (connectionsAtStart !== connectionsRevision) next.integrations = state.integrations;
  state = next;
  render();
  if (shellOnly) return;
  if (selectedRun && $('run-detail').open) await refreshRun();
  if (currentView === 'analytics') return loadAnalytics();
  if (currentView === 'prs' && prMode === 'open') return loadPRs();
  if (currentView === 'lanes') return loadLanes();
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
async function dependencyCacheSize(name) {
  const el=$('repo-dependency-cache-size'); if(!el) return;
  try{const r=await api(`/repos/${name}/dependency-cache`);el.textContent=(r.bytes?` (${(r.bytes/(1024*1024)).toFixed(1)} MiB on disk)`:'')+(r.purge_pending?' (clearing)':'');
  }catch{el.textContent='';}
}
async function configure(name) {
  selectedRepo=state.repos.find(r=>r.name===name);const r=selectedRepo;addedPaths.clear();
  repoSession++; draftBase=null; immediateActions.clear();
  $('workflow-audit-refresh').disabled=false;
  for(const scope of ['ci','review']) $(scope+'-credential-result').textContent='';
  document.querySelector(`input[name="repo-mode"][value="${effectiveMode(r)}"]`).checked=true;
  $('repo-backup-workflow').value=r.config.backup_workflow||'ci.yml';
  $('repo-backup-delay').value=r.config.backup_delay_minutes??10;
  $('settings-error').textContent='';$('settings-title').textContent=name;$('repo-hosted-pause').checked=!!r.config.github_actions_pause;showLocalSettings();$('repo-run-bot-prs').checked=!!r.config.run_bot_prs;$('repo-dependency-cache').checked=!!r.config.dependency_cache_enabled;dependencyCacheSize(name);$('repo-publish-workflow-review').checked=!!r.config.publish_workflow_review;$('repo-review').checked=!!r.config.review;$('repo-review-threshold').value=r.config.review_failure_threshold||'major';
  const reviewPipeline=Array.isArray(r.config.review_pipeline)?r.config.review_pipeline:[];
  $('repo-mergecraft-summary').textContent=`${reviewersSentence({reviewers:reviewPipeline.length?'my-ci':r.config.review?'base':'none',reviewerCount:reviewPipeline.length})} · ${reviewThresholdLabel(r.config.review_failure_threshold)||'Major or Critical'}`;
  $('repo-mergecraft-edit').dataset.mergecraftRepo=name;
  $('repo-mergecraft-edit').href=routeHref('mergecraft',null,name);
  $('repo-require-previous').checked=!!r.config.require_previous_workflow_success;
  $('repo-ci-requires-review').checked=!!r.config.ci_requires_review;
  const merge=r.config.auto_merge||{};$('repo-auto-merge').checked=!!merge.enabled;$('repo-auto-merge-label').value=merge.label||'execution-files';$('repo-auto-merge-prefix').value=merge.path_prefix||'';$('repo-auto-merge-method').value=merge.method||'merge';$('repo-auto-merge-delete-branch').checked=merge.delete_branch??true;$('auto-merge-options').open=!!merge.enabled;$('repo-auto-merge-result').textContent=merge.enabled||r.auto_merge_result?autoMergeSummary(r.auto_merge_result):'';
  $('repo-github-auth').value=r.config.github_auth||'none';$('repo-parallel').value=r.config.job_parallelism||1;$('repo-timeout').value=(r.config.timeout||7200)/60;$('repo-review-timeout').value=(r.config.review_timeout||3000)/60;$('repo-review-token-ceiling').value=r.config.review_token_ceiling??'';
  variableRows(r.config.variables||{});$('workflow-options').textContent='Loading workflows…';workflowChoices=[];workflowsLoaded=false;
  $('add-workflow').open=false;for(const id of ['add-path','add-name','add-yaml','add-file'])$(id).value='';$('add-workflow-result').textContent='';
  $('base-credentials').open=false;
  resetLanes(r);loadLaneChoices(r);
  renderSecrets();credentialChoices();showLocalSettings();draftBase=Object.fromEntries(Object.entries(readDraft()).map(([key,value])=>[key,JSON.stringify(value)]));updateDraft();$('settings').showModal();
  await loadWorkflowChoices(r.config.workflows||[]);
  void loadWorkflowAudit();
}
// Files outside .github/workflows/ added in this dialog, listed until it closes.
const addedPaths=new Set();
const sourceLabel={workflows:'GITHUB BASE → LOCAL DOCKER',repository:'REPOSITORY FILE · BASE → LOCAL DOCKER',local:'LOCAL ONLY'};
const auditStatus = {pass:['success','Pass'],fail:['failure','Fail'],n_a:['none','Not applicable']};
function renderWorkflowAudit(report) {
  const panel = $('workflow-audit-score'), table = $('workflow-audit-checks'), status = $('workflow-audit-status');
  if (!report) {
    panel.hidden = table.hidden = true;
    status.textContent = 'No workflow audit yet.';
    return;
  }
  const when = report.audited_at ? date(report.audited_at) : 'unknown time';
  const ziz = report.zizmor_error ? report.zizmor_error : report.zizmor_available ? `${(report.zizmor_findings || []).length} zizmor finding(s)` : 'zizmor not installed';
  status.textContent = `Audited ${report.ref || 'default branch'} at ${when} · ${ziz}.`;
  replaceHTML(panel, `<div><dt>Score</dt><dd>${esc(String(report.score?.percent ?? 0))}%</dd></div><div><dt>Passed</dt><dd>${esc(String(report.score?.passed ?? 0))}</dd></div><div><dt>Failed</dt><dd>${esc(String(report.score?.failed ?? 0))}</dd></div>`);
  panel.hidden = false;
  const rows = (report.checks || []).map(check => {
    const findings = (check.findings || []).slice(0, 3).map(f => `<small>${esc(f.file)}${f.job ? ' · ' + esc(f.job) : ''} — ${esc(f.detail)}</small>`).join('');
    const extra = check.pinned_ratio != null ? `<small>Pinned ${Math.round(check.pinned_ratio * 100)}% (${check.pinned_count}/${(check.pinned_count||0)+(check.unpinned_count||0)})</small>` : '';
    const [tone, label] = auditStatus[check.status] || ['none', check.status];
    return `<tr><td><span class="badge ${esc(tone)}">${esc(label)}</span></td><td>${esc(check.title)}</td><td>${findings}${extra}</td></tr>`;
  });
  replaceHTML(table, rows.length ? `<div class="data-table"><table><thead><tr><th>Status</th><th>Check</th><th>Details</th></tr></thead><tbody>${rows.join('')}</tbody></table></div>` : '<p class="muted">No checks ran.</p>');
  table.hidden = false;
}
async function loadWorkflowAudit() {
  const session = repoSession, name = selectedRepo?.name;
  if (!name) return;
  $('workflow-audit-status').textContent = 'Loading workflow audit…';
  $('workflow-audit-score').hidden = $('workflow-audit-checks').hidden = true;
  try {
    const report = await api(`/repos/${name}/workflow-audit`);
    if (session !== repoSession) return;
    renderWorkflowAudit(report);
  } catch (error) {
    if (session !== repoSession) return;
    $('workflow-audit-status').textContent = error.message || 'Workflow audit failed.';
  }
}
async function refreshWorkflowAudit() {
  const session = repoSession, name = selectedRepo?.name;
  if (!name) return;
  const button = $('workflow-audit-refresh');
  button.disabled = true;
  $('workflow-audit-status').textContent = 'Refreshing workflow audit…';
  try {
    const report = await api(`/repos/${name}/workflow-audit`, {method:'POST'});
    if (session !== repoSession) return;
    renderWorkflowAudit(report);
  } catch (error) {
    if (session !== repoSession) return;
    $('workflow-audit-status').textContent = error.message || 'Workflow audit refresh failed.';
  } finally {
    if (session === repoSession) button.disabled = false;
  }
}
async function loadWorkflowChoices(selected) {
  const session=repoSession, request=++workflowRequest, name=selectedRepo.name, include=[...addedPaths].map(p=>'include='+encodeURIComponent(p)).join('&');
  try {
    const choices=await api(`/repos/${name}/workflows${include?'?'+include:''}`);
    if(session!==repoSession||request!==workflowRequest)return;
    workflowChoices=choices.filter(w=>!w.review);
    workflowsLoaded=true;
    const saved = new Set(selectedRepo.config.workflows || []);
    const listed = new Set(workflowChoices.map(w => w.path));
    const rows = workflowChoices.map(w=>{
      const off=!!w.error || (!w.pr && !saved.has(w.path));
      const why=w.error?` · ${w.error}`:!w.pr?' · not a PR workflow':'';
      const version=w.local_version?`${w.source==='local'?'LOCAL ONLY':'LOCAL'} v${w.local_version}`:sourceLabel[w.source]||sourceLabel.workflows;
      return `<div class="workflow-row"><label class="workflow ${off?'workflow-disabled':''}"><input type="checkbox" name="workflow" value="${esc(w.path)}" ${off?'disabled':''} ${selected.includes(w.path)&&!off?'checked':''}><span>${esc(w.name)}<small>${esc(w.path)} · ${version}${esc(why)}</small><small>${esc((w.jobs||[]).join(' · '))}</small></span></label>${w.error?'':`<button type="button" class="button" data-edit-workflow="${esc(w.path)}">Edit local copy</button>`}</div>`;
    });
    for (const path of saved) {
      if (listed.has(path)) continue;
      rows.push(`<div class="workflow-row"><label class="workflow"><input type="checkbox" name="workflow" value="${esc(path)}" ${selected.includes(path)?'checked':''}>
        <span>${esc(path)}<small>Saved workflow missing from discovery. Uncheck to remove it.</small></span></label></div>`);
    }
    replaceHTML($('workflow-options'),rows.join('') || '<p class="muted">No CI workflows found. Add one from a YAML file below.</p>');
    $('variable-names').innerHTML=[...new Set(choices.flatMap(w=>w.variables||[]))].map(v=>`<option value="${esc(v)}"></option>`).join('');credentialChoices();
  }catch(e){if(session===repoSession && request===workflowRequest) $('workflow-options').textContent=e.message;}
}
let repoSession=0, workflowRequest=0, draftBase=null, savingRepo=false;
const immediateActions = new Set();
const repositoryMode = () => document.querySelector('input[name=repo-mode]:checked')?.value || 'off';
function readDraft() {
  const values = ids => ids.map(id => $(id).type==='checkbox' ? $(id).checked : $(id).value);
  return {
    Mode:repositoryMode(),
    Workflows:workflowsToSave({saved:selectedRepo.config.workflows||[],choices:workflowChoices,checked:selectedWorkflows(),loaded:workflowsLoaded}).slice().sort(),
    'Dependency cache':values(['repo-dependency-cache']),
    'Backup CI':values(['repo-backup-workflow','repo-backup-delay']),
    Limits:values(['repo-require-previous','repo-parallel','repo-timeout','repo-github-auth','repo-run-bot-prs']),
    Variables:[...$('variable-rows').querySelectorAll('input')].map(el=>el.value),
    mergeCraft:values(['repo-publish-workflow-review','repo-ci-requires-review','repo-review','repo-review-threshold','repo-review-token-ceiling','repo-review-timeout']),
    Automation:values(['repo-auto-merge','repo-auto-merge-label','repo-auto-merge-prefix','repo-auto-merge-method','repo-auto-merge-delete-branch','repo-hosted-pause']),
    Lanes:laneDraft,
  };
}
function changedGroups() {
  if (!draftBase) return [];
  const current=readDraft();
  return Object.keys(current).filter(key=>JSON.stringify(current[key])!==draftBase[key]);
}
function updateDraft() {
  if (!draftBase) return;
  const changes=changedGroups();
  $('repo-draft').textContent = (changes.length?`Unsaved: ${changes.join(', ')}.`:'No pending changes.')+
    (immediateActions.size?` Saved separately: ${[...immediateActions].join(', ')}.`:'');
}
function showLocalSettings() {
  const mode=repositoryMode(), run=runsLocally(mode);
  $('local-settings').hidden=!run;
  $('repo-secrets').hidden=!run;
  // Dormant options retain their values; hidden required fields must not block Save.
  for (const group of [$('local-settings'),$('repo-mergecraft')]) {
    for (const field of group.querySelectorAll('input[type=number]')) field.disabled=!run;
  }
  const backup=mode==='backup';
  $('backup-ci-options').hidden=!backup;
  $('repo-backup-workflow').disabled=!backup;
  $('repo-backup-delay').disabled=!backup;
  showIntegrations();
  if (!selectedRepo) return;
  const auto=automationState(mode,$('repo-auto-merge').checked);
  $('repo-effect').textContent=modeDescription(mode,effectiveMode(selectedRepo),$('repo-backup-workflow').value.trim())+' Auto-merge: '+auto+'.';
  const fields=[['Policy',auto],['PR label',$('repo-auto-merge-label').value || 'execution-files'],['Path prefix',$('repo-auto-merge-prefix').value || 'Any path'],['Method',$('repo-auto-merge-method').selectedOptions[0]?.textContent || 'Merge commit'],['Branch after merge',$('repo-auto-merge-delete-branch').checked?'Delete if eligible':'Keep']];
  $('repo-auto-merge-summary').innerHTML=fields.map(([name,value])=>`<div><dt>${esc(name)}</dt><dd>${esc(value)}</dd></div>`).join('');
  updateDraft();
}
function showIntegrations() {
  $('repo-mergecraft').hidden=!runsLocally(repositoryMode());
  $('native-review-settings').hidden=!mergecraft();
  $('repo-ci-requires-review').disabled=!$('repo-review').checked;
  for (const button of $('settings').querySelectorAll('[data-section]')) button.hidden=$(button.dataset.section).hidden;
}
async function mayDiscardRepo() {
  return !savingRepo && (!changedGroups().length || await confirmAction('Discard repository changes','Discard the unsaved repository draft. Credentials and workflow revisions saved separately are already active.'));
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
  const session=repoSession, repo=selectedRepo, result=$('add-workflow-result'),source=workflowSource(),selected=selectedWorkflows();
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
    if(session!==repoSession)return;
    await api(`/repos/${repo.name}/workflow`,{method:'PUT',body:JSON.stringify({path,content,source_ref:source==='file'?`uploaded file ${file.name}`.slice(0,200):'pasted YAML',expected_version:0})});
  }
  if(session!==repoSession)return;
  await loadWorkflowChoices([...selected,path]);
  if(session!==repoSession)return;
  const added=workflowChoices.find(w=>w.path===path);
  if(!added){addedPaths.delete(path);await loadWorkflowChoices(selected);result.textContent=`${path} could not be listed.`;return;}
  result.textContent=added.error||!added.pr?`${path} was added but cannot run: ${added.error||'it has no on: pull_request trigger'}.`:`Added and selected ${path}. Save repository settings to use it in new runs.`;
  if(source!=='repository'){immediateActions.add('local workflow');updateDraft();}
  if(source==='repository'&&!added.error)$('add-path').value='';
  if(source!=='repository'){for(const id of ['add-name','add-yaml','add-file'])$(id).value='';}
}
function selectedWorkflows(){return [...document.querySelectorAll('input[name=workflow]:checked:not(:disabled)')].map(x=>x.value);}
async function removeCredential(button) {
  const [scope,name]=button.dataset.deleteSecret.split(':');
  const repo=selectedRepo, session=repoSession, status=$(scope+'-credential-result');
  if (button.disabled || !await confirmAction('Remove credential',`Remove ${scope.toUpperCase()} credential ${name} from ${repo.name}. This takes effect immediately.`) || session!==repoSession) return;
  button.disabled=true;
  try {
    await api(`/repos/${repo.name}/secrets/${scope}/${encodeURIComponent(name)}`,{method:'DELETE'});
    const scoped=scope+':'+name;
    for(const entry of new Set([repo,state.repos.find(r=>r.name===repo.name)])) if(entry) entry.secrets=(entry.secrets||[]).filter(k=>k!==scoped);
    if(session!==repoSession) return;
    renderSecrets();credentialChoices();immediateActions.add('credential removal');updateDraft();
    status.textContent=`Removed ${name} from ${repo.name}.`;
    const list=$(scope==='ci'?'secret-list':'review-secret-list');
    (list.querySelector('button') || $(scope==='ci'?'secret-choice':'base-secret-name')).focus();
  } catch(error) {
    if(session===repoSession) {status.textContent=error.message;button.disabled=false;button.focus();}
  }
}
function renderSecrets() {
  const names=(selectedRepo.secrets||[]);
  for (const [scope, id] of [['ci','secret-list'], ['review','review-secret-list']]) {
    const scoped=names.filter(key=>key.startsWith(scope+':'));
    $(id).innerHTML=scoped.map(key=>`<div class="credential-row"><small>${scope.toUpperCase()}</small><code>${esc(key.split(':')[1])}</code><button type="button" class="button" data-delete-secret="${esc(key)}" aria-label="Remove ${scope.toUpperCase()} credential ${esc(key.split(':')[1])}">Remove</button></div>`).join('')||'<span class="muted">No saved credentials</span>';
  }
  const keys=names.filter(k=>k.startsWith('review:')).map(k=>k.split(':')[1]);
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
let editorRequest=0;
async function openEditor(path) {
  const session=repoSession, repo=selectedRepo, request=++editorRequest;editor=null;$('workflow-save').disabled=$('workflow-reset').disabled=true;
  $('editor-result').textContent='';$('editor-title').textContent=path;$('workflow-yaml').value='Loading…';$('workflow-editor').showModal();
  let data;
  try {data=await api(`/repos/${repo.name}/workflow?path=${encodeURIComponent(path)}`);}
  catch(e){if(session===repoSession && request===editorRequest)$('editor-result').textContent=e.message;return;}
  if(session!==repoSession||request!==editorRequest||!$('workflow-editor').open)return;
  $('workflow-save').disabled=$('workflow-reset').disabled=false;
  editor={...data,repo:repo.name,expected_version:data.version};renderEditor(data);
  $('editor-version').innerHTML=`<option value="current">${data.version?'Active local v'+data.version:'Imported GitHub version'}</option>`+data.versions.filter(v=>v.version!==data.version).map(v=>`<option value="${v.version}">Local v${v.version} · ${date(v.created)}</option>`).join('');
}
function renderEditor(data) {
  const local=data.path?.startsWith('local:');$('workflow-yaml').value=data.content;
  $('editor-source').textContent=local?`Local-only workflow, version ${data.version} · ${data.source_ref}. It exists only on this worker; saving creates a new version for future runs.`:`${data.version?'Local version '+data.version:'GitHub import'} · source commit/ref ${data.source_ref}. Saving creates a new local version for future runs.`;
  $('workflow-reset').textContent=local?'Delete local workflow':'Use GitHub version again';$('workflow-reset').classList.toggle('danger',local);
}
async function openRun(id) {
  selectedRun = id;
  $('run-back').textContent = 'Back to ' + destinations[currentView];
  await investigator.open(id);
}
$('run-detail').addEventListener('close', () => { if (!$('run-detail').open) selectedRun = null; });
const investigator = investigationView({get:$, api, host:() => state.host || 'configured worker',
  refreshDashboard:refresh, esc, badge, date, elapsed, fixed, memory,
  mergecraft, mergecraftHref: repo => routeHref('mergecraft', null, repo)});
function refreshRun() { return investigator.refresh(); }
let executionRequest=0, executionCapacity=null, savedAllocation=null;
async function loadExecution() {
  const request=++executionRequest;
  const live=()=>request===executionRequest && currentView==='execution';
  loadUpdate();
  api('/auto-merge').then(data=>{if(live())$('auto-merge-interval').value=data.settings.interval_seconds;}).catch(e=>{if(live())$('auto-merge-saved').textContent=e.message;});
  try {
    const {settings,capacity}=await api('/execution');
    if (!live()) return;
    executionCapacity=capacity;savedAllocation=settings;
    for(const [id,key] of [['max-runs','max_parallel_runs'],['max-retries','max_retries'],['run-cpus','cpus_per_run'],['run-memory','memory_gb_per_run']]) $(id).value=settings[key];
    $('queue-paused').checked=settings.paused;
    $('host-capacity').textContent=allocation(capacity,settings)?`${state.host||'Worker'} · ${capacity.cpus} logical CPUs · ${capacity.memory_gb} GiB RAM`:'Waiting for a host capacity report.';
    capacityPlan();
  } catch(error) {
    if(live()) {$('execution-result').textContent=error.message;executionCapacity=null;capacityPlan();}
  }
}
let updateActive = false;
let pendingRelease;
const updatePoll = createPoller(readUpdate, {
  // A brief disconnect is expected during a restart. Retry once at normal cadence.
  firstRetry: 5000,
  visible: !document.hidden,
  enabled: () => currentView === 'execution' && updateActive,
  onError(message) {
    $('update-status').textContent = 'Waiting for my-ci to respond: ' + message;
    $('update-now').disabled = true;
  },
});
function loadUpdate() {
  updateActive = true;
  return updatePoll.refresh();
}
const shortSha = sha => sha ? sha.slice(0,7) : 'unknown';
async function readUpdate() {
  if (currentView !== 'execution') return;
  const data = await api('/update');
  const u=data.update||{}, latest=data.latest||{}, active=['requested','running'].includes(u.state);
  const current=data.current?`<code>${esc(shortSha(data.current))}</code>`:'an unrecorded build';
  const upstream=latest.sha?`<a href="${esc(latest.url)}" target="_blank" rel="noreferrer"><code>${esc(shortSha(latest.sha))}</code></a> ${esc(latest.tag)} · ${date(latest.date)}`:esc(latest.error||'unknown');
  const upToDate=Boolean(data.current&&latest.sha&&data.current===latest.sha);
  $('update-versions').innerHTML=`Running ${current}. Latest release from ${esc(latest.repo||'upstream')}: ${upstream}.${upToDate?' This deployment is up to date.':''}`;
  const status={
    requested:`Update requested ${date(u.requested)}. New runs are paused until it finishes; waiting for ${data.active_runs} active run${data.active_runs===1?'':'s'} to finish.`,
    running:`Updating since ${date(u.started)}: pulling, rebuilding and restarting my-ci. The dashboard disconnects for about a minute.`,
    succeeded:`Last update finished ${date(u.finished)}${u.to?`: now at ${esc(shortSha(u.to))}`:''}.`,
    failed:`Last update failed ${date(u.finished)}: ${esc(u.error||'see the log')}. Runs have resumed.`,
    cancelled:`Update cancelled ${date(u.finished)}.`,
  }[u.state];
  $('update-status').innerHTML=[status,data.unavailable&&!active?esc(data.unavailable):''].filter(Boolean).join(' ');
  const {repo,tag,sha,dashboard,executor}=latest;
  pendingRelease=repo&&tag&&sha&&dashboard&&executor?{repo,tag,sha,dashboard,executor,from:data.current}:null;
  $('update-now').disabled=active||Boolean(data.unavailable)||upToDate||!pendingRelease;
  $('update-now').textContent=upToDate?'Up to date':'Update to release';
  $('update-cancel').hidden=u.state!=='requested';
  $('update-log-box').hidden=!u.log; $('update-log').textContent=u.log||'';
  updateActive = active;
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
function capacityPlan() {
  const draft={max_parallel_runs:Number($('max-runs').value),cpus_per_run:Number($('run-cpus').value),memory_gb_per_run:Number($('run-memory').value)};
  const proposed=allocation(executionCapacity,draft), saved=savedAllocation&&allocation(executionCapacity,savedAllocation);
  const panel=$('capacity-plan');
  if(!proposed || !saved) {panel.textContent='Available capacity is unknown until the worker reports.';return;}
  const constraint=[];
  const rows=[['cpu','CPU','cores'],['ram','Memory','GiB']].map(([key,label,unit])=>{
    const {requested,available,reserved,remaining}=proposed[key];
    if(remaining<0)constraint.push(label);
    const amount = n => esc(n) + ' ' + unit;
    const balance = remaining < 0 ? amount(-remaining) + ' over budget' : amount(remaining) + ' remaining';
    const cells = {
      resource:label, budget:amount(available), saved:amount(saved[key].requested),
      proposed:amount(requested) + `<meter min="0" max="${available}" value="${Math.min(available,requested)}" aria-label="${label} requested allocation"></meter>`,
      remaining:`<span class="${remaining<0?'budget-over':'muted'}">${balance}</span>`,
      total:amount(proposed[key].total), reserve:amount(reserved),
    };
    return '<tr>' + tableCells('capacity',cells) + '</tr>';
  });
  replaceHTML(panel,dataTable('capacity','<tbody>' + rows.join('') + '</tbody>')+`<p>${constraint.length?'Reduce the proposed '+constraint.join(' and ')+' allocation before saving.':'The proposed allocation fits this host.'}</p><small class="muted">Allocation ceilings apply to new runs. CI and review share each run’s allocation.</small>`);
}
let analyticsRequest=0, analyticsData=null, analyticsLoadedAt=0;
function timingStatsTable(id, rows, emptyText) {
  if (!rows?.length) return `<p class="muted">${emptyText}</p>`;
  const body = rows.map(row => {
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
  }).join('');
  return dataTable(id, '<tbody>' + body + '</tbody>');
}
function renderTimingAnalytics(timings) {
  if (!timings) return;
  const queue = timings.queue || {};
  const cards = [
    ['Queue median', timingSec(queue.p50_seconds), 'Worker start − run created'],
    ['Queue p95', timingSec(queue.p95_seconds), `${queue.samples || 0} samples`],
    ['Slowest p95', timingSec(timings.slowest_gating?.[0]?.p95_seconds), timings.slowest_gating?.[0]?.label || 'No gating checks'],
    ['Regressions', String(timings.regressions?.length || 0), 'vs equal prior window'],
  ];
  replaceHTML($('analytics-timing-metrics'), cards.map(([label,value,detail]) => `<article><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(detail)}</small></article>`).join(''));
  replaceHTML($('analytics-timing-slow'), timingStatsTable('timing-slow', timings.slowest_gating, 'No gating check timings in this period.'));
  replaceHTML($('analytics-timing-regress'), timingStatsTable('timing-regress', timings.regressions, 'No significant slowdowns versus the prior window.'));
  replaceHTML($('analytics-timing-workflows'), timingStatsTable('timing-workflow', timings.workflows, 'No workflow-level timings recorded.'));
  replaceHTML($('analytics-timing-jobs'), timingStatsTable('timing-job', timings.jobs, 'No job timings (act events may have been pruned).'));
  replaceHTML($('analytics-timing-steps'), timingStatsTable('timing-step', timings.steps, 'No step timings (act events may have been pruned).'));
  $('analytics-timing-note').textContent = timings.note || '';
}
function syncAnalyticsRepoOptions(repositories = [], selected) {
  const select = $('analytics-repo');
  const value = selected ?? select.value;
  // A filtered answer names only the selected repository; keep offering the others.
  const repos = [...new Set([...state.repos.map(repo => repo.name), ...repositories.map(row => row.repo), value].filter(Boolean))].sort();
  select.innerHTML = '<option value="">All repositories</option>' + repos.map(repo => `<option value="${esc(repo)}">${esc(repo)}</option>`).join('');
  if (value && repos.includes(value)) select.value = value;
}
function usageTable(rows, first) {
  if(!rows.length)return '<p class="muted">No retained runs in this period.</p>';
  const id = first === 'day' ? 'daily' : 'usage';
  const body = rows.map(r => {
    const cells = {
      [first]:esc(r[first]), runs:esc(r.runs), success:esc(r.success), failure:esc(r.failure),
      minutes:fixed(r.minutes), cpu:r.runs && !r.measured_runs ? 'Unmeasured' : fixed(r.cpu_minutes),
      peak:r.measured_runs ? memory(r.peak_memory_bytes) : '—', coverage:esc(r.measured_runs) + ' / ' + esc(r.runs),
      unmeasured:esc(r.runs - r.measured_runs), average:r.runs ? fixed(r.minutes / r.runs) : '—',
    };
    return '<tr>' + tableCells(id,cells) + '</tr>';
  }).join('');
  return dataTable(id,'<tbody>' + body + '</tbody>');
}
function renderDailyUsage() {
  if(!analyticsData) return;
  const metric=$('analytics-measure').value, cpu=metric==='cpu_minutes';
  const days=usageDays(analyticsData.daily,analyticsData.days,analyticsLoadedAt),max=Math.max(1,...days.map(d=>d[metric]));
  const bars=days.map((d,i)=>{
    const unknown=cpu&&d.runs>0&&!d.measured_runs, height=!d.runs||unknown?3:Math.max(2,d[metric]/max*90);
    const reading=!d.runs?'No retained runs':unknown?'Unmeasured CPU':fixed(d[metric])+(cpu?' core-min':' min');
    return `<rect x="${i*10+1}" y="${95-height}" width="8" height="${height}" class="usage-${!d.runs?'empty':unknown?'missing':'measured'}"><title>${esc(d.day)} · ${reading} · ${d.measured_runs} of ${d.runs} runs measured</title></rect>`;
  });
  const unit=cpu?'CPU core-minutes':'elapsed minutes';
  $('analytics-chart').innerHTML=`<svg class="usage-chart" role="img" aria-label="Daily ${unit} in UTC. Values are available in Daily measurements." viewBox="0 0 ${days.length*10} 96" preserveAspectRatio="none">${bars.join('')}</svg><div class="usage-axis"><span>${days[0].day}</span><span>${days.at(-1).day}</span></div><p class="muted">Peak daily scale · ${fixed(max)} ${unit}. Grey marks days with no retained runs.${cpu?' Amber marks runs without CPU samples.':''}</p>`;
  replaceHTML($('analytics-daily'),usageTable(days,'day'));
}
async function loadAnalytics() {
  const request=++analyticsRequest, days=Number($('analytics-days').value);
  const repo=$('analytics-repo').value;
  const live=()=>request===analyticsRequest && currentView==='analytics' && Number($('analytics-days').value)===days && $('analytics-repo').value===repo;
  if(analyticsData?.days!==days || analyticsData?.repo!==repo){$('analytics-content').hidden=true;$('analytics-status').textContent='Loading usage for the selected period…';}
  try {
    const params=new URLSearchParams({days:String(days)});
    if(repo) params.set('repo', repo);
    const data=await api('/analytics?'+params);
    if(!live()||data.days!==days||(data.repo||'')!==repo)return;
    analyticsData=data;analyticsLoadedAt=Date.now();
    syncAnalyticsRepoOptions(data.repositories, repo);
    const t=data.totals;
    const cards=[['Runs',t.runs,`${t.success} passed · ${t.failure} failed / blocked`],['Run minutes',fixed(t.minutes),'Elapsed across runs'],['CPU core-minutes',t.runs&&!t.measured_runs?'Unmeasured':fixed(t.cpu_minutes),`${t.measured_runs} of ${t.runs} runs sampled`],['Peak memory',t.measured_runs?memory(t.peak_memory_bytes):'—','Largest sampled single-run usage']];
    replaceHTML($('analytics-metrics'),cards.map(([label,value,detail])=>`<article><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(detail)}</small></article>`).join(''));
    $('analytics-note').textContent=data.measurement;
    renderDailyUsage();
    renderTimingAnalytics(data.timings);
    replaceHTML($('analytics-repos'),usageTable(data.repositories,'repo'));
    $('analytics-content').hidden=false;
    const repoLabel=repo?` · ${repo}`:'';
    $('analytics-status').textContent=`Last ${days===1?'24 hours':days+' days'}${repoLabel} · UTC day buckets`;
  } catch(error) {
    if (!live()) return;
    $('analytics-status').textContent=`${analyticsData?.days===days?'Showing previously loaded '+days+'-day usage. ':''}Could not refresh usage: ${error.message}`;
    return false;
  }
}
$('analytics-measure').addEventListener('change',renderDailyUsage);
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
      if (value.trim()) params.append(key, value.trim());
    }
    for (const value of categoryValues($('logs-level'))) {
      if (value.startsWith('!')) params.append('exclude_level', value.slice(1));
      else params.append('level', value);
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
    const body = events.map(entry => {
      const tags = [entry.tag, entry.phase, entry.job].filter(Boolean);
      const pr = entry.pr && entry.repo ? prLinks.prLink(entry.repo, entry.pr) : esc(entry.repo || '—');
      const attemptLabel = entry.attempt ? 'Attempt ' + esc(entry.attempt) : 'Run';
      const run = entry.run && logPaths('run',entry.run) ?
        `<a class="attempt-link" data-run="${esc(entry.run)}" data-focus="event:${esc(entry.id ?? entry.timestamp)}:${esc(entry.run)}"
          href="${esc(routeHref('logs',entry.run))}">${attemptLabel} <code>${esc(entry.run.slice(0,8))}</code></a>` :
        entry.tag === 'merge' && entry.pr ? `Merge #${esc(entry.pr)}${entry.merge ? ` <code title="${esc(entry.merge)}">${esc(entry.merge.slice(0,12))}</code>` : ''}` : '—';
      const cells = {
        time:esc(date(entry.timestamp)), level:`<span class="badge ${esc(logLevelClasses[entry.level] || '')}">${esc(entry.level)}</span>`, source:esc(logSourceLabels[entry.source] || entry.source),
        tags:tags.map(tag => `<span class="log-tag">${esc(tag)}</span>`).join(' '), pr, run, message:esc(entry.message),
        repo:esc(entry.repo || '—'), phase:esc(entry.phase || '—'), job:esc(entry.job || '—'),
        merge:esc(entry.merge || '—'), attempt:esc(entry.attempt ?? '—'),
      };
      return '<tr>' + tableCells('logs',cells) + '</tr>';
    }).join('');
    replaceHTML(table,dataTable('logs','<tbody>' + body + '</tbody>'));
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
  const scope = {all:'system service',service:'system service',worker:'worker',dashboard:'dashboard',update:'update helper',run:'workflow run'}[source];
  copy.textContent = 'Copy full ' + scope + ' log';
  download.textContent = 'Download full ' + scope + ' log';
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
$('logs-filters').addEventListener('reset', () => {
  restoreCategory($('logs-level'), []);
  setTimeout(() => loadTimeline({resetPage:true}),0);
});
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
    const readLog = () => api(path.slice('/api'.length));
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
  if(target.dataset.close === 'run-detail' && history.state?.dashboardRunEntry) history.back();
  else if(target.dataset.close && (target.dataset.close!=='settings'||await mayDiscardRepo()))$(target.dataset.close).close();
  if(target.dataset.repo){
    if(target.dataset.openReview)await navigate('repositories');
    const loaded=configure(target.dataset.repo);
    if(target.dataset.openReview && !$('repo-mergecraft').hidden){$('repo-mergecraft').tabIndex=-1;$('repo-mergecraft').focus();}
    await loaded;
  }
  if(target.dataset.run)await navigate(currentView,target.dataset.run,target);
  if(target.dataset.editWorkflow)await openEditor(target.dataset.editWorkflow);
  if(target.dataset.removeVariable){target.closest('.variable-row').remove();updateDraft();}
  if(target.dataset.deleteSecret)await removeCredential(target);
  if(target.dataset.section){const el=$(target.dataset.section);el.tabIndex=-1;el.focus();el.scrollIntoView({block:'start'});}
  if(target.hasAttribute('data-discover'))$('sync').click();
  if(target.id==='clear-repo-search'){$('search').value='';filterRepos();$('search').focus();}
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
  $('pr-search').value = '';
  for (const id of ['pr-repo', 'pr-status', 'pr-result']) restoreCategory($(id), []);
  resetPeriodFilter('pr');
  prSort = 'updated';
  prDirection = 'desc';
  filterPRs();
});
$('pr-list').addEventListener('click', event => {
  const header = event.target.closest('[data-sort]');
  if (header) {
    prDirection = prSort === header.dataset.sort && prDirection === 'asc' ? 'desc' : 'asc';
    prSort = header.dataset.sort;
    $('pr-sort').value = prSort; $('pr-order').value = prDirection;
    filterPRs(); return;
  }
  const button = event.target.closest('[data-pull]');
  if (!button) return;
  selectedPRKey = button.dataset.pull;
  filterPRs();
  if (button.hasAttribute('data-inspect-pr') || matchMedia('(max-width:760px)').matches) $('pr-inspector').querySelector('h2').focus();
});
$('prs').addEventListener('click', event => {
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
$('repo-dependency-cache-purge')?.addEventListener('click',async()=>{
  if(!selectedRepo||!confirm(`Clear all dependency cache data for ${selectedRepo.name}?`))return;
  try{await api(`/repos/${selectedRepo.name}/dependency-cache`,{method:'DELETE'});notice('The worker clears this cache once no run of the repository is in progress.');await dependencyCacheSize(selectedRepo.name);}
  catch(e){notice(e.message);}
});
$('repo-failure-memory-delete').addEventListener('click',async()=>{
  const name=selectedRepo?.name;
  if(!name||!await confirmAction('Delete failure records',`Delete every failure record and review summary of ${name}. Runs, logs and artifacts stay. This cannot be undone.`))return;
  try{await api(`/repos/${name}/failure-memory`,{method:'DELETE'});notice(`The worker deletes the failure records of ${name} at its next pass.`);}
  catch(e){notice(e.message);}
});
$('apply-vars').addEventListener('click',()=>{try{const v=JSON.parse($('repo-vars').value);if(!v||Array.isArray(v)||typeof v!=='object'||Object.values(v).some(x=>typeof x!=='string'))throw new Error('Use a JSON object with string values, for example {"RUN_CODEQL":"false"}.');variableRows(v);}catch(e){notice(e.message);}});
$('settings-form').addEventListener('submit',async event=>{
  event.preventDefault();
  if(savingRepo)return;
  const mode=repositoryMode(), repo=selectedRepo, button=$('repo-save');
  savingRepo=true;button.disabled=true;
  try {
    const config={
      ...modeFlags(mode),
      backup_workflow:mode==='backup' ? $('repo-backup-workflow').value.trim() : mode==='run' ? '' : repo.config.backup_workflow||'',
      backup_delay_minutes:mode==='backup' ? Number($('repo-backup-delay').value) : repo.config.backup_delay_minutes??10,
      github_actions_pause:$('repo-hosted-pause').checked,
      run_bot_prs:$('repo-run-bot-prs').checked,
      dependency_cache_enabled:$('repo-dependency-cache').checked,
      publish_workflow_review:$('repo-publish-workflow-review').checked,
      require_previous_workflow_success:$('repo-require-previous').checked,
      ci_requires_review:mergecraft()&&$('repo-review').checked&&$('repo-ci-requires-review').checked,
      review:mergecraft()&&$('repo-review').checked,
      review_failure_threshold:$('repo-review-threshold').value,
      auto_merge:{
        enabled:$('repo-auto-merge').checked,
        label:$('repo-auto-merge-label').value.trim()||'execution-files',
        path_prefix:$('repo-auto-merge-prefix').value.trim(),
        method:$('repo-auto-merge-method').value,
        delete_branch:$('repo-auto-merge-delete-branch').checked,
      },
      github_auth:$('repo-github-auth').value,
      workflows:workflowsToSave({saved:repo.config.workflows||[],choices:workflowChoices,checked:selectedWorkflows(),loaded:workflowsLoaded}),
      variables:variables(), timeout:Number($('repo-timeout').value)*60,
      review_timeout:Number($('repo-review-timeout').value)*60,
      review_token_ceiling:$('repo-review-token-ceiling').value===''?null:Number($('repo-review-token-ceiling').value),
      job_parallelism:Number($('repo-parallel').value),
      // Lanes only when edited here: the dashboard keeps the stored lanes when they are
      // left out, so a dialog opened earlier cannot send back a stale copy of them.
      ...(changedGroups().includes('Lanes')?{lanes:laneDraft}:{}),
    };
    await api(`/repos/${repo.name}`,{method:'PUT',body:JSON.stringify(config)});
    draftBase=null;$('settings').close();
    const result={
      watch:`Watching ${repo.name}. PRs and GitHub CI appear after the next sync. Local checks are off.`,
      backup:`Watching ${repo.name}. Local CI is on standby for ${config.backup_workflow}.`,
      off:'Repository is off. Queued and active local runs receive a cancellation request.',
      run:'Settings saved. New attempts use this configuration.',
    };
    notice(result[mode]);await refresh();
    if (mergecraftData.shell && mergecraftData.selected === repo.name) mergecraftData.shell.reload();
  } catch(error){if(!showLaneErrors(error.detail))notice(error.message);}
  finally {savingRepo=false;button.disabled=false;}
});
$('secret-choice').addEventListener('change',credentialHelp);$('workflow-options').addEventListener('change',credentialChoices);
async function saveCredential(scope,name,valueInput) {
  const repo=selectedRepo, session=repoSession;
  await api(`/repos/${repo.name}/secrets`,{method:'PUT',body:JSON.stringify({scope,name,value:valueInput.value})});
  if(session!==repoSession)return;
  valueInput.value='';repo.secrets=[...new Set([...repo.secrets,`${scope}:${name}`])];
  const current=state.repos.find(r=>r.name===repo.name);if(current)current.secrets=repo.secrets;
  renderSecrets();credentialChoices();$(scope+'-credential-result').textContent=`Saved ${name} for ${repo.name}.`;
  immediateActions.add('credential');updateDraft();
}
$('secret-form').addEventListener('submit',async e=>{e.preventDefault();const session=repoSession;try{await saveCredential('ci',$('secret-choice').value==='custom'?$('secret-name').value:$('secret-choice').value,$('secret-value'));}catch(err){if(session===repoSession)$('ci-credential-result').textContent=err.message;}});
$('base-secret-form').addEventListener('submit',async e=>{e.preventDefault();const session=repoSession;try{await saveCredential('review',$('base-secret-name').value,$('base-secret-value'));}catch(err){if(session===repoSession)$('review-credential-result').textContent=err.message;}});
$('settings').addEventListener('cancel', async e=>{e.preventDefault();if(await mayDiscardRepo()) $('settings').close();});
$('settings').addEventListener('close',()=>{repoSession++;draftBase=null;$('secret-value').value='';$('base-secret-value').value='';$('base-secret-name').value='';});
$('workflow-editor').addEventListener('close',()=>{editorRequest++;editor=null;$('workflow-yaml').value='';});
$('workflow-save').addEventListener('click',async()=>{const active=editor;if(!active)return;$('workflow-save').disabled=true;try{const result=await api(`/repos/${editor.repo}/workflow`,{method:'PUT',body:JSON.stringify({path:editor.path,content:$('workflow-yaml').value,source_ref:editor.source_ref,expected_version:editor.expected_version})});if(editor!==active)return;immediateActions.add('workflow revision');updateDraft();editor.expected_version=result.version;editor.version=result.version;editor.content=$('workflow-yaml').value;renderEditor(editor);$('editor-version').options[0].textContent='Active local v'+result.version;$('editor-version').value='current';$('editor-result').textContent=`Saved local v${result.version}. GitHub is unchanged. New runs will use this version when the workflow is selected.`;await loadWorkflowChoices(selectedWorkflows());}catch(e){if(editor===active)$('editor-result').textContent=e.message;}finally{if(editor===active)$('workflow-save').disabled=false;}});
$('workflow-reset').addEventListener('click',async()=>{
  const active=editor, session=repoSession;
  if(!active)return;
  const local=active.path.startsWith('local:');
  if(local && !await confirmAction('Delete local workflow',`Delete ${active.path} and remove its saved selection. Existing runs keep their copy.`))return;
  if(editor!==active || session!==repoSession)return;
  $('workflow-reset').disabled=true;
  try {
    await api(`/repos/${active.repo}/workflow?path=${encodeURIComponent(active.path)}`,{method:'DELETE'});
    if(editor!==active || session!==repoSession)return;
    if(local)selectedRepo.config.workflows=(selectedRepo.config.workflows||[]).filter(path=>path!==active.path);
    const selected=selectedWorkflows().filter(path=>path!==active.path);
    $('workflow-editor').close();
    immediateActions.add('workflow revision');await loadWorkflowChoices(selected);
    if(session===repoSession){updateDraft();notice(local?`Deleted ${active.path}.`:'Future runs use the GitHub base workflow. Local revision history is retained.');}
  } catch(error){if(editor===active)$('editor-result').textContent=error.message;}
  finally{if(editor===active)$('workflow-reset').disabled=false;}
});
$('editor-version').addEventListener('change',async()=>{
  const active=editor, version=$('editor-version').value, request=++editorRequest;
  if(!active)return;
  if(version==='current'){renderEditor(active);return;}
  try {
    const data=await api(`/repos/${active.repo}/workflow?path=${encodeURIComponent(active.path)}&version=${encodeURIComponent(version)}`);
    if(editor===active && request===editorRequest)renderEditor(data);
  } catch(error){if(editor===active && request===editorRequest)$('editor-result').textContent=error.message;}
});
$('sync').addEventListener('click',async()=>{try{await api('/sync',{method:'POST'});notice('Checking GitHub now: new repositories and pull requests appear within a few seconds. This happens on its own every 60 seconds for PRs and every 10 minutes for repositories.');}catch(e){notice(e.message);}});
const pendingHistoryPRs = new Set();
$('history-order').replaceChildren(...historyColumns.map(([key,label]) => new Option(label,key)));
$('history-order').addEventListener('change', () => { historySort.key = $('history-order').value; filterRuns(); });
$('history-direction').addEventListener('click', () => {
  historySort.direction = historySort.direction === 'desc' ? 'asc' : 'desc';
  filterRuns();
});
$('history-group').addEventListener('change',filterRuns);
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
  const release=pendingRelease;
  if(!release||!await confirmAction('Update my-ci',`Install ${release.repo} ${release.tag} at commit ${release.sha}? New runs pause until the dashboard and worker restart. Verify your backup first.`)) return;
  try {await api('/update',{method:'POST',body:JSON.stringify(release)}); notice('');} catch(error) {notice(error.message);}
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
    savedAllocation=saved.settings;executionCapacity=saved.capacity||executionCapacity;capacityPlan();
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
for (const id of ['analytics-days','analytics-repo']) $(id).addEventListener('change',()=>loadAnalytics().catch(e=>notice(e.message)));
const connections=agentConnections({get:$,api,escape:esc,formatDate:date});
let connectionsRevision=0, repoLinksHTML='';
function renderPreferences() {
  const app=state.github_app, login=state.login;
  const method=app?`<strong>Check Runs via ${esc(app.name||'GitHub App')}</strong> · App ID ${esc(app.app_id)}`:login?`<strong>Commit statuses via ${esc(login)}</strong>`:'<strong>Waiting for the worker’s GitHub login</strong>';
  const fallback=login?`Repositories without the App installation receive a commit status from ${esc(login)}.`:'A worker GitHub login supplies commit-status fallback when available.';
  $('reporting-status').innerHTML=method+'<p>'+(app?fallback:login?'New local results publish the my-ci commit status. A GitHub App is optional.':'Authenticate on the worker with ./login.sh to publish commit statuses.')+'</p>';
  $('app-heading').textContent=app?'Replace or disconnect the GitHub App':'Publish Check Runs with a GitHub App';
  $('app-connect').textContent=app?'Validate & replace App':'Validate & connect App';
  $('app-disconnect').hidden=!app;
  const flags=[['integration-mergecraft',mergecraft()],['integration-agent-access',agentAccess()]];
  for(const [id,enabled] of flags)if(!$(id).disabled)$(id).checked=enabled;
  const using=state.repos.filter(r=>r.config?.review);
  const html=using.map(r=>`<button type="button" class="button" data-repo="${esc(r.name)}" data-open-review="true">Configure ${esc(r.name)} review</button>`).join('');
  if(html!==repoLinksHTML){repoLinksHTML=html;$('integration-repos').innerHTML=html;}
  $('agent-access-panel').hidden=!agentAccess();
  $('preferences-sync-state').textContent=state.last_poll?'Last successful sync · '+date(state.last_poll):'Waiting for the first successful sync.';
  connections.setActive(currentView==='preferences'&&agentAccess());
}
$('preferences-sync').addEventListener('click',async event=>{
  const button=event.currentTarget;button.disabled=true;
  try {await api('/sync',{method:'POST'});$('preferences-sync-result').textContent='Sync requested. Repositories and PRs update after discovery.';}
  catch(error){$('preferences-sync-result').textContent=error.message;}
  finally{button.disabled=false;}
});
$('app-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const button=$('app-connect');if(button.disabled)return;
  const picker=$('app-key');button.disabled=true;
  try {
    const file=picker.files[0], appId=$('app-id').value;
    if(!file||file.size>20000)throw new Error('Choose a PEM key under 20 KB.');
    const result=await api('/github-app',{method:'PUT',body:JSON.stringify({app_id:appId,private_key:await file.text()})});
    if(picker.files[0]===file)picker.value='';
    if($('app-id').value===appId)$('app-id').value='';
    $('app-result').textContent=`Connected ${result.name}. New results publish as Check Runs where installed.`;
    await refresh();
  } catch(error){$('app-result').textContent=error.message;}
  finally{button.disabled=false;}
});
window.addEventListener('pagehide',()=>{$('app-key').value='';});
$('app-disconnect').addEventListener('click',async event=>{
  const button=event.currentTarget;
  if(button.disabled||!await confirmAction('Disconnect GitHub App','New results use commit statuses with the worker’s GitHub login. Published Check Runs stay on GitHub.'))return;
  button.disabled=true;
  try{await api('/github-app',{method:'DELETE'});$('app-result').textContent='Disconnected. New results use commit statuses.';await refresh();}
  catch(error){$('app-result').textContent=error.message;}
  finally{button.disabled=false;}
});
async function changeIntegration(button,key,resultId) {
  const enabled=button.checked, using=state.repos.filter(r=>r.config?.review).map(r=>r.name);
  if(key==='mergecraft'&&!enabled&&using.length&&!await confirmAction('Remove mergeCraft',`This turns review off in ${using.join(', ')}. Queued runs keep their settings.`)){button.checked=true;return;}
  button.disabled=true;
  try {
    const result=await api('/integrations',{method:'PUT',body:JSON.stringify({[key]:enabled})});
    connectionsRevision++;
    state.integrations={...state.integrations,[key]:result.integrations?.[key]??enabled};
    if(key==='mergecraft'){
      const removed=result.review_turned_off||[];
      for(const repo of state.repos)if(removed.includes(repo.name))repo.config.review=false;
      $(resultId).textContent=enabled?'mergeCraft enabled. Choose a repository to configure its review.':`mergeCraft disabled.${removed.length?' Review turned off in '+removed.join(', ')+'.':''}`;
    } else $(resultId).textContent=enabled?'Agent access enabled. Use a scoped token over the tailnet.':'Agent access disabled. Agent API and MCP requests return 404.';
    if(currentView==='preferences')renderPreferences();
    await refresh();
  } catch(error){button.checked=!enabled;$(resultId).textContent=error.message;}
  finally{button.disabled=false;if(currentView==='preferences')renderPreferences();}
}
$('integration-agent-access').addEventListener('change',event=>changeIntegration(event.target,'agent_access','integration-agent-result'));
$('integration-mergecraft').addEventListener('change',event=>changeIntegration(event.target,'mergecraft','integration-result'));
$('settings').addEventListener('input',e=>{
  if(e.target.name==='repo-mode'||e.target.id==='repo-backup-workflow'||e.target.id.startsWith('repo-auto-merge'))showLocalSettings();
  else updateDraft();
});
$('repo-review').addEventListener('change',()=>{
  if (!$('repo-review').checked) $('repo-ci-requires-review').checked=false;
  showIntegrations();
});
$('settings').addEventListener('change',updateDraft);
$('apply-vars').addEventListener('click',updateDraft);
document.querySelectorAll('input[name=workflow-source]').forEach(el=>el.addEventListener('change',showWorkflowSource));
$('add-file').addEventListener('change',()=>{const file=$('add-file').files[0];if(file&&!$('add-name').value)$('add-name').value=localName(file.name);});
$('add-path').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();$('add-workflow-button').click();}});
$('add-name').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();$('add-workflow-button').click();}});
$('add-workflow-button').addEventListener('click',async()=>{const button=$('add-workflow-button');button.disabled=true;try{await addWorkflow();}catch(e){$('add-workflow-result').textContent=e.message;}finally{button.disabled=false;}});
$('workflow-audit-refresh').addEventListener('click',()=>void refreshWorkflowAudit());
// ------------------------------------------------------------------ Lane rules editor
// The repository dialog's Lanes section edits the draft's lanes directly; Save repository
// settings sends them with the rest of the configuration, and the server's refusal is
// shown beside the field it names. The editor only offers choices (branches, labels,
// authors, templates): every lane it loads is saved exactly as it was unless the user
// changes a field.
let laneDraft = [], laneStored = [], laneEditing = null;
// The draft lanes that are saved already: their id is fixed, because the worker would read a
// new id as a removed lane (its pull requests released) plus a new one.
let laneSaved = new WeakSet();
// What GET /api/repos/{repo}/lane-choices offered; null lists are unknown (GitHub unread).
const noLaneChoices = () => ({loading:true, branches:null, labels:null, authors:[], error:''});
let laneChoices = noLaneChoices(), laneChoicesRequest = 0;
// Each editor field: its id, where it lives in a lane, and how its value is read.
const laneFields = [
  ['lane-id', ['id'], 'text'], ['lane-staging', ['staging_branch'], 'text'], ['lane-target', ['target_branch'], 'text'],
  ['lane-hourly-merge', ['dependabot_auto_merge'], 'check'],
  ['lane-enabled', ['enabled'], 'check'], ['lane-create-branch', ['create_branch'], 'check'],
  ['lane-merge-method', ['merge', 'method'], 'text'], ['lane-ignore-checks', ['green', 'ignore_checks'], 'lines'], ['lane-merge-delete', ['merge', 'delete_branch'], 'check'],
  ['lane-fix-enabled', ['fix', 'enabled'], 'check'], ['lane-fix-attempts', ['fix', 'max_attempts'], 'number'],
  ['lane-promote-enabled', ['promote', 'enabled'], 'check'], ['lane-promote-hours', ['promote', 'every_hours'], 'number'],
  ['lane-promote-method', ['promote', 'method'], 'text'], ['lane-promote-auto', ['promote', 'auto_merge'], 'check'],
  ['lane-fix-usd', ['fix', 'max_usd_per_attempt'], 'number'], ['lane-fix-daily', ['fix', 'daily_usd'], 'number'],
  ['lane-fix-files', ['fix', 'max_files'], 'number'], ['lane-fix-bytes', ['fix', 'max_bytes'], 'number'],
  ['lane-fix-base-wide', ['fix', 'base_wide_threshold'], 'number'], ['lane-deny-paths', ['fix', 'deny_paths'], 'lines'],
  ['lane-fix-precedents', ['fix', 'precedents'], 'text'],
];
// The author and label boxes hold a list of chosen values ("tokens") and a box to add more.
const tokenKinds = {
  authors:{label:'Authors', one:'author', list:'lane-author-options', placeholder:'dependabot[bot]',
    hint:'GitHub logins; a bot ends in [bot]. Press Enter or type a comma after each one.'},
  labels:{label:'Labels', one:'label', list:'lane-label-options', placeholder:'dependencies',
    hint:'The pull request must carry every label listed. Press Enter or type a comma after each one.'},
};
const methodNames = {merge:'a merge commit', squash:'squash', rebase:'rebase'};
const fieldValue = (lane, path) => path.reduce((value, key) => value?.[key], lane);
function setFieldValue(lane, path, value) {
  let target = lane;
  for (const key of path.slice(0, -1)) target = target[key] ??= {};
  target[path.at(-1)] = value;
}
const laneDefaultBranch = () => selectedRepo?.default_branch || '';
function resetLanes(repo) {
  laneStored = structuredClone(repo.config.lanes || []);
  laneDraft = structuredClone(laneStored);
  laneSaved = new WeakSet(laneDraft);
  laneEditing = null;
  showLaneTemplates(false);
  clearLaneErrors();
  renderLaneRules();
  renderLaneEditor();
}
async function loadLaneChoices(repo) {
  const request = ++laneChoicesRequest, session = repoSession;
  laneChoices = noLaneChoices();
  renderLaneChoices();
  let value;
  try { value = await api(`/repos/${repo.name}/lane-choices`); }
  catch (error) { value = {error:error.message}; }
  if (request !== laneChoicesRequest || session !== repoSession) return;
  const list = items => Array.isArray(items) ? items.filter(item => typeof item === 'string') : [];
  const error = typeof value?.error === 'string' ? value.error : '';
  const branches = list(value?.branches), labels = list(value?.labels);
  // A repository always has a branch, so none means GitHub was not read; labels may be none.
  laneChoices = {loading:false, branches:branches.length ? branches : null, labels:error && !labels.length ? null : labels,
    authors:list(value?.authors), error};
  renderLaneChoices();
}
const options = values => values.map(value => `<option value="${esc(value)}"></option>`).join('');
function renderLaneChoices() {
  $('lane-branch-options').innerHTML = options(laneChoices.branches || []);
  $('lane-label-options').innerHTML = options(laneChoices.labels || []);
  $('lane-author-options').innerHTML = options(authorSuggestions(laneChoices.authors));
  $('lane-prefix-options').innerHTML = options(prefixSuggestions(laneChoices.branches || []));
  const status = $('lane-choices-status');
  status.textContent = laneChoices.loading ? 'Loading branches and labels from GitHub…' : laneChoices.error || !laneChoices.branches ?
    `Branches and labels could not all be read from GitHub${laneChoices.error ? ` (${laneChoices.error})` : ''}, so type any that are missing.` : '';
  status.hidden = !status.textContent;
  if (laneDraft[laneEditing]) { renderTargetOptions(laneDraft[laneEditing]); rerenderMatchers(); renderLaneEffect(); }
}
function renderTargetOptions(lane) {
  $('lane-target').innerHTML = targetOptions(lane.target_branch, {branches:laneChoices.branches || [], defaultBranch:laneDefaultBranch()})
    .map(option => `<option value="${esc(option.value)}">${esc(option.text)}</option>`).join('');
  $('lane-target').value = lane.target_branch ?? '';
}
function showLaneTemplates(open) {
  $('lane-templates').hidden = !open;
  $('lane-add').setAttribute('aria-expanded', String(open));
}
$('lane-template-list').innerHTML = laneTemplates.map(template => `<button type="button" class="lane-template" data-lane-template="${template.key}" aria-label="${esc(template.title)}" aria-describedby="lane-template-${template.key}">` +
  `<strong>${esc(template.title)}</strong><span id="lane-template-${template.key}">${esc(template.detail)}</span></button>`).join('');
function renderLaneRules() {
  const branch = laneDefaultBranch();
  const removed = laneStored.filter(old => !laneDraft.some(lane => lane.id === old.id)).map(lane => lane.id);
  $('lane-rules').innerHTML = laneDraft.map((lane, index) => {
    const status = !lane.enabled ? 'Off' : lane.paused ? 'Paused' : 'On';
    const name = lane.id || '(new)';
    return `<li class="lane-rule-item${index === laneEditing ? ' selected' : ''}"><div class="row-copy"><strong>Lane ${esc(name)}</strong> <span class="lane-switch" data-switch="${status === 'On' ? 'active' : status.toLowerCase()}">${status}</span>` +
      `<p class="lane-rule">${esc(ruleSentence(lane, branch))}</p></div><button type="button" class="button" data-lane-rule="${index}" aria-label="Edit lane ${esc(name)}"${index === laneEditing ? ' aria-pressed="true"' : ''}>Edit</button></li>`;
  }).join('') + removed.map(id => `<li class="lane-rule-item"><p class="lane-rule">Lane ${esc(id)} will be removed when you save: its routed pull requests are released at the worker's next pass and stay on their staging branch.</p></li>`).join('') ||
    '<li class="muted lane-empty-rules">No lanes yet. Add one to batch dependency updates or agent pull requests on a staging branch.</li>';
  const full = laneDraft.length >= MAX_LANES;
  $('lane-add').disabled = full;
  $('lane-add').title = full ? 'A repository has at most four lanes' : '';
  if (full) showLaneTemplates(false);
}
function tokenField(j, key, values, suggestions) {
  const kind = tokenKinds[key], id = `lane-match-${j}-${key}`;
  const chips = values.map(value => `<li><button type="button" class="lane-token" data-remove-token="${key}" data-value="${esc(value)}" aria-label="Remove ${kind.one} ${esc(value)}">${esc(value)}<span aria-hidden="true">×</span></button></li>`).join('');
  const offers = suggestions.slice(0, 6).map(value => `<button type="button" class="lane-suggestion" data-add-token="${key}" data-value="${esc(value)}" aria-label="Add ${kind.one} ${esc(value)}">+ ${esc(value)}</button>`).join('');
  const none = key === 'labels' && Array.isArray(laneChoices.labels) && !laneChoices.labels.length ? ' This repository has no labels yet.' : '';
  return `<div class="lane-field lane-token-field" data-token-box="${j}-${key}"><label for="${id}">${kind.label}</label>` +
    (chips ? `<ul class="lane-tokens" aria-label="${kind.label} chosen">${chips}</ul>` : '') +
    `<input id="${id}" name="lane-match-${key}" data-match-field="${key}" data-token-field="${key}"${values.length ? ' data-filled="true"' : ''} list="${kind.list}" placeholder="${values.length ? '' : esc(kind.placeholder)}" spellcheck="false" autocomplete="off" aria-describedby="${id}-hint">` +
    (offers ? `<div class="lane-suggestions"><span>Suggested:</span> ${offers}</div>` : '') +
    `<small id="${id}-hint" class="field-hint lane-hint">${kind.hint}${none}</small></div>`;
}
function textMatchField(j, key, name, label, placeholder, hint, list = '') {
  const id = `lane-match-${j}-${key}`, match = laneDraft[laneEditing].match[j];
  return `<div class="lane-field"><label>${label}<input id="${id}" name="${name}" data-match-field="${key}" value="${esc(match[key] || '')}"${list ? ` list="${list}"` : ''} placeholder="${esc(placeholder)}" spellcheck="false" autocomplete="off" aria-describedby="${id}-hint"></label>` +
    `<small id="${id}-hint" class="field-hint lane-hint">${hint}</small></div>`;
}
const tokenSuggestions = (key, chosen) => key === 'authors' ? authorSuggestions(laneChoices.authors, chosen) : labelSuggestions(laneChoices.labels || [], chosen);
function renderMatchers(lane) {
  $('lane-matchers').innerHTML = lane.match.map((match, j) => `<fieldset class="lane-matcher" data-matcher="${j}"><legend>Matcher ${j + 1}</legend><div class="field-grid">` +
    tokenField(j, 'authors', match.authors || [], tokenSuggestions('authors', match.authors || [])) +
    tokenField(j, 'labels', match.labels || [], tokenSuggestions('labels', match.labels || [])) +
    textMatchField(j, 'title_regex', 'lane-match-title', 'Title pattern', '^Bump ', 'Optional. A regular expression searched in the title, for example ^chore\\(deps\\): or ^Bump .') +
    textMatchField(j, 'head_prefix', 'lane-match-prefix', 'Branch prefix', 'factory/', 'Optional. The branch name starts with this, for example dependabot/ or factory/.', 'lane-prefix-options') +
    `</div><p class="field-error" id="lane-match-${j}-error" hidden></p>` +
    (lane.match.length > 1 ? `<button type="button" class="text-button" data-remove-matcher="${j}">Remove matcher ${j + 1}</button>` : '') + '</fieldset>').join('');
}
// Re-render the matchers keeping what is being typed and where: a token box's text is not
// part of the lane until it is added.
function rerenderMatchers(focusId = document.activeElement?.id) {
  const lane = laneDraft[laneEditing];
  if (!lane) return;
  const typed = Object.fromEntries([...$('lane-matchers').querySelectorAll('[data-token-field]')].map(input => [input.id, input.value]));
  const invalid = [...$('lane-matchers').querySelectorAll('[aria-invalid]')].length > 0;
  if (invalid) clearLaneErrors();
  renderMatchers(lane);
  for (const [id, value] of Object.entries(typed)) if ($(id)) $(id).value = value;
  if (focusId && $('lane-matchers').contains($(focusId))) $(focusId).focus({preventScroll:true});
}
// Re-render one author or label box after its list changed, keeping its typed text.
function rerenderToken(j, key, focus) {
  const box = $('lane-matchers').querySelector(`[data-token-box="${j}-${key}"]`), id = `lane-match-${j}-${key}`;
  if (!box) return;
  const typed = $(id).value, values = laneDraft[laneEditing].match[j][key] || [];
  box.outerHTML = tokenField(j, key, values, tokenSuggestions(key, values));
  $(id).value = typed;
  if (focus) $(id).focus({preventScroll:true});
}
function renderLaneEditor() {
  const lane = laneDraft[laneEditing];
  $('lane-editor').hidden = !lane;
  // Hidden fields must not block Save with the browser's own range checks.
  for (const field of $('lane-editor').querySelectorAll('input,select,textarea')) field.disabled = !lane;
  if (!lane) return;
  $('lane-editor-title').textContent = 'Lane ' + (lane.id || '(new)');
  $('lane-id').readOnly = laneSaved.has(lane);
  $('lane-id-hint').hidden = !laneSaved.has(lane);
  $('lane-id-rule').hidden = laneSaved.has(lane);
  renderTargetOptions(lane);
  for (const [id, path, kind] of laneFields) {
    if (id === 'lane-target') continue;
    const value = fieldValue(lane, path);
    if (kind === 'check') $(id).checked = !!value;
    else if (kind === 'lines') $(id).value = (value || []).join('\n');
    else $(id).value = value ?? $(id).options?.[0]?.value ?? '';
  }
  const hourly = !!lane.hourly_dependabot;
  $('lane-hourly-options').hidden = !hourly;
  $('lane-base-name').textContent = hourly ? 'Existing base branch' : 'Staging branch';
  $('lane-staging-hint').textContent = hourly ? 'Enter the branch Dependabot targets. The worker never changes the base.' : 'Pick an existing branch or type a new name, such as deps-staging.';
  $('lane-target').closest('.lane-field').hidden = hourly;
  $('lane-create-branch').closest('label').hidden = hourly;
  $('lane-step-branches').parentElement.querySelector('.lane-why').hidden = hourly;
  for (const step of ['match', 'green', 'promote']) $('lane-step-' + step).parentElement.hidden = hourly;
  $('lane-step-merge').parentElement.hidden = hourly && !lane.dependabot_auto_merge;
  $('lane-step-merge').textContent = hourly ? 'Merge options' : 'Merging into the staging branch';
  $('lane-step-merge').parentElement.querySelector('.lane-why').hidden = hourly;
  $('lane-advanced').open = false;
  renderMatchers(lane);
  renderLaneEffect();
}
function readLaneField(id) {
  const [, path, kind] = laneFields.find(field => field[0] === id);
  const el = $(id);
  const value = kind === 'check' ? el.checked : kind === 'lines' ? el.value.split('\n').map(v => v.trim()).filter(Boolean) :
    kind === 'number' ? (el.value.trim() !== '' && Number.isFinite(Number(el.value)) ? Number(el.value) : el.value) : el.value.trim();
  setFieldValue(laneDraft[laneEditing], path, value);
}
const matcherOf = input => laneDraft[laneEditing].match[Number(input.closest('[data-matcher]').dataset.matcher)];
function readMatcherField(input) {
  matcherOf(input)[input.dataset.matchField] = input.value; // A pattern's spaces are part of it.
}
// Add what is typed in a token box to the matcher's list; `render` false leaves the box as
// it is, for a click inside it that re-renders it itself.
function commitToken(input, render = true) {
  const key = input.dataset.tokenField, values = splitValues(input.value, key);
  input.value = '';
  if (!values.length) return false;
  const match = matcherOf(input);
  match[key] = addValues(match[key] || [], values, key);
  if (render) rerenderToken(Number(input.closest('[data-matcher]').dataset.matcher), key, document.activeElement === input);
  return true;
}
function renderLaneEffect() {
  const lane = laneDraft[laneEditing];
  if (!lane) return;
  const mode = repositoryMode(), branch = laneDefaultBranch();
  const target = lane.target_branch || branch || 'the default branch', staging = lane.staging_branch || 'its staging branch';
  const status = laneStatus(lane);
  $('lane-editor-state').textContent = status.key === 'active' ? 'On' : status.key === 'paused' ? 'Paused' : 'Off';
  $('lane-editor-state').dataset.switch = status.key;
  $('lane-summary').textContent = laneSummary(lane, branch);
  $('lane-staging-note').textContent = lane.hourly_dependabot ? '' : stagingNote(lane.staging_branch, {branches:laneChoices.branches, target, create:lane.create_branch});
  const who = (lane.match || []).some(m => m.authors?.length || m.labels?.length || m.title_regex || m.head_prefix);
  const lines = [];
  if (!lane.enabled) lines.push('This lane is off: saving it routes, merges and promotes nothing until you turn it on.');
  else if (lane.paused) lines.push('This lane is paused: nothing is routed, fixed, merged or promoted until you resume it on the Lanes screen.');
  if (mode === 'off') lines.push('This repository is off. Lanes act only on repositories my-ci runs or watches, so choose Watch or Run local checks for this lane to work.');
  if (lane.hourly_dependabot) {
    $('lane-step-merge').parentElement.hidden = !lane.dependabot_auto_merge;
    lines.push('No retargeting or promotion. After an agent pushes a fix, the worker checks the new commit on its next hourly pass. Exhausted attempts are parked for manual retry.');
    $('lane-effect').innerHTML = lines.map(line => `<p>${esc(line)}</p>`).join('');
    return;
  }
  lines.push(`When saved, every open pull request ${who ? 'that matches a matcher' : '(once a matcher is filled in)'} and targets ${target} is retargeted to ${staging}: the worker changes its base branch on GitHub` +
    (lane.create_branch ? `, creating ${staging} at ${target}'s tip if it is missing.` : `; ${staging} must already exist.`) +
    ` This applies to watched-only repositories as well as to ones that run checks here. Pull requests already based on ${staging} are tracked as they are; drafts and forks are left alone.`);
  lines.push(`Green pull requests are merged into ${staging} with ${methodNames[lane.merge?.method] || lane.merge?.method}, one per pass, at the commit that was checked.` +
    (lane.promote?.enabled ? ` Every ${lane.promote.every_hours} hour${lane.promote.every_hours === 1 ? '' : 's'} a promotion pull request from a snapshot of ${staging} to ${target} opens when ${staging} is ahead${lane.promote.auto_merge ? ' and is merged once it is green' : '; you merge it'}.` : ` Nothing is promoted to ${target}.`));
  if (lane.promote?.enabled && lane.promote.method !== 'merge')
    lines.push(`Promotion by ${lane.promote.method}: after a promotion merges, ${staging} no longer shares history with ${target}, so my-ci resets ${staging} to ${target}'s tip. If a lane merge landed on ${staging} while the promotion was open, the lane pauses after that promotion merges instead, until you bring the branches together by hand. Promoting with a merge commit avoids this.`);
  if (lane.fix?.enabled && !(lane.fix.deny_paths || []).some(path => path.replace(/^\/+/, '').startsWith('.github/workflows')))
    lines.push('Fixes may change workflow files: with .github/workflows/ removed from the denied paths, an agent fix can change what the checks run. That is your decision to make.');
  $('lane-effect').innerHTML = lines.map(line => `<p>${esc(line)}</p>`).join('');
}
function clearLaneErrors() {
  for (const id of ['lane-list-error', 'lane-editor-error']) { $(id).hidden = true; $(id).textContent = ''; }
  for (const field of $('lane-settings').querySelectorAll('[aria-invalid]')) {
    field.removeAttribute('aria-invalid');
    const ids = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter(id => id && !id.endsWith('-error'));
    if (ids.length) field.setAttribute('aria-describedby', ids.join(' ')); else field.removeAttribute('aria-describedby');
  }
  for (const message of $('lane-settings').querySelectorAll('.lane-matcher .field-error')) { message.hidden = true; message.textContent = ''; }
  for (const message of $('lane-settings').querySelectorAll('.field-error[data-for]')) message.remove();
}
function markLaneField(field, message) {
  field.setAttribute('aria-invalid', 'true');
  const ids = new Set((field.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean));
  ids.add(message.id);
  field.setAttribute('aria-describedby', [...ids].join(' '));
}
// FastAPI's 422 names the refused value by its path in the body: show it at that field.
function showLaneErrors(detail) {
  if (!Array.isArray(detail)) return false;
  const refusals = detail.filter(item => item?.loc?.[0] === 'body' && item.loc[1] === 'lanes');
  if (!refusals.length) return false;
  clearLaneErrors();
  let first = null;
  for (const item of refusals) {
    const text = String(item.msg || 'Refused').replace(/^Value error, /, '');
    const [, , index, ...path] = item.loc;
    if (typeof index !== 'number' || !laneDraft[index]) {
      $('lane-list-error').textContent = text; $('lane-list-error').hidden = false; first ??= $('lane-list-error'); continue;
    }
    if (laneEditing !== index) { laneEditing = index; renderLaneRules(); renderLaneEditor(); }
    if (path[0] === 'match' && typeof path[1] === 'number' && $('lane-match-' + path[1] + '-error')) {
      const message = $('lane-match-' + path[1] + '-error');
      message.textContent = text; message.hidden = false;
      const inputs = [...message.closest('fieldset').querySelectorAll('input')];
      const named = inputs.filter(input => input.dataset.matchField === path[2]);
      const filled = inputs.filter(input => input.value.trim() || input.dataset.filled);
      for (const input of named.length ? named : filled.length ? filled : inputs.slice(0, 1)) markLaneField(input, message);
      first ??= (named[0] || filled[0] || inputs[0]);
      continue;
    }
    const field = laneFields.find(([, fieldPath]) => fieldPath.join('.') === path.filter(key => typeof key === 'string').join('.'));
    if (field) {
      const message = document.createElement('p');
      message.className = 'field-error'; message.id = field[0] + '-error'; message.dataset.for = field[0]; message.textContent = text;
      ($(field[0]).closest('label') || $(field[0])).after(message);
      markLaneField($(field[0]), message);
      if (field[0].startsWith('lane-fix-') && $(field[0]).closest('#lane-advanced')) $('lane-advanced').open = true;
      first ??= $(field[0]);
    } else {
      $('lane-editor-error').textContent = text; $('lane-editor-error').hidden = false; first ??= $('lane-editor-error');
    }
  }
  $('settings-error').textContent = 'Check the lane rules: the worker refused ' + (refusals.length === 1 ? 'one value' : refusals.length + ' values') + ', shown beside the field.';
  first?.scrollIntoView({block:'center'});
  if (first?.matches('input,select,textarea')) first.focus({preventScroll:true});
  return true;
}
function laneChanged() { renderLaneRules(); renderLaneEffect(); updateDraft(); }
function openLane(index, focus = 'lane-id') {
  laneEditing = index;
  renderLaneRules(); renderLaneEditor();
  $('lane-editor').scrollIntoView({block:'start'});
  $(focus).focus({preventScroll:true});
}
$('lane-add').addEventListener('click', () => {
  if (laneDraft.length >= MAX_LANES) return;
  const open = $('lane-templates').hidden;
  showLaneTemplates(open);
  if (open) $('lane-template-list').querySelector('button')?.focus();
});
$('lane-template-list').addEventListener('click', event => {
  const button = event.target.closest('[data-lane-template]');
  if (!button || laneDraft.length >= MAX_LANES) return;
  laneDraft.push(templateLane(button.dataset.laneTemplate, {lanes:laneDraft, login:state.login || ''}));
  showLaneTemplates(false);
  openLane(laneDraft.length - 1);
  updateDraft();
});
$('lane-templates').addEventListener('keydown', event => {
  if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); showLaneTemplates(false); $('lane-add').focus(); }
});
$('lane-rules').addEventListener('click', event => {
  const button = event.target.closest('[data-lane-rule]');
  if (button) { showLaneTemplates(false); openLane(Number(button.dataset.laneRule)); }
});
$('lane-editor').addEventListener('input', event => {
  if (laneEditing === null) return;
  const target = event.target;
  if (target.dataset.tokenField) {
    // Picking a suggestion, or typing a separator, adds the value; the rest waits for
    // Enter or for the box to lose focus.
    const separator = target.dataset.tokenField === 'authors' ? /[\s,]/ : /,/;
    if ((event.inputType === 'insertReplacementText' || !event.inputType || separator.test(target.value)) && commitToken(target)) laneChanged();
    return;
  }
  if (target.dataset.matchField) readMatcherField(target);
  else if (laneFields.some(field => field[0] === target.id)) readLaneField(target.id);
  else return;
  if (target.getAttribute('aria-invalid')) clearLaneErrors();
  if (target.id === 'lane-id') $('lane-editor-title').textContent = 'Lane ' + (laneDraft[laneEditing].id || '(new)');
  laneChanged();
});
// A token box's leftover text is added when focus leaves it (before Save's click is handled).
// Moving to one of its own buttons leaves the box in place, so that click is not lost.
$('lane-editor').addEventListener('focusout', event => {
  const input = event.target;
  if (laneEditing === null || !input.dataset?.tokenField || !input.value.trim()) return;
  const inside = event.relatedTarget && input.closest('[data-token-box]').contains(event.relatedTarget);
  if (commitToken(input, !inside)) laneChanged();
});
$('lane-editor').addEventListener('change', event => {
  if (laneEditing === null || event.target.dataset.tokenField) return;
  if (laneFields.some(field => field[0] === event.target.id)) { readLaneField(event.target.id); laneChanged(); }
});
$('lane-editor').addEventListener('keydown', event => {
  const input = event.target;
  if (laneEditing === null || !input.dataset?.tokenField) return;
  if (event.key === 'Enter') {
    // Enter adds the value instead of submitting the settings form.
    event.preventDefault();
    if (commitToken(input)) laneChanged();
  } else if (event.key === 'Backspace' && !input.value) {
    const match = matcherOf(input), key = input.dataset.tokenField;
    if (!match[key]?.length) return;
    event.preventDefault();
    match[key] = match[key].slice(0, -1);
    rerenderToken(Number(input.closest('[data-matcher]').dataset.matcher), key, true); laneChanged();
  }
});
$('lane-editor').addEventListener('click', event => {
  if (laneEditing === null) return;
  const remove = event.target.closest('[data-remove-matcher]');
  if (remove) {
    laneDraft[laneEditing].match.splice(Number(remove.dataset.removeMatcher), 1);
    clearLaneErrors(); renderMatchers(laneDraft[laneEditing]); laneChanged();
    $('lane-add-matcher').focus();
    return;
  }
  const token = event.target.closest('[data-remove-token],[data-add-token]');
  if (!token) return;
  const key = token.dataset.removeToken || token.dataset.addToken, match = matcherOf(token);
  match[key] = token.dataset.removeToken ? match[key].filter(value => value !== token.dataset.value) : addValues(match[key] || [], [token.dataset.value], key);
  rerenderToken(Number(token.closest('[data-matcher]').dataset.matcher), key, true);
  laneChanged();
});
$('lane-add-matcher').addEventListener('click', () => {
  const lane = laneDraft[laneEditing];
  if (!lane || lane.match.length >= MAX_MATCHERS) return;
  lane.match.push(emptyMatcher());
  renderMatchers(lane); laneChanged();
  $('lane-match-' + (lane.match.length - 1) + '-authors').focus();
});
$('lane-done').addEventListener('click', () => {
  const index = laneEditing;
  laneEditing = null; clearLaneErrors(); renderLaneRules(); renderLaneEditor();
  $('lane-rules').querySelector(`[data-lane-rule="${index}"]`)?.focus();
});
$('lane-remove').addEventListener('click', () => {
  if (laneEditing === null) return;
  laneDraft.splice(laneEditing, 1);
  laneEditing = null; clearLaneErrors(); renderLaneRules(); renderLaneEditor(); updateDraft();
  $('lane-add').focus();
});
for (const radio of document.querySelectorAll('input[name=repo-mode]')) radio.addEventListener('change', renderLaneEffect);
// Logical run and view navigation. Only investigation filters enter history state.
const filterIds = {
  overview: ['overview-search','overview-repo','overview-result','overview-period','overview-from','overview-through','overview-limit','overview-latest','overview-sort','overview-order'],
  runs: ['run-search','run-repo','run-result','run-period','run-from','run-through','history-group','history-order'],
  prs: ['pr-search','pr-repo','pr-status','pr-result','pr-period','pr-from','pr-through','pr-sort','pr-order'],
  repositories:['search'], analytics:['analytics-days','analytics-repo'],
};
function snapshot(invoker = document.activeElement) {
  const filters = {};
  for (const id of filterIds[currentView] || []) {
    const control = $(id);
    filters[id] = control.classList.contains('category-filter') ? categoryValues(control) : control.type === 'checkbox' ? control.checked : control.value;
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
    if (control.classList.contains('category-filter')) restoreCategory(control,value);
    else if (control.type === 'checkbox') control.checked = value;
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
  let {view:name, run, repo} = routeFrom(location.search);
  const saved = history.state?.dashboardContext;
  closeMenus();
  // Off means absent: the mergeCraft tab is not a destination while the add-on is off.
  if (name === 'mergecraft' && !mergecraft()) {
    name = 'overview'; repo = null;
    history.replaceState({...history.state}, '', routeHref('overview'));
  }
  if (name === 'mergecraft') {
    mergecraftData.entry = {key: window.navigation?.currentEntry?.key, url: location.href, state: history.state};
  }
  if (!run && $('run-detail').open) $('run-detail').close();
  let viewResult;
  const change = currentView !== name || initial || (name === 'mergecraft' && repo !== mergecraftData.routeRepo);
  if (change) {
    if (restore && name === 'prs' && saved?.prMode) {
      prMode = saved.prMode; updatePRMode();
    }
    if (restore && name === 'analytics') {
      if (saved?.filters?.['analytics-days']) $('analytics-days').value = saved.filters['analytics-days'];
      if (saved?.filters?.['analytics-repo']) syncAnalyticsRepoOptions([], saved.filters['analytics-repo']);
    }
    viewResult = await view(name, repo);
    if (routeFrom(location.search).view !== name || routeFrom(location.search).run !== run) return;
  }
  if (run) {
    if (!$('run-detail').open || selectedRun !== run) await openRun(run);
    return viewResult;
  }
  if (restore && saved) restoreContext(saved);
  else if (!initial) { $('heading').focus({preventScroll:true}); window.scrollTo(0,0); }
  return viewResult;
}
async function navigate(name,run = null,invoker) {
  if (!Object.hasOwn(destinations,name)) return;
  if (!await mergecraftCanLeave(null, name !== 'mergecraft')) return;
  const current = routeFrom(location.search);
  if (current.view === name && current.run === run) { closeMenus(); if (!run) $('heading').focus(); return; }
  history.replaceState({...history.state,dashboardContext:snapshot(invoker)},'');
  const repo = name === 'mergecraft' && currentView === name ? mergecraftData.selected : null;
  history.pushState({dashboardRunEntry:!!run},'',routeHref(name,run,repo));
  await applyRoute();
}
document.addEventListener('click', async event => {
  const link = event.target.closest('a[data-view],a[data-run]');
  if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  if (link.dataset.mergecraftRepo) {
    if ($('settings').open && !await mayDiscardRepo()) return;
    if ($('settings').open) $('settings').close();
    await goMergecraft(link.dataset.mergecraftRepo);
    return;
  }
  navigate(link.dataset.view || currentView,link.dataset.run || null,link).catch(error => notice(error.message));
});
window.addEventListener('popstate', async () => {
  const {view, repo} = routeFrom(location.search);
  const leaving = view !== 'mergecraft' || repo !== mergecraftData.selected;
  const entry = mergecraftData.entry;
  // Returning after a cancelled exit must not let route restoration focus
  // the dashboard heading over the still-mounted editor.
  if (!leaving && mergecraftData.frame && entry?.key && entry.key === window.navigation.currentEntry.key) {
    mergecraftData.frame.focus();
    return;
  }
  if (!await mergecraftCanLeave(repo, leaving)) {
    // Traverse to the exact dashboard entry. Pushing a new one would erase
    // Forward, and counting history steps would include child navigations.
    if (entry.key) {
      try {
        await window.navigation.traverseTo(entry.key).finished;
        return;
      } catch {
        if (entry !== mergecraftData.entry) return;
      }
    }
    // Older browsers or a missing entry can still restore the exact URL.
    history.pushState(entry.state, '', entry.url);
    mergecraftData.frame?.focus();
    return;
  }
  applyRoute({restore:true}).catch(error => notice(error.message));
});
$('run-detail').addEventListener('close', () => {
  if ($('run-detail').open || !routeFrom(location.search).run) return;
  if (history.state?.dashboardRunEntry) history.back();
  else {
    history.replaceState({},'',routeHref(currentView, null, currentView === 'mergecraft' ? mergecraftData.selected : null));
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
  if (button.dataset.prAction) changePRPause(button);
  if (button.dataset.scope && !selectionAction) { overviewScope=button.dataset.scope; renderOverviewRuns(); }
  if (button.dataset.preview) { previewId=button.dataset.preview; renderOverviewRuns(); }
  if (button.dataset.emptyAction === 'clear') $('overview-reset').click();
  if (button.dataset.emptyAction === 'sync') $('sync').click();
});
$('logout-dashboard')?.addEventListener('click', async () => {
  const headers = {};
  const token = csrfToken();
  if (token) headers['X-CSRF-Token'] = token;
  try {
    const response = await fetch('/auth/logout', {method:'POST', credentials:'same-origin', headers});
    if (client.stopped) return;
    if (!response.ok && response.status !== 401) throw new Error('Sign out failed (' + response.status + ')');
    await endSession();
  } catch (error) { notice(error.message); }
});

let initialRoute = true;
const dashboardPoll = createPoller(async () => {
  const result = await readDashboard(initialRoute);
  if (initialRoute && !client.stopped) {
    initialRoute = false;
    return applyRoute({initial:true,restore:true});
  }
  return result;
}, {
  visible: !document.hidden,
  onError: notice,
  onRecovery(message) {
    if ($('notice').textContent === message) $('notice').hidden = true;
    if ($('settings-error').textContent === message) $('settings-error').textContent = '';
  },
});
function refresh() { return dashboardPoll.refresh(); }
document.addEventListener('visibilitychange', () => {
  dashboardPoll.setVisible(!document.hidden);
  updatePoll.setVisible(!document.hidden);
});
prepareView(routeFrom(location.search).view);
await refresh();

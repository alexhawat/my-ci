// Explain what controls affect. Keep form values, credentials and retained output out of help text.
const views = {
  overview:'Scan recent attempts, select runs and inspect the check that needs attention.',
  prs:'Compare local CI and GitHub checks for each pull request, inspect its revision and choose a merge method.',
  lanes:'Watch each merge lane: its rule, its routed pull requests by state with the reason for each, its attempts and when it next promotes. Pause a lane, retry or release a pull request, or promote now; the worker applies each request at its next pass.',
  mergecraft:'Review every repository my-ci knows: where its reviewers come from, what would block the next review, and the editor for one repository. A save to my-ci settings applies at once; a base-config save opens a pull request.',
  runs:'Search attempts by repository, revision or result and open the evidence for one exact run.',
  logs:'Filter retained service and workflow events or read and export their raw output.',
  repositories:'Choose which repositories to watch or run, and configure their workflows, credentials and automation.',
  execution:'Compare proposed limits with host capacity, manage the queue and update the worker.',
  analytics:'Compare elapsed time and sampled CPU and memory across UTC days and repositories.',
  preferences:'Manage the reporting identity, integrations, agent access and GitHub sync.',
};
const dialogs = {
  settings:'Configure the selected repository. Save the draft to apply its settings. Credential and workflow editors identify changes that save separately.',
  'slot-editor':'Choose a model, its position and its credential. Apply stages the model in the repository draft.',
  'workflow-editor':'Inspect a workflow revision or save new YAML on this worker. Existing runs keep their original workflow snapshot.',
  'run-detail':'Inspect the exact attempt shown here, including its timing, evidence, artifacts and output.',
  'merge-dialog':'Review the selected method, revision and check results before asking GitHub to merge.',
  'confirm-action':'Review the requested change and its effects. Cancel returns to the previous screen.',
};

const descriptions = {
  theme:'Choose a light or dark dashboard, or follow the appearance set by your device.',
  'menu-toggle':'Open or close the main navigation on small screens.',
  'admin-menu':'Open repository, analytics, execution and integration settings.',
  sync:'Ask the worker to refresh its GitHub data. The sync status shows when new results arrive.',
  'selection-mode':'Enter or leave batch selection. Choose individual attempts before starting or stopping work.',
  'overview-latest':'Show only the most recent attempt for each pull request in the worklist.',
  'overview-limit':'Choose how many matching attempts to show from the recent run window.',
  'select-visible-runs':'Select or deselect the attempts currently visible after filtering.',
  'run-selected':'Request new attempts for eligible selected pull requests using their latest revisions.',
  'stop-selected':'Request cancellation for selected queued or running attempts.',
  'clear-selection':'Deselect every selected attempt and keep the current filters.',
  'prs-open':'Show open pull requests and the checks and merge status reported for each head.',
  'prs-closed':'Show closed and merged pull requests from the available repository history.',
  'history-group':'Place attempts for the same repository and pull request under one heading.',
  search:'Filter the repository directory by its searchable repository details.',
  'logs-refresh':'Reload the selected log source and current filters.',
  'logs-copy':'Copy the full retained output for the selected log source to your clipboard.',
  'logs-download':'Download the retained log for the selected source as a file.',
  'logs-source':'Choose the dashboard, worker, update helper or workflow run whose output to inspect.',
  'logs-mode':'Switch between a structured event timeline and the retained raw output.',
  'logs-run':'Choose the individual workflow attempt whose logs you want to inspect.',
  'logs-prev':'Load the newer page of workflow attempts available in the run selector.',
  'logs-next':'Load the older page of workflow attempts available in the run selector.',
  'logs-older-events':'Look further back through retained events using the current filters.',
  'logs-newer-events':'Return to more recent matching events in the timeline.',
  'max-runs':'Limit how many pull requests can run at the same time. The host budget previews the effect.',
  'max-retries':'Limit additional attempts for the same PR head and base. A new revision gets a new budget.',
  'run-cpus':'Set the CPU core allowance for each newly started run.',
  'run-memory':'Set the memory allowance in GiB for each newly started run.',
  'queue-paused':'Pause the start of new runs when you save. Active runs can finish.',
  'auto-merge-interval':'Set how often the worker checks repositories that have auto-merge enabled.',
  'update-now':'Queue an update of the dashboard and execution worker. The updater waits for active runs before restarting.',
  'update-cancel':'Request cancellation of the pending update while cancellation is available.',
  'analytics-days':'Choose the reporting window used by the chart, totals and usage tables.',
  'analytics-measure':'Plot elapsed minutes or measured CPU core-minutes for each UTC day.',
  'app-id':'Enter the numeric ID of the GitHub App that will publish Check Runs.',
  'app-key':'Choose the GitHub App private key file for connection validation.',
  'app-connect':'Validate the App ID and key, then save the reporting connection if they work.',
  'app-disconnect':'Remove the GitHub App reporting connection. The worker can publish using its GitHub login.',
  'integration-mergecraft':'Immediately change availability of mergeCraft. Enabling it makes per-repository review configuration available.',
  'integration-agent-access':'Immediately enable or disable agent access to the dashboard API and MCP service.',
  'refresh-agent':'Reload the connection details and the list of agent tokens.',
  'agent-token-name':'Give the token a recognizable name so you can identify and revoke it later.',
  'agent-token-expiry':'Set how many days the token remains valid. Leave this blank for no expiry.',
  'copy-agent-token':'Copy the newly issued token to your clipboard while the one-time panel is open.',
  'dismiss-agent-token':'Clear the displayed token value. Its secret cannot be shown here again.',
  'repo-parallel':'Set how many independent jobs can run together within each workflow.',
  'repo-timeout':'Limit how many minutes this repository’s run may take.',
  'repo-github-auth':'Choose whether CI jobs receive the worker’s GitHub login and its existing permissions.',
  'repo-run-bot-prs':'Allow automatic local runs for bot-authored pull requests when the repository draft is saved.',
  'repo-publish-workflow-review':'Publish the mergeCraft report supplied by a workflow as that workflow’s review result.',
  'add-path':'Enter the path to a pull-request workflow to read from the repository.',
  'add-file':'Choose a YAML workflow file to store on this worker.',
  'add-yaml':'Paste the YAML for a local workflow version.',
  'add-name':'Name the local workflow so it can be selected and edited later.',
  'add-workflow-button':'Add the workflow using the chosen repository path, upload or pasted YAML.',
  'add-variable':'Add a name and value to the repository’s workflow variable draft.',
  'repo-vars':'Edit workflow variables as a JSON object whose values are strings.',
  'apply-vars':'Replace the draft variable rows with the entries in the JSON editor.',
  'repo-hosted-pause':'Include configured GitHub Actions workflows when an operator pauses this PR’s checks.',
  'lane-add':'Add a lane to this repository’s draft and open it in the lane editor. Nothing changes until you save repository settings.',
  'lane-id':'Name the lane: lowercase letters, digits and hyphens, unique in this repository. The Lanes screen and the agent API refer to it by this id. An id cannot be changed after saving: removing a lane releases its pull requests, which stay on the staging branch.',
  'lane-staging':'The branch matching pull requests are moved to and merged into, such as dep_test. It must differ from the target branch and may not start with promote/ or lane-fix/.',
  'lane-target':'The branch matching pull requests are moved away from and that promotions go to. Leave empty for the repository’s default branch.',
  'lane-enabled':'Turn the lane on or off. An off lane routes, merges and promotes nothing; its pull requests keep their recorded states.',
  'lane-create-branch':'Let the worker create the staging branch at the target branch’s tip before the first retarget. When off, a missing staging branch stops the lane with a message.',
  'lane-add-matcher':'Add another matcher. A pull request joins the lane when any one matcher holds.',
  'lane-merge-method':'How the worker merges a green pull request into the staging branch. The repository must allow this method.',
  'lane-ignore-checks':'Exact check or status names a routed pull request does not need to pass, one per line, such as a review that only runs against the default branch.',
  'lane-merge-delete':'Delete a merged pull request’s branch when no other open pull request uses it and nobody pushed to it after the merged commit.',
  'lane-fix-enabled':'Let a headless agent propose a fix for a red pull request. Its patch is checked by the worker’s guard before anything is pushed. Keep this off until the live check in docs/lanes.md has been run once, and give the repository’s review scope a dedicated model key with a spend limit set at the provider.',
  'lane-fix-attempts':'How many fix attempts one pull request gets before it is parked for you. Retry on the Lanes screen starts the count again.',
  'lane-promote-enabled':'Open a pull request from a snapshot of the staging branch to the target branch on the interval below, when the staging branch is ahead.',
  'lane-promote-hours':'Hours between promotions, from 1 to 168. Promote now on the Lanes screen skips the wait once.',
  'lane-promote-method':'How the promotion pull request merges into the target. With squash or rebase the staging branch is reset to the target after each promotion; a merge commit keeps their histories joined.',
  'lane-promote-auto':'Let the worker merge the promotion pull request once the target branch’s checks and rules pass. When off, you merge it.',
  'lane-fix-usd':'The most one fix attempt may spend on the model provider, in US dollars (0.1 to 5).',
  'lane-fix-daily':'The most this lane’s fix attempts may spend per UTC day, in US dollars (0 to 100).',
  'lane-fix-files':'The most files one fix may change; a larger patch is refused.',
  'lane-fix-bytes':'The most bytes of new file content one fix may write; a larger patch is refused.',
  'lane-fix-base-wide':'How many routed pull requests failing the same check make the failure count as the staging branch’s own, fixed once on the staging branch instead of on each pull request.',
  'lane-deny-paths':'Path prefixes a fix may never change, one per line. Workflow files are denied by default so a fix cannot change what the checks are; removing that prefix is your decision.',
  'lane-done':'Close the lane editor. The lane stays in the draft until you save or discard repository settings.',
  'lane-remove':'Remove this lane from the draft. Once saved, its routed pull requests are released and stay on the staging branch.',
  'repo-auto-merge':'Allow the worker to evaluate labelled pull requests for automatic merging when the repository settings are saved.',
  'repo-auto-merge-label':'Require this GitHub label before evaluating a pull request for automatic merging.',
  'repo-auto-merge-prefix':'Optionally restrict automatic merging to changes under this repository path.',
  'repo-auto-merge-method':'Choose the GitHub merge method to use for qualifying automatic merges.',
  'repo-auto-merge-delete-branch':'Allow deletion of the merged head branch when the worker’s branch checks permit it.',
  'secret-choice':'Choose a known credential name or enter a custom name.',
  'secret-name':'Name the credential that workflow jobs can reference.',
  'secret-value':'Enter a private credential. Saving the credential takes effect immediately.',
  'base-secret-name':'Name the credential supplied to trusted review configuration.',
  'base-secret-value':'Enter a private review credential. Saving the credential takes effect immediately.',
  'repo-review':'Run a separate mergeCraft review for this repository.',
  'repo-ci-requires-review':'Wait for the review of this attempt to pass before starting CI workflows.',
  'repo-require-previous':'Skip later workflows when an earlier selected workflow fails, skips or is blocked.',
  'repo-review-threshold':'Choose the minimum finding severity that fails new local reviews.',
  'repo-review-token-ceiling':'Set a trusted token budget for new reviews or leave blank to use the base configuration.',
  'repo-review-timeout':'Limit how many minutes a mergeCraft review may run.',
  'repo-save':'Apply the pending repository settings to future work. Existing attempts keep their saved configuration.',
  'add-reviewer':'Add another reviewer to the staged model pipeline.',
  'slot-label':'Give the model a recognizable name in the reviewer pipeline.',
  'slot-model':'Choose the provider model identifier for this pipeline position.',
  'slot-chain':'Choose the reviewer row that will contain this model.',
  'slot-position':'Choose whether this model runs first or as a backup within its reviewer row.',
  'slot-key':'Select or enter the credential name this model will use.',
  'slot-value':'Stage a new private model key. It takes effect with the saved repository settings.',
  'remove-slot':'Remove this model from the staged pipeline.',
  'editor-version':'Load a saved workflow revision into the editor for inspection.',
  'workflow-yaml':'Edit the workflow definition for local execution on this worker.',
  'workflow-reset':'Return this workflow to its GitHub source for future runs.',
  'workflow-save':'Save a new local workflow version. Existing attempts keep the version they started with.',
  'run-back':'Close this attempt and return to the view and selection you opened it from.',
  'run-reload':'Request the latest retained record for this exact attempt.',
  'open-run-output':'Expand the output section for this attempt and move to its logs.',
  retry:'Request a new attempt for the latest eligible PR revision.',
  cancel:'Request cancellation for this exact queued or running attempt.',
  'run-reports-panel':'Inspect the available CI and review reports, findings and recorded evidence.',
  'run-meta-panel':'See the attempt identity, revisions, workflow sources and limits saved with this run.',
  'run-resources-panel':'Load the CPU and memory samples captured during this attempt.',
  'run-artifacts-panel':'Load the files retained from this attempt for inspection or download.',
  'run-output-panel':'Inspect structured events or raw output retained for this attempt.',
  'copy-log':'Copy the full retained run log, including lines beyond the on-screen preview.',
  'export-log':'Download the full retained log file for this attempt.',
  'log-view':'Choose structured events or raw log text for this attempt.',
  'log-filter':'Narrow structured output by job, phase, severity or message.',
  'follow-output':'Keep the output at the newest entry as more data arrives.',
  'merge-confirm':'Ask GitHub to merge the exact head shown using the chosen method. GitHub enforces branch rules.',
  'confirmation-cancel':'Dismiss this request and return to the originating control without applying the change.',
  'logs-more-filters':'Set a tag, repository, pull request, attempt or merge commit before applying the event filters.',
  'overview-filters':'Filter recent attempts by repository, result or local date range. Choose the sort order and number of rows.',
  'pr-filters':'Filter by repository, opening date, readiness or local result. Choose Ready to merge under PR status to show only confirmed candidates.',
  'reporting-setup':'Set up or replace the GitHub App that publishes Check Runs for this worker.',
  'add-workflow':'Select a repository path, upload a file or paste a YAML definition to add a workflow.',
  'lane-advanced':'Cost, size and classification limits for the lane’s fix attempts.',
  'auto-merge-options':'Choose the qualifying label, optional path restriction, merge method and branch cleanup policy.',
  'base-credentials':'Manage saved credentials used by the reviewer pipeline in trusted base configuration.',
  'update-log-box':'Read the updater’s recorded progress and any errors from the latest update.',
};
descriptions['preferences-sync'] = descriptions.sync;

const fieldHelp = {
  repository:'Identifies the repository and pull request associated with this row.', title:'Identifies the pull request. Select its title to inspect the revision and evidence.',
  result:'Shows the outcome or current execution state of this attempt.', checks:'Summarizes the checks recorded for this revision.',
  branch:'Shows the source branch and related revision information.', trigger:'Shows the triggering event and attempt number.',
  workflow:'Identifies the workflow file and whether its definition came from GitHub or a local revision.',
  created:'Shows when this record was created.', started:'Shows when execution started, if recorded.', finished:'Shows when execution finished, if recorded.',
  queue:'Time between entering the queue and leaving it. A queued attempt is still accumulating wait time.',
  duration:'Elapsed execution time from the recorded start and finish, or the live interval for running work.',
  cpu:'CPU time consumed across cores, expressed in minutes.', memory:'Highest sampled memory use during the run.',
  commit:'Identifies the head and base commits used by the attempt.', actions:'Contains the operations available for this row.',
  reporting:'Identifies the reporting method saved with this attempt.', id:'A stable identifier for this record.',
  local:'Shows the local CI result and whether its revision matches this pull request.', github:'Summarizes external GitHub checks and their coverage for the head commit.',
  updated:'Shows the latest reported update time.', head:'Identifies the full Git commit at the tip of the pull request.', review:'Shows the review setting or decision for this record.',
  mode:'Indicates whether this repository runs local checks, is watched, or is off.', visibility:'Shows the repository’s GitHub visibility.',
  description:'The description reported for this repository.', auto:'Shows the effective auto-merge setting and its most recent evaluation.',
  prs:'Number of open pull requests in the worker’s repository snapshot.', workflows:'Lists the workflows selected in this repository’s configuration.',
  time:'The recorded timestamp displayed in your local timezone.', level:'Severity assigned to this log event.', source:'Identifies which service or run produced the event.',
  tags:'Labels attached to the event for filtering and investigation.', pr:'Identifies the associated pull request.', run:'Links retained evidence to the attempt or merge that produced it.',
  message:'Text recorded by the service, job or workflow for this event.', phase:'Identifies the execution phase.', job:'Identifies the job that produced this event.',
  merge:'The recorded merge commit associated with this event.', attempt:'Which attempt produced the event for this pull request.',
  resource:'The host resource being budgeted.', budget:'Capacity available to runs after the host reserve.', saved:'Allocation implied by the saved worker settings.',
  proposed:'Allocation implied by the limits currently in the form.', remaining:'Usable capacity left after the proposed allocation.',
  total:'Total capacity reported by the host before reserves.', reserve:'Capacity retained for the host.',
  day:'UTC calendar day used to group retained runs.', repo:'The repository associated with this record.',
  runs:'Number of retained runs in this group.', success:'Number of runs that passed.', failure:'Number of failed or blocked runs in this group.',
  minutes:'Total elapsed run time in minutes.', peak:'Highest memory usage observed by sampling.', coverage:'Number of sampled runs out of the total in this group.',
  unmeasured:'Number of runs in the group without usage samples.', average:'Elapsed minutes divided by the number of runs in this group.',
  scopes:'Permissions granted to this token.', expires:'When this token is due to expire.', used:'When the token was last used, if recorded.',
  state:'The state recorded for this item.', start:'Start of the recorded check interval.', finish:'End of the recorded interval, or live while running.',
  detail:'Additional information recorded for this check.', timeline:'Position and length of the measured check interval relative to the other checks.',
  mergecraft:'mergeCraft review outcome for the latest local attempt on this pull request.',
  calls:'Number of recorded calls to this tool.', seconds:'Total recorded tool time in seconds.', errors:'Number of tool calls that recorded an error.',
};
const tableOverrides = {
  'prs.state':'Shows the author and whether the pull request is open, closed, merged or a draft.', 'prs.branch':'Shows the head branch and the base branch it targets.',
  'repos.branch':'The default branch reported by GitHub.', 'repos.review':'Whether local mergeCraft review is configured for this repository.',
  'repos.name':'Identifies a repository discovered by this worker.', 'tokens.name':'The operator-assigned name used to identify and revoke this token.',
  'tokens.id':'The public identifier used to manage the token. The bearer secret is shown only at issuance.',
  'steps.name':'The named check or execution step recorded by this attempt.', 'profile.name':'The tool whose calls and timing are aggregated in this row.',
};
const controlHelp = {
  'pr-action':'Apply the indicated pause or resume operation to checks for this pull request.',
  merge:'Inspect the merge methods allowed by this repository, then review the chosen method before confirming.',
  method:'Select this merge method and review the current revision before confirming the merge.',
  pull:'Show this pull request’s local and GitHub evidence in the inspector.',
  run:'Open this exact attempt with its checks, revision, timing, artifacts and output.',
  preview:'Show the evidence for this attempt beside the Overview table.',
  'select-run':'Include this attempt in the current batch selection.',
  repo:'Open the configuration for this repository.', section:'Jump to this section of the repository configuration.',
  revoke:'Revoke this token to end its access to the worker.',
  'edit-workflow':'Open this workflow in the local revision editor.',
  'remove-variable':'Remove this variable from the draft. Save repository settings to apply it.',
  'delete-secret':'Remove the saved credential from the selected scope.',
  move:'Move this reviewer row earlier or later in the staged pipeline.', column:'Edit this model and its position in the reviewer pipeline.',
  backup:'Add a fallback model to this reviewer row.', discover:descriptions.sync,
  close:'Close this dialog and return to its originating control.',
  'lane-action':'Ask the worker to apply this lane request at its next pass. A confirmation states what the request changes first.',
  'lane-edit':'Open this repository’s lane rules in its settings.',
  'lane-attempt':'Show this attempt’s summary, outcome, cost and the end of its agent log.',
  'lane-inspector-close':'Close the attempt inspector.',
  'lane-rule':'Open this lane in the lane editor below.',
  'remove-matcher':'Remove this matcher from the lane draft.',
};
const formHelp = {
  'logs-filters':'Apply the chosen filters to retained events.', 'execution-form':'Save the proposed concurrency and resource limits for future work.',
  'auto-merge-form':'Save how often the worker evaluates enabled repositories.', 'agent-token-form':'Issue a token with the selected name, permissions and expiry.',
  'secret-form':'Save this CI credential immediately for the selected repository.', 'base-secret-form':'Save the credential now for trusted review configuration.',
  'slot-form':'Stage the edited model in the repository’s reviewer pipeline.',
};
const nameHelp = {
  'agent-scope':'Include this permission when creating the agent token.', workflow:'Include this workflow when saving the repository’s local CI configuration.',
  'workflow-source':'Choose where the new workflow definition comes from.', 'repo-mode':'Choose whether to run local checks, watch GitHub activity or turn this repository off.',
  q:'Search the recorded log event text.', tag:'Match the event tag.', repo:'Match events for a specific repository.', pr:'Match events for a pull request number.',
  'lane-match-authors':'GitHub logins; any one of them matches. Pick a suggestion or type a login and press Enter. Bots end in [bot], such as dependabot[bot].',
  'lane-match-labels':'Labels the pull request must all carry. Pick a label from the repository or type one and press Enter.',
  'lane-match-title':'A regular expression the title must match. Needs an author or a label in the same matcher.',
  'lane-match-prefix':'The head branch must start with this. Needs an author or a label in the same matcher.',
  attempt:'Match events for a particular run attempt.', merge:'Match events for a merge commit.', level:'Limit events to the selected severity.',
};
const headings = {
  'Latest runs':'Inspect recent attempts, their checks and their exact revisions. Select a title to open the run.',
  'Host capacity':'Compare the proposed allocation with the usable CPU and memory before saving.',
  'Usage by UTC day':'Compare retained activity by UTC date. Choose a measure to change what the chart plots.',
  'Usage by repository':'Compare retained runs, elapsed time and sampled resource use for each repository.',
  'Reporting':'See which GitHub identity publishes the worker’s results.',
  'Integrations':'Choose whether AI review and programmatic agent access are available on this worker.',
  'Agent tokens':'Review token metadata and revoke access for individual clients.',
  'Check timings':'Compare the recorded intervals of individual checks, including checks that ran concurrently.',
  'Daily measurements':'Read the underlying daily values and their sampling coverage.',
  'Repository mode':'Run local checks, watch PR activity or turn this repository off.',
  'Reviewer pipeline':'Reviewer rows run in order. Within each row, a backup can take over if the primary model cannot finish.',
  'Concurrency budget':'Preview CPU and memory demand before changing how many pull requests can run together.',
  'Auto-merge':'Configure when the worker evaluates eligible labelled pull requests for a merge.',
  'Workflow variables':'Supply named string values referenced by repository workflow expressions.',
  'CI workflow credentials':'Manage encrypted credentials available to this repository’s CI workflows.',
  'Local compute usage':'Compare elapsed run time and sampled resource consumption over the selected reporting period.',
  'Recent pass rate':'Share of retained completed attempts that passed among passed, failed, errored and blocked outcomes.',
  'GitHub connection':'Identifies the worker’s reporting connection and its most recent GitHub sync.',
  'Workspace summary':'Expand aggregate repository, result and connection information for this worker.',
};
// What each group of the Lanes screen means, one sentence each.
export const laneStateHelp = {
  waiting:'Its checks are still running or have not reported yet, so the lane cannot judge it.',
  red:'A required check failed, so the lane does not merge it until the checks pass again.',
  fixing:'my-ci re-ran its interrupted jobs, updated its branch or pushed a fix and waits for those checks, or an agent is working on a fix right now.',
  green:'Every required check passed, so the lane merges it into the staging branch, one per pass.',
  merged:'It was merged into the staging branch and has left the lane.',
  parked:'The guard refused the agent’s fix, or its fix attempts are used up, so the lane leaves it alone until someone pushes to it, or you retry or release it.',
  released:'The lane stopped tracking it; it stays on the staging branch as its base.',
};
function plainLabel(el) {
  const explicit = el.getAttribute('aria-label');
  if (explicit) return explicit;
  const label = el.labels?.[0];
  if (label) return [...label.childNodes].filter(n => n.nodeType === Node.TEXT_NODE || ['STRONG','SPAN'].includes(n.nodeName))
    .map(n => n.textContent.trim()).filter(Boolean).join(' ') || el.placeholder;
  if (el.matches('button,a,summary,h1,h2,h3,h4,h5,dt,legend')) return el.textContent.trim().replace(/\s+/g,' ').slice(0,100);
  return '';
}

const filterFields = {
  repo:'Limit the list to one repository.', result:'Limit the list to a local CI result.', status:'Limit pull requests to the chosen PR state.',
  period:'Choose the creation window or enter a custom local-calendar range.', from:'Set the inclusive first day of the local date range.',
  through:'Set the inclusive last day of the local date range.', search:'Search across the records in this view, including fields hidden from the table.',
  reset:'Clear the filters and restore the default sorting for this list.', sort:'Choose which field determines the row order.', order:'Choose ascending or descending order.',
};

export function helpFor(el) {
  const id = el.id, tag = el.localName, label = plainLabel(el);
  const catalogId = tag === 'summary' ? el.parentElement.id : id;
  const view = el.closest('.view')?.id || document.querySelector('.view:not([hidden])')?.id;
  const context = dialogs[el.closest('dialog')?.id] || views[view];
  if (el.dataset.helpDetail) return [el.dataset.helpTitle,el.dataset.helpDetail];
  if (el.hasAttribute('data-help-toggle')) return ['Inspect help','Turn on Help, then tap or select an item to read what it does. Choose Help again or press Escape to leave.'];
  const laneGroup = el.closest('.lane-group');
  if (laneGroup && el.closest('h4') && laneStateHelp[laneGroup.dataset.state])
    return [laneGroup.querySelector('h4 .state-label')?.textContent.trim() || 'Lane state',laneStateHelp[laneGroup.dataset.state]];
  if (el.classList.contains('worker-health')) return ['Execution worker','Shows whether the worker is reporting in. Open execution settings to inspect its capacity.'];
  if (el.dataset.view) return [label || 'Open view',views[el.dataset.view]];
  if (el.closest('.column-menu')) {
    if (tag === 'summary') return ['Choose columns','Show or hide fields for this table. Your browser remembers this selection separately for each table.'];
    if (el.dataset.preset) return [label,{all:'Show every available field in this table.',default:'Restore the original set of columns for this table.',compact:'Show a shorter set of fields for scanning this table.'}[el.dataset.preset]];
    const option = el.closest('label')?.control || el;
    if (option.dataset.columnChoice) {
      const table = option.closest('column-picker').getAttribute('for');
      const field = tableOverrides[table+'.'+option.value] || fieldHelp[option.value];
      return [option.closest('label').textContent.trim(),(field || '') + (option.disabled ? ' This identifying column is always visible.' : ' Toggle it to show or hide this column.')];
    }
  }
  const cell = el.closest('[data-field]');
  if (cell && (cell === el || el.hasAttribute('data-sort'))) {
    const key = cell.dataset.field, table = cell.closest('table');
    const header = table.tHead.querySelector('[data-field="'+key+'"]');
    const detail = tableOverrides[table.dataset.columnTable+'.'+key] || fieldHelp[key];
    return [header.textContent.replace(/\s*[↕↑↓]$/,'').trim(),detail + (el.hasAttribute('data-sort') ? ' Activate to sort by this field.' : '')];
  }
  if (descriptions[catalogId]) return [label || 'Dashboard control',descriptions[catalogId]];
  if (id === 'history-order') return [label,filterFields.sort];
  if (id === 'history-direction' || id === 'pr-order') return [label,filterFields.order];
  const filter = /^(overview|pr|run|history)-(repo|result|status|period|from|through|search|reset|sort|order)$/.exec(id);
  if (filter) return [label,filterFields[filter[2]]];
  if (el.dataset.historyAction) return [label,el.title || (el.dataset.historyAction === 'retry' ? descriptions.retry : descriptions.cancel)];
  if (el.hasAttribute('data-method')) return [el.querySelector('strong').textContent,el.querySelector('small').textContent];
  if (el.hasAttribute('data-scope')) return [label,{all:'Show all recent attempts within the current filters.',attention:'Show the latest attempts that need investigation.',active:'Show the latest attempts that are queued or running.'}[el.dataset.scope]];
  for (const [key,detail] of Object.entries(controlHelp)) if (el.hasAttribute('data-'+key)) return [label || 'Dashboard action',el.title || detail];
  if (el.name && nameHelp[el.name]) return [label || 'Filter',nameHelp[el.name]];
  if (el.type === 'reset') return [label,'Clear this form’s filters and restore its initial selection.'];
  if (el.type === 'submit' && formHelp[el.form?.id]) return [label,formHelp[el.form.id]];
  if (el.id === 'agent-token-value' || el.closest('#agent-token-once')) return ['One-time token','Copy and store the newly issued token before dismissing this panel.'];
  if (el.matches('a[download]')) return [label || 'Download file','Download the retained file or export linked here.'];
  if (el.matches('a.pr-link')) return ['Open pull request','Open this repository and pull request on GitHub in a new tab.'];
  if (el.matches('a[target="_blank"]')) return [label || 'Open external page','Open the linked resource in a new browser tab.'];
  if (el.matches('a')) return [label || 'Open link','Follow this link to the indicated destination.'];
  if (el.matches('summary')) return [label,headings[label] || 'Expand or collapse '+label+' to inspect the details in this section.'];
  if (el.matches('input,textarea,select')) return [label || 'Edit field',el.classList.contains('variable-name') ? 'Set the name used in workflow variable expressions.' : el.classList.contains('variable-value') ? 'Set the value supplied for this draft workflow variable.' : context];
  if (tag === 'button') return [label,el.title || (el.closest('#run-content') ? 'Request the evidence for this part of the current attempt again.' : context)];
  if (tag === 'dd' && el.previousElementSibling?.matches('dt')) return [el.previousElementSibling.textContent,context];
  if (el.matches('[role=status],[role=alert]')) return ['Status update','Shows the most recent result or progress message for this operation.'];
  if (el.matches('code,pre')) return ['Recorded value',el.closest('#run-detail,#logs') ? 'Read the retained value or output from the selected source.' : context];
  if (tag === 'h1' || id === 'heading') return [label,views[view]];
  if (id === 'confirmation-message' || id === 'confirmation-title') return ['Requested change',document.getElementById('confirmation-message').textContent];
  if (el.matches('svg[role=img],meter')) return [label || 'Measurement',el.querySelector('title')?.textContent || (tag === 'meter' ? headings['Host capacity'] : headings['Usage by UTC day'])];
  if (headings[label]) return [label,headings[label]];
  const section = el.closest('section,article,fieldset,details,dialog');
  const heading = section?.querySelector('h2,h3,h4,legend,summary')?.textContent.trim();
  if (el.matches('p.muted,.help-box,li') && !el.querySelector('form,input,textarea,pre') && !el.closest('[data-report],#logs,#agent-token-once')) {
    const copy = el.textContent.trim().split(/(?<=[.!?])\s/)[0];
    if (copy && copy.length <= 260) return [heading || 'About this setting',copy];
  }
  return [label || heading || 'Dashboard information',headings[heading] || context || 'Identifies this part of the dashboard and its current state.'];
}

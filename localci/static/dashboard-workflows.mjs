import { workflowsToSave } from './selection.mjs';

const sourceLabel = {
  workflows: 'GITHUB BASE → LOCAL DOCKER',
  repository: 'REPOSITORY FILE · BASE → LOCAL DOCKER',
  local: 'LOCAL ONLY',
};
const auditStatus = { pass: ['success', 'Pass'], fail: ['failure', 'Fail'], n_a: ['none', 'Not applicable'] };
function localName(value) {
  const name = value
    .trim()
    .split(/[\\/]/)
    .pop()
    .replace(/[^A-Za-z0-9_.-]+/g, '-')
    .replace(/^-+|-+$/g, '');
  return !name
    ? ''
    : /\.ya?ml$/i.test(name)
      ? name.replace(/\.YA?ML$/i, (m) => m.toLowerCase())
      : name + '.yml';
}

function workflowRow(w, saved, selected, esc) {
  const off = !!w.error || (!w.pr && !saved.has(w.path));
  const why = w.error ? ` · ${w.error}` : !w.pr ? ' · not a PR workflow' : '';
  const version = w.local_version
    ? `${w.source === 'local' ? 'LOCAL ONLY' : 'LOCAL'} v${w.local_version}`
    : sourceLabel[w.source] || sourceLabel.workflows;

  const edit = w.error
    ? ''
    : `<button type="button" class="button" data-edit-workflow="${esc(w.path)}">Edit local copy</button>`;
  return `<div class="workflow-row">
    <label class="workflow ${off ? 'workflow-disabled' : ''}">
      <input type="checkbox" name="workflow" value="${esc(w.path)}"
        ${off ? 'disabled' : ''} ${selected.includes(w.path) && !off ? 'checked' : ''}>
      <span>${esc(w.name)}<small>${esc(w.path)} · ${esc(version)}${esc(why)}</small>
        <small>${esc((w.jobs || []).join(' · '))}</small></span>
    </label>${edit}</div>`;
}

export function createWorkflows({
  get: $,
  root,
  api,
  esc,
  date,
  replaceHTML,
  credentialChoices,
  notice,
  confirmAction,
  confirmPurge,
  saved,
  updateDraft,
}) {
  let selectedRepo,
    repoSession = 0,
    workflowRequest = 0,
    auditRequest = 0,
    cacheRequest = 0,
    editor = null;
  let workflowChoices = [],
    workflowsLoaded = false;
  // Files outside .github/workflows/ added in this dialog, listed until it closes.
  const addedPaths = new Set();

  function close() {
    repoSession++;
    selectedRepo = null;
    editor = null;
    workflowChoices = [];
    workflowsLoaded = false;
    addedPaths.clear();
  }

  function open(repo) {
    close();
    selectedRepo = repo;
    $('workflow-audit-refresh').disabled = false;
    $('repo-dependency-cache-purge').disabled = false;
    $('add-workflow-button').disabled = false;
    $('workflow-options').textContent = 'Loading workflows…';
    $('variable-names').innerHTML = '';
    $('repo-dependency-cache-size').textContent = '';
    $('add-workflow').open = false;
    for (const id of ['add-path', 'add-name', 'add-yaml', 'add-file']) $(id).value = '';
    $('add-workflow-result').textContent = '';

    void dependencyCacheSize();
    void loadAudit();
    return loadWorkflowChoices(repo.config.workflows || []);
  }

  function selection() {
    return workflowsToSave({
      saved: selectedRepo?.config.workflows || [],
      choices: workflowChoices,
      checked: selectedWorkflows(),
      loaded: workflowsLoaded,
    });
  }

  function detectedSecrets() {
    const checked = new Set(selectedWorkflows());
    return workflowChoices.filter((w) => checked.has(w.path)).flatMap((w) => w.secrets || []);
  }

  async function dependencyCacheSize() {
    const session = repoSession,
      request = ++cacheRequest;
    const el = $('repo-dependency-cache-size');
    try {
      const data = await api(`/repos/${selectedRepo.name}/dependency-cache`);
      if (session !== repoSession || request !== cacheRequest) return;
      const size = data.bytes ? ` (${(data.bytes / (1024 * 1024)).toFixed(1)} MiB on disk)` : '';
      el.textContent = size + (data.purge_pending ? ' (clearing)' : '');
    } catch {
      if (session === repoSession && request === cacheRequest) el.textContent = '';
    }
  }

  $('repo-dependency-cache-purge').addEventListener('click', async () => {
    const session = repoSession,
      button = $('repo-dependency-cache-purge');
    if (
      button.disabled ||
      !selectedRepo ||
      !confirmPurge(`Clear all dependency cache data for ${selectedRepo.name}?`)
    )
      return;
    button.disabled = true;
    try {
      await api(`/repos/${selectedRepo.name}/dependency-cache`, { method: 'DELETE' });
      if (session !== repoSession) return;
      notice('The worker clears this cache once no run of the repository is in progress.');
      await dependencyCacheSize();
    } catch (error) {
      if (session === repoSession) notice(error.message);
    } finally {
      if (session === repoSession) button.disabled = false;
    }
  });
  function renderWorkflowAudit(report) {
    const panel = $('workflow-audit-score'),
      table = $('workflow-audit-checks'),
      status = $('workflow-audit-status');
    if (!report) {
      panel.hidden = table.hidden = true;
      status.textContent = 'No workflow audit yet.';
      return;
    }
    const when = report.audited_at ? date(report.audited_at) : 'unknown time';
    const ziz = report.zizmor_error
      ? report.zizmor_error
      : report.zizmor_available
        ? `${(report.zizmor_findings || []).length} zizmor finding(s)`
        : 'zizmor not installed';
    status.textContent = `Audited ${report.ref || 'default branch'} at ${when} · ${ziz}.`;
    replaceHTML(
      panel,
      `<div><dt>Score</dt><dd>${esc(String(report.score?.percent ?? 0))}%</dd></div><div><dt>Passed</dt><dd>${esc(String(report.score?.passed ?? 0))}</dd></div><div><dt>Failed</dt><dd>${esc(String(report.score?.failed ?? 0))}</dd></div>`,
    );
    panel.hidden = false;
    const rows = (report.checks || []).map((check) => {
      const findings = (check.findings || [])
        .slice(0, 3)
        .map((f) => `<small>${esc(f.file)}${f.job ? ' · ' + esc(f.job) : ''} — ${esc(f.detail)}</small>`)
        .join('');
      const extra =
        check.pinned_ratio != null
          ? `<small>Pinned ${Math.round(check.pinned_ratio * 100)}% (${esc(check.pinned_count)}/${esc((check.pinned_count || 0) + (check.unpinned_count || 0))})</small>`
          : '';
      const [tone, label] = auditStatus[check.status] || ['none', check.status];
      return `<tr><td><span class="badge ${esc(tone)}">${esc(label)}</span></td><td>${esc(check.title)}</td><td>${findings}${extra}</td></tr>`;
    });
    replaceHTML(
      table,
      rows.length
        ? `<div class="data-table"><table><thead><tr><th>Status</th><th>Check</th><th>Details</th></tr></thead><tbody>${rows.join('')}</tbody></table></div>`
        : '<p class="muted">No checks ran.</p>',
    );
    table.hidden = false;
  }

  async function loadAudit(refresh = false) {
    const button = $('workflow-audit-refresh'),
      status = $('workflow-audit-status');
    if (!selectedRepo || button.disabled) return;
    const session = repoSession,
      request = ++auditRequest;
    const live = () => session === repoSession && request === auditRequest;
    button.disabled = refresh;
    status.textContent = refresh ? 'Refreshing workflow audit…' : 'Loading workflow audit…';
    if (!refresh) $('workflow-audit-score').hidden = $('workflow-audit-checks').hidden = true;
    try {
      const report = await api(`/repos/${selectedRepo.name}/workflow-audit`, {
        method: refresh ? 'POST' : 'GET',
      });
      if (live()) renderWorkflowAudit(report);
    } catch (error) {
      if (live()) status.textContent = error.message || 'Workflow audit failed.';
    } finally {
      if (live()) button.disabled = false;
    }
  }
  async function loadWorkflowChoices(selected) {
    const session = repoSession,
      request = ++workflowRequest,
      name = selectedRepo.name,
      include = [...addedPaths].map((p) => 'include=' + encodeURIComponent(p)).join('&');
    try {
      const choices = await api(`/repos/${name}/workflows${include ? '?' + include : ''}`);
      if (session !== repoSession || request !== workflowRequest) return;
      workflowChoices = choices.filter((w) => !w.review);
      workflowsLoaded = true;
      const saved = new Set(selectedRepo.config.workflows || []);
      const listed = new Set(workflowChoices.map((w) => w.path));
      const rows = workflowChoices.map((w) => workflowRow(w, saved, selected, esc));
      for (const path of saved) {
        if (listed.has(path)) continue;
        rows.push(`<div class="workflow-row"><label class="workflow"><input type="checkbox" name="workflow" value="${esc(path)}" ${selected.includes(path) ? 'checked' : ''}>
        <span>${esc(path)}<small>Saved workflow missing from discovery. Uncheck to remove it.</small></span></label></div>`);
      }
      replaceHTML(
        $('workflow-options'),
        rows.join('') || '<p class="muted">No CI workflows found. Add one from a YAML file below.</p>',
      );
      $('variable-names').innerHTML = [...new Set(choices.flatMap((w) => w.variables || []))]
        .map((v) => `<option value="${esc(v)}"></option>`)
        .join('');
      credentialChoices();
      return true;
    } catch (error) {
      if (session !== repoSession || request !== workflowRequest) return;
      // The visible checkboxes are the draft. Replacing them on refresh failure
      // would turn the next repository save into an empty workflow selection.
      if (workflowsLoaded) notice(`Could not refresh workflows: ${error.message}`);
      else $('workflow-options').textContent = error.message;
      return false;
    }
  }
  function workflowSource() {
    return root.querySelector('input[name=workflow-source]:checked').value;
  }
  function showWorkflowSource() {
    const source = workflowSource();
    root
      .querySelectorAll('[data-workflow-source]')
      .forEach((el) => (el.hidden = !el.dataset.workflowSource.split(' ').includes(source)));
    $('add-workflow-result').textContent = '';
  }
  async function addWorkflow() {
    const session = repoSession,
      repo = selectedRepo,
      result = $('add-workflow-result'),
      source = workflowSource(),
      selected = selectedWorkflows();
    let path;
    if (source === 'repository') {
      path = $('add-path').value.trim().replace(/^\/+/, '');
      if (
        !/^(?:[A-Za-z0-9_.-]+\/){0,20}[A-Za-z0-9_.-]+\.ya?ml$/.test(path) ||
        path.split('/').some((part) => part === '.' || part === '..')
      ) {
        result.textContent =
          'Enter the path of a .yml or .yaml file in this repository, such as ci/pipeline.yml.';
        return;
      }
      addedPaths.add(path);
    } else {
      const file = $('add-file').files[0];
      if (source === 'file' && !file) {
        result.textContent = 'Choose a .yml or .yaml file.';
        return;
      }
      if (file && file.size > 200000) {
        result.textContent = 'Workflow files are limited to 200 KB.';
        return;
      }
      const content = source === 'file' ? await file.text() : $('add-yaml').value;
      if (session !== repoSession) return;
      const name = localName($('add-name').value || (file?.name ?? ''));
      if (!content.trim()) {
        result.textContent = 'Paste the workflow YAML first.';
        return;
      }
      if (!name || name.length > 100) {
        result.textContent = 'Give the workflow a name of up to 100 characters, such as my-checks.yml.';
        return;
      }
      path = 'local:' + name;
      if (session !== repoSession) return;
      await api(`/repos/${repo.name}/workflow`, {
        method: 'PUT',
        body: JSON.stringify({
          path,
          content,
          source_ref: source === 'file' ? `uploaded file ${file.name}`.slice(0, 200) : 'pasted YAML',
          expected_version: 0,
        }),
      });
    }
    if (session !== repoSession) return;
    if (source !== 'repository') saved('local workflow');
    const refreshed = await loadWorkflowChoices([...selected, path]);
    if (session !== repoSession || !refreshed) return;
    const added = workflowChoices.find((w) => w.path === path);
    if (!added) {
      addedPaths.delete(path);
      await loadWorkflowChoices(selected);
      if (session !== repoSession) return;
      result.textContent = `${path} could not be listed.`;
      return;
    }
    result.textContent =
      added.error || !added.pr
        ? `${path} was added but cannot run: ${added.error || 'it has no on: pull_request trigger'}.`
        : `Added and selected ${path}. Save repository settings to use it in new runs.`;
    updateDraft();
    if (source === 'repository' && !added.error) $('add-path').value = '';
    if (source !== 'repository') {
      for (const id of ['add-name', 'add-yaml', 'add-file']) $(id).value = '';
    }
  }
  function selectedWorkflows() {
    return [...root.querySelectorAll('input[name=workflow]:checked:not(:disabled)')].map((x) => x.value);
  }
  let editorRequest = 0;
  async function openEditor(path) {
    const session = repoSession,
      repo = selectedRepo,
      request = ++editorRequest;
    editor = null;
    $('editor-version').disabled = $('workflow-save').disabled = $('workflow-reset').disabled = true;
    $('editor-result').textContent = '';
    $('editor-title').textContent = path;
    $('workflow-yaml').value = 'Loading…';
    $('workflow-editor').showModal();
    let data;
    try {
      data = await api(`/repos/${repo.name}/workflow?path=${encodeURIComponent(path)}`);
    } catch (e) {
      if (session === repoSession && request === editorRequest) $('editor-result').textContent = e.message;
      return;
    }
    if (session !== repoSession || request !== editorRequest || !$('workflow-editor').open) return;
    $('editor-version').disabled = $('workflow-save').disabled = $('workflow-reset').disabled = false;
    editor = { ...data, repo: repo.name, expected_version: data.version };
    renderEditor(data);
    $('editor-version').innerHTML =
      `<option value="current">${data.version ? 'Active local v' + esc(data.version) : 'Imported GitHub version'}</option>` +
      data.versions
        .filter((v) => v.version !== data.version)
        .map(
          (v) => `<option value="${esc(v.version)}">Local v${esc(v.version)} · ${date(v.created)}</option>`,
        )
        .join('');
  }
  function renderEditor(data, replaceContent = true) {
    const local = data.path?.startsWith('local:');
    if (replaceContent) $('workflow-yaml').value = data.content;
    $('editor-source').textContent = local
      ? `Local-only workflow, version ${data.version} · ${data.source_ref}. It exists only on this worker; saving creates a new version for future runs.`
      : `${data.version ? 'Local version ' + data.version : 'GitHub import'} · source commit/ref ${data.source_ref}. Saving creates a new local version for future runs.`;
    $('workflow-reset').textContent = local ? 'Delete local workflow' : 'Use GitHub version again';
    $('workflow-reset').classList.toggle('danger', local);
  }
  $('workflow-editor').addEventListener('close', () => {
    if ($('workflow-editor').open) return;
    editorRequest++;
    editor = null;
    $('workflow-yaml').value = '';
  });

  async function saveRevision() {
    const active = editor,
      button = $('workflow-save'),
      field = $('workflow-yaml');
    if (!active || button.disabled) return;
    const { path, source_ref, expected_version } = active;
    const content = field.value;
    editorRequest++;
    button.disabled = $('workflow-reset').disabled = $('editor-version').disabled = true;
    try {
      const result = await api(`/repos/${active.repo}/workflow`, {
        method: 'PUT',
        body: JSON.stringify({ path, content, source_ref, expected_version }),
      });
      if (editor !== active) return;
      saved('workflow revision');
      Object.assign(active, { expected_version: result.version, version: result.version, content });
      renderEditor(active, false);
      $('editor-version').options[0].textContent = 'Active local v' + result.version;
      $('editor-version').value = 'current';
      $('editor-result').textContent =
        `Saved local v${result.version}. GitHub is unchanged. New runs will use this version when the workflow is selected.`;
      await loadWorkflowChoices(selectedWorkflows());
    } catch (error) {
      if (editor === active) $('editor-result').textContent = error.message;
    } finally {
      if (editor === active)
        button.disabled = $('workflow-reset').disabled = $('editor-version').disabled = false;
    }
  }
  $('workflow-save').addEventListener('click', saveRevision);
  $('workflow-reset').addEventListener('click', async () => {
    const active = editor,
      session = repoSession;
    if (!active) return;
    const local = active.path.startsWith('local:');
    if (
      local &&
      !(await confirmAction(
        'Delete local workflow',
        `Delete ${active.path} and remove its saved selection. Existing runs keep their copy.`,
      ))
    )
      return;
    if (editor !== active || session !== repoSession) return;
    $('workflow-save').disabled = $('workflow-reset').disabled = true;
    try {
      await api(`/repos/${active.repo}/workflow?path=${encodeURIComponent(active.path)}`, {
        method: 'DELETE',
      });
      if (session !== repoSession) return;
      if (local) {
        selectedRepo.config.workflows = (selectedRepo.config.workflows || []).filter(
          (path) => path !== active.path,
        );
        workflowChoices = workflowChoices.filter((w) => w.path !== active.path);
        addedPaths.delete(active.path);
        // Deletion has already succeeded, even if discovery is now offline.
        for (const input of $('workflow-options').querySelectorAll('input[name=workflow]')) {
          if (input.value === active.path) input.closest('.workflow-row').remove();
        }
        credentialChoices();
      }
      // Only a local-only deletion removes a selection. Reset keeps the repository file.
      const selected = selectedWorkflows();
      if (editor === active) $('workflow-editor').close();
      saved('workflow revision');
      const refreshed = await loadWorkflowChoices(selected);
      if (session === repoSession && refreshed) {
        updateDraft();
        notice(
          local
            ? `Deleted ${active.path}.`
            : 'Future runs use the GitHub base workflow. Local revision history is retained.',
        );
      }
    } catch (error) {
      if (editor === active) $('editor-result').textContent = error.message;
    } finally {
      if (editor === active) $('workflow-save').disabled = $('workflow-reset').disabled = false;
    }
  });
  $('editor-version').addEventListener('change', async () => {
    const active = editor,
      version = $('editor-version').value,
      request = ++editorRequest;
    if (!active) return;
    if (version === 'current') {
      renderEditor(active);
      return;
    }
    try {
      const data = await api(
        `/repos/${active.repo}/workflow?path=${encodeURIComponent(active.path)}&version=${encodeURIComponent(version)}`,
      );
      if (editor === active && request === editorRequest) renderEditor(data);
    } catch (error) {
      if (editor === active && request === editorRequest) $('editor-result').textContent = error.message;
    }
  });
  root
    .querySelectorAll('input[name=workflow-source]')
    .forEach((el) => el.addEventListener('change', showWorkflowSource));
  $('add-file').addEventListener('change', () => {
    const file = $('add-file').files[0];
    if (file && !$('add-name').value) $('add-name').value = localName(file.name);
  });
  $('add-path').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      $('add-workflow-button').click();
    }
  });
  $('add-name').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      $('add-workflow-button').click();
    }
  });

  $('add-workflow-button').addEventListener('click', async () => {
    const session = repoSession,
      button = $('add-workflow-button');
    if (button.disabled || !selectedRepo) return;
    button.disabled = true;
    try {
      await addWorkflow();
    } catch (error) {
      if (session === repoSession) $('add-workflow-result').textContent = error.message;
    } finally {
      if (session === repoSession) button.disabled = false;
    }
  });
  $('workflow-options').addEventListener('change', credentialChoices);
  $('workflow-audit-refresh').addEventListener('click', () => loadAudit(true));

  return {
    get session() {
      return repoSession;
    },
    open,
    close,
    selection,
    detectedSecrets,
    openEditor,
    hasDraft: () => !!editor && $('workflow-yaml').value !== editor.content,
  };
}

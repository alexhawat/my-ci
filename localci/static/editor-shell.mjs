// The dashboard's half of the hosted editor contract. A pure core: it imports no DOM and
// talks to the page through the injected `api` and `ui` so node:test can drive it with a
// fake window. Every request it makes names the repository it opened, never one from a
// message; every write is confirmed in my-ci's own interface (spec §7.3, D3–D12).

export const EDITOR_CONTRACT = 2;

const COMPUTE_NAMES = new Set([
  'check', 'edit', 'view', 'route', 'stage-schema', 'stage-render', 'stage-parse', 'plan', 'catalog',
]);
// The load reply of friend spec §5.2. The editor API also answers `repo`, which the page
// already has from `ready`; the page refuses a reply with any other key.
const LOAD_KEYS = ['base', 'baseText', 'pipeline', 'revision', 'secretNames', 'settings'];
const TOP_LEVEL = ['friend', 'id', 'payload', 'type'];
const SECRET_NAME = /^[A-Z][A-Z0-9_]{0,100}$/;
const SLOT_CREDENTIAL = /^(?:[A-Z][A-Z0-9_]*_)?API_KEY$/;
const RUN_ID = /^[0-9a-f]{32}$/;

const repoPath = repo => repo.split('/').map(encodeURIComponent).join('/');
const object = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);

function exact(payload, keys) {
  const own = Object.keys(payload);
  return own.length === keys.length && keys.every(key => Object.hasOwn(payload, key));
}

function allowed(payload, keys, required) {
  return required.every(key => Object.hasOwn(payload, key))
    && Object.keys(payload).every(key => keys.includes(key));
}

function validationBound(detail) {
  const item = detail[0];
  const field = Array.isArray(item?.loc) && item.loc.at(-1);
  if (!['timeoutSeconds', 'tokenCeiling'].includes(field)) return null;
  if (item.type === 'less_than_equal' && Number.isSafeInteger(item.ctx?.le)) return `${field}: Maximum ${item.ctx.le}`;
  if (item.type === 'greater_than_equal' && Number.isSafeInteger(item.ctx?.ge)) return `${field}: Minimum ${item.ctx.ge}`;
  return null;
}

function refusal(error) {
  const body = error?.body;
  const raw = error?.code || body?.code || body?.error?.code;
  const code = typeof raw === 'string' && /^[a-z][a-z0-9_-]{0,63}$/.test(raw) ? raw : 'request-failed';
  const detail = error?.detail ?? body?.detail ?? body?.error?.message ?? error?.message;
  const fallback = {code, message: 'The request failed'};
  if (Array.isArray(detail)) return {code, message: validationBound(detail) || fallback.message};
  if (typeof detail !== 'string' || detail.length > 512 || /[\r\n]|bearer\s|(?:password|token|key|secret)\s*[:=]/i.test(detail)) return fallback;
  return {code, message: detail};
}

function validKeyName(name) {
  return typeof name === 'string' && SECRET_NAME.test(name) && SLOT_CREDENTIAL.test(name)
    && name !== 'GITHUB_TOKEN' && name !== 'GH_TOKEN';
}

function pullMessage(repo, answer) {
  return Number.isInteger(answer?.number)
    ? `Opened pull request ${repo}#${answer.number}. The change applies after it merges.`
    : `Opened a pull request in ${repo}. The change applies after it merges.`;
}

export function createShell({repo, origin = 'null', api, ui}) {
  let disposed = false;
  let readyWindow = null;
  const window = () => disposed ? null : ui.frameWindow();
  let dirty = false;
  let pending = false;
  let lastPreview = null;
  // The list's blockers are the ones the last load recorded, so a load after a write is
  // when the list can show what the write fixed.
  let wrote = false;

  function saved(message) {
    if (disposed) return;
    wrote = true;
    ui.saved?.(message);
  }

  const post = message => {
    const frame = window();
    if (frame) frame.postMessage(message, '*');
  };
  const succeed = (id, payload) => post({friend: 1, id, ok: true, payload});
  const refuse = (id, code, message) => post({friend: 1, id, ok: false, error: {code, message}});

  const readOnly = () => Boolean(ui.readOnly?.());

  // A write holds the gate from its message until its reply, so a second write — including
  // during a save-base dry run — is answered busy and opens nothing (D7).
  async function write(id, run) {
    if (pending) return refuse(id, 'busy', 'Another save is waiting to finish');
    pending = true;
    try {
      return await run();
    } finally {
      pending = false;
    }
  }

  function ready(id, payload, source) {
    if (!exact(payload, ['contract'])) return refuse(id, 'bad-payload', 'ready takes exactly {contract}');
    if (!Number.isInteger(payload.contract) || payload.contract <= 0) {
      return refuse(id, 'bad-payload', 'contract must be a positive integer');
    }
    if (payload.contract !== EDITOR_CONTRACT) {
      return refuse(id, 'contract-mismatch',
        `my-ci speaks editor contract ${EDITOR_CONTRACT} and the editor speaks ${payload.contract}`);
    }
    // A replacement can send ready before its load event. Its WindowProxy
    // still matches the old source, but it must never inherit that session.
    if (readyWindow) {
      disposed = true;
      ui.lost?.();
      return;
    }
    readyWindow = source;
    const reply = succeed(id, {contract: EDITOR_CONTRACT, theme: ui.theme?.() || 'light', repo, readOnly: readOnly()});
    ui.ready?.();
    return reply;
  }

  async function load(id, payload) {
    if (!exact(payload, [])) return refuse(id, 'bad-payload', 'load takes an empty payload');
    try {
      const answer = await api(`/editor/v1/repos/${repoPath(repo)}`);
      if (!disposed) ui.loaded?.(answer.base?.branch, answer.revision, answer.base?.commit);
      const reply = succeed(id, Object.fromEntries(LOAD_KEYS.map(key => [key, answer[key]])));
      if (wrote && !disposed) {
        wrote = false;
        ui.reloaded?.();
      }
      return reply;
    } catch (error) {
      const {code, message} = refusal(error);
      return refuse(id, code, message);
    }
  }

  async function effective(id, payload) {
    if (!exact(payload, ['baseText', 'settings', 'pipeline'])) {
      return refuse(id, 'bad-payload', 'effective takes baseText, settings and pipeline');
    }
    try {
      return succeed(id, await api(`/editor/v1/repos/${repoPath(repo)}/effective`, {
        method: 'POST',
        body: JSON.stringify({baseText: payload.baseText, settings: payload.settings, pipeline: payload.pipeline}),
      }));
    } catch (error) {
      const {code, message} = refusal(error);
      return refuse(id, code, message);
    }
  }

  async function preview(id, payload) {
    if (!exact(payload, ['pull', 'settings', 'pipeline', 'baseText'])) {
      return refuse(id, 'bad-payload', 'preview takes pull, settings, pipeline and baseText');
    }
    if (payload.pull !== null && !(Number.isInteger(payload.pull) && payload.pull > 0)) {
      return refuse(id, 'bad-payload', 'pull must be a pull request number or null');
    }
    try {
      const answer = await api(`/editor/v1/repos/${repoPath(repo)}/preview`, {
        method: 'POST',
        body: JSON.stringify({
          pull: payload.pull, settings: payload.settings,
          pipeline: payload.pipeline, baseText: payload.baseText,
        }),
      });
      lastPreview = {pull: payload.pull, answer};
      return succeed(id, answer);
    } catch (error) {
      const {code, message} = refusal(error);
      return refuse(id, code, message);
    }
  }

  function tryRun(id, payload) {
    if (!exact(payload, ['pull'])) return refuse(id, 'bad-payload', 'try takes exactly {pull}');
    if (!Number.isInteger(payload.pull) || payload.pull <= 0) {
      return refuse(id, 'bad-payload', 'pull must be a pull request number');
    }
    if (readOnly()) return refuse(id, 'read-only', 'This repository is read-only in the editor');
    return write(id, async () => {
      const pulls = Array.isArray(lastPreview?.answer?.pulls) ? lastPreview.answer.pulls : [];
      const listed = pulls.find(item => item && item.number === payload.pull);
      const title = listed && typeof listed.title === 'string' ? listed.title : '';
      const details = [
        `Repository: ${repo}`,
        `Pull request: #${payload.pull}${title ? ` ${title}` : ''}`,
        'runs the saved pipeline as an ordinary retry',
      ];
      if (dirty) details.push('unsaved changes are not used');
      const confirmed = await ui.confirm(
        'Run the review',
        `Run pull request #${payload.pull} in ${repo}?`,
        {details: details.join('\n')},
      );
      if (disposed) return;
      if (!confirmed) return refuse(id, 'cancelled', 'The review was cancelled');
      try {
        return succeed(id, await api(`/editor/v1/repos/${repoPath(repo)}/try`, {
          method: 'POST', body: JSON.stringify({pull: payload.pull}),
        }));
      } catch (error) {
        const {code, message} = refusal(error);
        return refuse(id, code, message);
      }
    });
  }

  async function compute(id, payload) {
    if (!exact(payload, ['name', 'body'])) return refuse(id, 'bad-payload', 'compute takes name and body');
    if (!COMPUTE_NAMES.has(payload.name)) return refuse(id, 'bad-payload', 'Unknown compute name');
    if (!object(payload.body)) return refuse(id, 'bad-payload', 'body must be a JSON object');
    if (payload.name === 'stage-schema' && !exact(payload.body, ['id'])) {
      return refuse(id, 'bad-payload', 'stage-schema takes exactly {id}');
    }
    try {
      return succeed(id, await api(`/editor/v1/compute/${payload.name}`, {
        method: 'POST', body: JSON.stringify(payload.body),
      }));
    } catch (error) {
      const {code, message} = refusal(error);
      return refuse(id, code, message);
    }
  }

  function saveMyCi(id, payload) {
    if (!exact(payload, ['revision', 'settings', 'pipeline', 'summary'])) {
      return refuse(id, 'bad-payload', 'save-my-ci takes revision, settings, pipeline and summary');
    }
    if (!Array.isArray(payload.summary) || payload.summary.some(line => typeof line !== 'string')) {
      return refuse(id, 'bad-payload', 'summary must be a list of strings');
    }
    if (readOnly()) return refuse(id, 'read-only', 'This repository is read-only in the editor');
    return write(id, async () => {
      const details = [`Repository: ${repo}`, ...payload.summary.map(line => `• ${line}`)].join('\n');
      const confirmed = await ui.confirm('Save review settings',
        `Save the review settings for ${repo}?`, {details});
      if (disposed) return;
      if (!confirmed) return refuse(id, 'cancelled', 'The save was cancelled');
      try {
        const answer = await api(`/editor/v1/repos/${repoPath(repo)}/review`, {
          method: 'PUT',
          body: JSON.stringify({revision: payload.revision, settings: payload.settings, pipeline: payload.pipeline}),
        });
        if (!disposed) ui.loaded?.(undefined, answer.revision);
        saved(`Review settings saved for ${repo}. They apply from the next run or retry.`);
        return succeed(id, answer);
      } catch (error) {
        const {code, message} = refusal(error);
        return refuse(id, code, message);
      }
    });
  }

  function saveBase(id, payload) {
    if (!exact(payload, ['baseCommit', 'configText', 'summary'])) {
      return refuse(id, 'bad-payload', 'save-base takes baseCommit, configText and summary');
    }
    if (!Array.isArray(payload.summary) || payload.summary.some(line => typeof line !== 'string')) {
      return refuse(id, 'bad-payload', 'summary must be a list of strings');
    }
    if (readOnly()) return refuse(id, 'read-only', 'This repository is read-only in the editor');
    const body = {
      baseCommit: payload.baseCommit, configText: payload.configText,
      summary: payload.summary, dryRun: true,
    };
    return write(id, async () => {
      let dry;
      try {
        dry = await api(`/editor/v1/repos/${repoPath(repo)}/base-pull`, {method: 'POST', body: JSON.stringify(body)});
      } catch (error) {
        const {code, message} = refusal(error);
        return refuse(id, code, message);
      }
      if (disposed) return;
      const details = [
        `Repository: ${repo}`,
        `Base branch: ${dry?.branch ?? 'unknown'}`,
        typeof dry?.diff === 'string' ? dry.diff : '',
      ].join('\n');
      const confirmed = await ui.confirm('Open the base-config pull request',
        `Open a pull request against ${repo}?`, {details});
      if (disposed) return;
      if (!confirmed) return refuse(id, 'cancelled', 'The pull request was cancelled');
      try {
        const answer = await api(`/editor/v1/repos/${repoPath(repo)}/base-pull`, {
          method: 'POST', body: JSON.stringify({...body, dryRun: false}),
        });
        saved(pullMessage(repo, answer));
        return succeed(id, answer);
      } catch (error) {
        const {code, message} = refusal(error);
        return refuse(id, code, message);
      }
    });
  }

  function setKey(id, payload) {
    if (!exact(payload, ['name'])) return refuse(id, 'bad-payload', 'set-key takes exactly {name}');
    if (!validKeyName(payload.name)) return refuse(id, 'bad-payload', 'Enter a credential name ending in API_KEY');
    if (readOnly()) return refuse(id, 'read-only', 'This repository is read-only in the editor');
    return write(id, async () => {
      const value = await ui.askKey(payload.name);
      if (disposed) return;
      if (value === null || value === undefined) return succeed(id, {stored: false});
      if (typeof value !== 'string' || !value.length) return refuse(id, 'bad-payload', 'Enter a private value');
      try {
        await api(`/repos/${repoPath(repo)}/secrets`, {
          method: 'PUT', body: JSON.stringify({name: payload.name, value, scope: 'review'}),
        });
        await api(`/editor/v1/repos/${repoPath(repo)}/key-audit`, {
          method: 'POST', body: JSON.stringify({name: payload.name}),
        });
        saved(`Key ${payload.name} stored for ${repo}.`);
        return succeed(id, {stored: true});
      } catch {
        // This is the only request carrying a private value. Neither a server error
        // code nor its text is safe to forward if the endpoint echoes that input.
        return refuse(id, 'request-failed', 'Could not confirm key storage. Check the stored names before retrying.');
      }
    });
  }

  function open(id, payload) {
    if (!allowed(payload, ['target', 'id'], ['target'])) return refuse(id, 'bad-payload', 'open takes target and an optional id');
    if (payload.target === 'run') {
      if (!RUN_ID.test(payload.id || '')) return refuse(id, 'bad-payload', 'A run target needs a 32-character run id');
      ui.openRun(payload.id);
      return succeed(id, {opened: 'run'});
    }
    if (payload.target === 'configure') {
      ui.configure(repo);
      return succeed(id, {opened: 'configure'});
    }
    if (payload.target === 'docs') {
      ui.docs();
      return succeed(id, {opened: 'docs'});
    }
    return refuse(id, 'bad-payload', 'Unknown open target');
  }

  function workspace(id, payload) {
    if (origin !== 'null' || !Number.isSafeInteger(id) || (readyWindow && readyWindow !== window())) return null;
    if (!readyWindow) return refuse(id, 'not-ready', 'Connect the editor first');
    if (!exact(payload, ['action']) || !['search', 'expand', 'restore'].includes(payload.action)) {
      return refuse(id, 'bad-payload', 'Unknown workspace action');
    }
    if (!ui.workspace) return refuse(id, 'unknown-type', 'Unknown message type');
    if (ui.workspace(payload.action) === false) return refuse(id, 'busy', 'Workspace unavailable');
    return succeed(id, {handled: true});
  }

  function markDirty(id, payload) {
    if (!exact(payload, ['dirty']) || typeof payload.dirty !== 'boolean') {
      return refuse(id, 'bad-payload', 'dirty takes exactly {dirty}');
    }
    dirty = payload.dirty;
    ui.dirtyChanged?.(dirty);
    return succeed(id, {dirty});
  }

  async function handle(event) {
    if (disposed || !event?.source || event.source !== window() || event.origin !== origin) return null;
    const message = event.data;
    if (!object(message) || Object.keys(message).length !== TOP_LEVEL.length) return null;
    if (!TOP_LEVEL.every(key => Object.hasOwn(message, key))) return null;
    if (message.friend !== 1 || !Number.isInteger(message.id) || message.id <= 0) return null;
    if (typeof message.type !== 'string' || !object(message.payload)) return null;
    const {id, type, payload} = message;
    try {
      switch (type) {
        case 'ready': return ready(id, payload, event.source);
        case 'load': return await load(id, payload);
        case 'effective': return await effective(id, payload);
        case 'preview': return await preview(id, payload);
        case 'try': return await tryRun(id, payload);
        case 'compute': return await compute(id, payload);
        case 'save-my-ci': return await saveMyCi(id, payload);
        case 'save-base': return await saveBase(id, payload);
        case 'set-key': return await setKey(id, payload);
        case 'open': return open(id, payload);
        case 'workspace': return workspace(id, payload);
        case 'dirty': return markDirty(id, payload);
        default: return refuse(id, 'unknown-type', 'Unknown message type');
      }
    } catch (error) {
      return refuse(id, 'request-failed', error instanceof Error ? error.message : 'The request failed');
    }
  }

  return {
    handle,
    dispose() { disposed = true; readyWindow = null; },
    get dirty() { return dirty; },
    sendTheme: theme => post({friend: 1, type: 'theme', payload: {theme}}),
    reload: () => post({friend: 1, type: 'reload', payload: {}}),
    closing: () => post({friend: 1, type: 'closing', payload: {}}),
  };
}

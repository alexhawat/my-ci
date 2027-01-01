// The scripted stand-in for mergeCraft's hosted page. The browser spec sets
// window.__mergecraftScenario with addInitScript; every reply the shell posts is logged
// so the test can read it from the page's console.
import {PROBE} from '/mergecraft/static/host-origin.js';

const scenario = window.__mergecraftScenario || 'ready-only';
// The fixture and the WV runtime serve the dashboard at this one origin; a message from
// anywhere else is ignored, as the real hosted page ignores a foreign parent.
const PARENT_ORIGIN = 'https://dashboard.example.com';
const settings = {
  review: true, failureThreshold: 'minor', ciRequiresReview: false,
  timeoutSeconds: 3000, tokenCeiling: null, publishWorkflowReview: false, runBotPrs: false,
};
let nextId = 1;
let tryAfterPreview = null;
const send = (type, payload) => parent.postMessage({friend: 1, id: nextId++, type, payload}, '*');
const log = (label, value) => console.log('MERGE_' + label + ' ' + JSON.stringify(value));

addEventListener('message', event => {
  if (event.origin !== PARENT_ORIGIN || event.source !== parent) return;
  const data = event.data;
  if (!data || data.friend !== 1) return;
  log('REPLY', {origin: event.origin, data});
  if (data.id === 1 && data.ok) drive(data.payload);
  else if (data.ok && data.id === tryAfterPreview) {
    tryAfterPreview = null;
    send('try', {pull: 7});
  }
});

function drive(ready) {
  switch (scenario) {
    case 'workspace': {
      const graph = document.createElement('button');
      graph.textContent = 'Graph';
      const reviewer = document.createElement('input');
      reviewer.setAttribute('aria-label', 'Reviewer');
      reviewer.addEventListener('input', () => send('dirty', {dirty: true}));
      document.body.replaceChildren(graph, reviewer);
      // Stand in for M3. Only a fixed action crosses the sandbox boundary.
      addEventListener('keydown', event => {
        if (!(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey ||
            event.key.toLowerCase() !== 'k' || event.defaultPrevented) return;
        event.preventDefault();
        if (!event.repeat) send('workspace', {action: 'search'});
      });
      send('load', {});
      break;
    }
    case 'history':
      historyEditor();
      break;
    case 'ready-only':
      break;
    case 'dirty-loaded':
      send('load', {});
      send('dirty', {dirty: true});
      break;
    case 'dirty-save':
    case 'save-my-ci':
      if (scenario === 'dirty-save') send('dirty', {dirty: true});
      send('save-my-ci', {
        revision: 'a4ff1559f95837bf', settings, pipeline: [],
        summary: ['Raise the review budget', '<img src=x onerror="window.__frameXss=1">'],
      });
      break;
    case 'save-base':
      send('save-base', {
        baseCommit: 'c'.repeat(40), configText: 'agents:\n  verifier: {role: verifier}\n',
        summary: ['Add the verifier model'],
      });
      break;
    case 'save-base-diff-key':
      send('save-base', {
        baseCommit: 'c'.repeat(40), configText: 'agents: {}\n', summary: [],
        diff: '<img src=x onerror="window.__frameXss=1">',
      });
      break;
    case 'set-key':
      send('set-key', {name: 'OPENAI_API_KEY'});
      break;
    case 'set-key-forbidden':
      send('set-key', {name: 'GITHUB_TOKEN'});
      break;
    case 'foreign-repo':
      send('load', {repo: 'example/relay'});
      break;
    case 'unknown':
      send('nope', {});
      break;
    case 'dirty':
      if (!ready?.readOnly) send('dirty', {dirty: true});
      break;
    case 'dirty-open-relay-run':
      if (ready?.readOnly) break;
      send('dirty', {dirty: true});
      send('open', {target: 'run', id: '9'.repeat(32)});
      break;
    case 'pipeline-edits-save':
      send('save-my-ci', {
        revision: 'a4ff1559f95837bf',
        settings,
        pipeline: [
          {
            name: 'reviewer-2', label: 'Second', after: null, lens: null, required: true,
            timeoutSeconds: null,
            chain: [{label: 'Primary', model: 'anthropic/claude-sonnet', credential: 'ANTHROPIC_API_KEY'}],
          },
          {
            name: 'reviewer', label: 'Primary', after: null, lens: null, required: true,
            timeoutSeconds: null,
            chain: [{label: 'Primary', model: 'openai/gpt-5', credential: 'OPENAI_API_KEY'}],
          },
        ],
        summary: ['Added a reviewer', 'Reordered reviewers', 'Removed a slot'],
      });
      break;
    case 'preview-try': {
      if (ready?.readOnly) break;
      send('dirty', {dirty: true});
      const previewId = nextId;
      send('preview', {
        pull: 7, settings, pipeline: [],
        baseText: 'agents:\n  verifier: {role: verifier}\n',
      });
      tryAfterPreview = previewId;
      break;
    }
    default:
      break;
  }
}

if (scenario !== 'never-ready') send('ready', {contract: 2});

(async () => {
  let cookie, fetchError;
  try { cookie = document.cookie; } catch (error) { cookie = 'threw:' + error.name; }
  try { await fetch('/api/state'); fetchError = 'resolved'; } catch (error) { fetchError = 'rejected:' + error.name; }
  console.log('MERGE_PROBE ' + JSON.stringify({probe: PROBE, cookie, fetchError, origin: self.origin}));
})();

// Seed the editor route in the child document, leaving the dashboard URL alone.
function historyEditor() {
  let models = ['primary', 'backup'];
  let selection = 'primary';
  const undo = [];
  const order = document.createElement('output');
  const button = (label, action) => {
    const control = document.createElement('button');
    control.textContent = label;
    control.onclick = action;
    return control;
  };
  const reorder = button('Move backup up', () => {
    undo.push(models);
    models = [...models].reverse();
    selection = models[0];
    send('dirty', {dirty: true});
    render();
  });
  const review = button('Review and save', () => { location.hash = 'review'; });
  const back = button('Back to editor', () => history.back());
  const restore = button('Undo', () => {
    models = undo.pop();
    send('dirty', {dirty: undo.length > 0});
    render();
  });
  function render() {
    const reviewing = location.hash === '#review';
    order.textContent = models.join(', ') + ' / selected ' + selection;
    restore.disabled = !undo.length;
    document.body.replaceChildren(order, ...(reviewing ? [back] : [reorder, review, restore]));
    (reviewing ? back : review).focus();
  }
  location.replace('#pipeline');
  addEventListener('hashchange', render);
  render();
}

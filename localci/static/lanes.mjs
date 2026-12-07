// The Lanes screen's view model: GET /api/lanes grouped for display, each lane's rule as a
// sentence and when its next promotion is due. Plain text in, plain text out: app.js
// escapes every value once when it renders, so nothing here produces markup.

export const laneStates = ['waiting', 'red', 'fixing', 'green', 'merged', 'parked', 'released'];
const labels = {waiting:'Waiting', red:'Red', fixing:'Fixing', green:'Green', merged:'Merged', parked:'Parked', released:'Released'};
const finished = new Set(['merged', 'released']);
const requestTexts = {
  retry:'Retry requested; applies at the next pass',
  release:'Release requested; applies at the next pass',
};

// "a", "a or b", "a, b or c".
function alternatives(values) {
  return values.length < 2 ? values.join('') : values.slice(0, -1).join(', ') + ' or ' + values.at(-1);
}

function matcherPhrase(match) {
  const parts = [];
  if (match.authors?.length) parts.push('by ' + alternatives(match.authors));
  if (match.labels?.length) parts.push('labelled ' + match.labels.join(' and '));
  if (match.title_regex) parts.push(`with a title matching "${match.title_regex}"`);
  if (match.head_prefix) parts.push(`from a branch starting with "${match.head_prefix}"`);
  return parts.join(' and ');
}

export function laneTarget(lane, defaultBranch = '') {
  return lane.target_branch || defaultBranch || 'the default branch';
}

export function ruleSentence(lane, defaultBranch = '') {
  const phrases = (lane.match || []).map(matcherPhrase).filter(Boolean);
  const who = phrases.join(', or ') + (phrases.length > 1 ? ',' : '');
  const target = laneTarget(lane, defaultBranch);
  const promote = lane.promote || {}, fix = lane.fix || {};
  const every = promote.every_hours === 1 ? 'every hour' : `every ${promote.every_hours} hours`;
  const promotion = promote.enabled ? `promoted to ${target} ${every}` : `not promoted to ${target}`;
  const attempts = fix.max_attempts === 1 ? '1 attempt' : `${fix.max_attempts} attempts`;
  const fixing = fix.enabled ? `fixing on, ${attempts}` : 'fixing off';
  return `Pull requests ${who} go to ${lane.staging_branch}; ${promotion}; ${fixing}`;
}

export function nextPromotionText(lane, now) {
  if (lane.paused) return 'Lane paused: nothing is promoted while it is paused';
  if (lane.enabled === false) return 'Lane off: nothing is promoted until it is turned on';
  if (!lane.promote?.enabled) return 'No promotion configured';
  const open = (lane.promotions || []).find(promotion => promotion.state === 'open');
  if (open) return `Promotion open (#${open.number})`;
  if (lane.next_promotion == null) return 'Next promotion time not known yet';
  const seconds = lane.next_promotion - now / 1000;
  if (seconds <= 0) return 'Promotion due now';
  const minutes = Math.ceil(seconds / 60), hours = Math.floor(minutes / 60), rest = minutes % 60;
  return 'Next promotion in ' + [hours && `${hours} h`, rest && `${rest} min`].filter(Boolean).join(' ');
}

function stateText(pr, lane) {
  if (pr.state === 'fixing') return `fixing ${pr.fix_attempts}/${lane.fix?.max_attempts}`;
  if (pr.state === 'red') return pr.klass ? `red (${pr.klass})` : 'red';
  return pr.state;
}

function actions(pr) {
  if (pr.request || finished.has(pr.state)) return [];
  return pr.state === 'parked' ? ['retry', 'release'] : ['release'];
}

function groups(prs) {
  const byState = new Map(laneStates.map(state => [state, []]));
  for (const pr of prs) {
    if (!byState.has(pr.state)) byState.set(pr.state, []);
    byState.get(pr.state).push(pr);
  }
  return [...byState].filter(([, rows]) => rows.length).map(([state, rows]) => ({
    state, label:labels[state] || state, count:rows.length, prs:rows.sort((a, b) => a.number - b.number),
  }));
}

function notices(result, id) {
  if (!result) return [];
  const found = [result.permission, result.error, result.lanes?.[id]?.error].filter(text => typeof text === 'string' && text);
  return [...new Set(found)];
}

export function laneView(payload, {now = Date.now(), defaultBranches = {}} = {}) {
  return (payload?.repos || []).map(repo => {
    const defaultBranch = defaultBranches[repo.name] || '';
    return {
      name:repo.name,
      lanes:(repo.lanes || []).map(lane => {
        const result = repo.result?.lanes?.[lane.id] || {};
        const next = result.next_promotion ?? null;
        const promotions = (repo.promotions || []).filter(promotion => promotion.lane === lane.id);
        const rows = (repo.prs || []).filter(pr => pr.lane === lane.id).map(pr => ({
          ...pr, repo:repo.name, stateText:stateText(pr, lane), requestText:requestTexts[pr.request] || '', actions:actions(pr),
        }));
        return {
          repo:repo.name, id:lane.id, enabled:lane.enabled, paused:lane.paused, staging:lane.staging_branch,
          target:lane.target_branch || defaultBranch, sentence:ruleSentence(lane, defaultBranch),
          notices:notices(repo.result, lane.id),
          nextPromotion:nextPromotionText({...lane, next_promotion:next, promotions}, now),
          canPromote:next != null && !lane.paused && !!lane.promote?.enabled,
          groups:groups(rows),
        };
      }),
    };
  });
}

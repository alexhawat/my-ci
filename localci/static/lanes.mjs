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

export function matcherPhrase(match) {
  const parts = [];
  if (match.authors?.length) parts.push('by ' + alternatives(match.authors));
  if (match.labels?.length) parts.push('labelled ' + match.labels.join(' and '));
  if (match.title_regex) parts.push(`with a title matching "${match.title_regex}"`);
  if (match.head_prefix) parts.push(`from a branch starting with "${match.head_prefix}"`);
  return parts.join(' and ');
}

// The earlier fixed failures an attempt had (`precedents` of the attempt), or "" when it
// looked for none.
export function precedentText(precedents) {
  if (!precedents) return '';
  if (!precedents.count) return 'None matched';
  return precedents.mode === 'on' ? `${precedents.count} given to the agent` : `${precedents.count} found, not given to the agent (shadow)`;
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
  if (lane.hourly_dependabot) return `Hourly Dependabot checks on ${lane.staging_branch}, ${fixing}, automatic merge ${lane.dependabot_auto_merge ? 'on' : 'off'}`;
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

// A routed pull request's fix attempts are counted against the lane's max_attempts; my-ci's
// own pull requests (a promotion, a fix of the staging branch) are never fixed.
function stateText(pr, lane) {
  const used = Number(pr.fix_attempts) || 0, allowed = lane.fix?.max_attempts;
  const routed = !pr.kind || pr.kind === 'routed';
  if (pr.state === 'fixing' && routed) return allowed ? `fixing ${used}/${allowed}` : 'fixing';
  if (pr.state === 'red') {
    const red = pr.klass ? `red (${pr.klass})` : 'red';
    return routed && used && allowed ? `${red}, ${used}/${allowed} fix attempts used` : red;
  }
  return pr.state;
}

// Retry and Release are requests on routed pull requests; my-ci's own pull requests (a
// promotion, a fix of the staging branch) have neither.
function actions(pr) {
  if ((pr.kind && pr.kind !== 'routed') || pr.request || finished.has(pr.state)) return [];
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

// A paused lane sends nothing to GitHub, so its promotion and sync pull requests are not
// settled while it is paused, even when someone merges or closes one.
export const pausedHolds = 'While the lane is paused, its promotion and sync pull requests are left as they are: one merged or closed meanwhile is settled at the first pass after Resume.';

// Sync branches my-ci left alone because it could not prove it made their last commit:
// listed until they are gone from GitHub. my-ci never deletes them itself.
export const leftBranchesText = branches => 'my-ci left these sync branches alone because it could not prove it made their last commit; delete them when convenient: ' + branches.join(', ');

// A paused lane's stored reason is shown once, as the pause notice, not again as an error.
function notices(result, id, pauseReason = '', held = false, left = []) {
  const found = result ? [result.permission, result.error, result.lanes?.[id]?.error].filter(text => typeof text === 'string' && text && text !== pauseReason) : [];
  const branches = (Array.isArray(left) ? left : []).map(item => item?.branch).filter(name => typeof name === 'string' && name);
  return [...new Set(found), ...(branches.length ? [leftBranchesText(branches)] : []), ...(held ? [pausedHolds] : [])];
}

export const promotionReady = 'ready; waiting for the operator to merge';

// A promotion pull request, from the staging branch's snapshot to the target: shown apart
// from the routed pull requests while it is still open or being settled.
function promotionRow(pr, lane, promotions, target) {
  const promotion = promotions.find(item => item.number === pr.number) || {};
  const waiting = pr.state === 'green' && !pr.reason && !lane.promote?.auto_merge;
  return {...pr, isPromotion:true, branch:promotion.branch || '', target:pr.base || target, reason:waiting ? promotionReady : pr.reason};
}

// my-ci's fix of the staging branch: a pull request from a lane-fix/ branch into the
// staging branch, gated and merged like a routed one but never fixed, retried or released.
// Its branch is named after the attempt that pushed it.
function stagingFixRow(pr, lane) {
  const pushed = (pr.attempts || []).find(attempt => attempt.kind === 'base-fix' && typeof attempt.id === 'string');
  return {...pr, branch:pushed ? `lane-fix/${lane.id}-${pushed.id.slice(0, 8)}` : '', target:pr.base || lane.staging_branch};
}

// Every attempt of the lane, oldest first: on its pull requests (routed, promotion and
// staging-branch fixes) and on the staging branch itself (number 0: nothing was pushed).
function attemptRows(rows, staging, repo) {
  const onPrs = rows.flatMap(pr => (pr.attempts || []).map(attempt => ({repo, number:pr.number, attempt})));
  const onBranch = staging.map(attempt => ({repo, number:attempt.number || null, attempt}));
  return [...onPrs, ...onBranch].sort((a, b) => (a.attempt.started ?? 0) - (b.attempt.started ?? 0));
}

const money = value => '$' + Number(value || 0).toFixed(2);

// Today's fix spending against the lane's daily budget; nothing while fixing is off and
// nothing was charged.
function budgetText(lane, spent) {
  const fix = lane.fix || {};
  if (!fix.enabled && !spent) return '';
  return `Fix spending today (UTC): ${money(spent)} of ${money(fix.daily_usd)}`;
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
        const target = lane.target_branch || defaultBranch;
        const rows = (repo.prs || []).filter(pr => pr.lane === lane.id).map(pr => ({
          ...pr, repo:repo.name, stateText:stateText(pr, lane), requestText:requestTexts[pr.request] || '', actions:actions(pr),
        }));
        const routed = rows.filter(pr => !pr.kind || pr.kind === 'routed');
        const stagingFixRows = rows.filter(pr => pr.kind === 'base-fix' && !finished.has(pr.state))
          .sort((a, b) => b.number - a.number).map(pr => stagingFixRow(pr, lane));
        const staging = (repo.staging_attempts || []).filter(attempt => attempt.lane === lane.id);
        // my-ci's pull request bringing the staging branch level with the target.
        const syncRows = rows.filter(pr => pr.kind === 'sync' && !finished.has(pr.state))
          .sort((a, b) => b.number - a.number).map(pr => ({...pr, target:pr.base || lane.staging_branch}));
        const promotionRows = rows.filter(pr => pr.kind === 'promotion' && !finished.has(pr.state))
          .sort((a, b) => b.number - a.number).map(pr => promotionRow(pr, lane, promotions, target));
        const pause = lane.paused ? repo.paused_reasons?.[lane.id] : null;
        const pauseReason = typeof pause?.reason === 'string' ? pause.reason : '';
        return {
          repo:repo.name, id:lane.id, enabled:lane.enabled, paused:lane.paused, staging:lane.staging_branch,
          target, sentence:ruleSentence(lane, defaultBranch),
          notices:notices(repo.result, lane.id, pauseReason, !!lane.paused && (promotionRows.length + syncRows.length) > 0, repo.left_branches?.[lane.id]),
          pauseReason, pausedAt:pauseReason && typeof pause.at === 'number' ? pause.at : null,
          nextPromotion:nextPromotionText({...lane, next_promotion:next, promotions}, now),
          canPromote:next != null && lane.enabled !== false && !lane.paused && !!lane.promote?.enabled,
          groups:groups(routed), promotionRows, stagingFixRows, syncRows,
          attempts:attemptRows(rows, staging, repo.name),
          budget:budgetText(lane, Number(repo.fix_spent_today?.[lane.id]) || 0),
        };
      }),
    };
  });
}

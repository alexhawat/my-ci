// "Seen before": the earlier failures that match a run or a lane attempt, and what fixed them.
// Every text of a record is CI output that a pull request's author controls. It is escaped and
// becomes text only; a link is built from values of a known form, never from that text.
import {prLink, repositoryUrl} from './pr-link.mjs';
import {routeHref} from './navigation.mjs';

const MATCHES = {signature:'Same failure', text:'Similar text, may be unrelated'};
const FIXES = {push:'Fixed by a pushed commit', rerun:'Passed on a re-run of the same commit',
  update:'Fixed by a branch update', 'agent-fix':'Fixed by the lane’s fix agent'};

function commitLink(repo, commit, esc) {
  const url = repositoryUrl(repo);
  if (!url || !/^[0-9a-f]{40}$/.test(commit)) return commit ? '<code>' + esc(commit) + '</code>' : '';
  return `<a href="${url}/commit/${commit}" target="_blank" rel="noopener noreferrer"><code>${commit.slice(0,8)}</code></a>`;
}

function runLink(record) {
  if (!/^[0-9a-f]{32}$/.test(record.run_id)) return '';
  return record.run_retained
    ? `<a href="${routeHref('runs',record.run_id).replaceAll('&','&amp;')}" data-run="${record.run_id}">Open run</a>`
    : 'Run no longer retained';
}

export function seenBefore(answer, {esc, date}) {
  const notes = [answer.reason,
    answer.index === 'unavailable' ? 'The search index is unavailable, so only failures with the same signature are listed.' : '']
    .filter(Boolean).map(note => '<p class="muted">' + esc(note) + '</p>').join('');
  const records = answer.results.map(record => {
    const {fix, review} = record;
    const where = record.source === 'lane' ? ['Lane', record.klass, record.checks.join(', ')] : [record.workflow, record.job, record.step];
    const count = Number(record.occurrences) > 1 ? 'seen ' + Number(record.occurrences) + ' times' : '';
    const facts = [prLink(record.repo,record.pr), commitLink(record.repo,record.head,esc), esc(date(record.last_seen)), count,
      record.source === 'run' ? runLink(record) : '',
      review ? 'review: ' + esc(review.verdict || 'no verdict') + ', ' + esc(review.finding_count) + ' findings' : ''];
    const outcome = fix ? esc(FIXES[fix.kind] || 'Resolved') + ' ' + commitLink(record.repo,fix.commit,esc) : 'Not resolved';
    return `<li><strong>${esc(MATCHES[record.match] || 'Match')}</strong> · ${esc(where.filter(Boolean).join(' / ') || 'No failing step recorded')}
      <p class="muted">${facts.filter(Boolean).join(' · ')}</p><p>${outcome}</p>
      ${fix?.summary ? '<p>' + esc(fix.summary) + '</p>' : ''}
      ${record.excerpt ? `<details data-disclosure="seen:${esc(record.record_id)}"><summary>Excerpt</summary><pre>${esc(record.excerpt)}</pre></details>` : ''}</li>`;
  }).join('');
  if (records) return notes + '<p class="muted">' + esc(answer.notice) + '</p><ul class="seen-before">' + records + '</ul>';
  return notes || '<p class="muted">No earlier failure like this one is recorded.</p>';
}

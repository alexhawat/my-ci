// The mergeCraft tab's repository list, as a pure view model. The editor API answers
// the list row fields; app.js adds the reviewer count from the stored pipeline because
// the list route does not carry it.
import {reviewThresholdLabel} from './mergecraft-ui.mjs';
import {routeHref} from './navigation.mjs';

const rank = row => row.review ? 0 : row.mode === 'watch' ? 1 : row.mode === 'run' ? 2 : 3;

export function reviewersSentence(row) {
  if (row.reviewers === 'my-ci') {
    const count = Number(row.reviewerCount) || 0;
    return count > 0 ? `my-ci pipeline · ${count} reviewer${count === 1 ? '' : 's'}` : 'my-ci pipeline';
  }
  if (row.reviewers === 'base') return 'base config';
  return 'review off';
}

export function editorRows(repos) {
  return repos
    .map(row => ({
      ...row,
      sentence: reviewersSentence(row),
      threshold: reviewThresholdLabel(row.threshold),
      blocker: (row.blockers || [])[0] || null,
      readOnly: row.mode !== 'run',
      href: routeHref('mergecraft', null, row.repo),
    }))
    .sort((a, b) => rank(a) - rank(b) || a.repo.localeCompare(b.repo));
}

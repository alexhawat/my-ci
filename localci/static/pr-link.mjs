const owner = '[A-Za-z0-9][A-Za-z0-9-]*';
const project = '[A-Za-z0-9_.-]+';
const repoPattern = new RegExp(`^${owner}/${project}$`);
const referencePattern = new RegExp(`(?<![\\w./-])(${owner}/${project})\\s*#([1-9]\\d*)\\b`, 'g');

function escapeText(value) {
  return String(value).replace(/[&<>]/g, char => ({'&':'&amp;', '<':'&lt;', '>':'&gt;'}[char]));
}

// The repository's page on GitHub, or '' when the name is not one.
export function repositoryUrl(repo) {
  if (!repoPattern.test(repo) || ['.', '..'].includes(repo.split('/')[1])) return '';
  return 'https://github.com/' + repo.split('/').map(encodeURIComponent).join('/');
}

export function prLink(repo, number) {
  const label = `${repo} #${number}`, url = repositoryUrl(repo);
  if (!url || !/^[1-9]\d*$/.test(number) || !Number.isSafeInteger(Number(number))) return escapeText(label);
  return `<a class="pr-link" href="${url}/pull/${encodeURIComponent(number)}" target="_blank" rel="noopener noreferrer" title="Open pull request on GitHub in a new tab">${escapeText(label)}</a>`;
}

export function linkPRReferences(text) {
  let html = '', offset = 0;
  for (const match of text.matchAll(referencePattern)) {
    html += escapeText(text.slice(offset, match.index)) + prLink(match[1], match[2]);
    offset = match.index + match[0].length;
  }
  return html + escapeText(text.slice(offset));
}

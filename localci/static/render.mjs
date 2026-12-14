// The dashboard refreshes every few seconds by replacing whole tables. A replaced
// element starts at scroll position 0, so a reader who had scrolled a wide table to
// the right was sent back to the left on every refresh. replaceHTML carries each
// scrolled element's offsets over to the element in the same place in the new content.

import {reconcileListMotion, snapshotRows} from './motion.mjs';

function pathTo(root, node) {
  const steps = [];
  for (let el = node; el !== root; el = el.parentElement) steps.unshift(Array.prototype.indexOf.call(el.parentElement.children, el));
  return steps;
}

function follow(root, steps) {
  let el = root;
  for (const step of steps) { el = el?.children[step]; if (!el) return null; }
  return el;
}

export function scrollPositions(root) {
  const found = [];
  for (const el of [root, ...root.querySelectorAll('*')])
    if (el.scrollLeft || el.scrollTop) found.push({path: pathTo(root, el), tag: el.tagName, left: el.scrollLeft, top: el.scrollTop});
  return found;
}

export function restoreScroll(root, positions) {
  for (const {path, tag, left, top} of positions) {
    const el = follow(root, path);
    // A different element at that place (rows changed shape) keeps its own position.
    if (el && el.tagName === tag) { el.scrollLeft = left; el.scrollTop = top; }
  }
}

// Match controls by record and action, including after a row moves on refresh.
export function controlSelector(node) {
  if (!node?.getAttributeNames) return null;
  if (node.id) return '#' + CSS.escape(node.id);
  const attributes = node.getAttributeNames().filter(name => name.startsWith('data-'));
  if (node.hasAttribute('href')) attributes.push('href');
  if (attributes.length) return node.localName + attributes.map(name =>
    '[' + name + '="' + CSS.escape(node.getAttribute(name)) + '"]').join('');
  if (node.localName === 'summary' && node.parentElement.dataset.disclosure) {
    return '[data-disclosure="' + CSS.escape(node.parentElement.dataset.disclosure) + '"] > summary';
  }
  return null;
}

function disclosureKey(node) {
  const group = node.closest('[data-report]')?.dataset.report || '';
  return group + '/' + (node.dataset.disclosure || node.dataset.checks || node.id ||
    node.querySelector('summary')?.textContent);
}

export function replaceHTML(root, html) {
  if (root.innerHTML === html) return;
  const focused = root.ownerDocument?.activeElement;
  const hadFocus = focused && focused !== root && root.contains(focused);
  const selector = hadFocus ? controlSelector(focused) : null;
  const disclosureState = new Map();
  if (root.ownerDocument) {
    for (const item of root.querySelectorAll('details')) disclosureState.set(disclosureKey(item), item.open);
  }
  const positions = scrollPositions(root);
  const motionBefore = snapshotRows(root);
  root.innerHTML = html;
  reconcileListMotion(root, motionBefore);
  if (root.ownerDocument) {
    for (const item of root.querySelectorAll('details')) {
      const key = disclosureKey(item);
      if (disclosureState.has(key)) item.open = disclosureState.get(key);
    }
    if (hadFocus) {
      const replacement = selector && root.querySelector(selector);
      if (replacement && !replacement.disabled) replacement.focus({preventScroll:true});
      else {
        if (!root.hasAttribute('tabindex')) root.tabIndex = -1;
        root.focus({preventScroll:true});
      }
    }
  }
  restoreScroll(root, positions);
}

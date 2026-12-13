/** List and status motion for polled dashboard tables (Web Animations API + CSS). */

export function motionAllowed() {
  return !globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
}

export function snapshotRows(root) {
  const map = new Map();
  if (!root) return map;
  for (const row of root.querySelectorAll('[data-motion-row]')) {
    const key = row.dataset?.motionKey;
    if (key) map.set(key, row.dataset.motionState || '');
  }
  return map;
}

function motionTiming() {
  if (typeof getComputedStyle !== 'function' || !document.documentElement) {
    return { duration: 280, easing: 'ease-out' };
  }
  const styles = getComputedStyle(document.documentElement);
  const duration = parseFloat(styles.getPropertyValue('--motion-duration-md')) || 0.28;
  const easing = styles.getPropertyValue('--motion-ease-out').trim() || 'ease-out';
  return { duration: duration * 1000, easing };
}

function flashStatusBadge(row) {
  const badge = row.querySelector('[data-motion-status]') || row.querySelector('.state-label, .badge');
  if (!badge) return;
  badge.dataset.motionStatusFlash = '1';
  const { duration, easing } = motionTiming();
  if (typeof badge.animate === 'function') {
    badge.animate(
      [{ transform: 'scale(1)' }, { transform: 'scale(1.05)' }, { transform: 'scale(1)' }],
      { duration: duration * 1.15, easing },
    );
  }
  globalThis.setTimeout(() => {
    delete badge.dataset.motionStatusFlash;
  }, duration * 1.3);
}

export function reconcileListMotion(root, before) {
  if (!root || !motionAllowed()) return;
  const { duration, easing } = motionTiming();
  for (const row of root.querySelectorAll('[data-motion-row]')) {
    const key = row.dataset?.motionKey;
    if (!key) continue;
    const state = row.dataset?.motionState || '';
    const prev = before.get(key);
    if (prev === undefined) {
      row.classList?.add('motion-row-enter');
      if (typeof row.animate === 'function') {
        row.animate(
          [{ opacity: 0, transform: 'translateY(-4px)' }, { opacity: 1, transform: 'translateY(0)' }],
          { duration, easing, fill: 'backwards' },
        );
      }
      row.addEventListener?.(
        'animationend',
        () => row.classList?.remove('motion-row-enter'),
        { once: true },
      );
    } else if (prev !== state) {
      if (row.dataset) row.dataset.motionStateChanged = '1';
      flashStatusBadge(row);
      globalThis.setTimeout(() => {
        delete row.dataset.motionStateChanged;
      }, duration * 1.3);
    }
  }
}

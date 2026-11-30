import {helpFor} from './help-content.mjs';

const interactive = 'button,a[href],input:not([type=hidden]),select,textarea,summary,[data-help-detail],[role=tab]';
const textElements = 'th,td,h1,h2,h3,h4,h5,p,dt,dd,li,legend,pre,code,small,strong,b,time,span,svg[role=img],meter,[role=status],[role=alert],.help-box,.empty,.eyebrow,.row-meta,footer';
const tip = document.createElement('div');
tip.id = 'context-help-tip';
tip.setAttribute('popover','manual');
tip.setAttribute('role','tooltip');
const title = document.createElement('strong'), detail = document.createElement('span');
tip.append(title,detail);
document.body.append(tip);

export function helpButton() {
  const button = document.createElement('button');
  button.type = 'button';
  button.dataset.helpToggle = '';
  button.className = 'help-toggle';
  button.setAttribute('aria-label','Inspect dashboard help');
  button.setAttribute('aria-pressed','false');
  button.textContent = '?';
  return button;
}
document.querySelector('.bar-inner').append(helpButton());
for (const head of document.querySelectorAll('dialog .dialog-head')) head.append(helpButton());

let anchor, timer, inspecting = false, keyboard = false;
function targetFor(node) {
  if (!(node instanceof Element) || tip.contains(node) || node.closest('[hidden]')) return null;
  const control = node.closest(interactive) || node.closest('label')?.control;
  if (control) return control;
  if (node.closest('[aria-hidden=true]')) return null;
  // A cell's nested text shares its field explanation. Interactive descendants have their own.
  return node.closest('[data-field]') || node.closest(textElements) ||
    (node.childElementCount === 0 && node.textContent.trim() ? node : null);
}
function hide() {
  clearTimeout(timer);
  tip.hidePopover();
  if (anchor) {
    const ids = (anchor.getAttribute('aria-describedby') || '').split(/\s+/).filter(id => id && id !== tip.id);
    if (ids.length) anchor.setAttribute('aria-describedby',ids.join(' '));
    else anchor.removeAttribute('aria-describedby');
    anchor = null;
  }
}
function show(el) {
  clearTimeout(timer);
  if (!el?.isConnected || !el.getClientRects().length) return hide();
  if (el !== anchor) hide();
  const [short,long] = helpFor(el);
  if (!short || !long) return;
  title.textContent = short;
  detail.textContent = long;
  const host = el.closest('dialog[open],:popover-open') || document.body;
  if (tip.parentElement !== host) host.append(tip);
  anchor = el;
  const ids = new Set((el.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean));
  ids.add(tip.id);
  el.setAttribute('aria-describedby',[...ids].join(' '));
  if (!tip.matches(':popover-open')) tip.showPopover();
  const box = el.getBoundingClientRect(), bounds = tip.getBoundingClientRect();
  const width = document.documentElement.clientWidth, height = document.documentElement.clientHeight;
  const top = box.bottom + 5 + bounds.height <= height - 8 ? box.bottom + 5 : box.top - bounds.height - 5;
  tip.style.left = Math.max(8,Math.min(box.left,width - bounds.width - 8)) + 'px';
  tip.style.top = Math.max(8,Math.min(top,height - bounds.height - 8)) + 'px';
}
function setInspecting(enabled) {
  inspecting = enabled;
  document.documentElement.classList.toggle('inspecting-help',enabled);
  for (const button of document.querySelectorAll('[data-help-toggle]')) button.setAttribute('aria-pressed',String(enabled));
  hide();
}
document.addEventListener('pointerover', event => {
  if (event.pointerType === 'touch' || inspecting) return;
  if (tip.contains(event.target)) {clearTimeout(timer);return;}
  const el = targetFor(event.target);
  if (!el || el === targetFor(event.relatedTarget)) return;
  clearTimeout(timer);
  timer = setTimeout(() => show(el),550);
});
document.addEventListener('pointerout', event => {
  if (event.pointerType === 'touch' || inspecting || tip.contains(event.relatedTarget)) return;
  if (targetFor(event.target) === targetFor(event.relatedTarget) && !tip.contains(event.target)) return;
  clearTimeout(timer);
  timer = setTimeout(hide,180);
});
document.addEventListener('focusin', event => {
  if (keyboard && event.target.matches(interactive)) show(event.target);
});
document.addEventListener('focusout', event => {
  if (anchor === event.target && !inspecting) hide();
});
document.addEventListener('pointerdown', event => {
  keyboard = false;
  if (tip.contains(event.target)) return;
  if (inspecting && !event.target.closest('[data-help-toggle]')) {
    const el = targetFor(event.target);
    event.preventDefault(); event.stopImmediatePropagation();
    if (el) show(el); else hide();
  } else hide();
},true);
document.addEventListener('click', event => {
  const toggle = event.target.closest('[data-help-toggle]');
  if (toggle) {
    event.preventDefault(); event.stopImmediatePropagation();
    setInspecting(!inspecting);
    if (inspecting) show(toggle);
  } else if (inspecting && !tip.contains(event.target)) {
    event.preventDefault(); event.stopImmediatePropagation();
    const el = targetFor(event.target);
    if (el) show(el); else hide();
  } else hide();
},true);
document.addEventListener('keydown', event => {
  keyboard = true;
  if (event.key === 'Escape' && (inspecting || tip.matches(':popover-open'))) {
    if (inspecting) {event.preventDefault(); event.stopImmediatePropagation();}
    setInspecting(false); return;
  }
  if (inspecting && ['Enter',' ','ArrowDown','ArrowUp'].includes(event.key) && !event.target.closest('[data-help-toggle]')) {
    event.preventDefault(); event.stopImmediatePropagation(); show(targetFor(event.target));
  }
},true);
document.addEventListener('scroll', event => {
  if (tip.contains(event.target)) return;
  if (anchor && (inspecting || (keyboard && anchor === document.activeElement))) {
    const box = anchor.getBoundingClientRect();
    if (box.bottom > 0 && box.top < document.documentElement.clientHeight) {show(anchor);return;}
  }
  hide();
},true);
window.addEventListener('resize',hide);
document.addEventListener('close', () => setInspecting(false),true);
document.addEventListener('beforetoggle', event => {
  if (event.target !== tip && (event.target.matches('dialog') || event.newState === 'closed')) hide();
},true);
// Polling can replace the hovered row or disable its enclosing view.
new MutationObserver(() => {
  if (anchor && (!anchor.isConnected || anchor.closest('[hidden]') || !anchor.getClientRects().length)) hide();
}).observe(document.body,{childList:true,subtree:true});

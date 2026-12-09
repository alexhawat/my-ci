const dialog = document.getElementById('confirm-action');
const heading = document.getElementById('confirmation-title');
const message = document.getElementById('confirmation-message');
const details = document.getElementById('confirmation-details');
const accept = document.getElementById('confirmation-accept');
let pending = false;

// The accept button is styled as dangerous unless the caller passes {danger:false}.
export async function confirmAction(action, explanation, {danger = true, details: extra = ''} = {}) {
  if (pending) return false;
  const owner = document.activeElement?.closest('dialog');
  const cancel = () => { if (dialog.open) dialog.close('cancel'); };
  pending = true;
  try {
    heading.textContent = action + '?';
    message.textContent = explanation;
    // The details text is written as text into a scrollable block; it is never markup.
    if (details) {
      details.textContent = extra;
      details.hidden = !extra;
    }
    accept.textContent = action;
    accept.classList.toggle('danger', danger);
    accept.dataset.helpTitle = action;
    accept.dataset.helpDetail = explanation;
    dialog.returnValue = '';
    const closed = new Promise(resolve => dialog.addEventListener('close',resolve,{once:true}));
    owner?.addEventListener('close',cancel);
    window.addEventListener('popstate',cancel);
    dialog.showModal();
    await closed;
    return dialog.returnValue === 'confirm';
  } finally {
    pending = false;
    owner?.removeEventListener('close',cancel);
    window.removeEventListener('popstate',cancel);
    if (details) { details.textContent = ''; details.hidden = true; }
  }
}

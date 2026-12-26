// A refresh requested during a read may follow a write. Run one fresh read
// after the outstanding one, and let both callers await that result.
export function createPoller(read, {
  visible = true, firstRetry = 10000, enabled = () => true, onError = () => {}, onRecovery = () => {},
} = {}) {
  let timer, pending, queued = false, stopped = false;
  let retryDelay = 0, outage = null;

  async function drain() {
    do {
      queued = false;
      let failed;
      try {
        // A view can display its own error and signal a retry without a global notice.
        const success = await read();
        if (stopped) return;
        failed = success === false;
        if (outage !== null) onRecovery(outage);
        outage = null;
      } catch (error) {
        if (stopped) return;
        failed = true;
        if (outage !== error.message) onError(error.message);
        outage = error.message;
      }
      retryDelay = failed ? Math.min(retryDelay * 2 || firstRetry, 60000) : 0;
    } while (queued && visible && !stopped);
    if (visible && !stopped && enabled()) timer = setTimeout(refresh, retryDelay || 5000);
  }

  function refresh() {
    clearTimeout(timer);
    if (stopped || !visible) return;
    if (pending) queued = true;
    else pending = drain().finally(() => { pending = null; });
    return pending;
  }

  function setVisible(value) {
    if (visible === value || stopped) return;
    visible = value;
    clearTimeout(timer);
    if (visible && enabled()) return refresh();
  }

  function stop() {
    stopped = true;
    clearTimeout(timer);
  }
  return {refresh, setVisible, stop};
}

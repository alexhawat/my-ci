import {requestErrorMessage} from './request-error.mjs';

export function createDashboardApi({fetcher = fetch, csrfToken, onExpire} = {}) {
  let stopped = false;
  function checkSession() {
    if (stopped) throw Object.assign(new Error('Session ended. Sign in again.'), {status:401});
  }

  async function api(path, options = {}) {
    checkSession();
    const headers = {'Content-Type':'application/json', ...options.headers};
    const method = (options.method || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') {
      const token = csrfToken();
      if (token) headers['X-CSRF-Token'] = token;
    }
    const response = await fetcher('/api' + path, {credentials:'same-origin', ...options, headers});
    checkSession();
    if (response.status === 401) {
      stopped = true;
      onExpire();
      checkSession();
    }
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      checkSession();
      throw Object.assign(new Error(requestErrorMessage(body, response.status)), {
        status:response.status, detail:body?.detail, code:body?.code, body,
      });
    }
    const result = response.headers.get('content-type')?.includes('json')
      ? await response.json() : await response.text();
    checkSession();
    return result;
  }

  return {api, stop() { stopped = true; }, get stopped() { return stopped; }};
}

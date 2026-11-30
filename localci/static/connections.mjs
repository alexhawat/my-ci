export function agentConnections({get,api,escape,formatDate}) {
  let active=false, session=0, infoRequest=0, listRequest=0, issuing=false;
  const live=key=>active && session===key;
  const list=get('agent-token-list'), form=get('agent-token-form');
  const submit=form.querySelector('[type=submit]');

  function clearToken() {
    get('agent-token-value').textContent='';
    get('agent-token-once').hidden=true;
    get('agent-copy-status').textContent='';
  }
  function clear() {
    active=false;session++;issuing=false;submit.disabled=false;
    clearToken();
    list.replaceChildren();
    for(const id of ['agent-access-status','agent-mcp-cursor','agent-mcp-claude','agent-token-result','agent-list-status']) get(id).textContent='';
    form.reset();
  }
  async function loadInfo() {
    const key=session, request=++infoRequest;
    get('agent-access-status').textContent='Reading agent connection…';
    try {
      const info=await api('/agent-access');
      if(!live(key)||request!==infoRequest)return;
      get('agent-access-status').innerHTML=`<strong>HTTP API</strong> <code>${escape(info.http_base)}</code><br><strong>MCP URL</strong> <code>${escape(info.mcp_url)}</code><br>${escape(info.tailscale?.summary||'Tailnet status unavailable')}`;
      get('agent-mcp-cursor').textContent=JSON.stringify(info.mcp_config_cursor,null,2);
      get('agent-mcp-claude').textContent=JSON.stringify(info.mcp_config_claude,null,2);
    } catch(error) {
      if(live(key)&&request===infoRequest)get('agent-access-status').textContent='Connection information unavailable. '+error.message;
    }
  }
  async function loadList() {
    const key=session, request=++listRequest;
    try {
      const tokens=await api('/agent-tokens');
      if(!live(key)||request!==listRequest)return;
      const focused=list.contains(document.activeElement)?document.activeElement.dataset.revoke:null;
      const rows=tokens.map(t=>{
        const state=t.revoked?'Revoked':t.expired?'Expired':'Active';
        return `<tr><th scope="row">${escape(t.name)}</th><td>${escape(t.scopes.join(', '))}</td><td>${formatDate(t.created)}</td>
          <td>${t.expires_at?formatDate(t.expires_at):'No expiry'}</td><td>${t.last_used_at?formatDate(t.last_used_at):'Never'}</td>
          <td>${state}</td><td>${!t.revoked?`<button type="button" class="button danger" data-revoke="${escape(t.id)}" aria-label="Revoke token ${escape(t.name)}">Revoke</button>`:''}</td></tr>`;
      });
      list.innerHTML=tokens.length?`<div class="table-wrap"><table><thead><tr>${['Token','Scopes','Created','Expires','Last used','State','Action'].map(s=>`<th scope="col">${s}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`:'<p class="muted">No agent tokens yet.</p>';
      get('agent-list-status').textContent='';
      if(focused)(list.querySelector(`[data-revoke="${CSS.escape(focused)}"]`)||get('refresh-agent')).focus();
    } catch(error) {
      if(live(key)&&request===listRequest)get('agent-list-status').textContent='Token list unavailable. '+error.message;
    }
  }
  function refresh() {
    if(active) {loadInfo();loadList();}
  }
  list.addEventListener('click',async event=>{
    const button=event.target.closest('[data-revoke]');
    if(!button||button.disabled)return;
    const name=button.closest('tr').querySelector('th').textContent;
    if(!confirm(`Revoke ${name}? Agents using this token will immediately lose access.`))return;
    const key=session;
    button.disabled=true;
    try {
      await api('/agent-tokens/'+encodeURIComponent(button.dataset.revoke),{method:'DELETE'});
      if(!live(key))return;
      get('agent-token-result').textContent=`Revoked ${name}.`;
      await loadList();
      if(live(key))get('refresh-agent').focus();
    } catch(error) {
      if(live(key)){button.disabled=false;get('agent-token-result').textContent=error.message;button.focus();}
    }
  });
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    if(!active||issuing)return;
    const key=session;clearToken();issuing=true;submit.disabled=true;
    const scopes=[...form.querySelectorAll('[name=agent-scope]:checked')].map(el=>el.value);
    const expires=get('agent-token-expiry').value;
    try {
      const result=await api('/agent-tokens',{method:'POST',body:JSON.stringify({name:get('agent-token-name').value,scopes,expires_days:expires===''?null:Number(expires)})});
      if(!live(key))return;
      get('agent-token-value').textContent=result.token;
      get('agent-token-once').hidden=false;
      get('agent-token-result').textContent='Token created. Copy it before leaving this view.';
      get('agent-token-name').value='';get('agent-token-expiry').value='';
      get('copy-agent-token').focus();
      await loadList();
    } catch(error) {
      if(live(key))get('agent-token-result').textContent=error.message;
    } finally {
      if(live(key)){issuing=false;submit.disabled=false;}
    }
  });
  get('copy-agent-token').addEventListener('click',async()=>{
    const key=session, value=get('agent-token-value').textContent;
    if(!live(key)||!value)return;
    let message='Token copied.';
    try {await navigator.clipboard.writeText(value);}
    catch {message='Copy unavailable. Select the token text and copy it manually.';}
    if(live(key)&&get('agent-token-value').textContent===value)get('agent-copy-status').textContent=message;
  });
  get('dismiss-agent-token').addEventListener('click',()=>{clearToken();get('agent-token-name').focus();});
  get('refresh-agent').addEventListener('click',refresh);
  window.addEventListener('pagehide',clear);
  window.addEventListener('pageshow',event=>{if(event.persisted&&!get('preferences').hidden&&!get('agent-access-panel').hidden)setActive(true);});
  function setActive(enabled) {
    if(enabled===active)return;
    if(!enabled){clear();return;}
    active=true;session++;refresh();
  }
  return {setActive};
}

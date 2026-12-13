/* Agent Teams: sign-in (first owner, sign in, optional sign-up) and the Settings screen (account, people, API keys,
   connected MCP servers, tool packs, this app's MCP server, research and WhatsApp status). Uses the page's helpers
   (api, esc, $, el). */
(() => {
  const html = (s) => { const d = document.createElement('div'); d.innerHTML = s.trim(); return d.firstElementChild; };
  const when = (t) => t ? new Date(t * 1000).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '–';
  const post = (path, body, method = 'POST') => api(path, { method, body: JSON.stringify(body || {}) });

  /* ---------------------------------------------------------------- sign-in */
  function gate(state) {
    return new Promise((done) => {
      const mode = state.needs_owner ? 'setup' : 'login';
      const back = html(`<div class="auth-back"><form class="auth-card" autocomplete="on">
        <div class="auth-brand"><span class="mark" aria-hidden="true"></span><b>${esc(state.app)}</b></div>
        <h2>${mode === 'setup' ? 'Create the owner account' : 'Sign in'}</h2>
        <p class="muted">${mode === 'setup' ? 'You are the first person here: this account owns the app. It adds people, connects tools and manages keys.' : 'Teams of agents that work toward your goals, with you approving what matters.'}</p>
        ${mode === 'setup' ? '<label class="fld"><span>Your name</span><input class="t-in" name="name" autocomplete="name"></label>' : ''}
        <label class="fld"><span>Email</span><input class="t-in" name="email" type="email" required autocomplete="username"></label>
        <label class="fld"><span>Password</span><input class="t-in" name="password" type="password" required minlength="10" autocomplete="${mode === 'setup' ? 'new-password' : 'current-password'}"></label>
        ${mode === 'setup' ? '<small class="muted">At least 10 characters.</small>' : ''}
        <div class="err" role="alert" hidden></div>
        <button class="btn primary" type="submit">${mode === 'setup' ? 'Create account' : 'Sign in'}</button>
        ${mode === 'login' && state.signup_open ? '<button type="button" class="linkish" data-signup>New here? Create an account</button>' : ''}
      </form></div>`);
      document.body.append(back);
      const f = back.querySelector('form'), err = back.querySelector('.err');
      let signup = false;
      back.querySelector('[data-signup]')?.addEventListener('click', (e) => {
        signup = true; e.target.remove(); f.querySelector('h2').textContent = 'Create an account';
        f.querySelector('[type=submit]').textContent = 'Create account';
        f.querySelector('label').insertAdjacentHTML('beforebegin', '<label class="fld"><span>Your name</span><input class="t-in" name="name" autocomplete="name"></label>');
      });
      f.querySelector('input').focus();
      f.onsubmit = async (e) => {
        e.preventDefault(); err.hidden = true;
        const body = { email: f.email.value.trim(), password: f.password.value, name: f.name?.value.trim() || '' };
        try {
          await post(mode === 'setup' ? '/auth/setup' : signup ? '/auth/signup' : '/auth/login', body);
          back.remove(); done();
        } catch (x) { err.textContent = x.message; err.hidden = false; }
      };
    });
  }

  let expiredShown = false;
  window.Auth = {
    async ready() {
      for (;;) {
        const state = await api('/auth/state');
        if (state.signed_in) return api('/me');
        await gate(state);
      }
    },
    expired() {
      if (expiredShown) return; expiredShown = true;
      api('/auth/state').then(s => { if (!s.signed_in) gate(s).then(() => location.reload()); else expiredShown = false; }).catch(() => { expiredShown = false; });
    },
    decorate(me) {
      document.title = me.app;
      const bar = document.querySelector('.side .me');
      const gear = html(`<button class="icon-btn" id="settingsBtn" title="Settings" aria-label="Settings"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg></button>`);
      bar.querySelector('#themeBtn').before(gear);
      gear.onclick = () => Settings.open(me);
    },
  };

  /* ---------------------------------------------------------------- settings */
  const TABS = [['account', 'Account'], ['keys', 'API keys'], ['mcp', 'Use from other apps'], ['servers', 'Connected tools'], ['packs', 'Tool packs'], ['people', 'People'], ['about', 'Status']];
  const S = { tab: 'account', me: null, data: null };
  window.Settings = {
    async open(me, tab) {
      S.me = me; S.tab = tab || S.tab;
      document.getElementById('setBack')?.remove();
      const back = html(`<div class="t-modal-back" id="setBack"><div class="t-modal set-modal" role="dialog" aria-modal="true" aria-label="Settings">
        <div class="mh"><b>Settings</b><button class="icon-btn" data-close title="Close" aria-label="Close"><svg><use href="#i-x"/></svg></button></div>
        <div class="set-body"><nav class="set-nav" role="tablist"></nav><div class="set-main" id="setMain"><div class="muted">Loading…</div></div></div></div></div>`);
      document.body.append(back);
      back.addEventListener('click', (e) => { if (e.target === back || e.target.closest('[data-close]')) back.remove(); });
      back.addEventListener('keydown', (e) => { if (e.key === 'Escape') back.remove(); });
      this.nav(); await this.load(); this.paint();
    },
    nav() {
      const nav = document.querySelector('.set-nav');
      nav.innerHTML = TABS.filter(([k]) => S.me.is_owner || !['people', 'packs'].includes(k))
        .map(([k, l]) => `<button type="button" role="tab" data-tab="${k}" aria-selected="${S.tab === k}">${l}</button>`).join('');
      nav.onclick = (e) => { const b = e.target.closest('[data-tab]'); if (!b) return; S.tab = b.dataset.tab; this.nav(); this.paint(); };
    },
    async load() {
      S.data = await api('/settings');
      S.keys = await api('/keys').catch(() => []);
      S.people = S.me.is_owner ? await api('/users').catch(() => []) : [];
    },
    paint() {
      const box = $('setMain'), d = S.data;
      const f = {
        account: () => `<h3>Your account</h3>
          <div class="line"><span class="k">Name</span><span class="v">${esc(S.me.name || '–')}</span></div>
          <div class="line"><span class="k">Email</span><span class="v">${esc(S.me.email)}</span></div>
          <div class="line"><span class="k">Role</span><span class="v">${S.me.is_owner ? 'Owner' : 'Member'}</span></div>
          <form class="form" data-form="password"><b>Change password</b>
            <label class="fld"><span>Current password</span><input class="t-in" type="password" name="current" autocomplete="current-password" required></label>
            <label class="fld"><span>New password</span><input class="t-in" type="password" name="password" autocomplete="new-password" minlength="10" required></label>
            <div class="acts"><button class="btn primary" type="submit">Change password</button></div></form>
          <div class="acts" style="margin-top:12px"><button class="btn" type="button" data-logout>Sign out</button></div>`,
        keys: () => `<h3>API keys</h3><p class="muted">A key lets another app or script act as you: read your workspaces and records over the REST API or this app's MCP server, and message a Leader. Treat it like a password.</p>
          ${S.newKey ? `<div class="set-key"><b>Your new key</b><code>${esc(S.newKey)}</code><button class="sm" type="button" data-copykey>Copy</button><small class="muted">It is not shown again.</small></div>` : ''}
          <div class="panel">${S.keys.map(k => `<div class="line"><span class="k"><b>${esc(k.label)}</b> <code>${esc(k.prefix)}…</code><br><small class="muted">Made ${when(k.created)} · last used ${when(k.last_used)}</small></span><button class="sm" type="button" data-revoke="${k.id}">Revoke</button></div>`).join('') || '<div class="muted">No keys yet.</div>'}</div>
          <form class="form" data-form="key"><label class="fld"><span>What is it for?</span><input class="t-in" name="label" required maxlength="80" placeholder="e.g. Compliance dashboard"></label><div class="acts"><button class="btn primary" type="submit">Make a key</button></div></form>`,
        mcp: () => `<h3>Use from other apps</h3><p class="muted">Other apps read what the teams produce through this app's MCP server (for AI clients and agents) or its REST API. Both use an API key.</p>
          <div class="panel"><b>MCP server</b><pre class="set-pre">${esc(JSON.stringify({ mcpServers: { 'agent-teams': { type: 'http', url: location.origin + '/mcp', headers: { Authorization: 'Bearer <your API key>' } } } }, null, 2))}</pre>
          <small class="muted">Tools: list_workspaces, get_workspace, list_record_sets, query_records, record_history, list_artifacts, read_artifact, list_actions, message_leader.</small></div>
          <div class="panel"><b>REST</b><pre class="set-pre">GET ${esc(location.origin)}/api/teams/workspaces
GET ${esc(location.origin)}/api/workspaces/{id}/records
GET ${esc(location.origin)}/api/workspaces/{id}/records/{set}/rows?search=&amp;limit=50
GET ${esc(location.origin)}/api/workspaces/{id}/records/{set}/export.csv
Authorization: Bearer &lt;your API key&gt;</pre></div>`,
        servers: () => `<h3>Connected tools (MCP servers)</h3><p class="muted">Tools from other systems. Turn them on per workspace (Overview → Connected tools). Read-only tools run freely for members with Read; the others follow each workspace's Outside actions rules (ask, allow or block).${d.secrets_sealed ? '' : ' <b>SECRET_KEY is not set: headers cannot be stored.</b>'}</p>
          ${d.servers.map(sv => serverHtml(sv)).join('') || '<div class="muted">None yet.</div>'}
          ${S.me.is_owner ? serverForm() : '<div class="muted">The owner adds servers.</div>'}`,
        packs: () => `<h3>Tool packs</h3><p class="muted">Python tools the administrator put in the tool_packs folder. Each stays off until you turn it on.</p>
          ${d.packs.map(p => `<div class="panel"><div class="line"><span class="k"><b>${esc(p.name)}</b><br><small class="muted">${p.error ? 'Failed to load: ' + esc(p.error) : esc(p.tools.join(', ') || 'no tools')}</small></span>${p.error ? '' : `<label class="sw"><input type="checkbox" data-pack="${esc(p.name)}"${p.enabled ? ' checked' : ''}> on</label>`}</div></div>`).join('') || '<div class="muted">No tool packs in the folder.</div>'}`,
        people: () => `<h3>People</h3><p class="muted">Everyone here has their own workspaces. Only the owner adds people.</p>
          <div class="panel">${S.people.map(u => `<div class="line"><span class="k"><b>${esc(u.name || u.email)}</b> ${u.role === 'owner' ? '<span class="chip">owner</span>' : ''}${u.disabled_at ? '<span class="chip">off</span>' : ''}<br><small class="muted">${esc(u.email)} · since ${when(u.created)}</small></span>${u.role === 'owner' ? '' : `<button class="sm" type="button" data-resetpw="${u.id}">Reset password</button><button class="sm" type="button" data-toggleuser="${u.id}" data-off="${u.disabled_at ? 0 : 1}">${u.disabled_at ? 'Turn on' : 'Turn off'}</button>`}</div>`).join('')}</div>
          <form class="form" data-form="user"><b>Add a person</b><label class="fld"><span>Name</span><input class="t-in" name="name"></label><label class="fld"><span>Email</span><input class="t-in" name="email" type="email" required></label><label class="fld"><span>First password</span><input class="t-in" name="password" type="password" minlength="10" required autocomplete="new-password"></label><div class="acts"><button class="btn primary" type="submit">Add</button></div></form>`,
        about: () => `<h3>Status</h3>
          <div class="line"><span class="k">Models</span><span class="v">${esc(d.models.map(m => m.label).join(', ') || 'none configured')}</span></div>
          <div class="line"><span class="k">Web search</span><span class="v">${esc(d.research.search)}</span></div>
          <div class="line"><span class="k">Browser</span><span class="v">${d.research.browser ? 'on' : 'off'}</span></div>
          <div class="line"><span class="k">WhatsApp remote control</span><span class="v">${d.remote.configured ? 'set up' : 'not set up'}${d.remote.configured && !d.remote.public_url ? ' (no PUBLIC_URL)' : ''}</span></div>
          <div class="line"><span class="k">Stored secrets</span><span class="v">${d.secrets_sealed ? 'encrypted' : 'SECRET_KEY not set'}</span></div>
          <h3 style="margin-top:14px">Tools · ${d.tools.length}</h3>
          <div class="panel set-tools">${d.tools.map(t => `<div class="line"><span class="k"><b>${esc(t.label)}</b> <code>${esc(t.name)}</code><br><small class="muted">${esc(t.description)}</small></span><span class="chip">${esc(t.group)}${t.risk === 'high' ? ' · high' : ''}</span></div>`).join('')}</div>`,
      }[S.tab];
      box.innerHTML = f();
      bind(box);
    },
  };

  function serverHtml(sv) {
    return `<div class="panel set-server" data-sid="${sv.id}"><div class="line"><span class="k"><b>${esc(sv.name)}</b> <span class="chip">${esc(sv.transport)}</span>${sv.enabled ? '' : '<span class="chip">off</span>'}<br><small class="muted">${esc(sv.url || sv.command)} · ${(sv.tools || []).length} tools${sv.tools_at ? ' · read ' + when(sv.tools_at) : ''}</small>${sv.error ? `<br><small style="color:var(--bad)">${esc(sv.error)}</small>` : ''}</span>
      ${S.me.is_owner ? `<button class="sm" type="button" data-refresh="${sv.id}">Refresh</button><button class="sm" type="button" data-delserver="${sv.id}">Remove</button>` : ''}</div>
      ${(sv.tools || []).length && S.me.is_owner ? `<details><summary class="muted">Tools and how each is treated</summary>${sv.tools.map(t => {
        const mode = (sv.disabled_tools || []).includes(t.name) ? 'off' : (sv.read_tools || []).includes(t.name) || t.read_only ? 'read' : (sv.high_tools || []).includes(t.name) || t.destructive ? 'high' : 'act';
        return `<div class="line"><span class="k"><code>${esc(t.name)}</code><br><small class="muted">${esc((t.description || '').slice(0, 160))}</small></span><select class="t-in" style="width:auto" data-toolmode="${esc(t.name)}">${[['read', 'Read: runs freely'], ['act', 'Act: follows the rules'], ['high', 'Act, high risk'], ['off', 'Off']].map(([v, l]) => `<option value="${v}"${v === mode ? ' selected' : ''}>${l}</option>`).join('')}</select></div>`;
      }).join('')}<div class="acts"><button class="btn primary sm" type="button" data-savemodes="${sv.id}">Save</button></div></details>` : ''}</div>`;
  }
  function serverForm() {
    return `<form class="form" data-form="server"><b>Add an MCP server</b>
      <label class="fld"><span>Name</span><input class="t-in" name="name" required maxlength="60" placeholder="e.g. Shop"></label>
      <label class="fld"><span>Transport</span><select class="t-in" name="transport"><option value="http">Streamable HTTP</option><option value="sse">SSE</option>${S.data.stdio ? '<option value="stdio">Local command</option>' : ''}</select></label>
      <label class="fld"><span>Address</span><input class="t-in" name="url" placeholder="https://example.com/mcp"></label>
      ${S.data.stdio ? '<label class="fld"><span>Command (local only)</span><input class="t-in" name="command" placeholder="npx"></label><label class="fld"><span>Arguments, one per line</span><textarea class="t-in" name="args" rows="2"></textarea></label>' : ''}
      <label class="fld"><span>Headers, one per line (Name: value)</span><textarea class="t-in" name="headers" rows="2" placeholder="Authorization: Bearer …" autocomplete="off"></textarea><small class="muted">Stored encrypted and never shown again.</small></label>
      <div class="acts"><button class="btn primary" type="submit">Add and read its tools</button></div></form>`;
  }

  function bind(box) {
    box.querySelectorAll('form[data-form]').forEach(f => f.onsubmit = async (e) => {
      e.preventDefault();
      const kind = f.dataset.form, btn = f.querySelector('[type=submit]'); btn.disabled = true;
      try {
        if (kind === 'password') { await post('/me/password', { current: f.current.value, password: f.password.value }); alert('Password changed.'); f.reset(); }
        if (kind === 'key') { const k = await post('/keys', { label: f.label.value.trim() }); S.newKey = k.key; S.keys = await api('/keys'); }
        if (kind === 'user') { await post('/users', { name: f.name.value.trim(), email: f.email.value.trim(), password: f.password.value }); S.people = await api('/users'); }
        if (kind === 'server') {
          const headers = {};
          for (const line of (f.headers.value || '').split('\n')) { const i = line.indexOf(':'); if (i > 0) headers[line.slice(0, i).trim()] = line.slice(i + 1).trim(); }
          await post('/settings/servers', { name: f.name.value.trim(), transport: f.transport.value, url: f.url.value.trim(), command: f.command?.value.trim() || '', args: (f.args?.value || '').split('\n').map(x => x.trim()).filter(Boolean), headers });
          S.data = await api('/settings');
        }
        Settings.paint();
      } catch (x) { alert(x.message); btn.disabled = false; }
    });
    box.onclick = async (e) => {
      const t = e.target;
      try {
        if (t.closest('[data-logout]')) { await post('/auth/logout'); location.reload(); return; }
        if (t.closest('[data-copykey]')) { navigator.clipboard.writeText(S.newKey); t.textContent = 'Copied'; return; }
        const rv = t.closest('[data-revoke]'); if (rv) { if (!confirm('Revoke this key? Apps using it stop working at once.')) return; await api('/keys/' + rv.dataset.revoke, { method: 'DELETE' }); S.newKey = null; S.keys = await api('/keys'); Settings.paint(); return; }
        const rf = t.closest('[data-refresh]'); if (rf) { rf.disabled = true; await post(`/settings/servers/${rf.dataset.refresh}/refresh`); S.data = await api('/settings'); Settings.paint(); return; }
        const ds = t.closest('[data-delserver]'); if (ds) { if (!confirm('Remove this server? Workspaces lose its tools.')) return; await api('/settings/servers/' + ds.dataset.delserver, { method: 'DELETE' }); S.data = await api('/settings'); Settings.paint(); return; }
        const sm = t.closest('[data-savemodes]'); if (sm) {
          const panel = sm.closest('[data-sid]'), read = [], high = [], off = [];
          panel.querySelectorAll('[data-toolmode]').forEach(s => { const n = s.dataset.toolmode; if (s.value === 'read') read.push(n); if (s.value === 'high') high.push(n); if (s.value === 'off') off.push(n); });
          const sv = S.data.servers.find(x => String(x.id) === panel.dataset.sid);
          await post('/settings/servers/' + sv.id, { name: sv.name, transport: sv.transport, url: sv.url, command: sv.command, args: sv.args, enabled: sv.enabled, read_tools: read, high_tools: high, disabled_tools: off }, 'PATCH');
          S.data = await api('/settings'); Settings.paint(); return;
        }
        const rp = t.closest('[data-resetpw]'); if (rp) { const pw = prompt('New password for this person (at least 10 characters). They are signed out everywhere.'); if (!pw) return; await post('/users/' + rp.dataset.resetpw, { password: pw }, 'PATCH'); alert('Password reset.'); return; }
        const tu = t.closest('[data-toggleuser]'); if (tu) { await post('/users/' + tu.dataset.toggleuser, { disabled: tu.dataset.off === '1' }, 'PATCH'); S.people = await api('/users'); Settings.paint(); return; }
      } catch (x) { alert(x.message); }
    };
    box.onchange = async (e) => {
      const p = e.target.closest('[data-pack]');
      if (p) { try { await post('/settings/packs/' + encodeURIComponent(p.dataset.pack), { enabled: p.checked }, 'PUT'); } catch (x) { alert(x.message); p.checked = !p.checked; } }
    };
  }
})();

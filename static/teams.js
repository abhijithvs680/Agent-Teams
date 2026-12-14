/* Agent Teams: the workspace screens. Uses the conversation page's helpers (api, esc, icon, md, ago, fmtK,
   openThread) and components. One request per screen; live changes arrive on one event stream, so nothing polls. */
(() => {
  const T = {
    on: false, list: [], ws: null, id: null, tab: 'conversation', meta: null, es: null, agent: null,
    sel: { member: null, task: null, artifact: null, run: null }, adding: false, newTask: false,
    msgNodes: new Map(), live: {}, stream: {}, changes: null, activity: null, actFilter: { member: '', type: '' },
    toasts: [], toastOn: false, viewSeq: 0,
    older: [], hasOlder: false, olderKnown: false, loadingOlder: false, unseen: 0, stepOpen: new Set(),
    chgMore: false, arts: new Map(), chgFilter: { kind: 'edits', member: '' }, grpOpen: new Set(), actMore: false, runCache: new Map(),
    remote: null, remoteCode: null, recs: null, recSet: null, recSearch: '', recPage: null,
  };
  const app = $('app');
  const LABEL_TAB = { conversation: 'Conversation', review: 'Review', overview: 'Overview', team: 'Team', tasks: 'Tasks', records: 'Records', artifacts: 'Artifacts', actions: 'Actions', activity: 'Activity' };
  const COLS = [['To do', ['backlog', 'ready']], ['In progress', ['in_progress', 'waiting', 'review']], ['Blocked', ['blocked']], ['Done', ['done']]];
  const STATUS_WORD = { backlog: 'backlog', ready: 'ready', in_progress: 'in progress', waiting: 'waiting on subtasks', review: 'review', blocked: 'blocked', done: 'done', cancelled: 'cancelled' };
  // A button that starts a change shows a spinner until the server answers: every request goes to the database a few
  // times, so a click can take a second or two. The button pressed last (or a form's submit button) is the one.
  let pressed = null;
  document.addEventListener('click', (e) => { const b = e.target.closest?.('button'); if (b) pressed = { b, at: Date.now() }; }, true);
  document.addEventListener('submit', (e) => { const b = e.submitter || e.target.querySelector('[type=submit]'); if (b) pressed = { b, at: Date.now() }; }, true);
  const tapi = async (path, opts) => {
    const write = opts && opts.method && opts.method !== 'GET';
    const b = write && pressed && Date.now() - pressed.at < 15000 && pressed.b.isConnected ? pressed.b : null;
    if (b) { b.classList.add('is-busy'); b.setAttribute('aria-busy', 'true'); }
    try { return await api('/teams' + path, opts); }
    finally { if (b) { b.classList.remove('is-busy'); b.removeAttribute('aria-busy'); } }
  };
  const post = (path, body) => tapi(path, { method: 'POST', body: JSON.stringify(body || {}) });
  const patch = (path, body) => tapi(path, { method: 'PATCH', body: JSON.stringify(body || {}) });
  const initial = (name) => esc((name || '?').trim()[0] || '?');
  const profileLabel = (id) => (T.meta?.profiles.find(p => p.id === id) || {}).label || id;
  const memberById = (id) => T.ws?.members.find(m => m.id === id);
  const taskById = (id) => T.ws?.tasks.find(t => t.id === id);
  const debounce = (fn, ms) => { let h; return (...a) => { clearTimeout(h); h = setTimeout(() => fn(...a), ms); }; };

  /* ---------------------------------------------------------------- layout */
  const brand = document.querySelector('.side .brand');
  const xp = el(`<button type="button" role="tab" data-xp="builder">Builder</button><button type="button" role="tab" data-xp="teams">Teams</button>`, 'xp');
  xp.setAttribute('role', 'tablist'); xp.setAttribute('aria-label', 'Experience');
  const side = el(`<div class="nav"><button class="nav-item" id="tNew"><svg><use href="#i-plus"/></svg>New workspace</button><button class="nav-item" id="tRemote" title="Control your workspaces from WhatsApp"><svg class="t-phone" viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="2.5" width="10" height="19" rx="2.2" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M10.5 18.5h3" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>Remote control<span class="t-rstate" id="tRemoteState"></span></button></div>
    <div class="hint">Describe the goal; the Leader names it.</div>
    <label class="search"><svg><use href="#i-search"/></svg><input id="tQ" placeholder="Search workspaces" aria-label="Search workspaces"></label>
    <div class="sec">Workspaces</div><div id="tCards"></div>`);
  side.id = 'tSide'; side.hidden = true;
  document.querySelector('.side .me').before(side);
  const main = document.createElement('section'); main.className = 'tmain'; main.id = 'tMain'; main.hidden = true;
  main.innerHTML = `<div class="top"><button class="icon-btn" id="tSideBtn" title="Toggle sidebar"><svg><use href="#i-side"/></svg></button>
    <h1 id="tTitle" title="Click to rename">Teams</h1><span class="meta" id="tMeta"></span>
    <button class="icon-btn" id="tInspBtn" title="Toggle details"><svg><use href="#i-insp"/></svg></button></div>
    <div class="ttabs" role="tablist" aria-label="Workspace" id="tTabs"></div>
    <div class="scroll" id="tScroll"><div class="col" id="tCol"></div></div>
    <div class="composer-wrap" id="tComposer" hidden><button type="button" class="scroll-bottom" id="tBottom" title="Go to the latest messages" hidden><svg aria-hidden="true"><use href="#i-up"/></svg><span>Latest messages</span></button><form class="composer" id="tForm"><div id="tFiles" class="file-list" aria-live="polite"></div><div id="tFileErr" role="alert" class="file-error" hidden></div><textarea id="tInput" rows="1" placeholder="Message the Leader…"></textarea>
      <div class="bar"><button type="button" class="mode-btn" id="tAttach" title="Attach files · or paste or drop them here · up to 5 files, 50 MB each">＋ Attach</button><div class="hint" id="tHint">Enter to send · approvals wait for you</div><button class="send" id="tSend" type="submit" title="Send"><svg><use href="#i-up"/></svg></button></div></form></div>`;
  const insp = document.createElement('aside'); insp.className = 'insp tinsp'; insp.id = 'tInsp'; insp.hidden = true;
  $('insp').after(main, insp);
  Outline.attach($('tScroll'), $('tCol'));  // the conversation's messages and headings, an artifact's headings
  const back = el('', 't-back'); back.id = 'tBack'; back.hidden = true;
  document.querySelector('.app > .main').prepend(back);
  $('tSideBtn').onclick = () => $('sideBtn').click();
  $('tInspBtn').onclick = () => $('inspBtn').click();

  xp.onclick = (e) => { const b = e.target.closest('[data-xp]'); if (b) setExperience(b.dataset.xp); };
  function paintXp() { xp.querySelectorAll('[data-xp]').forEach(b => b.setAttribute('aria-selected', String((b.dataset.xp === 'teams') === T.on))); }

  async function setExperience(which, { open } = {}) {
    const teams = which === 'teams';
    try { localStorage.setItem('zab-xp', which); } catch (e) {}
    if (teams === T.on && !open) return;
    T.on = teams; paintXp();
    app.classList.toggle('teams-on', teams);
    side.hidden = !teams; main.hidden = !teams; insp.hidden = !teams;
    const url = new URL(location.href);
    if (teams) {
      detach(); setState('idle');
      url.searchParams.delete('session');
      history.replaceState(history.state, '', url);
      await ensureMeta();
      connect();
      loadRemote();
      await loadList();
      const target = open || T.id || T.list[0]?.id;
      if (target) await openWs(target); else newWorkspace();
    } else {
      leaveAgent(false);
      url.searchParams.delete('ws');
      history.replaceState(history.state, '', url);
      await loadThreads();
      if (threads.length) await openThread(threads[0].id); else newThread();
    }
  }

  async function ensureMeta() { if (!T.meta) T.meta = await tapi('/meta'); }

  /* ---------------------------------------------------------------- live events */
  /* The browser retries a dropped stream by itself, but gives up for good when the server answers with an error
     (a restart behind the proxy): then open a new one, and on every reconnect reload what may have changed
     meanwhile (a card answered from WhatsApp, a run that finished). */
  function connect() {
    if (T.es && T.es.readyState !== EventSource.CLOSED) return;
    if (T.es) T.es.close();
    const es = T.es = new EventSource(BASE + '/teams/events');
    let opened = false;
    es.onopen = () => {
      T.esWait = 0;
      if (opened || T.esLost) { T.esLost = false; loadList().catch(() => {}); if (T.id) loadView().catch(() => {}); }
      opened = true;
    };
    es.onmessage = (e) => { const ev = parse(e.data); if (ev) onEvent(ev); };
    es.onerror = () => {
      T.esLost = true;
      if (es.readyState !== EventSource.CLOSED || es !== T.es) return;
      T.esWait = Math.min((T.esWait || 2000) * 2, 30000);
      clearTimeout(T.esTimer);
      T.esTimer = setTimeout(connect, T.esWait);
    };
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden && T.on) connect(); });
  const refreshList = debounce(() => loadList().catch(() => {}), 1200);
  const refreshView = debounce(() => { if (T.id) loadView().catch(() => {}); }, 350);
  function onEvent(ev) {
    if (!T.on) return;
    if (ev.type === 'remote') { loadRemote(); return; }
    refreshList();
    if (ev.ws !== T.id) return;
    switch (ev.type) {
      case 'step': {
        T.live[ev.member_id] = { tool: ev.tool, at: Date.now(), run: ev.run_id };
        paintLive(); return;
      }
      case 'delta': {
        const s = T.stream[ev.run_id] || (T.stream[ev.run_id] = { text: '' });
        s.text += ev.text; paintStream(ev.run_id); return;
      }
      case 'delta_reset': {  // the server stopped a reply that kept repeating itself: show only what came before
        T.stream[ev.run_id] = { text: ev.text || '' }; paintStream(ev.run_id); return;
      }
      case 'message': {
        const m = ev.message; if (!m || m.task_id) return;
        const list = T.ws.messages; const i = list.findIndex(x => x.id === m.id);
        if (i >= 0) list[i] = m; else list.push(m);
        if (m.kind === 'leader' && m.ref?.run_id) { delete T.stream[m.ref.run_id]; $('tStream-' + m.ref.run_id)?.remove(); }
        if (T.tab === 'conversation' && !T.agent) { const away = !nearBottomT(); paintConversation(); if (away && m.kind !== 'step') { T.unseen++; paintBottomBtn(); } }
        if (m.kind === 'card') refreshView();
        return;
      }
      case 'needs_you': toast(ev.member, ev.approval.summary, ev.approval.id); refreshView(); return;
      case 'run':
        if (ev.run?.status && ev.run.status !== 'running' && ev.run.member_id) { delete T.live[ev.run.member_id]; }
        if (ev.run?.status !== 'running') { T.changes = null; }
        refreshView(); return;
      case 'action': T.changes = null; if (T.tab === 'actions') paintTab(); paintInsp(); return;
      case 'records': T.recPage = null; refreshView(); return;
      case 'comment': if (T.sel.task === ev.task_id) paintInsp(); return;
      case 'deleted': T.id = null; loadList().then(() => T.list[0] ? openWs(T.list[0].id) : newWorkspace()); return;
      default: refreshView();
    }
  }

  /* ---------------------------------------------------------------- sidebar */
  async function loadList() { T.list = await tapi('/workspaces'); paintList(); }
  function paintList() {
    const q = $('tQ').value.trim().toLowerCase();
    const cards = T.list.filter(w => !q || w.title.toLowerCase().includes(q));
    $('tCards').innerHTML = cards.map(w => {
      const pct = w.tasks ? Math.round(100 * w.done / w.tasks) : 0;
      const dot = w.waiting ? 'wait' : w.running ? 'run' : w.tasks && w.done === w.tasks ? 'ok' : '';
      const status = w.paused ? 'Stopped' : w.running ? `${esc(w.working || '')} working` : w.waiting ? 'Waiting for you' : w.tasks && w.done === w.tasks ? 'Completed' : 'Idle';
      const stage = (T.meta?.stages.find(s => s.id === w.stage) || {}).label || w.stage;
      return `<button type="button" class="ws-card${w.id === T.id ? ' on' : ''}" data-id="${w.id}">
        <span class="r"><b>${esc(w.title)}</b>${w.waiting ? `<span class="wait-n" title="Waiting for you">${w.waiting}</span>` : ''}</span>
        <span class="sum">${esc(stage)}${w.summary ? ' · ' + esc(w.summary) : ''}</span>
        <span class="r"><span class="t-prog"><i style="width:${pct}%"></i></span><span class="when">${w.done} of ${w.tasks}</span></span>
        <span class="r"><span class="dot ${dot}"></span><span class="who">${status}</span><span class="when">${ago(w.updated)}</span></span>${remoteSwitch(w)}</button>`;
    }).join('') + `<div class="muted" style="font-size:11px;padding:2px 4px">${T.list.length ? 'Titles are written by the Leader from your goal. Rename any time.' : 'No workspaces yet.'}</div>`;
  }
  $('tCards').onclick = (e) => {
    const sw = e.target.closest('[data-remote]');
    if (sw) { e.stopPropagation(); setRemote(sw.dataset.remote, sw.getAttribute('aria-checked') !== 'true'); return; }
    const b = e.target.closest('.ws-card'); if (b && b.dataset.id !== T.id) openWs(b.dataset.id); else if (b && T.agent) leaveAgent(); };
  $('tQ').oninput = paintList;
  $('tNew').onclick = () => newWorkspace();
  $('tRemote').onclick = () => remotePopup();
  $('tCards').onkeydown = (e) => { const sw = e.target.closest?.('[data-remote]'); if (sw && (e.key === ' ' || e.key === 'Enter')) { e.preventDefault(); e.stopPropagation(); sw.click(); } };

  /* ---------------------------------------------------------------- remote control (WhatsApp) */
  // A linked phone gets each workspace's cards, the Leader's replies and other notices on WhatsApp, and its
  // replies act on the workspace (app/teams/remote.py). Each workspace has its own switch, off by default.
  async function loadRemote() {
    let next = null;
    try { next = await tapi('/remote'); } catch (e) { next = null; }
    // Polled every few seconds while a code waits: repaint only when something changed, or the page blinks.
    const same = T.remoteLoaded && JSON.stringify(next) === JSON.stringify(T.remote);
    T.remote = next; T.remoteLoaded = true;
    if (same) return;
    const st = $('tRemoteState'), L = T.remote?.linked;
    st.textContent = !T.remote?.configured ? '' : L ? (L.stopped ? 'Stopped' : 'On') : '';
    st.className = 't-rstate' + (L && !L.stopped ? ' on' : '');
    if (L && T.remoteCode) { T.remoteCode = null; }
    paintList();
    if ($('tModal')?.dataset.kind === 'remote') remotePopup(true);
    if (T.ws) paintInsp();
  }
  function remoteSwitch(w) {
    if (!T.remote?.linked) return '';
    const on = !!w.remote;
    return `<span class="r t-rrow"><span class="t-rl">WhatsApp</span><span class="t-sw" role="switch" tabindex="0" aria-checked="${on}" data-remote="${w.id}" title="${on ? 'Remote control is on: this workspace messages your WhatsApp and takes your replies' : 'Turn on Remote control for this workspace'}"><i></i></span></span>`;
  }
  async function setRemote(id, on) {
    try { await patch('/workspaces/' + id, { remote: on }); }
    catch (err) { toast('Remote control', err.message); return; }
    const w = T.list.find(x => x.id === id); if (w) w.remote = on;
    if (T.ws?.ws?.id === id) T.ws.ws.remote = on;
    paintList(); if (T.ws) paintInsp();
    if ($('tModal')?.dataset.kind === 'remote') remotePopup(true);
  }
  const fmtTime = (t) => t ? new Date(t * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
  const REMOTE_KIND = { card: 'Card', replies: 'Leader reply', blocked: 'Blocked', done: 'Done', failed: 'Problem', answer: 'Answer' };
  const REMOTE_STATUS = { sent: 'sent', delivered: 'delivered', read: 'read', failed: 'failed', undelivered: 'not delivered', queued: 'waiting', held: 'held until you write', dropped: 'not sent', sending: 'sending' };
  function remotePopup(refresh) {
    const R = T.remote;
    if (!R) { loadRemote().then(() => T.remote && remotePopup()); return; }
    const L = R.linked;
    let inner;
    if (!R.configured) {
      inner = `<div class="mb"><p class="muted" style="margin:0">Remote control is not set up on this server yet. An administrator adds the Twilio settings (see .env.example, "Teams Remote control").</p><div class="mf"><button type="button" class="btn" data-close>Close</button></div></div>`;
    } else if (!L) {
      const c = T.remoteCode && T.remoteCode.expires * 1000 > Date.now() ? T.remoteCode : null;
      inner = `<form class="mb"><p style="margin:0">Control your workspaces from WhatsApp: cards that need you, the Leader's replies, blocked tasks and finished work come to your phone, and your replies act on the workspace.</p>
        <ol class="t-steps"><li>Choose <b>Link my WhatsApp</b> to get a one-time code.</li><li>Send <b>LINK &lt;code&gt;</b> from your phone to <b>${esc(R.number)}</b>. The button opens WhatsApp with it typed.</li><li>Turn on Remote control for each workspace that should message you.</li></ol>
        ${c ? `<div class="t-code"><span class="muted">Your code, valid until ${new Date(c.expires * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span><b>${esc(c.code)}</b><a class="btn primary" href="${esc(c.link)}" target="_blank" rel="noopener">Open WhatsApp</a><small class="muted">Waiting for your message… this updates by itself.</small></div>` : ''}
        ${R.public ? '' : '<small class="muted">Links back to this page are left out of messages until PUBLIC_URL is set.</small>'}
        <div class="err" role="alert" hidden></div>
        <div class="mf"><button type="button" class="btn" data-close>Close</button><button type="submit" class="btn primary">${c ? 'New code' : 'Link my WhatsApp'}</button></div></form>`;
    } else {
      const S = L.settings, N = S.notify, Q = S.quiet;
      const chk = (name, on, label) => `<label class="t-chk"><input type="checkbox" name="${name}"${on ? ' checked' : ''}> ${label}</label>`;
      const wsRows = T.list.map(w => `<div class="t-rws"><span class="clamp1">${esc(w.title)}</span>${remoteSwitch(w)}</div>`).join('') || '<div class="muted">No workspaces yet.</div>';
      const recent = (L.recent || []).map(o => `<div class="t-rlog"><span>${esc(REMOTE_KIND[o.kind] || o.kind)}${o.title ? ' · ' + esc(o.title) : ''}</span><span class="muted" title="${esc(o.error || '')}">${esc(REMOTE_STATUS[o.status] || o.status)} · ${ago(o.sent || o.created)}</span></div>`).join('') || '<div class="muted">Nothing sent yet.</div>';
      inner = `<form class="mb">
        <div class="t-rhead"><div><b>${esc(L.phone)}</b><div class="muted">Linked ${fmtTime(L.since)} · ${L.window_open ? 'chat open: replies go out at once' : 'chat closed: one short notice is sent until you write back'}</div></div><span class="t-rstate${L.stopped ? '' : ' on'}">${L.stopped ? 'Stopped' : 'On'}</span></div>
        <div class="fld"><span>Workspaces that use WhatsApp</span><div class="t-rlist">${wsRows}</div></div>
        <label class="fld"><span>Messages without a workspace go to</span><select class="t-in" name="default_ws">${T.list.filter(w => w.remote).map(w => `<option value="${w.id}"${w.id === L.default_ws ? ' selected' : ''}>${esc(w.title)}</option>`).join('') || '<option value="">Turn on a workspace first</option>'}</select></label>
        <div class="fld"><span>Send me</span><div class="t-chks">${chk('n_cards', N.cards, 'Cards that need me')}${chk('n_replies', N.replies, "The Leader's replies")}${chk('n_blocked', N.blocked, 'Blocked tasks')}${chk('n_done', N.done, 'Finished work')}${chk('n_failed', N.failed, 'Problems')}</div></div>
        <div class="fld"><span>Approvals</span>${chk('approvals', S.approvals, 'Answer cards from WhatsApp')}<small class="muted">Every card can be answered from WhatsApp. Actions in connected tools ask for a second "confirm" after the card says what they will do. Everything else (rules, mode, pause, new workspaces) can be run from WhatsApp too: send help.</small></div>
        <div class="fld"><span>Quiet hours</span><div class="t-chks">${chk('q_on', Q.on, 'Hold messages from')}<input class="t-in t-time" type="time" name="q_start" value="${esc(Q.start)}"> to <input class="t-in t-time" type="time" name="q_end" value="${esc(Q.end)}"></div>${chk('q_cards', Q.cards, 'Cards still come during quiet hours')}</div>
        <div class="fld"><span>Recent messages · ${L.sent_30d} in 30 days</span><div class="t-rlist">${recent}</div></div>
        <small class="muted">On WhatsApp, send <b>help</b> for the commands: status, waiting, workspaces, use, pause, resume, stop, start, unlink.</small>
        <div class="err" role="alert" hidden></div>
        <div class="mf"><button type="button" class="btn" data-unlink>Unlink phone</button><button type="button" class="btn" data-stop>${L.stopped ? 'Start messages' : 'Stop messages'}</button><span style="flex:1"></span><button type="button" class="btn" data-close>Close</button><button type="submit" class="btn primary">Save</button></div></form>`;
    }
    if (refresh && $('tModal')?.dataset.kind === 'remote') {
      const f = $('tModal').querySelector('form');
      // the user is typing in a field: leave it (a focused button or link, like Open WhatsApp, is not editing)
      if (f && f.contains(document.activeElement) && /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)) return;
    }
    modal('Remote control', inner, (f) => {
      $('tModal').dataset.kind = 'remote';
      if (!f) return;
      const fail = (err) => { const n = f.querySelector('.err'); n.textContent = err.message; n.hidden = false; };
      f.querySelectorAll('[data-remote]').forEach(sw => sw.onclick = (e) => { e.preventDefault(); setRemote(sw.dataset.remote, sw.getAttribute('aria-checked') !== 'true'); });
      if (!L) {
        f.onsubmit = async (e) => { e.preventDefault(); try { T.remoteCode = await post('/remote/link'); remotePopup(true); } catch (err) { fail(err); } };
        // The link arrives on the event stream; while a code waits, also check every few seconds in case the stream dropped.
        clearInterval(T.remoteWait);
        if (T.remoteCode) T.remoteWait = setInterval(() => {
          if ($('tModal')?.dataset.kind !== 'remote' || !T.remoteCode || T.remote?.linked || T.remoteCode.expires * 1000 < Date.now()) { clearInterval(T.remoteWait); return; }
          loadRemote();
        }, 4000);
        return;
      }
      f.querySelector('[data-unlink]').onclick = async () => {
        if (!confirm('Unlink this phone? Nothing more is sent to it and Remote control turns off for every workspace. You can link again any time.')) return;
        try { await tapi('/remote', { method: 'DELETE' }); await loadRemote(); } catch (err) { fail(err); }
      };
      f.querySelector('[data-stop]').onclick = async () => { try { await patch('/remote', { settings: { stopped: !L.stopped } }); await loadRemote(); } catch (err) { fail(err); } };
      f.onsubmit = async (e) => {
        e.preventDefault();
        const v = (n) => f.elements[n].checked;
        const body = { settings: { notify: { cards: v('n_cards'), replies: v('n_replies'), blocked: v('n_blocked'), done: v('n_done'), failed: v('n_failed') }, approvals: v('approvals'),
          quiet: { on: v('q_on'), start: f.q_start.value || '22:00', end: f.q_end.value || '07:00', cards: v('q_cards'), tz: -new Date().getTimezoneOffset() } } };
        if (f.default_ws.value) body.default_ws = f.default_ws.value;
        try { await patch('/remote', body); await loadRemote(); closeModal(); } catch (err) { fail(err); }
      };
    });
  }

  /* ---------------------------------------------------------------- repeated text */
  // A reply saved before the server stopped repeating replies (app/teams/loops.py) is shown without the repetition.
  function deloop(text) {
    const n = text.length;
    for (let p = 24; p <= Math.min(600, Math.floor(n / 3)); p++) {
      const unit = text.slice(n - p);
      if (text.slice(n - 2 * p, n - p) !== unit || text.slice(n - 3 * p, n - 2 * p) !== unit) continue;
      if ((unit.match(/[A-Za-z]/g) || []).length < p / 3 || !unit.trim().includes(' ')) continue;
      let start = n - 3 * p;
      while (start > 0 && text[start - 1] === text[start - 1 + p]) start--;
      while (start < n && '.!?)'.includes(text[start])) start++;
      const head = text.slice(0, start).trimEnd();
      return head ? head + ' …' : '(The Leader\'s reply repeated itself and was cut.)';
    }
    return text;
  }

  /* ---------------------------------------------------------------- attachments */
  // Files for a message: the Attach button, a paste or a drop. Same types and limits as a member's message box;
  // they are uploaded when the message is sent, and the Leader reads them with it.
  const ACCEPT = '.pdf,.docx,.xlsx,.txt,.md,.csv,.tsv,.json,.yaml,.yml,.xml,.html,.css,.js,.jsx,.ts,.tsx,.py,.sql,.log,.png,.jpg,.jpeg,.webp';
  const ACCEPTED = new Set(ACCEPT.split(',').map(x => x.slice(1)));
  const extOf = (name) => (name.split('.').pop() || '').toLowerCase();
  function attachBox(zone, text, button, list, err) {
    const picker = document.createElement('input');
    picker.type = 'file'; picker.multiple = true; picker.hidden = true; picker.accept = ACCEPT; zone.append(picker);
    const box = { items: [], busy: false };
    const paint = () => {
      list.innerHTML = box.items.map((it, i) => `<span class="file-chip">${/^image\//.test(it.file.type) ? `<img class="mini" alt="" src="${esc(it.preview ||= URL.createObjectURL(it.file))}">` : ''}${esc(it.file.name)} <small>${(it.file.size / 1024).toFixed(0)} KB</small><button type="button" data-rm="${i}" aria-label="Remove ${esc(it.file.name)}" ${box.busy ? 'disabled' : ''}>×</button></span>`).join('');
      list.hidden = !box.items.length;
    };
    box.error = (msg) => { err.textContent = msg || ''; err.hidden = !msg; };
    box.add = (files) => {
      if (!files.length || box.busy) return;
      const bad = files.find(f => !ACCEPTED.has(extOf(f.name || '')));
      const msg = bad ? `${bad.name || 'This file'} is not a supported file type.`
        : box.items.length + files.length > 5 ? 'Attach up to five files per message.'
        : files.some(f => !f.size || f.size > 50 * 1024 * 1024) ? 'Each file must be nonempty and no larger than 50 MB.' : '';
      box.error(msg);
      if (!msg) box.items.push(...files.map(file => ({ file })));
      paint();
    };
    box.upload = async () => {
      box.busy = true; paint(); button.disabled = true;
      try {
        for (const it of box.items) {
          if (it.id) continue;
          const res = await fetch(`${BASE}/attachments?filename=${encodeURIComponent(it.file.name)}`, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/octet-stream' }, body: it.file });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(`${it.file.name}: ${data.error || data.detail || 'Upload failed.'}`);
          it.id = data.id;
        }
        return box.items.map(it => it.id);
      } finally { box.busy = false; button.disabled = false; paint(); }
    };
    box.clear = () => { box.items.forEach(it => it.preview && URL.revokeObjectURL(it.preview)); box.items = []; box.error(''); paint(); };
    button.onclick = () => picker.click();
    picker.onchange = () => { const f = Array.from(picker.files); picker.value = ''; box.add(f); };
    list.onclick = (e) => { const b = e.target.closest('[data-rm]'); if (b && !box.busy) { box.items.splice(Number(b.dataset.rm), 1); paint(); } };
    text.addEventListener('paste', (e) => { const f = Array.from(e.clipboardData?.files || []); if (f.length) { e.preventDefault(); box.add(f); } });
    zone.addEventListener('dragover', (e) => { if (e.dataTransfer?.types?.includes('Files')) { e.preventDefault(); zone.classList.add('drop'); } });
    zone.addEventListener('dragleave', () => zone.classList.remove('drop'));
    zone.addEventListener('drop', (e) => { if (!e.dataTransfer?.files?.length) return; e.preventDefault(); zone.classList.remove('drop'); box.add(Array.from(e.dataTransfer.files)); });
    paint();
    return box;
  }

  /* ---------------------------------------------------------------- workspace */
  function newWorkspace() {
    leaveAgent(false);
    T.id = null; T.ws = null; paintList();
    setUrl(null);
    $('tTitle').textContent = 'New workspace'; $('tMeta').textContent = ''; $('tTabs').innerHTML = ''; $('tComposer').hidden = true;
    $('tCol').innerHTML = `<div class="t-empty"><span class="mark big" aria-hidden="true"></span>
      <h2>What should the team work on?</h2><p>Describe the goal. The Leader names the workspace, proposes a team for you to edit, plans the work as tasks and keeps it moving. Every question and approval comes to you here.</p>
      <form class="composer t-goal" id="tGoalForm">
        <div id="tGoalFiles" class="file-list" aria-live="polite"></div><div id="tGoalErr" role="alert" class="file-error" hidden></div>
        <textarea id="tGoal" rows="4" placeholder="e.g. Review our customer-data practices against the DPDP Act: list every gap with its risk and a fix, and keep the findings as records the compliance dashboard can read. Or attach the task as a file."></textarea>
        <div class="bar"><button type="button" class="mode-btn" id="tGoalAttach" title="Attach the task as files · or paste or drop them here · up to 5 files, 50 MB each">＋ Attach</button>
          <span class="hint">Enter to start · Shift+Enter for a new line</span>
          <button class="btn primary t-start" type="submit">Start workspace</button></div></form></div>`;
    insp.innerHTML = `<div class="box"><h4><span>How Teams works</span></h4><div class="muted">One workspace has one team: a Leader you talk to, and members it proposes or you add, with any name and role. Up to ${T.meta?.max_runs || 8} members work at the same time. Each member's work is its own conversation you can open, with every step and approval.</div></div>`;
    const files = attachBox($('tGoalForm'), $('tGoal'), $('tGoalAttach'), $('tGoalFiles'), $('tGoalErr'));
    $('tGoal').oninput = () => { const g = $('tGoal'); g.style.height = 'auto'; g.style.height = Math.min(g.scrollHeight, 320) + 'px'; };
    $('tGoal').onkeydown = (e) => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('tGoalForm').requestSubmit(); } };
    $('tGoalForm').onsubmit = async (e) => {
      e.preventDefault();
      const goal = $('tGoal').value.trim(); if ((!goal && !files.items.length) || files.busy) return;
      const btn = $('tGoalForm').querySelector('.t-start'); btn.disabled = true; $('tGoal').disabled = true;
      try {
        const attachment_ids = await files.upload();
        const w = await post('/workspaces', { goal, attachment_ids });
        files.clear(); await Promise.all([openWs(w.id), loadList()]);  // side by side, not one after the other
      } catch (err) { files.error(err.message); btn.disabled = false; $('tGoal').disabled = false; }
    };
    $('tGoal').focus();
  }

  function setUrl(id) {
    const url = new URL(location.href);
    if (id) url.searchParams.set('ws', id); else url.searchParams.delete('ws');
    url.searchParams.delete('session');
    history.replaceState(history.state, '', url);
  }

  async function openWs(id) {
    leaveAgent(false);
    if (T.id !== id) { T.recSet = null; T.recPage = null; T.recSearch = ''; T.newSet = false; T.tab = 'conversation'; T.sel = { member: null, task: null, artifact: null, run: null }; T.adding = false; T.newTask = false; T.changes = null; T.activity = null; T.live = {}; T.stream = {}; T.older = []; T.olderKnown = false; T.hasOlder = false; T.stepOpen = new Set(); T.grpOpen = new Set(); T.runCache = new Map(); T.unseen = 0; }
    T.id = id; T.msgNodes = new Map(); paintList(); setUrl(id);
    $('tCol').innerHTML = '<div class="muted">Loading workspace…</div>';
    try { await loadView(); } catch (e) { $('tCol').textContent = e.message; }
  }

  async function loadView() {
    const seq = ++T.viewSeq, id = T.id;
    const ws = await tapi('/workspaces/' + id);
    if (seq !== T.viewSeq || id !== T.id) return;
    // the view holds the latest 50 messages; pages loaded earlier, and messages that slid out of the window, are kept
    const first = ws.messages.reduce((n, m) => Math.min(n, m.id), Infinity), keep = new Map();
    for (const m of [...T.older, ...(T.ws?.ws.id === id ? T.ws.messages : [])]) if (m.id < first) keep.set(m.id, m);
    T.older = [...keep.values()].sort((a, b) => a.id - b.id);
    if (!T.olderKnown) { T.hasOlder = ws.messages.length >= 50; T.olderKnown = true; }
    T.ws = ws;
    for (const m of ws.members) if (!m.live) delete T.live[m.id];
    paint();
  }

  function paint() {
    if (!T.ws || T.agent) return;
    const w = T.ws.ws, tasks = T.ws.tasks.filter(t => t.status !== 'cancelled');
    const done = tasks.filter(t => t.status === 'done').length, tokens = T.ws.members.reduce((n, m) => n + Number(m.tokens || 0), 0);
    if (document.activeElement !== $('tTitle')) $('tTitle').textContent = w.title;
    $('tMeta').textContent = `${stageLabel(w.stage)} · ${done} of ${tasks.length} tasks done · ${fmtK(tokens)} tokens${w.paused ? ' · stopped' : ''}`;
    const open = T.ws.approvals.filter(a => a.status === 'open').length;
    const counts = { review: open || '', team: T.ws.members.filter(m => !m.removed_at).length, tasks: tasks.length ? `${done}/${tasks.length}` : '', records: T.ws.records.length || '', artifacts: T.ws.artifacts.length || '' };
    const card = T.list.find(x => x.id === T.id);  // the sidebar card shows the same numbers as the header, without waiting for its own refresh
    if (card && (card.done !== done || card.tasks !== tasks.length || card.waiting !== open)) { Object.assign(card, { done, tasks: tasks.length, waiting: open }); paintList(); }
    $('tTabs').innerHTML = Object.entries(LABEL_TAB).map(([k, v]) => `<button type="button" role="tab" data-tab="${k}" aria-selected="${T.tab === k}">${v}${counts[k] ? `<span class="n">${counts[k]}</span>` : ''}</button>`).join('');
    $('tComposer').hidden = T.tab !== 'conversation';
    paintTab(); paintInsp();
  }
  const stageLabel = (s) => (T.meta?.stages.find(x => x.id === s) || {}).label || s;

  $('tTabs').onclick = (e) => { const b = e.target.closest('[data-tab]'); if (!b) return; if (b.dataset.tab === 'tasks' && T.tab === 'tasks') T.sel.task = null; if (b.dataset.tab === 'artifacts' && T.tab === 'artifacts') T.sel.artifact = null; T.tab = b.dataset.tab; T.msgNodes = new Map(); paint(); $('tScroll').scrollTop = T.tab === 'conversation' ? $('tScroll').scrollHeight : 0; paintBottomBtn(); };

  $('tTitle').onclick = () => { if (!T.ws) return; const h = $('tTitle'); h.contentEditable = 'true'; h.focus(); document.getSelection().selectAllChildren(h); };
  $('tTitle').onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); $('tTitle').blur(); } if (e.key === 'Escape') { $('tTitle').textContent = T.ws.ws.title; $('tTitle').blur(); } };
  $('tTitle').onblur = async () => {
    const h = $('tTitle'); if (h.contentEditable !== 'true') return; h.contentEditable = 'false';
    const title = h.textContent.trim().slice(0, 80);
    if (title && T.ws && title !== T.ws.ws.title) { await patch('/workspaces/' + T.id, { title }); T.ws.ws.title = title; loadList(); }
    else if (T.ws) h.textContent = T.ws.ws.title;
  };

  function paintTab() {
    const col = $('tCol');
    // Drawn whole only when it is new here (another workspace or tab, or a redraw asked for): a refresh after a
    // change elsewhere (a card for review, a member starting) adds what is new and leaves the reader where they are.
    if (T.tab === 'conversation') return paintConversation(!T.msgNodes?.size);
    T.msgNodes = new Map();
    if (T.tab === 'review') return paintReview();
    const f = { overview: overviewHtml, team: teamHtml, tasks: tasksHtml, records: recordsHtml, artifacts: artifactsHtml, actions: actionsHtml, activity: activityHtml }[T.tab];
    // A wide table keeps where it was scrolled to when the tab is drawn again (a row picked, a row added).
    const wide = [...col.querySelectorAll('.rec-wrap')].map(n => [n.scrollLeft, n.scrollTop]);
    col.innerHTML = f();
    col.querySelectorAll('.rec-wrap').forEach((n, i) => { if (wide[i]) [n.scrollLeft, n.scrollTop] = wide[i]; });
    if (T.tab === 'records') bindRecords();
  }

  /* ---------------------------------------------------------------- review: everything waiting for the user, in one place */
  function paintReview() {
    const col = $('tCol');
    // a card being filled in (notes, answers, an edited team) is not redrawn under the user's hands
    const busy = document.activeElement && col.contains(document.activeElement) && document.activeElement.closest('.approve');
    const open = T.ws.approvals.filter(a => a.status === 'open').sort((x, y) => x.id - y.id);
    const done = T.ws.approvals.filter(a => a.status !== 'open').sort((x, y) => (y.decided || 0) - (x.decided || 0)).slice(0, 40);
    if (busy) {  // only add cards that are new, drop ones answered elsewhere
      const shown = new Set([...col.querySelectorAll('.approve[id^="card-"]')].map(n => Number(n.id.slice(5))));
      for (const id of shown) if (!open.some(a => a.id === id)) $('card-' + id)?.remove();
      for (const a of open) if (!shown.has(a.id)) { const n = el(cardHtml(a)); $('tOpenCards')?.append(n); bindCard(n.matches('.approve') ? n : n.querySelector('.approve') || n, a); }
      return;
    }
    col.innerHTML = `<div class="rv-head"><div><b>Waiting for you · ${open.length}</b><span>Approvals, questions and proposals from the team. Each member waits on its own item until you decide; the rest keep working.</span></div></div>
      <div id="tOpenCards" class="rv-list">${open.map(cardHtml).join('') || '<div class="rv-empty">Nothing is waiting for you. New items appear here, with a short notice, the moment a member needs you.</div>'}</div>
      ${done.length ? `<div class="rv-head" style="margin-top:8px"><div><b>Decided</b><span>The latest ${done.length}, newest first.</span></div></div>
      <div class="panel rv-done">${done.map(a => `<div class="rv-row"><span class="${a.status === 'rejected' ? 'no' : 'ok'}">${a.status === 'rejected' ? '✗' : '✓'}</span><b>${esc(a.requested_by)}</b><span class="w" title="${esc(a.summary)}">${esc(a.summary)}${a.note ? ` <span class="muted">· “${esc(a.note)}”</span>` : ''}</span><span class="when">${esc(a.status)} · ${ago(a.decided || a.created)}</span></div>`).join('')}</div>` : ''}`;
    for (const a of open) { const n = $('card-' + a.id); if (n) bindCard(n, a); }
  }

  /* ---------------------------------------------------------------- conversation */
  // The latest 50 messages come with the workspace; earlier ones load a page at a time as the user scrolls up, so a
  // long conversation never sits in the page all at once.
  const allMsgs = () => [...T.older, ...T.ws.messages];
  function paintConversation(full) {
    const col = $('tCol');
    if (full || !col.querySelector('#tConv')) {
      col.innerHTML = `<div id="tOlder" class="t-older"></div><div id="tConv" style="display:contents"></div><div id="tLive"></div><div id="tWait"></div>`;
      T.msgNodes = new Map();
    }
    const conv = $('tConv'), stick = nearBottomT();
    const list = allMsgs().filter(m => m.kind !== 'card');  // approvals and questions live in the Review tab
    if (!list.length) conv.innerHTML = '<div class="muted">The Leader is reading the goal…</div>';
    else conv.querySelector(':scope > .muted')?.remove();
    let next = null;  // newest first, so an earlier page goes in above what is already shown
    for (let i = list.length - 1; i >= 0; i--) {
      const m = list[i], sig = JSON.stringify([m.body, m.ref, m.kind === 'step' ? stepState(m) : 0]), known = T.msgNodes.get(m.id);
      if (known && known.sig === sig) { next = known.node; continue; }
      const node = el(messageHtml(m)).firstElementChild; node.dataset.mid = m.id;
      if (known) known.node.replaceWith(node); else conv.insertBefore(node, next);
      T.msgNodes.set(m.id, { node, sig }); next = node;
    }
    groupSteps(conv);
    $('tOlder').innerHTML = T.loadingOlder ? '<span class="muted">Loading earlier messages…</span>' : T.hasOlder ? '<button type="button" class="sm" data-older>Load earlier messages</button>' : list.length > 50 ? '<span class="muted">Start of the conversation</span>' : '';
    for (const id of Object.keys(T.stream)) paintStream(id);
    paintLive(); paintWait();
    if (full) T.pinned = true;  // opened (or drawn whole): stay at the latest message while views load above it
    if (stick || full) $('tScroll').scrollTop = $('tScroll').scrollHeight;
    paintBottomBtn();
  }
  // Status lines in a row ("is working on", "finished", "is blocked on") show only each member's latest one;
  // the earlier ones open on request.
  function groupSteps(conv) {
    conv.querySelectorAll(':scope > .step-more').forEach(n => n.remove());
    let run = [];
    const flush = () => {
      if (run.length) {
        const seen = new Set(), key = run[0].dataset.mid, open = T.stepOpen.has(key); let hidden = 0;
        for (let i = run.length - 1; i >= 0; i--) {
          const r = run[i], who = r.dataset.who, dup = seen.has(who); seen.add(who);
          r.classList.toggle('dup', dup && !open); r.classList.toggle('cont', i > 0); if (dup) hidden++;
        }
        if (hidden) {
          const b = el(`<button type="button" class="step-more cont" data-steps="${key}">${open ? 'Show only the latest update for each member' : `Show ${hidden} earlier update${hidden > 1 ? 's' : ''}`}</button>`).firstElementChild;
          run[0].before(b); run[0].classList.add('cont');
        }
      }
      run = [];
    };
    for (const n of conv.children) { if (n.matches('.lrow.step')) run.push(n); else if (!n.matches('.step-more')) flush(); }
    flush();
  }
  async function loadOlder() {
    if (T.loadingOlder || !T.hasOlder || !T.ws) return;
    const first = allMsgs().reduce((n, m) => Math.min(n, m.id), Infinity); if (!isFinite(first)) return;
    T.loadingOlder = true; paintOlderBar();
    const id = T.id, s = $('tScroll');
    try {
      const page = await tapi(`/workspaces/${id}/messages?before=${first}`);
      if (id !== T.id) return;
      const known = new Set(allMsgs().map(m => m.id));
      T.older = [...page.filter(m => !known.has(m.id)), ...T.older].sort((a, b) => a.id - b.id);
      T.hasOlder = page.length >= 60;
      const h = s.scrollHeight, top = s.scrollTop;
      T.loadingOlder = false;
      if (T.tab === 'conversation' && !T.agent) { paintConversation(); s.scrollTop = top + (s.scrollHeight - h); }
    } catch (e) { T.loadingOlder = false; paintOlderBar(); }
  }
  function paintOlderBar() { const b = $('tOlder'); if (b) b.innerHTML = T.loadingOlder ? '<span class="muted">Loading earlier messages…</span>' : T.hasOlder ? '<button type="button" class="sm" data-older>Load earlier messages</button>' : ''; }
  function paintBottomBtn() {
    const b = $('tBottom'); if (!b) return;
    const show = T.tab === 'conversation' && !T.agent && !nearBottomT();
    if (!show) T.unseen = 0;
    b.hidden = !show;
    b.querySelector('span').textContent = T.unseen ? `${T.unseen} new message${T.unseen > 1 ? 's' : ''}` : 'Latest messages';
  }
  $('tBottom').onclick = () => { const s = $('tScroll'); s.scrollTo({ top: s.scrollHeight, behavior: 'smooth' }); T.unseen = 0; };
  // After a workspace opens, its views, fonts and formulas finish drawing a moment later and push the latest
  // message down. Until the reader scrolls, clicks or presses a key in the page, it stays in view.
  new ResizeObserver(() => {
    if (!T.pinned || T.tab !== 'conversation' || T.agent) return;
    const s = $('tScroll'); s.scrollTop = s.scrollHeight; paintBottomBtn();
  }).observe($('tCol'));
  const unpin = (e) => { if (!e.target.closest?.('#tComposer')) T.pinned = false; };
  for (const type of ['wheel', 'touchstart', 'mousedown']) $('tScroll').parentElement.addEventListener(type, unpin, { passive: true });
  document.addEventListener('keydown', (e) => { if (['PageUp', 'PageDown', 'ArrowUp', 'ArrowDown', 'Home', 'End', ' '].includes(e.key) && !e.target.closest?.('input, textarea, [contenteditable="true"]')) T.pinned = false; });
  $('tScroll').addEventListener('scroll', () => {
    paintBottomBtn();
    if (T.tab === 'conversation' && !T.agent && $('tScroll').scrollTop < 200) loadOlder();
    if (T.tab === 'changes' || T.tab === 'activity') { const s = $('tScroll'); if (s.scrollHeight - s.scrollTop - s.clientHeight < 300) (T.tab === 'changes' ? moreChanges : moreActivity)(); }
  }, { passive: true });
  const nearBottomT = () => { const s = $('tScroll'); return s.scrollHeight - s.scrollTop - s.clientHeight < 160; };

  function whoLine(name, member, at) {
    const m = member || T.ws.members.find(x => x.name === name);
    return `<div class="who-line"><span class="av${m?.temporary ? ' tmp' : ''}">${initial(name)}</span><b>${esc(name)}</b><span class="m">${m ? esc(profileLabel(m.profile)) + ' · ' : ''}${ago(at)}</span></div>`;
  }

  function messageHtml(m, a) {
    switch (m.kind) {
      case 'user': { const files = m.ref?.attachments || [];
        return `<div class="msg-user">${esc(m.body)}${files.length && typeof attachmentHtml === 'function' ? `<div class="file-list">${files.map(attachmentHtml).join('')}</div>` : ''}</div>`; }
      case 'leader': case 'member': return `<div class="t-msg">${whoLine(m.sender, memberById(m.ref?.member_id), m.created)}<div class="prose">${md(deloop(m.body.trim().replace(/\n{3,}/g, '\n\n')))}</div></div>`;
      case 'step': {
        const s = stepState(m), dot = { running: 'run', done: 'ok', blocked: 'bad', waiting: 'wait', stopped: '' }[s] || '';
        return `<div class="lrow step${s === 'stopped' ? ' past' : ''}" data-who="${esc(String(m.ref?.member_id || m.sender))}"><span class="dot ${dot}"></span><b title="${esc(m.sender)}">${esc(m.sender)}</b><span class="w"><span class="clamp1" title="${esc(m.body)}">${esc(s === 'stopped' ? m.body.replace(/^is working on/, 'worked on') : m.body)}</span></span>${m.ref?.member_id ? `<button type="button" class="sm" data-open-member="${m.ref.member_id}">Open</button>` : '<span></span>'}</div>`;
      }
      case 'note': return `<div class="t-note"><span class="${/rejected/.test(m.body) ? 'no' : 'ok'}">${/rejected/.test(m.body) ? '✗' : '✓'}</span>${esc(m.body)}</div>`;
      case 'card': return a ? cardHtml(a) : `<div class="t-note">${esc(m.body)}</div>`;
      default: return `<div class="t-note">${esc(m.body)}</div>`;
    }
  }

  // A status line says what a member was doing when it was posted. "is working on" stays true only while that run
  // still runs; after it the line is shown as past (no pulsing dot), whatever the run did next has its own line.
  function stepState(m) {
    const s = m.ref?.state || 'running';
    if (s !== 'running') return s;
    const r = m.ref?.run_id && T.ws.runs.find(x => x.id === m.ref.run_id);
    if (r) return ['running', 'queued'].includes(r.status) ? 'running' : r.status === 'waiting' ? 'waiting' : 'stopped';
    const mem = memberById(m.ref?.member_id);
    return mem && (mem.live || T.live[mem.id]) && m === allMsgs().filter(x => x.kind === 'step' && x.ref?.member_id === mem.id).at(-1) ? 'running' : 'stopped';
  }
  const CARD_ICON = { team: '<svg viewBox="0 0 24 24"><circle cx="9" cy="8" r="3"/><path d="M3 20a6 6 0 0 1 12 0M16 4a3 3 0 0 1 0 6M21 20a6 6 0 0 0-3-5"/></svg>' };
  function cardHtml(a) {
    const d = a.detail || {}, closed = a.status !== 'open';
    const ico = CARD_ICON[a.kind] || icon('shield');
    if (closed) {
      const word = { approved: 'approved', rejected: 'rejected', answered: 'answered' }[a.status] || a.status;
      return `<div class="t-note"><span class="${a.status === 'rejected' ? 'no' : 'ok'}">${a.status === 'rejected' ? '✗' : '✓'}</span>You ${word}: ${esc(a.summary)}${a.note ? ' · ' + esc(a.note) : ''}</div>`;
    }
    const head = (title, sub) => `<div class="hd"><span class="ico">${ico}</span><div style="flex:1;min-width:0"><b>${esc(title)}</b><div class="muted" style="font-size:12px">${esc(sub)}</div></div></div>`;
    const foot = (ok = 'Approve', extra = '') => `<div class="ft">${extra}<input data-note placeholder="Optional: a note for the ${a.kind === 'team' ? 'Leader' : 'agent'}" aria-label="Note"><button type="button" class="btn" data-reject>Reject</button><button type="button" class="btn primary" data-approve>${ok}</button></div>`;
    if (a.kind === 'team') {
      const rows = (d.add || []).map((p, i) => `<div class="prow" data-i="${i}"><input class="t-in name" value="${esc(p.name)}" aria-label="Name"><select class="t-in" aria-label="Model">${profileOptions(p.model)}</select>
        <input class="t-in role" value="${esc(p.role)}" aria-label="Role"><span class="rowf">${groupChips(p.groups)}</span><button type="button" class="sm" data-drop title="Leave out">✕</button></div>`).join('');
      const rm = (d.remove || []).length ? `<div class="body">Remove: ${esc(d.remove.join(', '))}</div>` : '';
      return `<div class="approve" id="card-${a.id}">${head('Team proposal', `${(d.add || []).length} members · each works only with the tools you allow`)}
        ${d.reason ? `<div class="body">${esc(d.reason)}</div>` : ''}${rows}${rm}
        <div class="ft"><input data-say placeholder='Or say it: "add a database specialist"' aria-label="Change the team in your words"><button type="button" class="btn" data-addrow>+ Add member</button><button type="button" class="btn" data-reject>Reject</button><button type="button" class="btn primary" data-approve>Start with this team</button></div></div>`;
    }
    if (a.kind === 'records') {
      const types = T.meta?.record_types || ['text'];
      const rows = (d.fields || []).map((f, i) => `<div class="prow rf" data-i="${i}"><input class="t-in name" value="${esc(f.name)}" aria-label="Field name"><select class="t-in ftype" aria-label="Type">${types.map(t => `<option${t === f.type ? ' selected' : ''}>${t}</option>`).join('')}</select><input class="t-in role" value="${esc(f.description || '')}" placeholder="What it holds" aria-label="Description"><label class="muted" style="font-size:12px;display:flex;gap:4px;align-items:center"><input type="checkbox" class="freq"${f.required ? ' checked' : ''}>required</label><input class="t-in fopts" value="${esc((f.options || []).join(', '))}" placeholder="choices, comma separated" aria-label="Choices"><button type="button" class="sm" data-drop title="Leave out">✕</button></div>`).join('');
      return `<div class="approve" id="card-${a.id}">${head('Record set: ' + (d.name || ''), `${(d.fields || []).length} fields · where the team saves structured results${d.key_field ? ' · rows keyed by ' + d.key_field : ''}`)}
        ${d.reason ? `<div class="body">${esc(d.reason)}</div>` : ''}<div class="body"><input class="t-in" data-setname value="${esc(d.name || '')}" aria-label="Record set name"></div>${rows}
        <div class="ft"><button type="button" class="btn" data-addfield>+ Add field</button><input data-note placeholder="Optional: a note for the Leader" aria-label="Note"><button type="button" class="btn" data-reject>Reject</button><button type="button" class="btn primary" data-approve>Create record set</button></div></div>`;
    }
    if (a.kind === 'clarification') {
      const qs = (d.pending?.questions || []).map(q => `<div class="q"><label>${esc(q.question)}</label>${(q.options || []).length ? `<div class="rowf" style="margin-bottom:4px">${q.options.map(o => `<button type="button" class="chip" data-opt="${esc(q.id)}">${esc(o.label || o)}</button>`).join('')}</div>` : ''}<input class="t-in" data-q="${esc(q.id)}"></div>`).join('');
      return `<div class="approve" id="card-${a.id}">${head(`${a.requested_by} asks`, 'The run continues when you answer')}${qs}<div class="ft"><button type="button" class="btn" data-open-member="${a.member_id}">Open conversation</button><span style="flex:1"></span><button type="button" class="btn primary" data-answer>Continue</button></div></div>`;
    }
    if (a.kind === 'approval') {
      const acts = (d.pending?.actions || []).map(x => `<div class="item"><div class="t">${esc(x.tool)}</div><div class="d">${esc(describeAction(x))}</div></div>`).join('');
      return `<div class="approve" id="card-${a.id}">${head(`${a.requested_by} ${a.summary.replace(/^asks /, 'asks ')}`, d.pending?.note ? d.pending.note.slice(0, 200) : 'The run waits for your decision')}${acts}${foot('Approve', `<button type="button" class="btn" data-open-member="${a.member_id}">Details</button>`)}</div>`;
    }
    const body = d.body || d.impact || d.rationale || '';
    const affected = a.kind === 'change' ? [['Tasks', (d.tasks || []).map(t => '#' + t).join(', ')], ['Context', (d.parts || []).join(', ')], ['Decisions', (d.decisions || []).join('; ')], ['Finished work', (d.finished || []).join('; ')]].filter(x => x[1]) : [];
    const title = { context: `${cap(d.part || '')} v${d.version} from ${a.requested_by}`, artifact: `${a.summary.split(':')[0]} from ${a.requested_by}`, decision: `Decision from ${a.requested_by}`, change: `Change from ${a.requested_by}` }[a.kind] || a.summary;
    return `<div class="approve" id="card-${a.id}">${head(title, a.kind === 'change' ? `affects ${(d.tasks || []).length} tasks` : a.kind === 'decision' ? 'A rule the team will work by' : 'Approve before the team works from it')}
      <div class="body">${esc(a.kind === 'change' ? d.change : a.summary.replace(/^[^:]*:\s*/, ''))}${affected.map(([k, v]) => `<div class="muted" style="font-size:12.5px">${k}: ${esc(v)}</div>`).join('')}
      ${body ? `<details><summary>Read the full text</summary><div class="full prose">${md(body)}</div></details>` : ''}</div>${foot()}</div>`;
  }
  const cap = (s) => s ? s[0].toUpperCase() + s.slice(1) : s;
  function describeAction(x) { try { return typeof describe === 'function' ? describe(x.tool, x.args || {}) || '' : ''; } catch { return ''; } }
  function profileOptions(sel) { return (T.meta?.profiles || []).map(p => `<option value="${esc(p.id)}"${p.id === sel ? ' selected' : ''}>${esc(p.label)}</option>`).join(''); }
  function groupChips(on) { return (T.meta?.groups || []).map(g => `<button type="button" class="chip" data-g="${g.id}" aria-pressed="${(on || []).includes(g.id)}">${esc(g.label)}</button>`).join(''); }

  function bindCard(node, a) {
    node.querySelectorAll('[data-g]').forEach(b => b.onclick = () => b.setAttribute('aria-pressed', String(b.getAttribute('aria-pressed') !== 'true')));
    node.querySelectorAll('[data-drop]').forEach(b => b.onclick = () => b.closest('.prow').remove());
    node.querySelectorAll('[data-opt]').forEach(b => b.onclick = () => { node.querySelector(`[data-q="${CSS.escape(b.dataset.opt)}"]`).value = b.textContent; });
    const addfield = node.querySelector('[data-addfield]');
    if (addfield) addfield.onclick = () => {
      const row = el(`<input class="t-in name" placeholder="field_name" aria-label="Field name"><select class="t-in ftype" aria-label="Type">${(T.meta?.record_types || ['text']).map(t => `<option>${t}</option>`).join('')}</select><input class="t-in role" placeholder="What it holds" aria-label="Description"><label class="muted" style="font-size:12px;display:flex;gap:4px;align-items:center"><input type="checkbox" class="freq">required</label><input class="t-in fopts" placeholder="choices, comma separated" aria-label="Choices (for a choice field)"><button type="button" class="sm" data-drop title="Leave out">✕</button>`, 'prow rf');
      node.querySelector('.ft').before(row); row.querySelector('[data-drop]').onclick = () => row.remove(); row.querySelector('.name').focus();
    };
    const addrow = node.querySelector('[data-addrow]');
    if (addrow) addrow.onclick = () => {
      const row = el(`<input class="t-in name" placeholder="Name" aria-label="Name"><select class="t-in" aria-label="Model">${profileOptions(T.meta.default_profile)}</select><input class="t-in role" placeholder="Role, in your words" aria-label="Role"><span class="rowf">${groupChips(['read'])}</span><button type="button" class="sm" data-drop>✕</button>`, 'prow');
      node.querySelector('.ft').before(row);
      row.querySelectorAll('[data-g]').forEach(b => b.onclick = () => b.setAttribute('aria-pressed', String(b.getAttribute('aria-pressed') !== 'true')));
      row.querySelector('[data-drop]').onclick = () => row.remove();
      row.querySelector('.name').focus();
    };
    const say = node.querySelector('[data-say]');
    if (say) say.onkeydown = async (e) => {
      if (e.key !== 'Enter' || !say.value.trim()) return;
      e.preventDefault(); const text = `About the team proposal: ${say.value.trim()}`; say.value = '';
      await post(`/workspaces/${T.id}/messages`, { text });
    };
    const send = async (body, btn) => {
      node.querySelectorAll('button').forEach(b => b.disabled = true);
      try { await post(`/workspaces/${T.id}/approvals/${a.id}`, body); a.status = body.approve === false ? 'rejected' : body.answers ? 'answered' : 'approved'; a.note = body.note || ''; refreshView(); }
      catch (err) { alert(err.message); node.querySelectorAll('button').forEach(b => b.disabled = false); }
    };
    const note = () => node.querySelector('[data-note]')?.value.trim() || '';
    node.querySelector('[data-reject]')?.addEventListener('click', (e) => send({ approve: false, note: note() || node.querySelector('[data-say]')?.value.trim() || '' }, e.target));
    node.querySelector('[data-approve]')?.addEventListener('click', (e) => {
      const body = { approve: true, note: note() };
      if (a.kind === 'team') body.add = [...node.querySelectorAll('.prow')].map(r => ({
        name: r.querySelector('.name').value.trim(), role: r.querySelector('.role').value.trim(), model: r.querySelector('select').value,
        instructions: (a.detail.add || [])[Number(r.dataset.i)]?.instructions || '',
        groups: [...r.querySelectorAll('[data-g][aria-pressed="true"]')].map(b => b.dataset.g),
      })).filter(x => x.name);
      if (a.kind === 'records') {
        body.name = node.querySelector('[data-setname]')?.value.trim() || undefined;
        body.fields = readFields(node);
      }
      send(body, e.target);
    });
    node.querySelector('[data-answer]')?.addEventListener('click', (e) => {
      const answers = {}; node.querySelectorAll('[data-q]').forEach(i => answers[i.dataset.q] = i.value.trim());
      if (Object.values(answers).some(v => !v)) { alert('Answer each question first.'); return; }
      send({ answers }, e.target);
    });
  }

  function paintStream(runId) {
    const s = T.stream[runId]; if (!s || T.tab !== 'conversation' || T.agent || !s.text.trim()) return;
    let n = $('tStream-' + runId);
    const lead = T.ws.members.find(m => m.is_lead);
    if (!n) { n = el('', 't-msg'); n.id = 'tStream-' + runId; $('tConv')?.append(n); }
    const stick = nearBottomT();
    n.innerHTML = `${whoLine(lead?.name || 'Leader', lead, Date.now() / 1000)}<div class="prose caret">${md(s.text)}</div>`;
    if (stick) $('tScroll').scrollTop = $('tScroll').scrollHeight;
  }

  function paintWait() {
    const box = $('tWait'); if (!box || !T.ws) return;
    const open = T.ws.approvals.filter(a => a.status === 'open');
    box.className = open.length ? 'wait-bar' : '';
    box.innerHTML = open.length ? `<span class="dot wait"></span><span class="w"><b>${open.length} waiting for your review</b><span class="muted">${esc(open.slice(0, 3).map(a => a.requested_by).filter((x, i, l) => l.indexOf(x) === i).join(', '))}${open.length > 3 ? ' and others' : ''}</span></span><button type="button" class="btn primary" data-go-review>Review</button>` : '';
  }

  function paintLive() {
    const box = $('tLive'); if (!box || !T.ws) return;
    const working = T.ws.members.filter(m => m.live || T.live[m.id]);
    box.className = working.length ? 'live-strip' : '';
    box.innerHTML = working.length ? `<div class="lhead">Working now · ${working.length} of ${T.ws.ws.max_runs} at once</div>` + working.map(m => {
      const t = T.ws.tasks.find(x => x.assignee_id === m.id && ['in_progress', 'ready'].includes(x.status));
      return `<div class="lrow"><span class="dot run"></span><b title="${esc(m.name)}">${esc(m.name)}</b><span class="w"><span class="clamp1" title="${esc(t ? `#${t.num} ${t.title}` : '')}">${t ? `#${esc(t.num)} ${esc(t.title)}` : m.is_lead ? 'coordinating' : 'working'}</span>${T.live[m.id] ? `<span class="tool">${esc(T.live[m.id].tool)}</span>` : ''}</span><button type="button" class="sm" data-open-member="${m.id}">Open</button></div>`;
    }).join('') : '';
  }

  const leadFiles = attachBox($('tForm'), $('tInput'), $('tAttach'), $('tFiles'), $('tFileErr'));
  $('tForm').onsubmit = async (e) => {
    e.preventDefault();
    const text = $('tInput').value.trim(); if ((!text && !leadFiles.items.length) || !T.id || leadFiles.busy) return;
    $('tInput').value = ''; tAutosize(); $('tSend').disabled = true;
    try {
      const attachment_ids = await leadFiles.upload();
      const m = await post(`/workspaces/${T.id}/messages`, { text, attachment_ids });
      leadFiles.clear();
      if (!T.ws.messages.some(x => x.id === m.id)) T.ws.messages.push(m); paintConversation(); $('tScroll').scrollTop = $('tScroll').scrollHeight;
    } catch (err) { $('tInput').value = text; leadFiles.error(err.message); }
    finally { $('tSend').disabled = false; }
  };
  const tAutosize = () => { const i = $('tInput'); i.style.height = 'auto'; i.style.height = Math.min(i.scrollHeight, 220) + 'px'; };
  $('tInput').oninput = tAutosize;
  $('tInput').onkeydown = (e) => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('tForm').requestSubmit(); } };

  /* ---------------------------------------------------------------- tabs */
  function overviewHtml() {
    const w = T.ws.ws, tasks = T.ws.tasks.filter(t => t.status !== 'cancelled');
    const idx = T.meta.stages.findIndex(s => s.id === w.stage);
    const open = T.ws.approvals.filter(a => a.status === 'open');
    const blocked = tasks.filter(t => t.status === 'blocked');
    const ctx = T.ws.context.filter(c => c.status === 'approved' && c.part !== 'goal');
    const drafts = T.ws.context.filter(c => c.status === 'draft');
    const running = T.ws.members.filter(m => m.live).length;
    return `<div class="panel"><h2>Goal</h2><p style="margin:0 0 8px;color:var(--ink-2)">${esc(w.goal)}</p>
      ${ctx.length ? ctx.map(c => `<div class="muted" style="font-size:12.5px">${esc(cap(c.part))} v${c.version} · approved · ${esc(c.summary)}</div>`).join('') : '<div class="muted" style="font-size:12.5px">No other context approved yet.</div>'}
      ${drafts.map(c => `<div class="muted" style="font-size:12.5px;color:var(--warn)">${esc(cap(c.part))} v${c.version} · waiting for you</div>`).join('')}
      <div class="muted" style="font-size:12px;margin-top:10px">Stage · the Leader moves it as the work goes; you never switch it</div>
      <div class="stages">${T.meta.stages.map((s, i) => `<div class="${i < idx ? 'done' : i === idx ? 'now' : ''}"><i></i><span>${esc(s.label)}</span></div>`).join('')}</div>
      ${w.summary ? `<div style="margin-top:8px;color:var(--ink-2)">${esc(w.summary)}</div>` : ''}</div>
      <div class="grid4">${[[tasks.filter(t => t.status === 'done').length + ' / ' + tasks.length, 'Tasks done'], [tasks.filter(t => ['in_progress', 'waiting', 'review'].includes(t.status)).length, 'In progress'], [open.length, 'Waiting for you'], [`${running} / ${w.max_runs}`, 'Working now']].map(([n, l]) => `<div class="panel count"><b>${n}</b><span>${l}</span></div>`).join('')}</div>
      <div class="approve"><div class="list-row"><b style="font-weight:600">Waiting for you · ${open.length}</b><span class="muted" style="font-size:12px">Open takes you to it in Review</span></div>
      ${open.map(a => `<div class="list-row"><span style="color:var(--warn)">●</span><span style="flex:1"><b style="font-weight:500">${esc(a.requested_by)}</b> ${esc(a.summary)}</span><button type="button" class="sm" data-card="${a.id}">Open</button></div>`).join('') || '<div class="list-row muted">Nothing is waiting for you.</div>'}</div>
      <div class="grid2"><div class="panel"><h2>Recent decisions</h2>${T.ws.decisions.filter(d => d.status === 'accepted').slice(0, 6).map(d => `<div style="color:var(--ink-2)">✓ ${esc(d.decision)}</div>`).join('') || '<div class="muted">None yet.</div>'}</div>
      <div class="panel"><h2>Blocked · ${blocked.length}</h2>${blocked.map(t => `<div style="color:var(--ink-2)">#${esc(t.num)} ${esc(t.title)} · ${esc(memberById(t.assignee_id)?.name || 'unassigned')}<br><span class="muted">${esc((t.result || '').slice(0, 160))}</span></div>`).join('') || '<div class="muted">Nothing is blocked.</div>'}</div></div>
      <div class="panel"><h2>Recent activity</h2>${T.ws.runs.slice(0, 8).map(runLine).join('') || '<div class="muted">No runs yet.</div>'}</div>`;
  }

  function runLine(r) {
    const m = memberById(r.member_id), t = r.task_id ? taskById(r.task_id) : null;
    const dot = { running: 'run', waiting: 'wait', done: 'ok', failed: 'bad', queued: '' }[r.status] || '';
    const what = t ? `#${t.num} ${t.title}` : { chat: 'answered you', notify: 'was briefed', direct: 'talked with you' }[r.kind] || r.kind;
    return `<div class="lrow run${T.sel.run === r.id ? ' on' : ''}" data-run="${r.id}"><span class="dot ${dot}"></span><b title="${esc(m?.name || '?')}">${esc(m?.name || '?')}</b><span class="w"><span class="clamp1" title="${esc(what)}">${esc(what)}</span></span><span class="meta">${esc(r.status)}${r.attempt > 1 ? ' · try ' + r.attempt : ''} · ${r.steps} steps · ${fmtK(Number(r.tokens))} tokens · ${ago(r.started || r.created)}</span></div>`;
  }

  function memberStatus(m) {
    if (m.removed_at) return ['Finished', 'ok'];
    if (m.live) return ['Working', 'run'];
    if (m.run_status === 'waiting') return ['Waiting for you', 'wait'];
    if (m.run_status === 'queued') return ['Queued', ''];
    if (m.run_status === 'failed') return ['Failed', 'bad'];
    return ['Idle', ''];
  }
  function memberTask(m) { return T.ws.tasks.find(t => t.assignee_id === m.id && ['in_progress', 'waiting', 'ready', 'review'].includes(t.status)); }
  function origin(m) { return m.is_lead ? 'leads the team' : m.temporary ? `${m.origin} · ends with its task` : m.origin; }

  function teamHtml() {
    const add = `<button type="button" class="mtile add" data-startadd><span class="plus">+</span><b>Add member</b><small>Any name, any role, the tools you allow</small></button>`;
    return `<div class="muted" style="font-size:12.5px">Click a member for its details, or tell the Leader: "add a security reviewer for the approval rules".</div><div class="mgrid">${add}` + T.ws.members.map(m => {
      const [st, cls] = memberStatus(m), t = memberTask(m);
      return `<button type="button" class="mtile${T.sel.member === m.id ? ' on' : ''}${m.removed_at ? ' gone' : ''}" data-member="${m.id}">
        <span class="top"><span class="av lg${m.temporary ? ' tmp' : ''}">${initial(m.name)}</span><span class="mst ${cls}">${st}</span></span>
        <b title="${esc(m.name)}">${esc(m.name)}</b><span class="role" title="${esc(m.role)}">${esc(m.role)}</span>
        <span class="foot"><span class="clamp1" title="${esc(t ? `#${t.num} ${t.title}` : '')}">${t ? `#${esc(t.num)} ${esc(t.title)}` : 'No task now'}</span><span>${esc(profileLabel(m.profile))}${m.temporary ? ' · temporary' : m.is_lead ? ' · leads' : ''}</span></span></button>`;
    }).join('') + '</div>';
  }

  /* ---------------------------------------------------------------- popups */
  function modal(title, inner, bind) {
    closeModal();
    const back = el(`<div class="t-modal" role="dialog" aria-modal="true" aria-label="${esc(title)}"><div class="mh"><b>${esc(title)}</b><button type="button" class="icon-btn" data-close aria-label="Close">✕</button></div>${inner}</div>`, 't-modal-back');
    back.id = 'tModal';
    back.addEventListener('mousedown', (e) => { if (e.target === back) closeModal(); });
    back.querySelectorAll('[data-close]').forEach(b => b.onclick = closeModal);
    document.body.append(back);
    T.modalKeys = (e) => { if (e.key === 'Escape') closeModal(); };
    document.addEventListener('keydown', T.modalKeys);
    bind(back.querySelector('form'));
  }
  function closeModal() {
    $('tModal')?.remove();
    if (T.modalKeys) { document.removeEventListener('keydown', T.modalKeys); T.modalKeys = null; }
  }
  /* ---------------------------------------------------------------- tools of this workspace
     MCP servers and API packs belong to this workspace; tool packs (Python, installed by the administrator) are
     turned on here. Header values are sent once, stored encrypted, and never shown again: only their names. */
  const KIND_OPTS = [['read', 'Read: runs freely'], ['act', 'Act: follows the rules'], ['high', 'Act, high risk'], ['off', 'Off']];
  const kindSel = (attr, name, value) => `<select class="t-in" style="width:auto" ${attr}="${esc(name)}">${KIND_OPTS.map(([v, l]) => `<option value="${v}"${v === value ? ' selected' : ''}>${l}</option>`).join('')}</select>`;
  const headerLines = (text) => { const out = {}; for (const line of (text || '').split('\n')) { const i = line.indexOf(':'); if (i > 0) out[line.slice(0, i).trim()] = line.slice(i + 1).trim(); } return out; };
  // One parameter per line: name [path|query|body|header] [string|integer|number|boolean|object|array] [required] - description
  const PLACES = ['path', 'query', 'body', 'header'], TYPES = ['string', 'integer', 'number', 'boolean', 'object', 'array'];
  function parseParams(text) {
    return (text || '').split('\n').map(l => l.trim()).filter(Boolean).map(line => {
      const cut = line.search(/\s[-–—]\s/), head = cut < 0 ? line : line.slice(0, cut), description = cut < 0 ? '' : line.slice(cut + 3).trim();
      const [name, ...flags] = head.split(/[\s,()]+/).filter(Boolean), p = { name, description };
      for (const f of flags.map(x => x.toLowerCase())) { if (PLACES.includes(f)) p.in = f; else if (TYPES.includes(f)) p.type = f; else if (f === 'required') p.required = true; }
      return p;
    });
  }
  const paramsText = (params) => (params || []).map(p => `${p.name} ${p.in} ${p.type}${p.required && p.in !== 'path' ? ' required' : ''}${p.description ? ' - ' + p.description : ''}`).join('\n');

  async function toolsDialog() {
    T.tools = await tapi(`/workspaces/${T.id}/tools`);
    modal('Tools for this workspace', '<div class="mb tl-body" id="tlBody"></div>', () => {});
    $('tModal').querySelector('.t-modal').classList.add('tl-modal');
    paintTools();
    const body = $('tlBody');
    body.addEventListener('click', toolsClick);
    body.addEventListener('change', toolsChange);
    body.addEventListener('submit', toolsSubmit);
  }
  async function reloadTools() { T.tools = await tapi(`/workspaces/${T.id}/tools`); paintTools(); loadView(); }

  function paintTools(edit) {
    const d = T.tools, body = $('tlBody'); if (!body) return;
    const sealNote = d.can.seal ? '' : ' <b>SECRET_KEY is not set on the server, so headers cannot be stored.</b>';
    const server = (sv) => {
      const mode = (t) => (sv.disabled_tools || []).includes(t.name) ? 'off' : (sv.read_tools || []).includes(t.name) || t.read_only ? 'read' : (sv.high_tools || []).includes(t.name) || t.destructive ? 'high' : 'act';
      return `<div class="tl-item" data-sid="${sv.id}"><div class="line"><span class="k"><b>${esc(sv.name)}</b> <span class="chip">${esc(sv.transport)}</span>${sv.enabled ? '' : ' <span class="chip">off</span>'}<br><small class="muted">${esc(sv.url || sv.command)} · ${sv.tools.length} tools${sv.header_names.length ? ' · headers: ' + esc(sv.header_names.join(', ')) : ''}</small>${sv.error ? `<br><small class="tl-err">${esc(sv.error)}</small>` : ''}</span>
        <label class="sw"><input type="checkbox" data-sv-on="${sv.id}"${sv.enabled ? ' checked' : ''}> on</label><button class="sm" type="button" data-sv-refresh="${sv.id}">Refresh</button><button class="sm" type="button" data-sv-del="${sv.id}">Remove</button></div>
        ${sv.tools.length ? `<details><summary class="muted">Tools and how each is treated</summary>${sv.tools.map(t => `<div class="line"><span class="k"><code>${esc(t.name)}</code><br><small class="muted">${esc((t.description || '').slice(0, 160))}</small></span>${kindSel('data-toolmode', t.name, mode(t))}</div>`).join('')}<div class="acts"><button class="btn primary sm" type="button" data-sv-modes="${sv.id}">Save</button></div></details>` : ''}</div>`;
    };
    const api = (p) => `<div class="tl-item" data-aid="${p.id}"><div class="line"><span class="k"><b>${esc(p.name)}</b> <span class="chip">API</span>${p.enabled ? '' : ' <span class="chip">off</span>'}<br><small class="muted">${esc(p.base_url)} · ${p.endpoints.length} endpoints${p.header_names.length ? ' · headers: ' + esc(p.header_names.join(', ')) : ''}</small></span>
        <label class="sw"><input type="checkbox" data-api-on="${p.id}"${p.enabled ? ' checked' : ''}> on</label><button class="sm" type="button" data-api-edit="${p.id}">Edit</button><button class="sm" type="button" data-api-del="${p.id}">Remove</button></div>
        <div class="tl-eps">${p.endpoints.map(e => `<span class="chip" title="${esc(e.description || '')}">${esc(e.method)} ${esc(e.path)} · ${esc(e.kind)}</span>`).join('')}</div></div>`;
    const editing = edit === 'new' ? { name: '', base_url: '', header_names: [], endpoints: [{ name: '', method: 'GET', path: '/', kind: 'read', description: '', params: [] }] } : d.apis.find(p => p.id === edit);
    body.innerHTML = `
      <section class="tl-sec"><h4>MCP servers</h4><p class="muted">Tools from another system's MCP server. Read-only tools run freely for members with Read; the others follow Outside actions (ask, allow or block).${sealNote}</p>
        ${d.servers.map(server).join('') || '<div class="muted tl-none">None yet.</div>'}
        <details class="tl-add"${d.servers.length ? '' : ' open'}><summary>Add an MCP server</summary><form class="tl-form" data-form="server">
          <div class="grid2"><label class="fld"><span>Name</span><input class="t-in" name="name" required maxlength="60" placeholder="e.g. Shop"></label>
          <label class="fld"><span>Transport</span><select class="t-in" name="transport"><option value="http">Streamable HTTP</option><option value="sse">SSE</option>${d.can.stdio ? '<option value="stdio">Local command</option>' : ''}</select></label></div>
          <label class="fld"><span>Address</span><input class="t-in" name="url" placeholder="https://example.com/mcp"></label>
          ${d.can.stdio ? '<div class="grid2"><label class="fld"><span>Command (local only)</span><input class="t-in" name="command" placeholder="npx"></label><label class="fld"><span>Arguments, one per line</span><textarea class="t-in" name="args" rows="2"></textarea></label></div>' : ''}
          <label class="fld"><span>Headers, one per line (Name: value)</span><textarea class="t-in" name="headers" rows="2" placeholder="Authorization: Bearer …" autocomplete="off" spellcheck="false"></textarea><small class="muted">Stored encrypted and never shown again.</small></label>
          <div class="acts"><button class="btn primary" type="submit">Add and read its tools</button></div></form></details></section>
      <section class="tl-sec"><h4>APIs</h4><p class="muted">Tools that call a web API (REST), set up here with no code: each endpoint becomes one tool. GET endpoints start as Read; the others act and follow Outside actions.${sealNote}</p>
        ${d.apis.map(api).join('') || (editing ? '' : '<div class="muted tl-none">None yet.</div>')}
        ${editing ? apiForm(editing) : '<div class="acts"><button class="btn" type="button" data-api-new>Add an API</button></div>'}</section>
      <section class="tl-sec"><h4>Tool packs</h4><p class="muted">Python tools the administrator installed on the server (the tool_packs folder), for what an API or MCP server cannot do. Each starts off in every workspace.</p>
        ${d.packs.map(p => `<div class="tl-item"><div class="line"><span class="k"><b>${esc(p.name)}</b><br><small class="muted">${p.error ? 'Failed to load: ' + esc(p.error) : esc(p.tools.join(', ') || 'no tools')}</small></span>${p.error ? '' : `<label class="sw"><input type="checkbox" data-pack="${esc(p.name)}"${p.enabled ? ' checked' : ''}> on</label>`}</div></div>`).join('') || '<div class="muted tl-none">None installed.</div>'}</section>
      <div class="mf"><button type="button" class="btn" data-close-tools>Done</button></div>`;
    body.querySelector('[data-close-tools]').onclick = closeModal;
    if (editing) body.querySelector('[data-form="api"] [name=name]')?.focus();
  }

  function endpointCard(e, i) {
    return `<div class="tl-ep" data-ep="${i}">
      <div class="tl-ep-row"><select class="t-in" name="method" aria-label="Method">${['GET', 'POST', 'PUT', 'PATCH', 'DELETE'].map(m => `<option${m === e.method ? ' selected' : ''}>${m}</option>`).join('')}</select>
        <input class="t-in" name="path" value="${esc(e.path)}" placeholder="/orders/{order_id}" aria-label="Path" spellcheck="false">
        <button type="button" class="icon-btn" data-ep-del title="Remove this endpoint" aria-label="Remove this endpoint">${icon('trash')}</button></div>
      <div class="grid2"><label class="fld"><span>Tool name</span><input class="t-in" name="ename" value="${esc(e.name)}" placeholder="get_order" spellcheck="false"></label>
        <label class="fld"><span>Treated as</span>${kindSel('name', 'kind', e.kind)}</label></div>
      <label class="fld"><span>What it does (the agent reads this)</span><input class="t-in" name="description" value="${esc(e.description)}" placeholder="Read one order by its number"></label>
      <label class="fld"><span>Parameters, one per line</span><textarea class="t-in" name="params" rows="2" spellcheck="false" placeholder="order_id path integer - The order's number&#10;status query string - Only orders in this state">${esc(paramsText(e.params))}</textarea>
        <small class="muted">name, then where (path, query, body, header), type (string, integer, number, boolean, object, array), "required", and " - " a description. {name} in the path is a path parameter.</small></label></div>`;
  }
  function apiForm(p) {
    return `<form class="tl-form" data-form="api" data-aid="${p.id || ''}"><b>${p.id ? 'Edit ' + esc(p.name) : 'Add an API'}</b>
      <div class="grid2"><label class="fld"><span>Name</span><input class="t-in" name="name" required maxlength="60" value="${esc(p.name)}" placeholder="e.g. Shop API"></label>
      <label class="fld"><span>Base address</span><input class="t-in" name="base_url" required value="${esc(p.base_url)}" placeholder="https://api.example.com/v1" spellcheck="false"></label></div>
      <label class="fld"><span>Headers sent with every call, one per line (Name: value)</span><textarea class="t-in" name="headers" rows="2" placeholder="Authorization: Bearer …" autocomplete="off" spellcheck="false"></textarea>
        <small class="muted">Stored encrypted and never shown again.${p.header_names.length ? ` Kept: ${p.header_names.map(h => `<label class="sw"><input type="checkbox" data-drop-header="${esc(h)}"> remove ${esc(h)}</label>`).join(' ')}. A line with the same name replaces it.` : ''}</small></label>
      <div class="tl-eps-edit">${p.endpoints.map(endpointCard).join('')}</div>
      <div class="acts" style="justify-content:space-between"><button type="button" class="btn" data-ep-add>${icon('plus')}Add an endpoint</button>
        <span style="display:flex;gap:8px"><button type="button" class="btn" data-api-cancel>Cancel</button><button class="btn primary" type="submit">${p.id ? 'Save' : 'Add the API'}</button></span></div></form>`;
  }

  async function toolsClick(e) {
    const t = e.target, body = $('tlBody');
    const call = (path, opts) => tapi(`/workspaces/${T.id}` + path, opts);
    try {
      if (t.closest('[data-api-new]')) return paintTools('new');
      const ed = t.closest('[data-api-edit]'); if (ed) return paintTools(Number(ed.dataset.apiEdit));
      if (t.closest('[data-api-cancel]')) return paintTools();
      if (t.closest('[data-ep-add]')) {
        const list = body.querySelector('.tl-eps-edit'), i = list.children.length;
        list.insertAdjacentHTML('beforeend', endpointCard({ name: '', method: 'GET', path: '/', kind: 'read', description: '', params: [] }, i));
        list.lastElementChild.querySelector('[name=path]').focus(); return;
      }
      const epd = t.closest('[data-ep-del]'); if (epd) { epd.closest('.tl-ep').remove(); return; }
      const rf = t.closest('[data-sv-refresh]'); if (rf) { rf.disabled = true; rf.textContent = 'Reading…'; await call(`/servers/${rf.dataset.svRefresh}/refresh`, { method: 'POST' }); return reloadTools(); }
      const sd = t.closest('[data-sv-del]'); if (sd) { if (!confirm('Remove this MCP server from the workspace? Members lose its tools; its stored headers are deleted. You can add it again later.')) return; await call(`/servers/${sd.dataset.svDel}`, { method: 'DELETE' }); return reloadTools(); }
      const ad = t.closest('[data-api-del]'); if (ad) { if (!confirm('Remove this API from the workspace? Members lose its tools; its endpoints and stored headers are deleted.')) return; await call(`/apis/${ad.dataset.apiDel}`, { method: 'DELETE' }); return reloadTools(); }
      const sm = t.closest('[data-sv-modes]'); if (sm) {
        const item = sm.closest('[data-sid]'), read = [], high = [], off = [];
        item.querySelectorAll('[data-toolmode]').forEach(s => { const n = s.dataset.toolmode; if (s.value === 'read') read.push(n); if (s.value === 'high') high.push(n); if (s.value === 'off') off.push(n); });
        const sv = T.tools.servers.find(x => String(x.id) === item.dataset.sid);
        await call(`/servers/${sv.id}`, { method: 'PATCH', body: JSON.stringify({ name: sv.name, transport: sv.transport, url: sv.url, command: sv.command, args: sv.args, enabled: sv.enabled, read_tools: read, high_tools: high, disabled_tools: off }) });
        return reloadTools();
      }
    } catch (err) { alert(err.message); reloadTools(); }
  }
  async function toolsChange(e) {
    const t = e.target, call = (path, opts) => tapi(`/workspaces/${T.id}` + path, opts);
    try {
      if (t.dataset.pack) { await call(`/packs/${encodeURIComponent(t.dataset.pack)}`, { method: 'PUT', body: JSON.stringify({ enabled: t.checked }) }); return reloadTools(); }
      if (t.dataset.svOn) {
        const sv = T.tools.servers.find(x => String(x.id) === t.dataset.svOn);
        await call(`/servers/${sv.id}`, { method: 'PATCH', body: JSON.stringify({ name: sv.name, transport: sv.transport, url: sv.url, command: sv.command, args: sv.args, enabled: t.checked, read_tools: sv.read_tools, high_tools: sv.high_tools, disabled_tools: sv.disabled_tools }) });
        return reloadTools();
      }
      if (t.dataset.apiOn) { await call(`/apis/${t.dataset.apiOn}`, { method: 'PATCH', body: JSON.stringify({ enabled: t.checked }) }); return reloadTools(); }
    } catch (err) { alert(err.message); reloadTools(); }
  }
  async function toolsSubmit(e) {
    e.preventDefault();
    const f = e.target, btn = f.querySelector('[type=submit]'), call = (path, opts) => tapi(`/workspaces/${T.id}` + path, opts);
    btn.disabled = true;
    try {
      if (f.dataset.form === 'server') {
        await call('/servers', { method: 'POST', body: JSON.stringify({ name: f.name.value.trim(), transport: f.transport.value, url: f.url.value.trim(), command: f.command?.value.trim() || '', args: (f.args?.value || '').split('\n').map(x => x.trim()).filter(Boolean), headers: headerLines(f.headers.value) }) });
      } else {
        const headers = headerLines(f.headers.value);
        f.querySelectorAll('[data-drop-header]:checked').forEach(c => { if (!(c.dataset.dropHeader in headers)) headers[c.dataset.dropHeader] = ''; });
        const endpoints = [...f.querySelectorAll('.tl-ep')].map(c => ({ name: c.querySelector('[name=ename]').value.trim(), method: c.querySelector('[name=method]').value, path: c.querySelector('[name=path]').value.trim(), kind: c.querySelector('[name=kind]').value, description: c.querySelector('[name=description]').value.trim(), params: parseParams(c.querySelector('[name=params]').value) }));
        const payload = JSON.stringify({ name: f.name.value.trim(), base_url: f.base_url.value.trim(), headers, endpoints });
        await (f.dataset.aid ? call(`/apis/${f.dataset.aid}`, { method: 'PATCH', body: payload }) : call('/apis', { method: 'POST', body: payload }));
      }
      await reloadTools();
    } catch (err) { alert(err.message); btn.disabled = false; }
  }

  const chipToggle = (root) => root.querySelectorAll('[data-g]').forEach(b => b.onclick = () => b.setAttribute('aria-pressed', String(b.getAttribute('aria-pressed') !== 'true')));

  function addMemberPopup() {
    modal('Add a member', `<form class="mb">
      <div class="grid2"><label class="fld"><span>Name</span><input class="t-in" name="name" required maxlength="40" placeholder="e.g. Finance Reviewer"></label>
      <label class="fld"><span>Model</span><select class="t-in" name="model">${profileOptions(T.meta.default_profile)}</select></label></div>
      <label class="fld"><span>Role, in your words</span><input class="t-in" name="role" maxlength="300" placeholder="e.g. Checks approval limits against company policy"></label>
      <div class="fld"><span>Start from</span><div class="rowf">${T.meta.roles.map(r => `<button type="button" class="chip" data-idea="${esc(r.name)}">${esc(r.name)}</button>`).join('')}</div></div>
      <label class="fld"><span>Instructions</span><textarea class="t-in" name="instructions" rows="3" maxlength="4000" placeholder="What it works on, what it must not touch, how it reports"></textarea></label>
      <div class="fld"><span>Can</span><div class="rowf">${groupChips(['read'])}</div><small class="muted">What it can do comes only from these choices, never from its name or role.</small></div>
      <div class="err" role="alert" hidden></div>
      <div class="mf"><button type="button" class="btn" data-close>Cancel</button><button type="submit" class="btn primary">Add member</button></div></form>`, (add) => {
      chipToggle(add);
      add.querySelectorAll('[data-idea]').forEach(b => b.onclick = () => {
        const r = T.meta.roles.find(x => x.name === b.dataset.idea);
        if (!add.name.value) add.name.value = r.name; add.role.value = r.role;
        add.querySelectorAll('[data-g]').forEach(c => c.setAttribute('aria-pressed', String(r.groups.includes(c.dataset.g))));
      });
      add.querySelector('[data-close]').onclick = closeModal;
      add.onsubmit = async (e) => {
        e.preventDefault();
        const btn = add.querySelector('[type=submit]'); btn.disabled = true;
        const body = { name: add.name.value.trim(), role: add.role.value.trim(), instructions: add.instructions.value.trim(), model: add.model.value, groups: [...add.querySelectorAll('[data-g][aria-pressed="true"]')].map(b => b.dataset.g) };
        try { const m = await post(`/workspaces/${T.id}/members`, body); closeModal(); T.sel.member = m.id; await loadView(); }
        catch (err) { const n = add.querySelector('.err'); n.textContent = err.message; n.hidden = false; btn.disabled = false; }
      };
      add.name.focus();
    });
  }

  function newTaskPopup() {
    modal('New task', `<form class="mb">
      <label class="fld"><span>Title</span><input class="t-in" name="title" required maxlength="200"></label>
      <label class="fld"><span>What it must produce</span><input class="t-in" name="expected_output"></label>
      <label class="fld"><span>Acceptance criteria, one per line</span><textarea class="t-in" name="acceptance" rows="3"></textarea></label>
      <div class="grid2"><label class="fld"><span>Give it to</span><select class="t-in" name="assignee_id"><option value="">The Leader decides</option>${T.ws.members.filter(m => !m.removed_at).map(m => `<option value="${m.id}">${esc(m.name)}</option>`).join('')}</select></label>
      <label class="fld"><span>Waits for (task numbers)</span><input class="t-in" name="depends_on" placeholder="e.g. 3, 4 · optional"></label></div>
      <div class="err" role="alert" hidden></div>
      <div class="mf"><button type="button" class="btn" data-close>Cancel</button><button type="submit" class="btn primary">Create task</button></div></form>`, (tf) => {
      tf.querySelector('[data-close]').onclick = closeModal;
      tf.onsubmit = async (e) => {
        e.preventDefault();
        const btn = tf.querySelector('[type=submit]'); btn.disabled = true;
        const nums = tf.depends_on.value.split(/[\s,]+/).filter(Boolean);
        const depends_on = nums.map(n => T.ws.tasks.find(t => t.num === n.replace('#', '') || String(t.id) === n.replace('#', ''))?.id).filter(Boolean);
        const body = { title: tf.title.value.trim(), expected_output: tf.expected_output.value.trim(), acceptance: tf.acceptance.value.split('\n').map(x => x.trim()).filter(Boolean), assignee_id: tf.assignee_id.value ? Number(tf.assignee_id.value) : null, depends_on };
        try { const t = await post(`/workspaces/${T.id}/tasks`, body); closeModal(); T.sel.task = t.id; await loadView(); }
        catch (err) { const n = tf.querySelector('.err'); n.textContent = err.message; n.hidden = false; btn.disabled = false; }
      };
      tf.title.focus();
    });
  }

  function tasksHtml() {
    if (T.sel.task && taskById(T.sel.task)) return taskViewHtml(taskById(T.sel.task));
    const tasks = T.ws.tasks, name = (id) => memberById(id)?.name || 'unassigned';
    const card = (t) => `<button type="button" class="tcard${T.sel.task === t.id ? ' on' : ''}" data-task="${t.id}"><b class="clamp2" title="${esc(t.title)}">#${esc(t.num)} ${esc(t.title)}</b><small class="clamp1">${esc(name(t.assignee_id))}${t.deps.length ? ' · after ' + t.deps.map(d => '#' + (taskById(d)?.num || d)).join(', ') : ''}${t.status === 'waiting' ? ' · waits on subtasks' : t.status === 'review' ? ' · in review' : ''}</small></button>`;
    const cancelled = tasks.filter(t => t.status === 'cancelled');
    return `<div class="tab-head"><span class="muted">Tasks come from the Leader, any member or you. A task starts on its own when the tasks it waits for are done. Click one to read it.</span><button type="button" class="btn primary" data-newtask>+ New task</button></div>
      <div class="board">${COLS.map(([label, sts]) => { const list = tasks.filter(t => sts.includes(t.status)); return `<div class="bcol"><div class="colh">${label} · ${list.length}</div>${list.map(card).join('') || '<div class="bempty">None</div>'}</div>`; }).join('')}</div>
      ${cancelled.length ? `<details class="t-cancelled"><summary>Cancelled · ${cancelled.length} <span class="muted">· not counted in progress</span></summary><div class="board">${cancelled.map(card).join('')}</div></details>` : ''}`;
  }
  function taskViewHtml(t) {
    const subs = T.ws.tasks.filter(x => x.parent_id === t.id), m = memberById(t.assignee_id);
    const sec = (title, inner) => inner ? `<section class="tv-sec"><h3>${title}</h3>${inner}</section>` : '';
    const link = (id) => { const x = taskById(id); return x ? `<button type="button" class="chip" data-task="${x.id}">#${esc(x.num)} ${esc(x.title.slice(0, 40))}${x.title.length > 40 ? '…' : ''} · ${esc(STATUS_WORD[x.status])}</button>` : ''; };
    return `<div class="tv-top"><button type="button" class="back-btn" data-tasks-back><svg aria-hidden="true"><use href="#i-chev"/></svg>All tasks</button><span class="muted">Task #${esc(t.num)} · created by ${esc(t.created_by)} · ${ago(t.created)}</span></div>
      <div class="tv-head"><h2>${esc(t.title)}</h2><div class="rowf"><span class="tst ${t.status}">${esc(STATUS_WORD[t.status] || t.status)}</span>
        <span class="muted">${m ? `${esc(m.name)} · ${esc(m.role)}` : 'Unassigned'}</span>${m ? `<button type="button" class="sm" data-open-member="${m.id}">Open ${esc(m.name)}</button>` : ''}</div></div>
      ${t.deps.length ? sec('Waits for', `<div class="rowf">${t.deps.map(link).join('')}</div>`) : ''}
      ${sec('Description', t.description ? `<div class="prose">${md(t.description)}</div>` : '')}
      ${sec('What it must produce', t.expected_output ? `<div class="prose">${md(t.expected_output)}</div>` : '')}
      ${sec('Acceptance criteria', t.acceptance.length ? `<ul class="tv-ac">${t.acceptance.map(a => `<li>${esc(a)}</li>`).join('')}</ul>` : '')}
      ${sec('Result', t.result ? `<div class="prose">${md(deloop(t.result))}</div>` : '')}
      ${sec(`Subtasks · ${subs.length}`, subs.length ? `<div class="rowf">${subs.map(s => link(s.id)).join('')}</div>` : '')}
      ${!t.description && !t.expected_output && !t.acceptance.length && !t.result ? '<div class="muted">No description yet.</div>' : ''}`;
  }

  // Artifacts: a list to pick from, and a reading view for one, with its versions. The right panel holds the facts,
  // the outline of headings and the version history.
  const ART_STATUS = { approved: 'done', draft: 'review', rejected: 'blocked', superseded: 'backlog' };
  function artifactsHtml() {
    if (T.sel.artifact) return artifactViewHtml();
    if (!T.ws.artifacts.length) return '<div class="rv-empty">Deliverables appear here as members write them: research, requirements, architecture, data models, test reports and more, with versions and approval.</div>';
    const list = [...T.ws.artifacts].sort((a, b) => (b.created || 0) - (a.created || 0));
    return `<div class="muted" style="font-size:12.5px">${list.length} document${list.length > 1 ? "s" : ""} the team wrote. Open one to read it; every version is kept.</div><div class="art-list">${list.map(a => `
      <button type="button" class="art-row" data-artifact="${esc(a.key)}"><span class="ic">${icon('file')}</span>
        <span class="tx"><b class="clamp1" title="${esc(a.title)}">${esc(a.title)}</b><span class="clamp1">${esc(a.summary || '')}</span></span>
        <span class="meta"><span class="chip">${esc(a.kind.replace('_', ' '))}</span><span class="tst ${ART_STATUS[a.status] || ''}">${esc(a.status)}</span><span class="v">v${a.version} · ${esc(a.author)} · ${ago(a.created)}</span></span></button>`).join('')}</div>`;
  }
  function currentArt() {
    const versions = T.arts.get(T.sel.artifact), head = T.ws.artifacts.find(a => a.key === T.sel.artifact);
    if (versions?.length && head && head.version !== versions[0].version) { T.arts.delete(T.sel.artifact); return null; }  // a new version came in
    return versions ? { versions, v: versions.find(x => x.version === T.artVersion) || versions[0] } : null;
  }
  function artifactViewHtml() {
    const cur = currentArt();
    if (!cur) { loadArtifact(T.sel.artifact); return '<div class="muted">Loading…</div>'; }
    const v = cur.v, latest = cur.versions[0];
    const tasks = (v.task_ids || []).map(id => taskById(id)).filter(Boolean);
    return `<div class="tv-top"><button type="button" class="back-btn" data-arts-back><svg aria-hidden="true"><use href="#i-chev"/></svg>All artifacts</button>
        <span class="muted">${esc(v.kind.replace('_', ' '))} · v${v.version}${v.version !== latest.version ? ` · an older version (latest is v${latest.version})` : ''}</span></div>
      <div class="tv-head"><h2>${esc(v.title)}</h2>
        <div class="rowf"><span class="tst ${ART_STATUS[v.status] || ''}">${esc(v.status)}</span><span class="muted">${esc(v.author)} · ${ago(v.created)}</span>
        ${cur.versions.length > 1 ? `<select class="t-in" style="width:auto" data-artv aria-label="Version">${cur.versions.map(x => `<option value="${x.version}"${x.version === v.version ? ' selected' : ''}>v${x.version} · ${esc(x.status)}</option>`).join('')}</select>` : ''}
        ${tasks.map(t => `<button type="button" class="chip" data-art-task="${t.id}">#${esc(t.num)} ${esc(t.title.slice(0, 32))}${t.title.length > 32 ? '…' : ''}</button>`).join('')}</div>
        ${v.summary ? `<p class="art-sum">${esc(v.summary)}</p>` : ''}</div>
      <article class="prose art-body" id="tArtBody">${md(v.body || '')}</article>`;
  }
  async function loadArtifact(key) {
    if (T.loadingArt === key) return; T.loadingArt = key;
    const ids = (x) => Array.isArray(x) ? x : (() => { try { return JSON.parse(x || '[]'); } catch { return []; } })();
    try { T.arts.set(key, (await tapi(`/workspaces/${T.id}/artifacts/${encodeURIComponent(key)}`)).map(v => ({ ...v, task_ids: ids(v.task_ids) }))); }
    catch { T.arts.set(key, []); } finally { T.loadingArt = null; }
    if (T.tab === 'artifacts' && T.sel.artifact === key) { paintTab(); paintInsp(); }
  }
  function artPanel() {
    const cur = currentArt(); if (!cur || !cur.v) return box('Artifact', '<div class="muted">Loading…</div>');
    const v = cur.v;
    const heads = [...($('tArtBody')?.querySelectorAll('h1, h2, h3') || [])];
    const facts = box('Details', line('Type', v.kind.replace('_', ' ')) + line('Status', v.status) + line('Version', `v${v.version} of ${cur.versions.length}`) + line('Author', v.author) + line('Written', ago(v.created)) + line('Length', `${Math.max(1, Math.round((v.body || '').split(/\s+/).length / 230))} min read`));
    const outline = heads.length > 1 ? box('Contents', `<nav class="art-toc">${heads.map((h, i) => `<button type="button" class="${h.tagName.toLowerCase()}" data-toc="${i}" title="${esc(h.textContent)}">${esc(h.textContent)}</button>`).join('')}</nav>`) : '';
    const versions = box(`Versions · ${cur.versions.length}`, cur.versions.map(x => `<button type="button" class="art-ver${x.version === v.version ? ' on' : ''}" data-artver="${x.version}"><b>v${x.version}</b><span class="tst ${ART_STATUS[x.status] || ''}">${esc(x.status)}</span><span class="muted">${esc(x.author)} · ${ago(x.created)}</span></button>`).join(''));
    return facts + outline + versions;
  }

  function dayLabel(sec) {
    const d = new Date(sec * 1000), t = new Date(); t.setHours(0, 0, 0, 0);
    const diff = Math.round((t - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 864e5);
    return diff === 0 ? 'Today' : diff === 1 ? 'Yesterday' : d.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' });
  }
  const clock = (sec) => new Date(sec * 1000).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });

  // Actions: every call of a tool that acts outside this app (connected tools in the "act" group), newest first,
  // with who asked, the arguments, the result and who approved it.
  function actionsHtml() {
    if (!T.changes) { loadChanges(); return '<div class="muted">Loading actions…</div>'; }
    const f = T.chgFilter, members = [...new Set(T.changes.map(c => c.member))];
    const head = `<div class="cv-bar"><select class="t-in" style="width:auto" data-chgmember><option value="">Every member</option>${members.map(n => `<option${f.member === n ? ' selected' : ''}>${esc(n)}</option>`).join('')}</select>
      <span class="muted">Each of these was approved by you before it ran.</span></div>`;
    const shown = T.changes.filter(c => !f.member || c.member === f.member);
    if (!shown.length) return head + '<div class="rv-empty">When a member uses a connected tool that changes something outside this app, the call is listed here with its result.</div>';
    let day = '', html = head + '<div class="panel">';
    for (const c of shown) {
      const d = dayLabel(c.created); if (d !== day) { day = d; html += `<div class="day in">${esc(d)}</div>`; }
      html += actionRow(c);
    }
    html += '</div>';
    return html + `<div class="cv-more">${T.chgMore ? (T.loadingChanges ? '<span class="muted">Loading older actions…</span>' : '<button type="button" class="sm" data-morechg>Load older actions</button>') : `<span class="muted">${T.changes.length} actions · that is all</span>`}</div>`;
  }
  function actionRow(c, short = false) {
    if (short) return `<div class="chg"><span class="ic">${c.ok ? '✓' : '✗'}</span><span class="tx"><b title="${esc(c.label)}">${esc(c.label)}</b><span>${esc(c.member)} · ${ago(c.created)}</span></span></div>`;
    let args = c.args; try { args = JSON.stringify(JSON.parse(c.args), null, 2); } catch {}
    const run = c.run_id ? T.ws.runs.find(r => r.id === c.run_id) : null, task = run?.task_id ? taskById(run.task_id) : null;
    return `<details class="act-row"><summary><span class="${c.ok ? 'ok' : 'no'}">${c.ok ? '✓' : '✗'}</span><span class="tm">${clock(c.created)}</span><b>${esc(c.label)}</b><span class="muted">${esc(c.member)}${task ? ` · #${esc(task.num)} ${esc(task.title)}` : ''}${c.approved_by ? ' · approved by ' + esc(c.approved_by) : ''}</span></summary>
      <div class="act-body"><div class="muted">Tool <code>${esc(c.tool)}</code> · ${esc(c.source)}</div><pre>${esc(args)}</pre><div class="muted">Result</div><pre>${esc(c.result)}</pre></div></details>`;
  }
  async function loadChanges() {
    if (T.loadingChanges) return; T.loadingChanges = true;
    try { T.changes = await tapi(`/workspaces/${T.id}/actions?limit=100`); T.chgMore = T.changes.length >= 100; } catch (e) { T.changes = []; T.chgMore = false; } finally { T.loadingChanges = false; }
    if (T.tab === 'actions') paintTab(); paintInsp();
  }
  async function moreChanges() {
    if (T.loadingChanges || !T.chgMore || !T.changes?.length) return;
    T.loadingChanges = true; const id = T.id;
    try {
      const page = await tapi(`/workspaces/${id}/actions?limit=100&before=${T.changes[T.changes.length - 1].id}`);
      if (id !== T.id) return;
      T.changes = T.changes.concat(page); T.chgMore = page.length >= 100;
    } catch (e) { T.chgMore = false; } finally { T.loadingChanges = false; }
    if (T.tab === 'actions') { const s = $('tScroll'), top = s.scrollTop; paintTab(); s.scrollTop = top; }
  }

  // Records: the team's structured results, a table per record set, with search, paging, history and CSV export.
  const recApi = (path, opts) => api(`/workspaces/${T.id}/records${path}`, opts);
  function readFields(node) {
    return [...node.querySelectorAll('.prow.rf')].map(r => ({
      name: r.querySelector('.name').value.trim(), type: r.querySelector('.ftype').value, description: r.querySelector('.role').value.trim(),
      required: r.querySelector('.freq').checked, options: (r.querySelector('.fopts')?.value || '').split(',').map(x => x.trim()).filter(Boolean),
    })).filter(x => x.name);
  }
  function recordsHtml() {
    const sets = T.ws.records;
    if (!sets.length) return `<div class="rv-head"><div><b>Records</b><span>Structured results the team saves: findings, vendors, risks, anything with the same fields per row. Other systems read them through the API or this app's MCP server.</span></div></div>
      <div class="rv-empty">No record set yet. The Leader proposes one when the work produces structured results, or create one yourself.</div>${newSetForm()}`;
    if (!T.recSet || !sets.some(s => s.slug === T.recSet)) T.recSet = sets[0].slug;
    const s = sets.find(x => x.slug === T.recSet), p = T.recPage;
    if (!p || p.set !== s.slug) loadRecords();
    const head = `<div class="cv-bar"><div class="seg" role="group" aria-label="Record set">${sets.map(x => `<button type="button" data-recset="${esc(x.slug)}" aria-pressed="${x.slug === s.slug}">${esc(x.name)} <span class="n">${x.rows}</span></button>`).join('')}</div>
      <input class="t-in" style="width:200px" data-recsearch placeholder="Search rows" value="${esc(T.recSearch)}" aria-label="Search rows">
      <a class="sm btn" href="${BASE}/workspaces/${T.id}/records/${encodeURIComponent(s.slug)}/export.csv">Export CSV</a><button type="button" class="sm" data-newset>New record set</button></div>
      ${s.description ? `<div class="muted" style="margin:0 0 8px">${esc(s.description)}</div>` : ''}`;
    const extra = T.newSet ? newSetForm() : '';
    if (!p || p.set !== s.slug) return head + '<div class="muted">Loading rows…</div>' + extra;
    if (!p.rows.length) return head + `<div class="rv-empty">${T.recSearch ? 'No rows match.' : 'No rows yet. Members with the report group add them as they work.'}</div>` + extra;
    const cell = (f, v) => v === null || v === undefined ? '' : f.type === 'url' ? `<a href="${esc(v)}" target="_blank" rel="noopener noreferrer">${esc(v)}</a>` : Array.isArray(v) ? v.map(x => `<span class="chip">${esc(x)}</span>`).join(' ') : typeof v === 'object' ? `<code>${esc(JSON.stringify(v))}</code>` : typeof v === 'boolean' ? (v ? 'yes' : 'no') : esc(String(v));
    // Each column is as wide as its kind of value needs (short values on one line, text at a readable width); a long
    // value shows its first lines here and in full in the row's panel. Wider than the page: the table scrolls.
    const kind = f => ['number', 'integer', 'boolean', 'date', 'datetime', 'choice'].includes(f.type) ? 'short' : f.type === 'url' || f.type === 'email' ? 'link' : f.type === 'long_text' || f.type === 'json' ? 'long' : 'text';
    const table = `<div class="rec-wrap"><table class="rec"><thead><tr><th>#</th>${s.fields.map(f => `<th class="k-${kind(f)}" title="${esc(f.description || f.type)}">${esc(f.name)}</th>`).join('')}<th>By</th><th>Updated</th></tr></thead><tbody>
      ${p.rows.map(r => `<tr data-recrow="${r.id}"${T.sel.row === r.id ? ' class="on"' : ''}><td>${r.id}</td>${s.fields.map(f => `<td class="k-${kind(f)}"><div class="cv">${cell(f, r[f.name])}</div></td>`).join('')}<td class="k-short">${esc(r._meta.updated_by)}</td><td class="k-short">${ago(r._meta.updated)}${r._meta.version > 1 ? ` · v${r._meta.version}` : ''}</td></tr>`).join('')}</tbody></table></div>`;
    const pager = `<div class="cv-more"><span class="muted">${p.offset + 1}–${p.offset + p.rows.length} of ${p.total}</span>${p.offset ? '<button type="button" class="sm" data-recprev>Previous</button>' : ''}${p.offset + p.rows.length < p.total ? '<button type="button" class="sm" data-recnext>Next</button>' : ''}</div>`;
    return head + table + pager + extra;
  }
  function newSetForm() {
    const row = `<div class="prow rf"><input class="t-in name" placeholder="field_name" aria-label="Field name"><select class="t-in ftype" aria-label="Type">${(T.meta?.record_types || ['text']).map(t => `<option>${t}</option>`).join('')}</select><input class="t-in role" placeholder="What it holds" aria-label="Description"><label class="muted" style="font-size:12px;display:flex;gap:4px;align-items:center"><input type="checkbox" class="freq">required</label><input class="t-in fopts" placeholder="choices, comma separated" aria-label="Choices (for a choice field)"><button type="button" class="sm" data-drop title="Leave out">✕</button></div>`;
    return `<form class="form" id="tNewSet" style="margin-top:12px;padding:12px"><b>New record set</b>
      <label class="fld"><span>Name</span><input class="t-in" name="name" placeholder="e.g. Findings" required></label>
      <label class="fld"><span>Description</span><input class="t-in" name="description" placeholder="What one row is"></label>
      <div class="muted" style="font-size:12px">Fields</div><div id="tSetFields">${row}${row}</div>
      <div class="acts"><button type="button" class="btn" data-setfield>+ Field</button>${T.ws.records.length ? '<button type="button" class="btn" data-cancelset>Cancel</button>' : ''}<button type="submit" class="btn primary">Create</button></div></form>`;
  }
  async function loadRecords(offset = 0) {
    if (T.loadingRecs) return; T.loadingRecs = true;
    const set = T.recSet;
    try {
      const q = new URLSearchParams({ limit: 50, offset, order: '-updated' }); if (T.recSearch) q.set('search', T.recSearch);
      T.recPage = { ...(await recApi(`/${encodeURIComponent(set)}/rows?${q}`)), set, offset };
    } catch (e) { T.recPage = { set, rows: [], total: 0, offset: 0 }; } finally { T.loadingRecs = false; }
    if (T.tab === 'records') { paintTab(); paintInsp(); }
  }
  function bindRecords() {
    const f = $('tNewSet'); if (!f) return;
    const drops = () => f.querySelectorAll('[data-drop]').forEach(b => b.onclick = () => b.closest('.prow').remove());
    drops();
    f.querySelector('[data-setfield]').onclick = () => { $('tSetFields').append(el(`<input class="t-in name" placeholder="field_name" aria-label="Field name"><select class="t-in ftype" aria-label="Type">${(T.meta?.record_types || ['text']).map(t => `<option>${t}</option>`).join('')}</select><input class="t-in role" placeholder="What it holds" aria-label="Description"><label class="muted" style="font-size:12px;display:flex;gap:4px;align-items:center"><input type="checkbox" class="freq">required</label><input class="t-in fopts" placeholder="choices, comma separated" aria-label="Choices (for a choice field)"><button type="button" class="sm" data-drop title="Leave out">✕</button>`, 'prow rf')); drops(); };
    const cancel = f.querySelector('[data-cancelset]'); if (cancel) cancel.onclick = () => { T.newSet = false; paintTab(); };
    f.onsubmit = async (e) => {
      e.preventDefault();
      try { const s = await recApi('', { method: 'POST', body: JSON.stringify({ name: f.name.value.trim(), description: f.description.value.trim(), fields: readFields(f) }) }); T.newSet = false; T.recSet = s.slug; T.recPage = null; await loadView(); }
      catch (err) { alert(err.message); }
    };
  }
  function recordPanel() {
    const p = T.recPage, r = p?.rows.find(x => x.id === T.sel.row); if (!r) return '';
    const s = T.ws.records.find(x => x.slug === p.set); if (!s) return '';
    // Each value in full, under its name: the table shows only the first lines of long text.
    const val = (f, v) => v === null || v === undefined || v === '' ? '<span class="muted">–</span>'
      : f.type === 'url' && /^https?:\/\//i.test(String(v)) ? `<a href="${esc(v)}" target="_blank" rel="noopener noreferrer">${esc(v)}</a>`
      : Array.isArray(v) ? v.map(x => `<span class="chip">${esc(typeof x === 'object' ? JSON.stringify(x) : x)}</span>`).join(' ')
      : typeof v === 'object' ? `<code>${esc(JSON.stringify(v, null, 2))}</code>` : typeof v === 'boolean' ? (v ? 'yes' : 'no') : esc(String(v));
    const field = (f, v) => `<div class="fld"><span class="k" title="${esc(f.description || f.type)}">${esc(f.name)}</span><div class="v">${val(f, v)}</div></div>`;
    return box(`Row #${r.id}`, s.fields.map(f => field(f, r[f.name])).join('') + line('Added by', r._meta.created_by) + line('Changed by', r._meta.updated_by) + line('Version', r._meta.version) + line('Updated', ago(r._meta.updated))) +
      `<div class="box" id="tRowHist"><h4><span>History</span></h4><div class="muted">Loading…</div></div>`;
  }
  async function loadRowHistory(id) {
    const p = T.recPage; if (!p) return;
    const h = await recApi(`/${encodeURIComponent(p.set)}/rows/${id}/history`).catch(() => []);
    const b = $('tRowHist'); if (!b || T.sel.row !== id) return;
    b.innerHTML = `<h4><span>History · ${h.length}</span></h4>` + h.slice().reverse().map(v => `<div class="chg"><span class="tx"><b>v${v.version} · ${esc(v.action)}</b><span>${esc(v.by)}${v.run_id ? ' · run #' + v.run_id : ''} · ${ago(v.at)}</span></span></div>`).join('');
  }

  const EV_KIND = { run: 'Run', task: 'Task', stage: 'Stage', member: 'Team', records: 'Records', tools: 'Tools', remote: 'Remote' };
  function activityHtml() {
    if (!T.activity) loadActivity();
    const running = T.ws.runs.filter(r => ['running', 'queued', 'waiting'].includes(r.status));
    let html = `<div class="cv-bar"><select class="t-in" style="width:auto" data-filter="member"><option value="">Every member</option>${T.ws.members.map(m => `<option${T.actFilter.member === m.name ? ' selected' : ''}>${esc(m.name)}</option>`).join('')}</select>
      <select class="t-in" style="width:auto" data-filter="type"><option value="">Every kind</option>${Object.entries(EV_KIND).map(([k, l]) => `<option value="${k}"${T.actFilter.type === k ? ' selected' : ''}>${l}</option>`).join('')}</select>
      <span class="muted">Click a run for its details.</span></div>`;
    if (running.length) html += `<div class="panel"><h2>Now · ${running.length}</h2>${running.map(runLine).join('')}</div>`;
    if (!T.activity) return html + '<div class="muted">Loading activity…</div>';
    if (!T.activity.length) return html + '<div class="rv-empty">No activity yet.</div>';
    let day = '';
    html += '<div class="panel tl">';
    for (const e of T.activity) {
      const d = dayLabel(e.created); if (d !== day) { html += `<div class="day in">${esc(d)}</div>`; day = d; }
      const bad = /failed|error/i.test(e.text), ok = /^(done|finished)|: done$/i.test(e.text);
      html += `<div class="tl-row${e.run_id ? ' pick' : ''}${T.sel.run && e.run_id === T.sel.run ? ' on' : ''}"${e.run_id ? ` data-evrun="${e.run_id}"` : ''}><span class="tm">${clock(e.created)}</span><span class="kd ${e.type}${bad ? ' bad' : ok ? ' ok' : ''}">${esc(EV_KIND[e.type] || e.type)}</span><b title="${esc(e.member || '')}">${esc(e.member || '')}</b><span class="clamp1" title="${esc(e.text)}">${esc(e.text)}</span></div>`;
    }
    html += '</div>';
    return html + `<div class="cv-more">${T.actMore ? (T.loadingAct ? '<span class="muted">Loading older activity…</span>' : '<button type="button" class="sm" data-moreact>Load older activity</button>') : '<span class="muted">That is all</span>'}</div>`;
  }
  async function loadActivity() {
    if (T.loadingAct) return; T.loadingAct = true;
    const q = new URLSearchParams(Object.entries(T.actFilter).filter(([, v]) => v));
    try { T.activity = await tapi(`/workspaces/${T.id}/activity?${q}`); T.actMore = T.activity.length >= 80; } catch { T.activity = []; T.actMore = false; } finally { T.loadingAct = false; }
    if (T.tab === 'activity') paintTab();
  }
  async function moreActivity() {
    if (T.loadingAct || !T.actMore || !T.activity?.length) return;
    T.loadingAct = true; const id = T.id;
    const q = new URLSearchParams(Object.entries(T.actFilter).filter(([, v]) => v)); q.set('before', T.activity[T.activity.length - 1].id);
    try { const page = await tapi(`/workspaces/${id}/activity?${q}`); if (id !== T.id) return; T.activity = T.activity.concat(page); T.actMore = page.length >= 80; }
    catch { T.actMore = false; } finally { T.loadingAct = false; }
    if (T.tab === 'activity') { const s = $('tScroll'), top = s.scrollTop; paintTab(); s.scrollTop = top; }
  }
  async function selectRun(id) {
    T.sel.run = id;
    if (!T.ws.runs.some(r => r.id === id) && !T.runCache.has(id)) { try { T.runCache.set(id, await tapi(`/workspaces/${T.id}/runs/${id}`)); } catch { return; } }
    if (T.tab === 'activity') { const s = $('tScroll'), top = s.scrollTop; paintTab(); s.scrollTop = top; }
    paintInsp();
  }

  /* clicks inside the centre panel */
  $('tCol').addEventListener('click', async (e) => {
    const t = e.target;
    const om = t.closest('[data-open-member]'); if (om) return openAgent(Number(om.dataset.openMember));
    const mb = t.closest('[data-member]'); if (mb) { T.sel.member = Number(mb.dataset.member); paintTab(); paintInsp(); return; }
    const tk = t.closest('[data-task]'); if (tk) { T.sel.task = Number(tk.dataset.task); paintTab(); paintInsp(); $('tScroll').scrollTop = 0; return; }
    const ar = t.closest('[data-artifact]'); if (ar) { T.sel.artifact = ar.dataset.artifact; T.artVersion = null; paintTab(); paintInsp(); $('tScroll').scrollTop = 0; return; }
    if (t.closest('[data-arts-back]')) { T.sel.artifact = null; paintTab(); paintInsp(); $('tScroll').scrollTop = 0; return; }
    const at = t.closest('[data-art-task]'); if (at) { T.tab = 'tasks'; T.sel.task = Number(at.dataset.artTask); paint(); $('tScroll').scrollTop = 0; return; }
    const rn = t.closest('[data-run]'); if (rn) { if (T.tab !== 'activity') T.tab = 'activity', paint(); return selectRun(Number(rn.dataset.run)); }
    const er = t.closest('[data-evrun]'); if (er) return selectRun(Number(er.dataset.evrun));
    if (t.closest('[data-tasks-back]')) { T.sel.task = null; paintTab(); paintInsp(); $('tScroll').scrollTop = 0; return; }
    if (t.closest('[data-older]')) return loadOlder();
    const sm = t.closest('[data-steps]'); if (sm) { const k = sm.dataset.steps; T.stepOpen.has(k) ? T.stepOpen.delete(k) : T.stepOpen.add(k); groupSteps($('tConv')); return; }
    if (t.closest('[data-morechg]')) return moreChanges();
    const rset = t.closest('[data-recset]'); if (rset) { T.recSet = rset.dataset.recset; T.recPage = null; T.sel.row = null; paintTab(); paintInsp(); return; }
    const rrow = t.closest('[data-recrow]'); if (rrow && !t.closest('a')) { T.sel.row = Number(rrow.dataset.recrow); paintTab(); paintInsp(); return; }
    if (t.closest('[data-recnext]')) return loadRecords(T.recPage.offset + 50);
    if (t.closest('[data-recprev]')) return loadRecords(Math.max(0, T.recPage.offset - 50));
    if (t.closest('[data-newset]')) { T.newSet = true; paintTab(); $('tNewSet')?.scrollIntoView({ block: 'center' }); return; }
    if (t.closest('[data-moreact]')) return moreActivity();
    const cd = t.closest('[data-card]'); if (cd) return goCard(Number(cd.dataset.card));
    if (t.closest('[data-startadd]')) return addMemberPopup();
    if (t.closest('[data-newtask]')) return newTaskPopup();
    if (t.closest('[data-go-review]')) { T.tab = 'review'; paint(); $('tScroll').scrollTop = 0; return; }
  });
  const recSearch = debounce(() => { T.recPage = null; loadRecords(); }, 400);
  $('tCol').addEventListener('input', (e) => { const s = e.target.closest('[data-recsearch]'); if (s) { T.recSearch = s.value.trim(); recSearch(); } });
  $('tCol').addEventListener('change', (e) => {
    const av = e.target.closest('[data-artv]'); if (av) { T.artVersion = Number(av.value); paintTab(); paintInsp(); return; }
    const cm = e.target.closest('[data-chgmember]'); if (cm) { T.chgFilter.member = cm.value; paintTab(); return; }
    const f = e.target.closest('[data-filter]'); if (!f) return;
    T.actFilter[f.dataset.filter] = f.value; T.activity = null; paintTab();
  });
  function goCard(id) {
    T.tab = 'review'; paint();
    const n = $('card-' + id);
    if (n) { n.scrollIntoView({ block: 'center' }); n.classList.add('card-target'); setTimeout(() => n.classList.remove('card-target'), 1700); }
  }

  /* ---------------------------------------------------------------- right panel */
  function box(title, inner, action = '') { return `<div class="box"><h4><span>${esc(title)}</span>${action}</h4>${inner}</div>`; }
  function line(k, v) { return `<div class="line"><span class="k">${esc(k)}</span><span class="v" title="${esc(String(v))}">${esc(String(v))}</span></div>`; }

  function paintInsp() {
    if (!T.ws || T.agent) return;
    const w = T.ws.ws, parts = [];
    const tab = T.tab;
    if (tab === 'team' && T.sel.member && memberById(T.sel.member)) parts.push(memberPanel(memberById(T.sel.member)));
    else if (tab === 'tasks' && T.sel.task && taskById(T.sel.task)) { parts.push(taskPanel(taskById(T.sel.task))); }
    else if (tab === 'artifacts' && T.sel.artifact) parts.push(artPanel());
    else if (tab === 'activity' && T.sel.run) parts.push(runPanel(T.ws.runs.find(r => r.id === T.sel.run) || T.runCache.get(T.sel.run)));
    else if (tab === 'records' && T.sel.row && T.recPage?.rows.some(r => r.id === T.sel.row)) parts.push(recordPanel());
    else {
      const tasks = T.ws.tasks.filter(t => t.status !== 'cancelled'), done = tasks.filter(t => t.status === 'done').length;
      parts.push(box('Workspace', line('Stage', stageLabel(w.stage)) + line('Progress', `${done} of ${tasks.length} tasks`) +
        line('Working now', `${T.ws.members.filter(m => m.live).length} of ${w.max_runs}`) +
        `<div class="line"><span class="k" title="Auto: only actions outside this app ask you. Manual: saving records and artifacts asks too.">Approvals</span><select class="t-in" style="width:auto;margin-left:auto" data-ws="mode"><option value="auto"${w.mode === 'auto' ? ' selected' : ''}>Auto</option><option value="manual"${w.mode === 'manual' ? ' selected' : ''}>Manual</option></select></div>` +
        (T.remote?.linked ? `<div class="line"><span class="k">Remote control</span><span style="margin-left:auto">${remoteSwitch({ id: w.id, remote: w.remote })}</span></div>` : '') +
        `<div class="line"><span class="k">Members at once</span><select class="t-in" style="width:auto;margin-left:auto" data-ws="max_runs">${Array.from({ length: T.meta.max_runs }, (_, i) => i + 1).map(n => `<option${n === w.max_runs ? ' selected' : ''}>${n}</option>`).join('')}</select></div>` +
        `<div class="rowf" style="margin-top:8px"><button type="button" class="undo-btn" data-pause title="${w.paused ? 'Queued work runs, and tasks that were stopped pick up from their last saved step' : 'Every member stops now; nothing starts until you start it again'}">${w.paused ? 'Start again' : 'Stop all work'}</button><button type="button" class="undo-btn" data-delws>${icon('trash')}Delete</button></div>`));
      const open = T.ws.approvals.filter(a => a.status === 'open');
      if (open.length) parts.push(box(`Waiting for you · ${open.length}`, open.map(a => `<div class="chg"><span class="tx"><b>${esc(a.requested_by)}</b><span class="clamp3" title="${esc(a.summary)}">${esc(a.summary)}</span></span><button type="button" class="sm" data-card="${a.id}">Open</button></div>`).join('')));
      const nTools = Number(T.ws.connected || 0);
      parts.push(box('Tools', `<div class="muted" style="font-size:13px">${nTools ? `${nTools} connected here` : 'Built-in tools only'}. Add MCP servers and APIs for this workspace, or turn on a tool pack.</div><div class="rowf" style="margin-top:8px"><button type="button" class="undo-btn" data-tools>${icon('plus')}Manage tools</button></div>`));
      const RULES = [['ask', 'Ask me'], ['allow', 'Allow'], ['block', 'Block']];
      const ruleSel = (tool, value, withDefault) => `<select class="t-in" style="width:auto;margin-left:auto" data-rule="${esc(tool)}" aria-label="Rule">${withDefault ? `<option value=""${value === '' ? ' selected' : ''}>Default</option>` : ''}${RULES.map(([v, l]) => `<option value="${v}"${v === value ? ' selected' : ''}>${l}</option>`).join('')}</select>`;
      const acts = T.ws.acts || [];
      parts.push(box('Outside actions', `<div class="line"><span class="k">Default</span>${ruleSel('*', T.ws.default_rule || 'ask', false)}</div>`
        + acts.map(t => `<div class="line"><span class="k" title="${esc(t.name)}">${esc(t.label)}${t.risk === 'high' ? ' <span class="chip">high risk</span>' : ''}</span>${ruleSel(t.name, t.own ? t.rule : '', true)}</div>`).join('')
        + `<div class="muted" style="font-size:12px;margin-top:4px">${acts.length ? 'Ask me: a card before each call. Allow: runs without asking, still logged under Actions. Block: members never get it.' : 'No tool here acts outside this app yet: add one with Manage tools above.'}</div>`));
    }
    if (tab !== 'actions' && tab !== 'activity' && tab !== 'records' && !(tab === 'artifacts' && T.sel.artifact)) parts.push(recentChanges());
    insp.innerHTML = parts.join('');
  }

  function recentChanges() {
    const member = T.tab === 'team' && T.sel.member ? memberById(T.sel.member) : null;
    const task = T.tab === 'tasks' && T.sel.task ? taskById(T.sel.task) : null;
    if (!T.changes) { loadChanges(); return ''; }
    const runIds = task ? new Set(T.ws.runs.filter(r => r.task_id === task.id).map(r => r.id)) : null;
    const list = T.changes.filter(c => (!member || c.member_id === member.id) && (!runIds || runIds.has(c.run_id))).slice(0, 5);
    if (!T.changes.length) return '';
    return box(task ? 'Actions for this task' : member ? `${member.name}'s actions` : 'Recent actions', list.map(c => actionRow(c, true)).join('') || '<div class="muted">None yet.</div>', `<button type="button" class="sm" data-allchanges>All actions</button>`);
  }

  function memberPanel(m) {
    const [st] = memberStatus(m), t = memberTask(m);
    const editing = T.editMember === m.id;
    const inner = line('Role', m.role) + line('Model', profileLabel(m.profile)) + line('Can', (m.groups || []).map(g => (T.meta.groups.find(x => x.id === g) || {}).label || g).join(', ') + (m.is_lead ? ', Coordinate' : '')) +
      line('Status', st) + line('Task', t ? `#${t.num} ${t.title}` : 'No task yet') + line('Runs', m.runs) + line('Tokens', fmtK(Number(m.tokens))) + line('Origin', origin(m)) +
      (m.instructions ? `<div class="muted" style="margin-top:6px;white-space:pre-wrap">${esc(m.instructions)}</div>` : '') +
      `<div class="rowf" style="margin-top:8px"><button type="button" class="btn primary" data-open-member="${m.id}" style="padding:4px 10px">Open conversation</button>${m.removed_at ? '' : `<button type="button" class="undo-btn" data-editm>${icon('edit')}Edit</button>${m.is_lead ? '' : `<button type="button" class="undo-btn" data-rmm>${icon('trash')}Remove</button>`}`}</div>`;
    const form = editing ? `<form class="form" id="tEditMember" style="margin-top:8px;padding:10px"><label class="fld"><span>Role</span><input class="t-in" name="role" value="${esc(m.role)}"></label>
      <label class="fld"><span>Instructions</span><textarea class="t-in" name="instructions" rows="3">${esc(m.instructions)}</textarea></label>
      <label class="fld"><span>Model</span><select class="t-in" name="model">${profileOptions(m.profile)}</select></label>
      ${m.is_lead ? '' : `<div class="rowf">${groupChips(m.groups)}</div>`}<div class="acts"><button type="button" class="btn" data-canceledit>Cancel</button><button type="submit" class="btn primary">Save</button></div></form>` : '';
    return box(m.name, inner + form);
  }

  function taskPanel(t) {
    const members = T.ws.members.filter(m => !m.removed_at);
    const acts = (t.status !== 'cancelled' && t.status !== 'done' ? '<button type="button" class="undo-btn" data-tstatus="cancelled">Cancel task</button>' : '<button type="button" class="undo-btn" data-tstatus="backlog">Reopen</button>') +
      (t.status === 'blocked' || t.status === 'review' ? '<button type="button" class="undo-btn" data-tstatus="backlog">Retry</button><button type="button" class="undo-btn" data-tstatus="done">Mark done</button>' : '');
    return box(`Task #${t.num}`, line('Status', STATUS_WORD[t.status] || t.status) +
      `<div class="line"><span class="k">Assignee</span><select class="t-in" style="width:auto;max-width:62%;margin-left:auto" data-assign><option value="">Unassigned</option>${members.map(m => `<option value="${m.id}"${m.id === t.assignee_id ? ' selected' : ''}>${esc(m.name)}</option>`).join('')}</select></div>` +
      line('Waits for', t.deps.map(d => '#' + (taskById(d)?.num || d)).join(', ') || 'nothing') + line('Created by', t.created_by) +
      `<div class="rowf" style="margin-top:8px">${acts}</div>`) +
      `<div class="box" id="tTaskMore"><h4><span>Comments and runs</span></h4><div class="muted">Loading…</div></div>`;
  }

  function runPanel(r) {
    if (!r) return '';
    const m = memberById(r.member_id), t = r.task_id ? taskById(r.task_id) : null;
    const dur = r.started ? Math.round(((r.ended || Date.now() / 1000) - r.started)) : 0;
    return box(`Run #${r.id}`, line('Member', m?.name || '?') + line('Task', t ? `#${t.num} ${t.title}` : '–') + line('Status', r.status) + line('Attempt', r.attempt) +
      line('Steps', r.steps) + line('Duration', dur >= 60 ? `${Math.floor(dur / 60)}m ${dur % 60}s` : `${dur}s`) + line('Tokens', fmtK(Number(r.tokens))) +
      (r.error ? `<div style="margin-top:6px;color:var(--bad);white-space:pre-wrap">${esc(r.error)}</div>` : '') +
      `<div class="rowf" style="margin-top:8px"><button type="button" class="btn primary" style="padding:4px 10px" data-open-member="${r.member_id}">Open conversation</button>${['running', 'queued', 'waiting'].includes(r.status) ? `<button type="button" class="undo-btn" data-cancelrun="${r.id}">Stop</button>` : ''}</div>`);
  }

  async function loadTaskMore(id) {
    const d = await tapi(`/workspaces/${T.id}/tasks/${id}`).catch(() => null);
    const b = $('tTaskMore'); if (!b || !d || T.sel.task !== id) return;
    const dot = (s) => ({ running: 'run', waiting: 'wait', done: 'ok', failed: 'bad' }[s] || '');
    b.innerHTML = `<h4><span>Comments · ${d.comments.length}</span></h4>
      <div class="cm-list">${d.comments.map(c => `<div class="cm"><div class="cm-h"><b>${esc(c.sender)}</b><span>${ago(c.created)}</span></div><div class="prose">${md(c.body)}</div></div>`).join('') || '<div class="muted">No comments yet.</div>'}</div>
      <form id="tComment" class="cm-form"><input class="t-in" name="text" placeholder="Add a comment" aria-label="Add a comment"><button class="sm" type="submit">Add</button></form>
      <h4 style="margin-top:12px"><span>Runs · ${d.runs.length}</span></h4>
      ${d.runs.map(r => `<div class="rrow"><span class="dot ${dot(r.status)}"></span><span class="tx"><b>${esc(memberById(r.member_id)?.name || '?')}</b><span>${esc(r.status)}${r.attempt > 1 ? ' · try ' + r.attempt : ''} · ${r.steps} steps · ${fmtK(Number(r.tokens))} tokens · ${ago(r.started || r.ended)}</span></span><button type="button" class="sm" data-open-member="${r.member_id}">Open</button></div>`).join('') || '<div class="muted">No runs yet.</div>'}`;
    $('tComment').onsubmit = async (e) => { e.preventDefault(); const text = e.target.text.value.trim(); if (!text) return; await post(`/workspaces/${T.id}/tasks/${id}/comments`, { text }); loadTaskMore(id); };
  }

  const _paintInsp = paintInsp;
  paintInsp = function () { _paintInsp(); if (T.tab === 'tasks' && T.sel.task && $('tTaskMore')) loadTaskMore(T.sel.task); if (T.tab === 'records' && T.sel.row && $('tRowHist')) loadRowHistory(T.sel.row); bindInsp(); };

  function bindInsp() {
    const em = $('tEditMember');
    if (em) {
      em.querySelectorAll('[data-g]').forEach(b => b.onclick = () => b.setAttribute('aria-pressed', String(b.getAttribute('aria-pressed') !== 'true')));
      em.querySelector('[data-canceledit]').onclick = () => { T.editMember = null; paintInsp(); };
      em.onsubmit = async (e) => {
        e.preventDefault();
        const chips = [...em.querySelectorAll('[data-g]')];
        try { await patch(`/workspaces/${T.id}/members/${T.sel.member}`, { role: em.role.value, instructions: em.instructions.value, model: em.model.value, groups: chips.length ? chips.filter(b => b.getAttribute('aria-pressed') === 'true').map(b => b.dataset.g) : null }); T.editMember = null; await loadView(); }
        catch (err) { alert(err.message); }
      };
    }
  }

  insp.addEventListener('click', async (e) => {
    const t = e.target;
    const om = t.closest('[data-open-member]'); if (om) return openAgent(Number(om.dataset.openMember));
    const rsw = t.closest('[data-remote]'); if (rsw) return setRemote(rsw.dataset.remote, rsw.getAttribute('aria-checked') !== 'true');
    const cd = t.closest('[data-card]'); if (cd) return goCard(Number(cd.dataset.card));
    if (t.closest('[data-allchanges]')) { T.tab = 'actions'; paint(); return; }
    const tc = t.closest('[data-toc]'); if (tc) { const h = $('tArtBody')?.querySelectorAll('h1, h2, h3')[Number(tc.dataset.toc)]; if (h) { const s = $('tScroll'); s.scrollTo({ top: s.scrollTop + h.getBoundingClientRect().top - s.getBoundingClientRect().top - 12, behavior: 'smooth' }); } return; }
    const avr = t.closest('[data-artver]'); if (avr) { T.artVersion = Number(avr.dataset.artver); paintTab(); paintInsp(); $('tScroll').scrollTop = 0; return; }
    if (t.closest('[data-editm]')) { T.editMember = T.sel.member; paintInsp(); return; }
    if (t.closest('[data-rmm]')) { const m = memberById(T.sel.member); if (confirm(`Remove ${m.name} from the team? Its unfinished tasks go back to the backlog. Its conversation stays readable.`)) { await tapi(`/workspaces/${T.id}/members/${m.id}`, { method: 'DELETE' }); T.sel.member = null; await loadView(); } return; }
    const ts = t.closest('[data-tstatus]'); if (ts) { await patch(`/workspaces/${T.id}/tasks/${T.sel.task}`, { status: ts.dataset.tstatus }).catch(err => alert(err.message)); await loadView(); return; }
    const cr = t.closest('[data-cancelrun]'); if (cr) { await post(`/workspaces/${T.id}/runs/${cr.dataset.cancelrun}/cancel`); await loadView(); return; }
    if (t.closest('[data-tools]')) { toolsDialog(); return; }
    if (t.closest('[data-pause]')) {
      const stop = !T.ws.ws.paused;
      if (stop && !confirm('Stop all work in this workspace now? Every running member stops; nothing starts until you press Start again.')) return;
      await patch('/workspaces/' + T.id, { paused: stop }); await loadView(); return;
    }
    if (t.closest('[data-delws]')) {
      if (!confirm('Delete this workspace? Work stops, and it and its members\' conversations are hidden. You can restore it for 7 days.')) return;
      const id = T.id; await tapi('/workspaces/' + id, { method: 'DELETE' });
      T.id = null; await loadList(); T.list[0] ? openWs(T.list[0].id) : newWorkspace(); showWsUndo(id); return;
    }
  });
  insp.addEventListener('change', async (e) => {
    const rl = e.target.closest('[data-rule]');
    if (rl) {
      try { await tapi(`/workspaces/${T.id}/rules`, { method: 'PUT', body: JSON.stringify({ tool: rl.dataset.rule, rule: rl.value || null }) }); } catch (err) { alert(err.message); }
      await loadView(); return;
    }
    const s = e.target.closest('[data-ws]');
    if (s) { await patch('/workspaces/' + T.id, { [s.dataset.ws]: s.dataset.ws === 'max_runs' ? Number(s.value) : s.value }); await loadView(); return; }
    const a = e.target.closest('[data-assign]');
    if (a) { await patch(`/workspaces/${T.id}/tasks/${T.sel.task}`, a.value ? { assignee_id: Number(a.value) } : { unassign: true }).catch(err => alert(err.message)); await loadView(); }
  });

  function showWsUndo(id) {
    document.getElementById('undo-delete')?.remove();
    const bar = el('Workspace deleted. <button type="button" class="sm">Undo</button>', 't-toast'); bar.id = 'undo-delete';
    bar.querySelector('button').onclick = async () => { bar.remove(); await post(`/workspaces/${id}/restore`); await loadList(); openWs(id); };
    document.body.append(bar); setTimeout(() => bar.remove(), 10000);
  }

  /* ---------------------------------------------------------------- toasts: 3 s each, one after another */
  function toast(who, what, approvalId) {
    T.toasts.push({ who, what, approvalId });
    if (!T.toastOn) nextToast();
  }
  function nextToast() {
    const t = T.toasts.shift();
    if (!t) { T.toastOn = false; return; }
    T.toastOn = true;
    const n = el(`<span class="ico">${icon('shield')}</span><span class="tx"><b>${esc(t.who)}</b> needs you<span title="${esc(t.what)}">${esc(t.what)}</span></span><button type="button" class="btn">Open</button>`, 't-toast');
    n.setAttribute('role', 'status'); n.setAttribute('aria-live', 'polite');
    n.querySelector('button').onclick = () => { n.remove(); if (T.agent) leaveAgent(); goCard(t.approvalId); };
    document.body.append(n);
    setTimeout(() => { n.remove(); nextToast(); }, 3000);
  }

  /* ---------------------------------------------------------------- an agent's own conversation */
  async function openAgent(memberId) {
    const m = memberById(memberId); if (!m) return;
    T.agent = m;
    app.classList.add('t-agent');
    const [st] = memberStatus(m), t = memberTask(m);
    const sub = `${m.role} · ${profileLabel(m.profile)} · ${st}${t ? ` · #${t.num} ${t.title}` : ''}`;
    back.innerHTML = `<button type="button" class="back-btn" id="tBackBtn"><svg aria-hidden="true"><use href="#i-chev"/></svg>Workspace</button><span class="av">${initial(m.name)}</span><span class="bk-t" title="${esc(sub)}"><b>${esc(m.name)}</b><span>${esc(sub)}</span></span><span class="note" title="This member's own conversation: every step, approval and result">Conversation</span>`;
    back.hidden = false;
    $('tBackBtn').onclick = () => leaveAgent();
    await openThread(m.thread_id);
    input.placeholder = `Message ${m.name} directly…`;
  }
  function leaveAgent(repaint = true) {
    if (!T.agent) return;
    T.agent = null; detach(); setState('idle');
    app.classList.remove('t-agent'); back.hidden = true;
    input.placeholder = 'Message this member…';
    thread = null;
    if (repaint && T.ws) { T.msgNodes = new Map(); loadView(); }
  }

  /* ---------------------------------------------------------------- dropdowns */
  // Every Teams dropdown is drawn as a button and a menu in the page's own style. The <select> stays in the page,
  // hidden, so forms read it and its change event still fires.
  let ddOpen = null;
  function dress(sel) {
    sel.dataset.dressed = '1'; sel.classList.add('dd-native'); sel.tabIndex = -1; sel.setAttribute('aria-hidden', 'true');
    const btn = document.createElement('button');
    btn.type = 'button'; btn.className = 't-in dd-btn'; btn.style.cssText = sel.style.cssText;
    btn.setAttribute('aria-haspopup', 'listbox'); if (sel.getAttribute('aria-label')) btn.setAttribute('aria-label', sel.getAttribute('aria-label'));
    const label = () => { btn.innerHTML = `<span>${esc(sel.selectedOptions[0]?.textContent || '')}</span><svg aria-hidden="true"><use href="#i-chev"/></svg>`; };
    label(); sel._label = label;
    sel.addEventListener('change', label);
    btn.onclick = (e) => { e.stopPropagation(); ddOpen?.sel === sel ? closeDd() : openDd(sel, btn); };
    btn.onkeydown = (e) => { if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); openDd(sel, btn); } };
    sel.after(btn);
  }
  function openDd(sel, btn) {
    closeDd();
    const r = btn.getBoundingClientRect();
    const menu = el([...sel.options].map((o, i) => `<button type="button" role="option" class="dd-opt" data-i="${i}" aria-selected="${o.selected}">${o.selected ? '<svg aria-hidden="true"><use href="#i-check"/></svg>' : '<i></i>'}<span>${esc(o.textContent)}</span></button>`).join(''), 'dd-menu');
    menu.setAttribute('role', 'listbox');
    document.body.append(menu);
    menu.style.minWidth = r.width + 'px';
    placeDd(menu, btn);
    menu.onclick = (e) => {
      const o = e.target.closest('.dd-opt'); if (!o) return;
      const i = Number(o.dataset.i); closeDd(); btn.focus();
      if (sel.selectedIndex !== i) { sel.selectedIndex = i; sel._label(); sel.dispatchEvent(new Event('change', { bubbles: true })); }
    };
    menu.onkeydown = (e) => {
      const opts = [...menu.querySelectorAll('.dd-opt')], at = opts.indexOf(document.activeElement);
      if (e.key === 'ArrowDown') { e.preventDefault(); opts[Math.min(at + 1, opts.length - 1)].focus({ preventScroll: true }); }
      if (e.key === 'ArrowUp') { e.preventDefault(); opts[Math.max(at - 1, 0)].focus({ preventScroll: true }); }
      if (e.key === 'Escape' || e.key === 'Tab') { e.preventDefault(); closeDd(); btn.focus(); }
    };
    ddOpen = { sel, menu, btn }; btn.setAttribute('aria-expanded', 'true');
    (menu.querySelector('[aria-selected="true"]') || menu.firstElementChild)?.focus({ preventScroll: true });
  }
  function placeDd(menu, btn) {
    const r = btn.getBoundingClientRect(), h = menu.offsetHeight, below = innerHeight - r.bottom - 8;
    menu.style.left = Math.max(8, Math.min(r.left, innerWidth - menu.offsetWidth - 8)) + 'px';
    menu.style.top = (below >= Math.min(h, 240) ? r.bottom + 4 : Math.max(8, r.top - h - 4)) + 'px';
    return r.bottom > 0 && r.top < innerHeight && btn.isConnected;
  }
  function closeDd() { if (!ddOpen) return; ddOpen.menu.remove(); ddOpen.btn.setAttribute('aria-expanded', 'false'); ddOpen = null; }
  document.addEventListener('mousedown', (e) => { if (ddOpen && !e.target.closest('.dd-menu') && !e.target.closest('.dd-btn')) closeDd(); });
  window.addEventListener('resize', closeDd);
  document.addEventListener('scroll', (e) => { if (ddOpen && !ddOpen.menu.contains(e.target) && !placeDd(ddOpen.menu, ddOpen.btn)) closeDd(); }, true);
  let ddFrame = 0;
  new MutationObserver(() => {
    if (ddFrame) return;
    ddFrame = requestAnimationFrame(() => { ddFrame = 0; document.querySelectorAll('select.t-in:not([data-dressed])').forEach(dress); });
  }).observe(document.body, { childList: true, subtree: true });

  /* ---------------------------------------------------------------- boot */
  window.Teams = {
    // A follow-up button in a view (static/genui) sends its text to the Leader, as if typed in the composer.
    ask(text) { if (!T.id || $('tSend').disabled) return; $('tInput').value = text; tAutosize(); $('tForm').requestSubmit(); },
    async boot() {
      paintXp();
      const url = new URL(location.href);
      const ws = url.searchParams.get('ws');
      await setExperience('teams', { open: ws && /^[0-9a-f]{32}$/.test(ws) ? ws : undefined });
      return true;
    },
  };
  paintXp();
})();

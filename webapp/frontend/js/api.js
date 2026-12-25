// apply the saved theme ASAP (default dark; .light flips CSS vars)
if (localStorage.getItem('atla_theme') === 'light') document.documentElement.classList.add('light');
// apply the saved sidebar-collapsed state ASAP (desktop icon rail; no flash)
if (localStorage.getItem('atla_sb_collapsed') === '1') document.documentElement.classList.add('sb-collapsed');

// shared helpers + sidebar for the Atlastra UI
async function api(path) {
  const r = await fetch(path);
  if (!r.ok) throw new Error((await r.json()).error || r.statusText);
  return r.json();
}
async function apiPost(path, body) {
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || r.statusText);
  return d;
}

// ---- Optional accounts: sign in to sync the Store across devices --------------
// Guest is always fine (localStorage only). When signed in, the local Store blob
// is pushed to the server on change and pulled back on the next login.
const Auth = {
  user: null, _t: null,
  async me() { try { this.user = (await api('/api/auth/me')).user; } catch { this.user = null; } return this.user; },
  async signup(username, password) { this.user = (await apiPost('/api/auth/signup', { username, password })).user; return this.user; },
  async login(username, password) { this.user = (await apiPost('/api/auth/login', { username, password })).user; return this.user; },
  async google(credential) { const r = await apiPost('/api/auth/google', { credential }); this.user = r.user; return r; },
  async logout() { try { await apiPost('/api/auth/logout'); } catch { /* ignore */ } this.user = null; },
  pushSoon() { clearTimeout(this._t); this._t = setTimeout(() => this.push(), 800); },
  async push() { if (this.user) { try { await apiPost('/api/user/data', { data: Store._read() }); } catch { /* offline */ } } },
  // server wins on pull; if the account has no data yet, seed it from local (guest carry-over)
  async pull() {
    try {
      const d = await api('/api/user/data');
      if (d.data) { localStorage.setItem(ATLA_KEY, JSON.stringify(d.data)); window.dispatchEvent(new Event('atla-store')); }
      else { await this.push(); }
    } catch { /* ignore */ }
  },
};

// ---- Store: client-side personalization (no backend) -------------------------
// Follows, watchlist and saved comparisons persist in localStorage. Lists hold
// items keyed by a stable `id`; toggle() flips membership and returns the new
// state. An 'atla-store' event lets open views refresh live.
const ATLA_KEY = 'atlastra_store_v1';
// Lists saved before Dec 2026 hold the old spelling of his name.
try {
  const old = localStorage.getItem(ATLA_KEY);
  if (old && old.includes('Kylian Mbappe-Lottin')) localStorage.setItem(ATLA_KEY, old.replaceAll('Kylian Mbappe-Lottin', 'Kylian Mbappé'));
} catch { /* storage blocked */ }
const Store = {
  _read() { try { return JSON.parse(localStorage.getItem(ATLA_KEY)) || {}; } catch { return {}; } },
  _write(s) { try { localStorage.setItem(ATLA_KEY, JSON.stringify(s)); } catch { /* quota */ }
    window.dispatchEvent(new Event('atla-store'));
    if (typeof Auth !== 'undefined' && Auth.user) Auth.pushSoon(); },
  list(k) { return this._read()[k] || []; },
  has(k, id) { return this.list(k).some(x => x.id === id); },
  count(k) { return this.list(k).length; },
  toggle(k, item) {
    const s = this._read(), a = s[k] || [];
    const i = a.findIndex(x => x.id === item.id);
    let added;
    if (i >= 0) { a.splice(i, 1); added = false; } else { a.unshift({ ...item, ts: Date.now() }); added = true; }
    s[k] = a; this._write(s); return added;
  },
  remove(k, id) { const s = this._read(); s[k] = (s[k] || []).filter(x => x.id !== id); this._write(s); },
  // full user profile (identity). memberSince is stamped once, silently.
  profile() {
    const s = this._read(); s.profile = s.profile || {};
    if (s.profile.name == null && s.profileName) s.profile.name = s.profileName;   // migrate legacy
    if (!s.profile.memberSince) {
      s.profile.memberSince = Date.now();
      try { localStorage.setItem(ATLA_KEY, JSON.stringify(s)); } catch { /* quota */ }
    }
    return Object.assign({ name: 'Guest Scout', username: '', bio: '', picture: '',
      country: '', city: '', favClubs: [], favPlayers: [], favNations: [],
      memberSince: s.profile.memberSince }, s.profile);
  },
  setProfile(patch) { const s = this._read(); s.profile = Object.assign({}, s.profile, patch); this._write(s); },
  name() { return this.profile().name || 'Guest Scout'; },
  setName(n) { this.setProfile({ name: (n || '').trim() || 'Guest Scout' }); },
  // profile showcase favourites (favClubs / favPlayers / favNations), keyed by name
  hasFav(key, name) { return (this.profile()[key] || []).some(x => x.name === name); },
  toggleFav(key, item) {
    const list = (this.profile()[key] || []).slice();
    const i = list.findIndex(x => x.name === item.name);
    if (i >= 0) list.splice(i, 1); else list.push(item);
    this.setProfile({ [key]: list });
    return i < 0;                                 // true if now favourited
  },
};

// Wire a one-tap "♡ Favourite" toggle button -> a profile showcase list, so a fan
// can mark a favourite straight from a player/team/national-team page.
function wireFavBtn(btn, key, item) {
  if (!btn) return;
  const sync = () => { const on = Store.hasFav(key, item.name);
    btn.classList.toggle('on', on); btn.textContent = on ? 'Favourited' : 'Favourite'; };
  btn.onclick = () => { Store.toggleFav(key, item); sync(); };
  sync();
}

// ---- Notifications: poll the live feed, alert on followed teams/players --------
// No push backend — a client-side engine polls /api/live (+ /api/match/timeline
// for live scorers) every 45s, diffs against followed teams/players, and raises
// in-app notifications (and real desktop ones if the user opts in). State + the
// notification log live in localStorage so they survive across pages/reloads.
const NOTIF_KEY = 'atlastra_notifs_v1';
const Notif = {
  _read() { try { return JSON.parse(localStorage.getItem(NOTIF_KEY)) || {}; } catch { return {}; } },
  _write(s) { try { localStorage.setItem(NOTIF_KEY, JSON.stringify(s)); } catch { /* quota */ } },
  items() { return this._read().items || []; },
  unread() { return this.items().filter(i => !i.read).length; },
  add(it) {
    const s = this._read(); s.items = s.items || [];
    if (s.items.some(i => i.id === it.id)) return false;
    s.items.unshift({ ...it, read: false }); s.items = s.items.slice(0, 80); this._write(s); return true;
  },
  markRead() { const s = this._read(); (s.items || []).forEach(i => i.read = true); this._write(s); },
  clear() { const s = this._read(); s.items = []; this._write(s); },
  state() { return this._read().state || {}; },
  saveState(st) { const s = this._read(); s.state = st; this._write(s); },
};
// Whether we're allowed to raise real OS notifications. Derived straight from the
// browser's own permission each time (not a separate localStorage flag) so it can
// never drift out of sync with what the user actually granted at the browser level.
function desktopAlertsOn() { return 'Notification' in window && Notification.permission === 'granted'; }

function timeAgo(ts) {
  const s = (Date.now() - ts) / 1000;
  if (s < 60) return 'just now';
  if (s < 3600) return Math.floor(s / 60) + 'm ago';
  if (s < 86400) return Math.floor(s / 3600) + 'h ago';
  return Math.floor(s / 86400) + 'd ago';
}

let _notifTimer = null;
async function notifTick() {
  const followedTeams = new Set(Store.list('teams').map(t => t.name));  // explicitly followed
  const players = Store.list('players');
  const followedPlayers = new Set(players.map(p => p.name));
  // matches worth watching = followed teams + the clubs of followed players
  const teams = new Set(followedTeams);
  players.forEach(p => { if (p.team) teams.add(p.team); });
  if (!teams.size) { updateNotifBadge(); return; }
  let d; try { d = await api('/api/live?recent=60&upcoming=60'); } catch { return; }
  const st = Notif.state(); st.status = st.status || {}; st.kick = st.kick || {}; st.goals = st.goals || {};
  const firstRun = !st.seeded;
  const now = Date.now() / 1000;
  const all = [...(d.live || []), ...(d.upcoming || []), ...(d.recent || [])];
  const mine = all.filter(m => teams.has(m.home) || teams.has(m.away));
  const fresh = [];
  for (const m of mine) {
    const eid = m.event_id, vs = `${m.home} vs ${m.away}`, href = `/match.html?id=${eid}`;
    const prev = st.status[eid];
    if (m.status === 'notstarted' && m.kickoff_ts && m.kickoff_ts > now && m.kickoff_ts - now < 7200 && !st.kick[eid]) {
      st.kick[eid] = 1;
      fresh.push({ id: 'k' + eid, ts: Date.now(), icon: '⏰', title: vs + ' — kicks off soon',
        body: 'Kickoff ' + new Date(m.kickoff_ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }), href });
    }
    if (m.status === 'inprogress' && prev !== 'inprogress') {
      const sc = m.home_score != null ? ` (${m.home_score}-${m.away_score}${m.minute ? ", " + m.minute + "'" : ''})` : '';
      fresh.push({ id: 'live' + eid, ts: Date.now(), icon: '🟢', title: vs + ' is live' + sc, body: m.competition || '', href });
    }
    if (m.status === 'finished' && prev && prev !== 'finished') {
      fresh.push({ id: 'ft' + eid, ts: Date.now(), icon: '🏁', title: `FT: ${m.home} ${m.home_score}-${m.away_score} ${m.away}`, body: m.competition || '', href });
    }
    st.status[eid] = m.status;
  }
  // live scorers (with names) via the timeline — only for live matches we care about
  for (const m of mine.filter(x => x.status === 'inprogress')) {
    let tl; try { tl = await api('/api/match/timeline?id=' + m.event_id); } catch { continue; }
    for (const ev of (tl.events || [])) {
      if (ev.type !== 'goal') continue;
      const key = m.event_id + '-' + ev.minute + '-' + (ev.player || '');
      if (st.goals[key]) continue;
      st.goals[key] = 1;
      if (firstRun) continue;                 // seed silently — don't replay past goals
      const team = ev.side === 'home' ? m.home : m.away;   // the team the goal counts for
      const ownGoal = ev.klass === 'ownGoal';
      // Notify only when a followed entity is involved: my player scored, my player
      // assisted, or my team scored. (Own goals aren't credited to the scorer.)
      let icon, title;
      if (!ownGoal && ev.player && followedPlayers.has(ev.player)) { icon = '⭐'; title = `${ev.player} scored!`; }
      else if (ev.assist && followedPlayers.has(ev.assist)) { icon = '🅰️'; title = `${ev.assist} with an assist!`; }
      else if (followedTeams.has(team)) { icon = '⚽'; title = `${team} scored!`; }
      else continue;                          // goal doesn't involve anyone you follow
      fresh.push({ id: 'g' + key, ts: Date.now(), icon, title,
        body: `${m.home} ${ev.home_score}-${ev.away_score} ${m.away} · ${ev.minute}'`,
        href: `/match.html?id=${m.event_id}`, big: true });
    }
  }
  st.seeded = 1; Notif.saveState(st);
  for (const f of fresh) {
    if (Notif.add(f) && desktopAlertsOn()) {
      try { new Notification('Atlastra · ' + f.title, { body: f.body }); } catch { /* */ }
    }
  }
  updateNotifBadge();
  const panel = document.getElementById('npanel');
  if (panel && panel.classList.contains('open')) renderNotifPanel();
}

function updateNotifBadge() {
  const b = document.getElementById('nbadge'); if (!b) return;
  const n = Notif.unread(); b.textContent = n > 9 ? '9+' : n; b.style.display = n ? 'flex' : 'none';
}

function renderNotifPanel() {
  const p = document.getElementById('npanel'); if (!p) return;
  const items = Notif.items();
  const permBtn = ('Notification' in window && Notification.permission !== 'granted')
    ? `<button class="npanel-perm" id="nperm">🔔 Enable desktop alerts</button>` : '';
  const list = items.length ? items.map(i => `
    <a class="nitem ${i.read ? '' : 'unread'} ${i.big ? 'big' : ''}" href="${i.href || '#'}">
      <span class="nitem-ic">${i.icon || '🔔'}</span>
      <span class="nitem-tx"><b>${i.title}</b><span>${i.body || ''}</span></span>
      <span class="nitem-ago">${timeAgo(i.ts)}</span></a>`).join('')
    : `<div class="npanel-empty">No alerts yet.<br>Follow players and teams to get notified when they score or assist in live matches.</div>`;
  p.innerHTML = `<div class="npanel-h"><b>Notifications</b>${items.length ? '<button id="nclear">Clear</button>' : ''}</div>
    ${permBtn}<div class="npanel-list">${list}</div>`;
  const pb = document.getElementById('nperm');
  if (pb) pb.onclick = (e) => { e.preventDefault(); Notification.requestPermission().then(() => renderNotifPanel()); };
  const cl = document.getElementById('nclear');
  if (cl) cl.onclick = (e) => { e.preventDefault(); Notif.clear(); renderNotifPanel(); updateNotifBadge(); };
}

// Make the top-right avatar a link to the user's profile (shows their picture
// or initials). Runs on every page alongside the notification bell.
function initTopbarUser() {
  const av = document.querySelector('.tb-icons .avatar');
  if (!av) return;
  const p = Store.profile();
  av.style.cursor = 'pointer';
  av.title = 'Your profile';
  if (p.picture) {
    av.style.backgroundImage = `url('${p.picture}')`;
    av.style.backgroundSize = 'cover';
    av.style.backgroundPosition = 'center';
    av.textContent = '';
  } else {
    av.textContent = initials(p.name);
    av.classList.add('avatar-ini');
  }
  av.onclick = () => { location.href = '/profile.html'; };
}

// light / dark toggle button in the top bar (persists to localStorage)
function initThemeToggle() {
  const icons = document.querySelector('.tb-icons');
  if (!icons || document.getElementById('themeToggle')) return;
  [...icons.children].forEach(c => { if (['🌙', '☀️', '🌗', '🌞'].includes((c.textContent || '').trim())) c.remove(); });
  const btn = document.createElement('button');
  btn.className = 'theme-toggle'; btn.id = 'themeToggle'; btn.title = 'Toggle light / dark';
  const sync = () => { btn.innerHTML = svg(document.documentElement.classList.contains('light') ? 'moon' : 'sun'); };
  btn.onclick = () => {
    const light = document.documentElement.classList.toggle('light');
    localStorage.setItem('atla_theme', light ? 'light' : 'dark');
    sync();
  };
  sync();
  icons.prepend(btn);
}

function initNotifications() {
  const icons = document.querySelector('.tb-icons');
  if (!icons || document.getElementById('nbell')) return;
  initThemeToggle();
  initTopbarUser();
  [...icons.children].forEach(c => { if ((c.textContent || '').trim() === '🔔') c.remove(); });
  const wrap = document.createElement('div'); wrap.className = 'nbell-wrap';
  wrap.innerHTML = `<button class="nbell" id="nbell" title="Notifications">${svg('bell')}<i class="nbadge" id="nbadge"></i></button><div class="npanel" id="npanel"></div>`;
  icons.prepend(wrap);
  const panel = document.getElementById('npanel');
  document.getElementById('nbell').onclick = (e) => {
    e.stopPropagation();
    const open = panel.classList.toggle('open');
    if (open) { renderNotifPanel(); Notif.markRead(); updateNotifBadge(); }
  };
  document.addEventListener('click', (e) => { if (!wrap.contains(e.target)) panel.classList.remove('open'); });
  updateNotifBadge();
  notifTick();
  if (_notifTimer) clearInterval(_notifTimer);
  _notifTimer = setInterval(notifTick, 45000);
  window.addEventListener('atla-store', () => notifTick());
}
// ---- auth UI: sidebar control + sign-in/up modal ----
// Load Google Identity Services once (only when a Google client id is configured).
let _gsiPromise = null;
function loadGsi() {
  if (_gsiPromise) return _gsiPromise;
  _gsiPromise = new Promise((res, rej) => {
    const s = document.createElement('script');
    s.src = 'https://accounts.google.com/gsi/client'; s.async = true; s.defer = true;
    s.onload = res; s.onerror = rej; document.head.appendChild(s);
  });
  return _gsiPromise;
}
// Render the "Sign in with Google" button into the auth modal, if enabled.
async function mountGoogleSignin(modal, onErr, onDone) {
  let cfg;
  try { cfg = await api('/api/auth/config'); } catch { return; }
  if (!cfg.google_client_id || !modal.isConnected) return;
  const form = modal.querySelector('#authForm');
  const slot = document.createElement('div');
  slot.className = 'auth-google';
  slot.innerHTML = '<div id="gbtn" class="gbtn-wrap"></div><div class="auth-or"><span>or</span></div>';
  form.parentNode.insertBefore(slot, form);
  try { await loadGsi(); } catch { slot.remove(); return; }
  if (!window.google || !modal.isConnected) return;
  google.accounts.id.initialize({
    client_id: cfg.google_client_id,
    callback: async (resp) => {
      try { const r = await Auth.google(resp.credential); onDone(r && r.google_name); }
      catch (ex) { onErr(ex.message || 'Google sign-in failed.'); }
    },
  });
  google.accounts.id.renderButton(document.getElementById('gbtn'),
    { theme: 'filled_blue', size: 'large', shape: 'pill', text: 'continue_with', width: 280 });
}

let _sbActive = null;                          // last active key passed to renderSidebar
function refreshAuthUI() {
  const btn = document.getElementById('sbAuthBtn'), sub = document.getElementById('sbUserSub');
  if (!btn) return;
  if (Auth.user) {
    btn.textContent = 'Sign out'; btn.classList.add('out');
    btn.onclick = async (e) => { e.preventDefault(); sessionStorage.removeItem('atla_synced'); await Auth.logout(); location.reload(); };
    if (sub) sub.textContent = '@' + Auth.user.username + ' · synced';
  } else {
    btn.textContent = 'Sign in to sync'; btn.classList.remove('out');
    btn.onclick = (e) => { e.preventDefault(); openAuthModal(); };
    if (sub) sub.textContent = 'View Profile';
  }
}
function openAuthModal(mode = 'login') {
  if (document.getElementById('authModal')) return;
  const el = document.createElement('div');
  el.id = 'authModal'; el.className = 'auth-ov';
  el.innerHTML = `<div class="auth-card">
    <button class="auth-x" id="authX" title="Close">✕</button>
    <div class="auth-h">Atlastra account</div>
    <p class="auth-sub">Optional — sign in to sync your profile, follows and saved comparisons across devices. Atlastra works fully as a guest too.</p>
    <div class="auth-tabs"><button type="button" data-m="login">Sign in</button><button type="button" data-m="signup">Create account</button></div>
    <form id="authForm" autocomplete="on">
      <input id="authU" name="username" placeholder="Username" autocomplete="username" maxlength="24" required>
      <input id="authP" name="password" type="password" placeholder="Password (min 6 chars)" required>
      <div class="auth-err" id="authErr"></div>
      <button class="btn btn-primary auth-go" id="authGo" type="submit">Sign in</button>
    </form></div>`;
  document.body.appendChild(el);
  let m = mode;
  const setMode = (x) => {
    m = x;
    el.querySelectorAll('.auth-tabs button').forEach(b => b.classList.toggle('active', b.dataset.m === x));
    document.getElementById('authGo').textContent = x === 'login' ? 'Sign in' : 'Create account';
    document.getElementById('authP').autocomplete = x === 'login' ? 'current-password' : 'new-password';
  };
  el.querySelectorAll('.auth-tabs button').forEach(b => b.onclick = () => setMode(b.dataset.m));
  const close = () => el.remove();
  document.getElementById('authX').onclick = close;
  el.onclick = (e) => { if (e.target === el) close(); };
  document.getElementById('authForm').onsubmit = async (e) => {
    e.preventDefault();
    const u = document.getElementById('authU').value.trim(), p = document.getElementById('authP').value;
    const err = document.getElementById('authErr'), go = document.getElementById('authGo');
    err.textContent = ''; go.disabled = true; go.textContent = '…';
    try {
      if (m === 'signup') await Auth.signup(u, p); else await Auth.login(u, p);
      sessionStorage.setItem('atla_synced', '1');
      await Auth.pull();
      close(); location.reload();
    } catch (ex) { err.textContent = ex.message || 'Something went wrong.'; go.disabled = false; go.textContent = m === 'login' ? 'Sign in' : 'Create account'; }
  };
  setMode(mode);
  document.getElementById('authU').focus();
  // Google sign-in (only shows if a client id is configured server-side).
  mountGoogleSignin(el,
    (msg) => { const e = document.getElementById('authErr'); if (e) e.textContent = msg; },
    async (googleName) => {
      sessionStorage.setItem('atla_synced', '1');
      try { await Auth.pull(); } catch { /* */ }
      // first Google sign-in: use the Google account name as the display name,
      // unless this account already set a custom one (server data wins on pull).
      if (googleName) {
        const cur = (Store._read().profile || {}).name;
        if (!cur || cur === 'Guest Scout') { Store.setName(googleName); try { await Auth.push(); } catch { /* */ } }
      }
      close(); location.reload();
    });
}
async function initAuth() {
  await Auth.me();
  if (Auth.user) {
    const before = localStorage.getItem(ATLA_KEY);
    await Auth.pull();
    // first load of a session: if the server had newer data, reload once so every
    // view reflects it (sessionStorage guard prevents a loop).
    if (before !== localStorage.getItem(ATLA_KEY) && !sessionStorage.getItem('atla_synced')) {
      sessionStorage.setItem('atla_synced', '1'); location.reload(); return;
    }
  }
  if (_sbActive != null) renderSidebar(_sbActive);
  refreshAuthUI();
}

// Mobile: a hamburger in the topbar slides the sidebar in as a drawer, with a
// backdrop that closes it; tapping any nav link (or Escape) closes it too.
function initMobileNav() {
  const topbar = document.querySelector('.topbar');
  if (!topbar || document.querySelector('.sb-toggle')) return;
  const btn = document.createElement('button');
  btn.className = 'sb-toggle'; btn.setAttribute('aria-label', 'Menu'); btn.innerHTML = '☰';
  topbar.insertBefore(btn, topbar.firstChild);
  const backdrop = document.createElement('div');
  backdrop.className = 'sb-backdrop';
  document.body.appendChild(backdrop);
  const close = () => document.body.classList.remove('sb-open');
  btn.addEventListener('click', () => document.body.classList.toggle('sb-open'));
  backdrop.addEventListener('click', close);
  const sb = document.getElementById('sidebar');
  if (sb) sb.addEventListener('click', (e) => { if (e.target.closest('a')) close(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') close(); });
}

// Registers the PWA service worker (offline fallback + installability for
// "Add to Home Screen" / the Android TWA and iOS wrappers) -- see sw.js. Never
// caches API/page data itself, so this can't cause the stale-content bugs a
// heavier SW strategy would.
function initServiceWorker() {
  if (!('serviceWorker' in navigator)) return;
  window.addEventListener('load', () => { navigator.serviceWorker.register('/sw.js').catch(() => {}); });
}

function _boot() { initNotifications(); initAuth(); initMobileNav(); initServiceWorker(); }
if (document.readyState !== 'loading') _boot();
else document.addEventListener('DOMContentLoaded', _boot);
const el = (html) => { const t = document.createElement('template'); t.innerHTML = html.trim(); return t.content.firstChild; };
const initials = (n) => n.replace(/[^A-Za-z .'-]/g, '').split(/\s+/).map(w => w[0]).slice(0, 2).join('').toUpperCase();
const eurM = (v) => v == null ? '—' : '€' + (v / 1e6).toFixed(0) + 'M';
// Safe nav hrefs — encodeURIComponent at build time so the URL has no quotes/
// apostrophes that would break an onclick="" attribute (e.g. "Matt O'Riley").
const pHref = (n) => `/player.html?name=${encodeURIComponent(n)}`;
const tHref = (n) => `/team.html?name=${encodeURIComponent(n)}`;
// colour tiers for a match rating: <=6 red, 6-7 yellow, 7-8 green, 8+ blue
const ratingColor = (r) => r > 8.0 ? '#3b82f6' : r > 7.0 ? '#34c46a' : r > 6.0 ? '#f2c230' : '#e5484d';

// Player avatar: initials sit behind; the FotMob photo overlays and removes itself
// on error (missing image) so we gracefully fall back. Container needs the avatar CSS.
function avatarHTML(url, name) {
  return `<span class="ini">${initials(name || '')}</span>` +
    (url ? `<img src="${url}" alt="" loading="lazy" onerror="this.remove()">` : '');
}
// Team crest <img> (hidden on error); cls lets callers size it inline vs as a badge.
function crestHTML(url, cls = 'crest') {
  return url ? `<img class="${cls}" src="${url}" alt="" loading="lazy" onerror="this.remove()">` : '';
}

// Live global search dropdown on a topbar search input: players + teams as you
// type, click a result to navigate, Enter for the full /search.html page.
//
// Opts (all optional -- default is the global behaviour above, unchanged):
//   playersOnly  omit the Teams / National Teams sections (just players)
//   onPick(p)    called with the picked player row instead of navigating; a
//                click or Enter selects and clears the box (used by Compare to
//                ADD a player rather than open their profile).
function attachSearchDropdown(input, opts = {}) {
  if (!input) return;
  const playersOnly = !!opts.playersOnly;
  const onPick = typeof opts.onPick === 'function' ? opts.onPick : null;
  const wrap = input.closest('.search');
  wrap.classList.add('has-dd');
  const dd = document.createElement('div');
  dd.className = 'search-dd';
  wrap.appendChild(dd);
  let timer;
  let lastPlayers = [];                          // most recent results, for Enter/click pick
  const hide = () => dd.classList.remove('open');
  const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
  input.addEventListener('input', () => {
    const q = input.value.trim();
    clearTimeout(timer);
    if (!q) { hide(); lastPlayers = []; return; }
    timer = setTimeout(async () => {
      let d;
      try { d = await api('/api/search?q=' + encodeURIComponent(q)); } catch { return; }
      const players = d.players.slice(0, 6), teams = d.teams.slice(0, 4);
      lastPlayers = players;
      const row = (href, pic, nm, sub, attrs = '') =>
        `<a class="dd-row" href="${href}"${attrs}><span class="pic">${pic}</span>
          <span class="ddx"><div class="nm">${esc(nm)}</div><div class="sub">${sub}</div></span></a>`;
      let html = '';
      if (players.length) html += '<div class="dd-h">Players</div>' + players.map((p, i) =>
        row(`/player.html?name=${encodeURIComponent(p.player)}`, avatarHTML(p.photo, p.player),
            p.player, `${crestHTML(p.team_logo, 'crest-sm')}${esc(p.team || '')} · ${esc(p.position || '')}`,
            ` data-pi="${i}"`)).join('');
      if (!playersOnly) {
        if (teams.length) html += '<div class="dd-h">Teams</div>' + teams.map(t =>
          row(`/team.html?name=${encodeURIComponent(t.team)}`,
              `<span class="crest-pic">${crestHTML(t.team_logo, 'crest-md') || '🛡️'}</span>`,
              t.team, esc(t.league))).join('');
        const national = (d.national || []).slice(0, 4);
        if (national.length) html += '<div class="dd-h">National Teams</div>' + national.map(t =>
          row(t.team_id != null ? `/nat.html?id=${t.team_id}` : `/search.html?q=${encodeURIComponent(t.team)}`,
              `<span class="crest-pic">${flagISO2(t.cc) || '🏳️'}</span>`,
              t.team, t.team_id != null ? 'National team' : 'National team · no recent matches')).join('');
      }
      if (onPick) {                              // add-a-player mode: no "see all" nav footer
        html = html || '<div class="dd-empty">No players found</div>';
      } else {
        html = html ? html + `<a class="dd-all" href="/search.html?q=${encodeURIComponent(q)}">See all results for “${esc(q)}” →</a>`
          : '<div class="dd-empty">No results</div>';
      }
      dd.innerHTML = html;
      dd.classList.add('open');
    }, 170);
  });
  if (onPick) {                                  // click a player row -> add, don't navigate
    dd.addEventListener('click', (e) => {
      const r = e.target.closest('.dd-row');
      if (!r || r.dataset.pi === undefined) return;
      e.preventDefault();
      const p = lastPlayers[+r.dataset.pi];
      if (p) { onPick(p); input.value = ''; }
      hide();
    });
  }
  input.addEventListener('keydown', async (e) => {
    if (e.key === 'Escape') { hide(); return; }
    if (e.key !== 'Enter' || !input.value.trim()) return;
    if (!onPick) { location.href = '/search.html?q=' + encodeURIComponent(input.value.trim()); return; }
    // Enter picks the top player -- fetch first if the debounce hasn't landed yet
    let p = lastPlayers[0];
    if (!p) {
      try { const d = await api('/api/search?q=' + encodeURIComponent(input.value.trim())); p = (d.players || [])[0]; } catch {}
    }
    if (p) { onPick(p); input.value = ''; hide(); }
  });
  document.addEventListener('click', (e) => { if (!wrap.contains(e.target)) hide(); });
}

// FotMob 3-letter (FIFA) nationality code -> flag emoji.
const FIFA2ISO = {
  ESP: 'ES', FRA: 'FR', ITA: 'IT', POR: 'PT', NED: 'NL', BEL: 'BE', GER: 'DE',
  IRL: 'IE', BRA: 'BR', ARG: 'AR', URU: 'UY', COL: 'CO', CHI: 'CL', ECU: 'EC',
  PER: 'PE', PAR: 'PY', VEN: 'VE', MEX: 'MX', USA: 'US', CAN: 'CA', CRO: 'HR',
  SRB: 'RS', SVN: 'SI', SVK: 'SK', CZE: 'CZ', POL: 'PL', UKR: 'UA', SUI: 'CH',
  AUT: 'AT', DEN: 'DK', SWE: 'SE', NOR: 'NO', FIN: 'FI', ISL: 'IS', TUR: 'TR',
  GRE: 'GR', HUN: 'HU', ROU: 'RO', BUL: 'BG', ALB: 'AL', KOS: 'XK', BIH: 'BA',
  MKD: 'MK', MNE: 'ME', SEN: 'SN', CIV: 'CI', GHA: 'GH', NGA: 'NG', CMR: 'CM',
  MAR: 'MA', ALG: 'DZ', TUN: 'TN', EGY: 'EG', MLI: 'ML', GUI: 'GN', COD: 'CD',
  GAB: 'GA', ANG: 'AO', RSA: 'ZA', JPN: 'JP', KOR: 'KR', AUS: 'AU', IRN: 'IR',
  KSA: 'SA', UZB: 'UZ', GEO: 'GE', ARM: 'AM', ISR: 'IL', JAM: 'JM', PAN: 'PA',
};
// ISO 3166 alpha-2 (e.g. 'BR') -> flag emoji via regional-indicator symbols.
// Used for national teams in the live/fixtures feed, which carry an alpha-2 code.
function flagISO2(cc) {
  if (!cc || cc.length !== 2) return '';
  const up = cc.toUpperCase();
  if (up === 'GB') return ''; // home nations come through as ENG/SCO/WAL separately
  return up.replace(/./g, (c) => String.fromCodePoint(127397 + c.charCodeAt()));
}
function flagEmoji(ccode) {
  const special = { ENG: '🏴\u{E0067}\u{E0062}\u{E0065}\u{E006E}\u{E0067}\u{E007F}',
    SCO: '🏴\u{E0067}\u{E0062}\u{E0073}\u{E0063}\u{E0074}\u{E007F}',
    WAL: '🏴\u{E0067}\u{E0062}\u{E0077}\u{E006C}\u{E0073}\u{E007F}' };
  if (special[ccode]) return special[ccode];
  const iso = FIFA2ISO[ccode];
  return iso ? iso.replace(/./g, (c) => String.fromCodePoint(127397 + c.charCodeAt())) : '';
}

// clean line icons (stroke = currentColor so they inherit nav colour)
const ICONS = {
  bell: '<path d="M6 9.5a6 6 0 0 1 12 0c0 5 2 6.5 2 6.5H4s2-1.5 2-6.5"/><path d="M10.3 19.5a1.9 1.9 0 0 0 3.4 0"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4"/>',
  moon: '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
  pin: '<path d="M12 21s-6.5-5.6-6.5-11a6.5 6.5 0 0 1 13 0c0 5.4-6.5 11-6.5 11z"/><circle cx="12" cy="10" r="2.3"/>',
  home: '<path d="M3 10.5 12 3l9 7.5M5.5 9.5V20h13V9.5"/>',
  live: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="3" fill="currentColor" stroke="none"/>',
  players: '<circle cx="12" cy="8" r="3.6"/><path d="M5 19.5c0-3.6 3.1-5.4 7-5.4s7 1.8 7 5.4"/>',
  teams: '<path d="M12 3l7 2.5v6.2c0 4.2-3 7.1-7 8.8-4-1.7-7-4.6-7-8.8V5.5z"/>',
  compare: '<path d="M4 9h13M14 6l3 3-3 3M20 15H7M10 12l-3 3 3 3"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="M20.5 20.5 16 16"/>',
  feed: '<path d="M20 4H4a1.5 1.5 0 00-1.5 1.5v9A1.5 1.5 0 004 16h4v4l4.5-4H20a1.5 1.5 0 001.5-1.5v-9A1.5 1.5 0 0020 4z"/>',
  rankings: '<path d="M5 20v-5M10 20v-9M15 20v-6M20 20V7"/>',
  profile: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="10" r="3"/><path d="M6.4 18.5c1.1-2.2 3.1-3.3 5.6-3.3s4.5 1.1 5.6 3.3"/>',
  myplayers: '<circle cx="9" cy="8.5" r="3.2"/><path d="M3 19c0-3.1 2.7-4.7 6-4.7s6 1.6 6 4.7"/><path d="M16 6.2a3 3 0 010 5.6M21 19c0-2.4-1.6-3.9-3.7-4.4"/>',
  watchlist: '<path d="M6.5 4h11v17l-5.5-3.8L6.5 21z"/>',
  pro: '<path d="M6 4h12l3 5-9 11L3 9z"/><path d="M3 9h18M9 4l3 16 3-16"/>',
  chevR: '<path d="M9 6l6 6-6 6"/>',
  chevD: '<path d="M6 9l6 6 6-6"/>',
  archetypes: '<rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/>',
  scout: '<circle cx="11" cy="11" r="7"/><path d="M11 7v8M7 11h8M20.5 20.5 16 16"/>',
  styles: '<path d="M12 2.5 21 7.5v9L12 21.5 3 16.5v-9z"/><path d="M12 8l4 2.2v4.4L12 17l-4-2.4v-4.4z"/>',
  ucl: '<path d="M7 4h10v3a5 5 0 01-10 0z"/><path d="M7 5H4v1a3 3 0 003 3M17 5h3v1a3 3 0 01-3 3"/><path d="M12 12v4M9 20h6M10 16h4l1 4H9z"/>',
  worldcup: '<circle cx="12" cy="12" r="9"/><path d="M12 3v18M3 12h18M5.5 6.2c2 1.4 11 1.4 13 0M5.5 17.8c2-1.4 11-1.4 13 0"/>',
  guess: '<circle cx="12" cy="12" r="9"/><path d="M9.2 9.3a2.9 2.9 0 015.6 1c0 1.9-2.8 2.5-2.8 4.2"/><circle cx="12" cy="17.6" r="1" fill="currentColor" stroke="none"/>',
  daily: '<rect x="3.5" y="5" width="17" height="15.5" rx="2"/><path d="M3.5 9.5h17M8 3v4M16 3v4"/><path d="m12 12.4 1 2 2.2.3-1.6 1.5.4 2.2-2-1-2 1 .4-2.2-1.6-1.5 2.2-.3z" fill="currentColor" stroke="none"/>',
  higherlower: '<path d="M7 21V5M7 5 3.5 8.5M7 5l3.5 3.5M17 3v16m0 0 3.5-3.5M17 19l-3.5-3.5"/>',
  mystery: '<circle cx="12" cy="8.4" r="3.4"/><path d="M5.5 20c0-3.4 2.9-5.2 6.5-5.2s6.5 1.8 6.5 5.2"/><path d="M10.4 7.6a1.7 1.7 0 013.3.6c0 1.1-1.6 1.4-1.6 2.4"/>',
  draft: '<rect x="4" y="3.5" width="16" height="17" rx="2"/><path d="M4 8h16M4 16h16M12 8v8"/><circle cx="12" cy="12" r="2"/>',
  predict: '<rect x="3" y="6" width="18" height="12" rx="2"/><path d="M12 6v12"/><circle cx="7.5" cy="12" r="1.3" fill="currentColor" stroke="none"/><circle cx="16.5" cy="12" r="1.3" fill="currentColor" stroke="none"/>',
  award: '<circle cx="12" cy="14" r="5"/><path d="M9 9.6 6.5 3M15 9.6 17.5 3"/><path d="m12 11.7.9 1.8 2 .3-1.45 1.4.35 2L12 16.5l-1.8.95.35-2L9.1 14.1l2-.3z" fill="currentColor" stroke="none"/>',
  biggame: '<path d="M12 3c1 3-2 4-2 7a2 2 0 004 0c0-1 .5-2 .5-2 1 1 2.5 2.9 2.5 5a5 5 0 01-10 0c0-3.6 4-5.6 5-10z"/>',
  budget: '<ellipse cx="12" cy="6.3" rx="7" ry="3"/><path d="M5 6.3v5.4c0 1.7 3.1 3 7 3s7-1.3 7-3V6.3"/><path d="M5 11.7v5.4c0 1.7 3.1 3 7 3s7-1.3 7-3v-5.4"/>',
  target: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4.5"/><circle cx="12" cy="12" r="1" fill="currentColor" stroke="none"/>',
  dnamap: '<path d="M3.5 4v16.5H20"/><circle cx="8" cy="15.5" r="1.4"/><circle cx="11.5" cy="10" r="1.4"/><circle cx="16" cy="13" r="1.4"/><circle cx="18.5" cy="6.5" r="1.4"/>',
  card: '<rect x="3.5" y="5" width="17" height="14" rx="2"/><circle cx="8.5" cy="11" r="2.2"/><path d="M5.5 16.4c.4-1.5 1.6-2.3 3-2.3s2.6.8 3 2.3"/><path d="M14.5 9.5h4M14.5 13h4M14.5 16.2h2.5"/>',
  highlights: '<rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="M10 9.2v5.6l4.7-2.8z" fill="currentColor" stroke="none"/>',
  blog: '<path d="M5 3.5h9l5 5V20.5H5z"/><path d="M13.5 3.5V9H19"/><path d="M8 12.5h8M8 15.5h8M8 18h5"/>',
  tactics: '<rect x="3.5" y="3.5" width="17" height="17" rx="2"/><path d="M12 3.5v17M3.5 12h17"/><circle cx="8" cy="8" r="1.4" fill="currentColor" stroke="none"/><circle cx="16" cy="16" r="1.4" fill="currentColor" stroke="none"/><path d="M9 8h5M10 16h4"/>',
  value: '<circle cx="12" cy="12" r="8.5"/><path d="M14.5 9c-.5-1-1.5-1.5-2.7-1.5-1.5 0-2.6.8-2.6 2 0 2.7 5.4 1.3 5.4 4 0 1.3-1.2 2.1-2.8 2.1-1.3 0-2.4-.6-2.9-1.6"/><path d="M12 6v1.6M12 16.4V18"/>',
  trend: '<path d="M4 16.5l5-5 3.5 3.5L20 7.5"/><path d="M15 7.5h5v5"/>',
  plan: '<path d="M4 6h7M4 12h13M4 18h9"/><circle cx="19" cy="6" r="2"/><circle cx="20" cy="18" r="2"/>',
  buildplayer: '<circle cx="10.5" cy="10" r="4"/><path d="M3.5 20.5c0-3.7 3.1-5.6 7-5.6 1 0 1.9.1 2.7.4"/><path d="M18 13.5v6M15 16.5h6"/>',
  ask: '<path d="M4 5.5h16v10.5H9.5L5.5 20v-4H4z"/><circle cx="8.3" cy="10.7" r="1" fill="currentColor" stroke="none"/><circle cx="12" cy="10.7" r="1" fill="currentColor" stroke="none"/><circle cx="15.7" cy="10.7" r="1" fill="currentColor" stroke="none"/>',
  career: '<path d="M12 3l7 2.5v6.2c0 4.2-3 7.1-7 8.8-4-1.7-7-4.6-7-8.8V5.5z"/><path d="M9 12l2 2 4-4"/>',
  github: '<path fill="currentColor" stroke="none" d="M12 .5C5.73.5.5 5.73.5 12c0 5.08 3.29 9.39 7.86 10.91.58.1.79-.25.79-.56 0-.27-.01-1-.02-1.97-3.2.7-3.88-1.54-3.88-1.54-.53-1.34-1.29-1.7-1.29-1.7-1.05-.72.08-.71.08-.71 1.17.08 1.78 1.2 1.78 1.2 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.55-.29-5.23-1.28-5.23-5.68 0-1.25.45-2.28 1.19-3.08-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.18 1.18a11.1 11.1 0 012.9-.39c.98 0 1.97.13 2.9.39 2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.8 1.19 1.83 1.19 3.08 0 4.41-2.69 5.39-5.25 5.67.41.36.78 1.07.78 2.15 0 1.55-.01 2.8-.01 3.18 0 .31.21.67.8.56A10.52 10.52 0 0023.5 12c0-6.27-5.23-11.5-11.5-11.5z"/>',
};
const svg = (k) => `<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${ICONS[k]}</svg>`;

// [label, icon, href, trailing, children]  trailing: 'live' dot / 'chevR' arrow;
// children: nested [label, icon, href] tools shown indented under the parent.
const NAV_MAIN = [
  ['Home', 'home', '/index.html'], ['Live Matches', 'live', '/live.html', 'live'],
  ['Highlights', 'highlights', '/highlights.html'],
  ['Players', 'players', '/players.html', null, [
    ['Compare', 'compare', '/compare.html'],
    ['Scout', 'scout', '/scout.html'],
    ['Shortlist', 'target', '/recruit.html'],
    ['Archetypes', 'archetypes', '/archetypes.html'],
  ]],
  ['Teams', 'teams', '/teams.html', null, [
    ['Team Styles', 'styles', '/styles.html'],
    ['Squad Planner', 'plan', '/squadplan.html'],
  ]],
  ['Champions League', 'ucl', '/ucl.html'],
  ['World Cup', 'worldcup', '/worldcup.html'],
  ['Tactics Lab', 'tactics', '/tactics.html'],
  ['Blog', 'blog', '/blog.html'],
  ['Search', 'search', '/search.html'],
  ['Ask Atlastra', 'ask', '/ask.html'],
];
const NAV_ANALYTICS = [
  // leaderboards
  ['Rankings', 'rankings', '/rankings.html'],
  ['Stat Leaders', 'rankings', '/leaders.html'],
  ['Evaluation Lab', 'trend', '/evaluation.html'],
  ['Big Game Index', 'biggame', '/biggame.html'],
  // discovery & tools
  ['Value Finder', 'value', '/value.html'],
  ['Risers & Fallers', 'trend', '/trajectory.html'],
  ['Player Cards', 'card', '/card.html'],
];
// Games & engagement hub
const NAV_GAMES = [
  ['Manager Career', 'career', '/career.html'],
  ['Score Predictor', 'predict', '/predict.html'],
  ['Daily Challenge', 'daily', '/daily.html'],
  ['Guess the Rating', 'guess', '/guess.html'],
  ['Higher or Lower', 'higherlower', '/higherlower.html'],
  ['Guess the Player', 'mystery', '/mystery.html'],
];

// in-page sub-tabs mirroring the sidebar groups. tab = [label, href, activeKey];
// activeKey matches the value a page passes to renderSidebar().
const TAB_GROUPS = [
  [['Directory', '/players.html', 'Players'], ['Compare', '/compare.html', 'Compare'],
   ['Scout', '/scout.html', 'Scout'], ['Shortlist', '/recruit.html', 'Shortlist'],
   ['Archetypes', '/archetypes.html', 'Archetypes']],
  [['Standings', '/teams.html', 'Teams'], ['Team Styles', '/styles.html', 'Team Styles']],
];

// fills an existing #subtabs placeholder (opt-in per page) with its group's tabs
function renderSubtabs(active) {
  const el = document.getElementById('subtabs');
  if (!el) return;
  const group = TAB_GROUPS.find(g => g.some(([, , key]) => key === active));
  if (!group) return;
  el.innerHTML = group.map(([label, href, key]) =>
    `<a href="${href}" class="${key === active ? 'active' : ''}">${label}</a>`).join('');
}
const NAV_MINE = [
  ['My Profile', 'profile', '/profile.html'], ['My Players', 'myplayers', '/profile.html?tab=players'],
  ['My Comparisons', 'compare', '/profile.html?tab=comparisons'], ['Watchlist', 'watchlist', '/profile.html?tab=watchlist'],
];
// name, FotMob league id (for the crest), colour fallback if the logo 404s
const LEAGUES = [['Premier League', 47, '#3d195b'], ['La Liga', 87, '#e8a33d'],
                 ['Serie A', 55, '#0067b1'], ['Bundesliga', 54, '#d20515'], ['Ligue 1', 53, '#091c3e']];

function renderSidebar(active) {
  _sbActive = active;
  const item = ([n, ic, href, trail, children]) => {
    const end = trail === 'live' ? '<span class="livedot"></span>'
      : trail === 'chevR' ? `<span class="chev">${svg('chevR')}</span>` : '';
    const childActive = children && children.some(([cn]) => cn === active);
    const parentCls = `navi ${n === active ? 'active' : ''} ${childActive ? 'group-active' : ''}`;
    let html = `<a href="${href}" class="${parentCls}">${svg(ic)}<span class="t">${n}</span>${end}</a>`;
    if (children) html += `<div class="subnav">${children.map(([cn, cic, chref]) =>
      `<a href="${chref}" class="navi sub ${cn === active ? 'active' : ''}">${svg(cic)}<span class="t">${cn}</span></a>`).join('')}</div>`;
    return html;
  };
  const section = (label, items, extra = '') =>
    `<div class="nav-label">${label}${extra}</div><nav class="nav">${items.map(item).join('')}</nav>`;
  // Admin-only section (shown once Auth.me() confirms an admin session).
  const adminSec = (Auth.user && Auth.user.is_admin)
    ? `<div class="sb-div"></div>${section('Admin', [['Dashboard', 'rankings', '/admin.html']])}`
    : '';
  const leagues = LEAGUES.map(([n, id, c]) =>
    `<a href="/teams.html?league=${encodeURIComponent(n)}" class="navi league"><span class="lglogo"><img src="https://images.fotmob.com/image_resources/logo/leaguelogo/${id}.png" alt="" loading="lazy" onerror="this.parentElement.style.background='${c}';this.remove()"></span><span class="t">${n}</span></a>`).join('');
  document.getElementById('sidebar').innerHTML = `
    <div class="sb-top">
      <a class="brand" href="/" aria-label="Atlastra home"><svg class="logo" viewBox="0 0 32 32"><path d="M16 3 L29 28 H3 Z" fill="none" stroke="url(#g)" stroke-width="3" stroke-linejoin="round"/><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#5570f0"/><stop offset="1" stop-color="#7d5cf5"/></linearGradient></defs></svg><span class="brand-tx">ATLASTRA</span></a>
      <button class="sb-collapse" id="sbCollapse" title="Collapse sidebar" aria-label="Collapse sidebar"><span class="sbc-ic">«</span></button>
    </div>
    <div class="sb-scroll">
      ${section('Main', NAV_MAIN)}
      <div class="sb-div"></div>
      ${section('Games', NAV_GAMES)}
      <div class="sb-div"></div>
      ${section('Analytics', NAV_ANALYTICS)}
      <div class="sb-div"></div>
      ${section('My Stuff', NAV_MINE)}
      ${adminSec}
      <div class="sb-div"></div>
      <div class="nav-label">Leagues<span class="chev">${svg('chevD')}</span></div>
      <nav class="nav">${leagues}</nav>
      <div class="sb-div"></div>
      <nav class="nav"><a href="https://github.com/hankechen/atlastra" class="navi" target="_blank" rel="noopener">${svg('github')}<span class="t">GitHub</span></a></nav>
    </div>
    <a href="/profile.html" class="sb-user"><span class="ava"${Store.profile().picture ? ` style="background-image:url('${Store.profile().picture}');background-size:cover;background-position:center;color:transparent"` : ''}>${initials(Store.name())}<i class="on"></i></span>
      <span class="u-tx"><b>${Store.name()}</b><span class="u-sub" id="sbUserSub">View Profile</span></span><span class="chev">${svg('chevR')}</span></a>
    <button class="sb-auth" id="sbAuthBtn">Sign in to sync</button>`;
  document.querySelectorAll('.topbar .search>span:first-child').forEach((el) => { el.innerHTML = svg('search'); });
  const main = document.querySelector('.main');
  if (main && !document.getElementById('dataCredit')) {
    main.insertAdjacentHTML('beforeend', `<footer class="data-credit" id="dataCredit">Heatmaps, goalkeeper stats and
      Champions League and World Cup stats include data from <a href="https://www.sofascore.com" target="_blank" rel="noopener">SofaScore</a>.
      Other data: FotMob, Understat and datamb.</footer>`);
  }
  renderSubtabs(active);
  refreshAuthUI();
  const cb = document.getElementById('sbCollapse');
  if (cb) cb.onclick = () => {
    const on = document.documentElement.classList.toggle('sb-collapsed');
    localStorage.setItem('atla_sb_collapsed', on ? '1' : '0');
  };
}

// ---- live / fixtures match row (shared by home widget + /live.html) ----
// A team's badge: flag emoji for national teams (have a country code), else the
// club crest, else an empty placeholder square so the grid stays aligned.
// SofaScore gives UK home nations non-ISO codes (England 'EN', Scotland 'SX' --
// which is really Sint Maarten's code), so resolve those by name to the proper
// tag-sequence flag emoji (held in flagEmoji's special map) before any ISO lookup.
const HOME_NATION = { England: 'ENG', Scotland: 'SCO', Wales: 'WAL' };
function teamBadge(m, side) {
  const hn = HOME_NATION[m[side]];
  const f = hn ? flagEmoji(hn) : flagISO2(m[side + '_country']);
  if (f) return `<span class="nflag">${f}</span>`;
  return crestHTML(m[side + '_logo'], 'crest') || '<span class="crest"></span>';
}
// FIFA World Ranking badge (e.g. FIFA #4) for a national team, or '' when unknown.
// The "FIFA" caption is hidden by default (compact lists) and revealed + enlarged
// in the live-matches feed and match-header contexts via CSS.
function rankBadge(r) {
  return r != null
    ? `<span class="fifa-rank" title="FIFA World Ranking"><span class="fr-cap">FIFA </span>#${r}</span>`
    : '';
}
// A live match on a break has no running clock (minute is null). Map the status
// description to a compact tag so we never mislabel penalties / extra time as 'HT'.
function liveBreakTag(m) {
  const d = (m.status_desc || '').toLowerCase();
  if (d.includes('halftime') || d.includes('half-time')) return 'HT';
  if (d.includes('penalt')) return 'PEN';
  if (d.includes('extra') || d.includes('await')) return 'ET';
  if (d.includes('break')) return 'BRK';
  return 'LIVE';
}
// Left "minute" cell: running clock for live, break tag on a stoppage, 'FT' for
// results, local kickoff time for upcoming.
function matchClock(m) {
  if (m.status === 'inprogress') return m.minute ? `${m.minute}'` : liveBreakTag(m);
  if (m.status === 'finished') return 'FT';
  return new Date(m.kickoff_ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}
const matchDay = (ts) => new Date(ts * 1000)
  .toLocaleDateString([], { day: 'numeric', month: 'short' });
// One `.match` grid row. The trailing tag is LIVE (red) for in-play, else the date.
function matchRow(m) {
  const played = m.home_score != null;
  const pens = (m.home_pens != null && m.away_pens != null)
    ? `<span class="match-pens">pens ${m.home_pens}-${m.away_pens}</span>` : '';
  const score = played ? `<span class="sh">${m.home_score}</span><span class="sd"> - </span><span class="sa">${m.away_score}</span>${pens}` : '<span class="sd">vs</span>';
  const clk = m.status === 'inprogress' ? 'min live-min' : 'min';
  const tag = m.status === 'inprogress'
    ? `<span class="live">● LIVE</span>`
    : m.status === 'delayed' ? `<span class="tag">Delayed</span>`
    : `<span class="tag">${matchDay(m.kickoff_ts)}</span>`;
  const bold = (side) => m.winner === (side === 'home' ? 1 : 2) ? ' won' : '';
  const href = m.event_id != null ? ` onclick="location.href='/match.html?id=${m.event_id}'" style="cursor:pointer"` : '';
  const venue = m.venue ? `<div class="match-venue"${href}>${svg('pin')}${m.venue}</div>` : '';
  return `<div class="match"${href}>
    <span class="${clk}">${matchClock(m)}</span>
    <span class="tm${bold('home')}">${teamBadge(m, 'home')}<span class="nm">${m.home}</span>${rankBadge(m.home_rank)}</span>
    <span class="sc">${score}</span>
    <span class="tm away${bold('away')}">${rankBadge(m.away_rank)}<span class="nm">${m.away}</span>${teamBadge(m, 'away')}</span>
    ${tag}</div>${venue}`;
}

// ---- "has highlights" marker -------------------------------------------------
// A small ▶ badge next to players whose highlight reel we've analysed (Top 25 are
// pre-warmed; grows as profiles are viewed). The set loads once; rows render a
// hidden badge tagged with the player name, and decorateHighlights() reveals the
// ones in the set (covers the race where a list renders before the set arrives).
let HL_PLAYERS = new Set();
const hlAttr = (name) => String(name || '').replace(/"/g, '&quot;');
function hlBadge(name) {
  const on = HL_PLAYERS.has(name);
  return `<span class="hl-mark" data-hlp="${hlAttr(name)}"${on ? '' : ' hidden'} title="Highlights available">▶</span>`;
}
function decorateHighlights() {
  document.querySelectorAll('.hl-mark[data-hlp]').forEach(el => {
    if (HL_PLAYERS.has(el.getAttribute('data-hlp'))) el.hidden = false;
  });
}
api('/api/highlight_players').then(d => {
  HL_PLAYERS = new Set((d && d.players) || []);
  decorateHighlights();
}).catch(() => {});

// ---- skill example clips -----------------------------------------------------
// A self-hosted example clip for each signature move (/clips/<id>.mp4). Click a
// move on a profile to see what it looks like. Maps the AI's skill phrasing -> id.
const SKILL_CLIP = {
  stepover: 'stepover', elastico: 'elastico', 'la croqueta': 'la_croqueta', roulette: 'roulette',
  'cruyff turn': 'cruyff_turn', nutmeg: 'nutmeg', 'body feint': 'body_feint',
  'chop/cut inside': 'chop', chop: 'chop', 'cut inside': 'chop', 'ball roll': 'ball_roll',
  rabona: 'rabona', 'rainbow flick': 'rainbow_flick', sombrero: 'sombrero', backheel: 'backheel',
  'fake shot': 'fake_shot', 'chip/dink': 'chip', chip: 'chip', dink: 'chip', trivela: 'trivela',
  curler: 'curler', volley: 'volley', knuckleball: 'knuckleball',
};
const SKILL_CLIPS_ENABLED = false;  // OFF: hides all skill clips (own + generic). Files/data kept; flip to re-enable.
function skillClipId(name) {
  if (!SKILL_CLIPS_ENABLED) return null;
  const k = String(name || '').toLowerCase().trim();
  if (SKILL_CLIP[k]) return SKILL_CLIP[k];
  const norm = k.replace(/[^a-z]/g, '');
  for (const key in SKILL_CLIP) {
    const nk = key.replace(/[^a-z]/g, '');
    if (nk && (norm.startsWith(nk) || nk.startsWith(norm))) return SKILL_CLIP[key];
  }
  return null;
}
function openSkillClip(name) {
  const id = skillClipId(name);
  if (!id) return;
  const e = (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
  let m = document.getElementById('skClipModal');
  if (!m) { m = document.createElement('div'); m.id = 'skClipModal'; m.className = 'sk-modal'; document.body.appendChild(m); }
  m.innerHTML = `<div class="sk-modal-bd"><button class="sk-close" aria-label="Close">✕</button>
    <video src="/clips/${id}.mp4" autoplay loop muted playsinline controls></video>
    <div class="sk-cap"><b>${e(name)}</b> — example</div></div>`;
  m.hidden = false;
  const close = () => { m.hidden = true; const v = m.querySelector('video'); if (v) v.pause(); };
  m.onclick = (ev) => { if (ev.target === m || ev.target.classList.contains('sk-close')) close(); };
  document.addEventListener('keydown', function esc(ev) { if (ev.key === 'Escape') { close(); document.removeEventListener('keydown', esc); } });
}
// Open a specific clip URL (used for per-player skill clips cut from their own reel).
function openClipUrl(url, label) {
  if (!url) return;
  const e = (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
  let m = document.getElementById('skClipModal');
  if (!m) { m = document.createElement('div'); m.id = 'skClipModal'; m.className = 'sk-modal'; document.body.appendChild(m); }
  m.innerHTML = `<div class="sk-modal-bd"><button class="sk-close" aria-label="Close">✕</button>
    <video src="${e(url)}" autoplay loop muted playsinline controls></video>
    <div class="sk-cap"><b>${e(label || 'Signature move')}</b></div></div>`;
  m.hidden = false;
  const close = () => { m.hidden = true; const v = m.querySelector('video'); if (v) v.pause(); };
  m.onclick = (ev) => { if (ev.target === m || ev.target.classList.contains('sk-close')) close(); };
  document.addEventListener('keydown', function esc(ev) { if (ev.key === 'Escape') { close(); document.removeEventListener('keydown', esc); } });
}
// delegated: data-clipurl (this player's own clip) or data-skillclip (generic example)
document.addEventListener('click', (e) => {
  const own = e.target.closest && e.target.closest('[data-clipurl]');
  if (own) { e.preventDefault(); e.stopPropagation(); openClipUrl(own.getAttribute('data-clipurl'), own.getAttribute('data-cliplabel')); return; }
  const el = e.target.closest && e.target.closest('[data-skillclip]');
  if (el) { e.preventDefault(); e.stopPropagation(); openSkillClip(el.getAttribute('data-skillclip')); }
});

// player list row used by rankings / trending
function playerRow(p, { chip, arrow, value } = {}) {
  const end = chip ? `<span class="ratingchip">${p.rating}</span>`
    : arrow ? `<span class="up">▲</span><span>${value ?? p.rating}</span>`
    : `<span>${value ?? p.rating}</span>`;
  return `<div class="prow" onclick="location.href='${pHref(p.player)}'"><span class="rk">${p.rank}</span>
    <span class="pic" title="${p.player}">${avatarHTML(p.photo, p.player)}</span>
    <span><div class="nm">${p.player}${hlBadge(p.player)}</div><div class="sub">${crestHTML(p.team_logo, 'crest-sm')}${[p.team, p.rank_label || p.position].filter(Boolean).join(' · ')}</div></span>
    <span class="end">${end}</span></div>`;
}

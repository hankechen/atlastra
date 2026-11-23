// Admin dashboard: usage rates, sign-ups, top pages, engagement.
// Data comes from /api/admin/overview (server-side admin-session gated). This page
// is not secret — a non-admin just gets a friendly "admins only" message.
renderSidebar('Dashboard');

const OUT = document.getElementById('adm-out');
let charts = [];

function cssv(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
function fmt(n) { return (n ?? 0).toLocaleString(); }
function ago(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 3600) return Math.max(1, Math.round(s / 60)) + 'm ago';
  if (s < 86400) return Math.round(s / 3600) + 'h ago';
  return Math.round(s / 86400) + 'd ago';
}
function esc(s) { return (s ?? '').toString().replace(/[&<>"]/g, c =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }

function tile(icon, value, label) {
  return `<div class="tile"><div class="ic">${icon}</div><b>${value}</b><span>${label}</span></div>`;
}
function tblRows(rows) {
  return rows.length
    ? rows.map(r => `<tr><td class="p">${esc(r.path)}</td><td>${fmt(r.count)}</td></tr>`).join('')
    : `<tr><td class="p muted">No data yet</td><td>—</td></tr>`;
}

// Auto-generated posts now auto-publish (see webapp/auto_blog.py) -- this list is a
// retroactive audit trail, not a pre-publish review queue. Status decides the action:
// 'published' -> unpublish; 'draft' -> approve/discard (only reachable if something
// left a row mid-flight, e.g. a crash between save and approve); 'discarded' -> none.
function postCard(p) {
  const actions = p.status === 'published'
    ? `<button class="btn btn-ghost btn-sm" data-act="unpublish">⨯ Unpublish</button>`
    : p.status === 'draft'
    ? `<button class="btn btn-primary btn-sm" data-act="approve">✓ Approve &amp; publish</button>
       <button class="btn btn-ghost btn-sm" data-act="discard">✕ Discard</button>`
    : `<span class="muted">discarded</span>`;
  return `<div class="adm-draft" data-slug="${esc(p.slug)}">
    <div class="adm-draft-h">
      <span class="blog-emoji sm">${esc(p.emoji || '📝')}</span>
      <div class="adm-draft-t"><b>${esc(p.title)}</b><span class="muted">${esc(p.subtitle || '')}</span></div>
    </div>
    <div class="adm-draft-meta">
      <span>${esc(p.player || '')}</span><span>·</span><span>${p.read_min || 3} min</span>
      <span>·</span><span>${esc(p.model || '')}</span><span>·</span><span>week ${esc(p.week || '')}</span>
      <span>·</span><span>${esc(p.status || '')}</span>
    </div>
    <div class="adm-draft-actions">
      <a class="btn btn-ghost btn-sm" href="/blogpost.html?slug=${encodeURIComponent(p.slug)}&preview=1" target="_blank">👁 View</a>
      ${actions}
    </div>
  </div>`;
}

async function blogAction(path, slug) {
  try { await apiPost(path, { slug }); } catch { /* surfaced by the refresh below */ }
  loadDrafts();
}

// Why the last check didn't produce a post -- distinguishes "hasn't run yet" from
// "ran and found nothing to say" from "ran and the AI call actually failed", which
// otherwise all looked identical as an empty list. See blog.record_refresher_attempt.
function lastAttemptNote(la) {
  if (!la) return 'The weekly auto-writer hasn’t run yet since the last restart.';
  const when = ago(new Date(la.checked_at).getTime() / 1000);
  if (la.available) return `Last check ${when} published a post (see below).`;
  const reason = la.skipped || 'unknown reason';
  const isFailure = /LLM|validation|Exception|Error/i.test(reason);
  return `${isFailure ? '⚠️' : '✓'} Last check ${when}: ${esc(reason)}` +
    (isFailure ? ' — try "Generate now" once that clears up.' : '');
}

async function loadDrafts() {
  const el = document.getElementById('adm-drafts');
  if (!el) return;
  let d; try { d = await api('/api/admin/blog/drafts'); } catch { return; }
  const posts = (d && d.posts) || [];
  el.innerHTML = `
    <div class="card-h" style="margin-bottom:12px">
      <h3>Recent auto-written posts</h3>
      <button class="btn btn-ghost btn-sm" id="admGenNow">✨ Generate now</button>
    </div>
    ${posts.length ? posts.map(postCard).join('')
      : `<div class="adm-err" style="padding:20px">None yet. ${lastAttemptNote(d && d.last_attempt)}</div>`}`;
  el.querySelectorAll('.adm-draft').forEach((card) => {
    const slug = card.dataset.slug;
    const approve = card.querySelector('[data-act="approve"]');
    const discard = card.querySelector('[data-act="discard"]');
    const unpublish = card.querySelector('[data-act="unpublish"]');
    if (approve) approve.onclick = () => blogAction('/api/admin/blog/approve', slug);
    if (discard) discard.onclick = () => {
      if (confirm('Discard this draft? This can’t be undone.')) blogAction('/api/admin/blog/discard', slug);
    };
    if (unpublish) unpublish.onclick = () => {
      if (confirm('Unpublish this post? It will come off the public site.')) blogAction('/api/admin/blog/unpublish', slug);
    };
  });
  const gen = document.getElementById('admGenNow');
  if (gen) gen.onclick = async () => {
    gen.disabled = true; gen.textContent = 'Writing…';
    try { await apiPost('/api/admin/blog/generate', { force: true }); } catch { /* shown by refresh */ }
    await loadDrafts();
  };
}

function render(d) {
  const u = d.users, t = d.traffic, c = d.content;
  OUT.innerHTML = `
    <div id="adm-drafts" style="margin-bottom:18px"><div class="adm-err">Loading drafts…</div></div>

    <div class="card-h" style="margin-bottom:12px"><h3>Traffic</h3></div>
    <div class="tiles" style="margin-bottom:18px">
      ${tile('👥', fmt(t.uniq_1d), 'Unique visitors · 24h')}
      ${tile('📈', fmt(t.hits_1d), 'Requests · 24h')}
      ${tile('📄', fmt(t.page_1d), 'Page views · 24h')}
      ${tile('🔌', fmt(t.api_1d), 'API calls · 24h')}
      ${tile('🗓️', fmt(t.uniq_7d), 'Unique visitors · 7d')}
      ${tile('∑', fmt(t.hits_total), 'Requests · all time')}
    </div>

    <div class="adm-grid" style="margin-bottom:18px">
      <div class="card"><div class="card-h"><h3>Requests · last 24 hours</h3></div>
        <div class="adm-chart"><canvas id="chHourly"></canvas></div></div>
      <div class="card"><div class="card-h"><h3>Requests · last 30 days</h3></div>
        <div class="adm-chart"><canvas id="chDaily"></canvas></div></div>
    </div>

    <div class="card-h" style="margin-bottom:12px"><h3>Accounts</h3></div>
    <div class="tiles" style="margin-bottom:18px">
      ${tile('🧑', fmt(u.total), 'Registered users')}
      ${tile('🟢', fmt(u.active_sessions), 'Active sessions')}
      ${tile('✨', fmt(u.new_1d), 'New · 24h')}
      ${tile('📅', fmt(u.new_7d), 'New · 7d')}
      ${tile('🔑', fmt(u.password), 'Password logins')}
      ${tile('🇬', fmt(u.google), 'Google logins')}
    </div>

    <div class="adm-grid" style="margin-bottom:18px">
      <div class="card"><div class="card-h"><h3>Sign-ups · last 30 days</h3></div>
        <div class="adm-chart"><canvas id="chSignup"></canvas></div></div>
      <div class="card"><div class="card-h"><h3>Newest users</h3></div>
        <div class="adm-list">${
          u.recent.length ? u.recent.map(r => `
            <div class="adm-u"><span class="who">
              <b>${esc(r.username)}</b>
              ${r.admin ? '<span class="tag a">admin</span>' : ''}
              ${r.google ? '<span class="tag g">google</span>' : ''}
            </span><span class="when">${ago(r.created)}</span></div>`).join('')
          : '<div class="adm-err">No users yet</div>'
        }</div></div>
    </div>

    <div class="adm-grid" style="margin-bottom:18px">
      <div class="card"><div class="card-h"><h3>Top pages · 30d</h3></div>
        <table class="adm-tbl"><tbody>${tblRows(t.top_pages)}</tbody></table></div>
      <div class="card"><div class="card-h"><h3>Top API endpoints · 30d</h3></div>
        <table class="adm-tbl"><tbody>${tblRows(t.top_api)}</tbody></table></div>
    </div>

    <div class="card-h" style="margin-bottom:12px"><h3>Engagement</h3></div>
    <div class="tiles" style="margin-bottom:18px">
      ${tile('💬', fmt(c.comments), 'Comments')}
      ${tile('🆕', fmt(c.comments_7d), 'Comments · 7d')}
      ${tile('🎮', fmt(c.scores), 'Game scores')}
      ${tile('🏆', fmt(u.admins), 'Admins')}
    </div>
    <div class="card"><div class="card-h"><h3>Games played</h3></div>
      <table class="adm-tbl"><tbody>${
        c.games.length ? c.games.map(g => `<tr><td class="p">${esc(g.game)}</td>
          <td>${fmt(g.plays)} plays · ${fmt(g.players)} players</td></tr>`).join('')
        : '<tr><td class="p muted">No games played yet</td><td>—</td></tr>'
      }</tbody></table></div>`;

  drawCharts(d);
  loadDrafts();
}

function drawCharts(d) {
  charts.forEach(ch => ch.destroy());
  charts = [];
  const accent = cssv('--accent') || '#5570f0';
  const grid = cssv('--line') || 'rgba(150,158,178,.22)';
  const muted = cssv('--muted') || '#9aa4ba';
  const green = cssv('--green') || '#34c46a';

  const bar = (id, labels, data, color) => {
    const el = document.getElementById(id);
    if (!el) return;
    charts.push(new Chart(el, {
      type: 'bar',
      data: { labels, datasets: [{ data, backgroundColor: color, borderRadius: 4,
        maxBarThickness: 26 }] },
      options: {
        maintainAspectRatio: false, plugins: { legend: { display: false } },
        scales: {
          x: { grid: { display: false }, ticks: { color: muted, font: { size: 10 },
               maxRotation: 0, autoSkip: true, maxTicksLimit: 12 } },
          y: { beginAtZero: true, grid: { color: grid }, ticks: { color: muted,
               precision: 0, maxTicksLimit: 5 } },
        },
      },
    }));
  };

  const h = d.traffic.hourly_series;
  bar('chHourly', h.map(x => x.hours_ago === 0 ? 'now' : `-${x.hours_ago}h`),
      h.map(x => x.count), accent);

  const dd = d.traffic.daily_series;
  bar('chDaily', dd.map(x => x.days_ago === 0 ? 'today' : `-${x.days_ago}d`),
      dd.map(x => x.count), accent);

  const s = d.users.signups_series;
  bar('chSignup', s.map(x => x.days_ago === 0 ? 'today' : `-${x.days_ago}d`),
      s.map(x => x.count), green);
}

// System Health: reliability signals a human should notice without having to
// be told the site feels off (see memory fotmob-signing-break-oct13 -- the
// live feed went to zero rows for days with nothing anywhere saying so).
async function loadHealth() {
  const el = document.getElementById('adm-health');
  if (!el) return;
  let h; try { h = await api('/api/admin/health'); } catch { return; }
  const lf = h.live_feed, dp = h.deploy;
  const lfText = lf.ok ? `Updated ${ago(lf.updated_at)}` : (lf.detail || 'Not updating');
  const dpText = dp.available
    ? `${esc(dp.sha)} · ${ago(new Date(dp.deployed_at).getTime() / 1000)}`
    : (dp.detail || 'Unknown');
  el.innerHTML = `
    <div class="card">
      <div class="card-h" style="margin-bottom:4px"><h3>System Health</h3></div>
      <div class="adm-health">
        <div class="adm-health-row">
          <div class="adm-health-l"><span class="adm-dot ${lf.ok ? 'ok' : 'bad'}"></span><b>Live match feed</b></div>
          <div class="adm-health-r ${lf.ok ? '' : 'bad'}">${esc(lfText)}</div>
        </div>
        <div class="adm-health-row">
          <div class="adm-health-l"><span class="adm-dot na"></span><b>Last deploy</b></div>
          <div class="adm-health-r">${esc(dpText)}</div>
        </div>
      </div>
    </div>`;
}

async function load() {
  loadHealth();
  try {
    render(await api('/api/admin/overview'));
  } catch (e) {
    OUT.innerHTML = `<div class="adm-err">${
      /admin/i.test(e.message) ? '🔒 Admins only. Sign in with an admin account to view this dashboard.'
                               : 'Couldn’t load dashboard: ' + esc(e.message)}</div>`;
  }
}

load();
setInterval(load, 30000);   // live-ish refresh

renderSidebar('Manager Career');
attachSearchDropdown(document.getElementById('searchBox'));

const esc = (s) => (s == null ? '' : String(s)).replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const body = () => document.getElementById('crBody');

// Same icon/formatting convention as Tactics Lab's match-result card (webapp/frontend/js/
// tactics.js's matchHTML/evText/statRow) -- reusing its CSS classes (.tl-*) for visual
// consistency, but a small local copy here rather than importing that page's script: it's
// one big page-local closure with no exported pieces (see the Manager Career Mode plan).
const _EVICON = { goal: '⚽', yellow: '🟨', red: '🟥', miss: '❌', save: '🧤' };
function evText(e) {
  if (e.type === 'goal') {
    const how = e.how && e.how !== 'open play' ? ` <i class="tl-evhow">${esc(e.how)}</i>` : '';
    const as = e.assist ? `<span class="tl-evas">assist: ${esc(e.assist)}</span>` : '';
    return `<b>${esc(e.player)}</b>${how}${as}`;
  }
  const note = e.type === 'red' ? 'sent off' : e.type === 'yellow' ? 'booked' : (e.how || '');
  return `<span>${esc(e.player)}</span> <i class="tl-evhow">${esc(note)}</i>`;
}
function statRow(s) {
  const h = +s.home, a = +s.away, tot = (h + a) || 1, hp = Math.round(h / tot * 100);
  const fmt = (v) => s.dp ? v.toFixed(s.dp) : Math.round(v);
  return `<div class="tl-mstat"><b>${fmt(h)}</b><span class="tl-mslbl">${esc(s.label)}</span><b>${fmt(a)}</b>
      <span class="tl-msbar"><i class="you" style="width:${hp}%"></i><i class="opp" style="width:${100 - hp}%"></i></span></div>`;
}

const TACTIC_LABELS = { tempo: 'Tempo', width: 'Width', directness: 'Directness',
  patience: 'Final-third patience', counter: 'Counter-press', line_height: 'Defensive line',
  press: 'Press intensity', compactness: 'Compactness' };

let STATE = null;        // last /api/career/state (or /advance) payload
let SQUAD = null;        // {squad, roles, role_defaults, tactic_keys} for the lineup editor
let XI = null;           // editable copy of the xi wire array
let TACTICS = null;      // editable copy of the tactics body

// ---------------- start screen ----------------
async function renderStart() {
  let teams = [];
  try { teams = await api('/api/team_options'); } catch { teams = []; }
  body().innerHTML = `<section class="card" style="padding:24px;max-width:480px">
      <h3 style="margin-top:0">Start a career</h3>
      <p class="muted">Pick a club. Your save forks from its real current standing and
        remaining fixtures — today's results, not a fresh slate.</p>
      <label style="display:block;margin:14px 0">Club
        <select id="crTeam" style="width:100%;margin-top:6px">
          ${teams.map((t) => `<option value="${esc(t.team)}">${esc(t.team)}</option>`).join('')}
        </select>
      </label>
      <button class="btn btn-primary" id="crStart">Start Career</button>
      <div id="crStartErr" class="muted" style="margin-top:10px;color:var(--red)"></div>
    </section>`;
  document.getElementById('crStart').onclick = async () => {
    const team = document.getElementById('crTeam').value;
    const btn = document.getElementById('crStart');
    btn.disabled = true; btn.textContent = 'Starting…';
    try {
      const res = await apiPost('/api/career/start', { team });
      if (!res.available) throw new Error(res.error || 'Could not start a career.');
      STATE = res; await renderDashboard();
    } catch (e) {
      document.getElementById('crStartErr').textContent = e.message;
      btn.disabled = false; btn.textContent = 'Start Career';
    }
  };
}

// ---------------- standings table ----------------
function standingsTable(rows, highlightId) {
  return `<div class="ltbl-wrap"><table class="ltbl"><thead><tr>
      <th>#</th><th>Team</th><th>Pld</th><th>GD</th><th>Pts</th><th>Form</th>
    </tr></thead><tbody>${rows.map((r, i) =>
      `<tr class="ltbl-row${r.team_id === highlightId ? ' ucl' : ''}" style="cursor:default">
        <td class="pos">${i + 1}</td>
        <td class="tcell"><span class="tn">${esc(r.team)}</span></td>
        <td>${r.played ?? 0}</td>
        <td class="${r.gd > 0 ? 'pos-n' : r.gd < 0 ? 'neg-n' : ''}">${r.gd > 0 ? '+' : ''}${r.gd}</td>
        <td><b>${r.pts}</b></td>
        <td class="formcell">${(r.form || []).map((f) =>
          `<span class="form-pill form-${f}">${f}</span>`).join('')}</td>
      </tr>`
    ).join('')}</tbody></table></div>`;
}

// A UCL track has no full 36-club table (see webapp/career.py's module
// docstring) -- just this club's own evolving record, shown as a single row.
function uclRow(team, row) {
  return `<div class="ltbl-wrap"><table class="ltbl"><thead><tr>
      <th>Team</th><th>Pld</th><th>GD</th><th>Pts</th><th>Form</th>
    </tr></thead><tbody><tr class="ltbl-row ucl" style="cursor:default">
      <td class="tcell"><span class="tn">${esc(team)}</span></td>
      <td>${row.played ?? 0}</td>
      <td class="${row.gd > 0 ? 'pos-n' : row.gd < 0 ? 'neg-n' : ''}">${row.gd > 0 ? '+' : ''}${row.gd}</td>
      <td><b>${row.pts}</b></td>
      <td class="formcell">${(row.form || []).map((f) =>
        `<span class="form-pill form-${f}">${f}</span>`).join('')}</td>
    </tr></tbody></table></div>`;
}

// The full 36-club league-phase table (ucl.table, see webapp/career.py's
// _ucl_table_view): the real live UCL table with this club's row swapped for
// the career record. Zone bar on the left = UEFA's real bands: 1-8 straight to
// the Round of 16, 9-24 knockout playoff, 25+ out. Falls back to the
// single-row view if the live table couldn't be fetched.
function uclTable(ucl, team) {
  const rows = ucl.table || [];
  if (!rows.length) return uclRow(team, ucl.standings_row);
  const zone = (k) => k <= 8 ? 'var(--green)' : k <= 24 ? 'var(--amber, #e0a800)' : 'transparent';
  return `<div class="ltbl-wrap" style="max-height:520px;overflow-y:auto"><table class="ltbl"><thead><tr>
      <th>#</th><th>Team</th><th>Pld</th><th>GD</th><th>Pts</th>
    </tr></thead><tbody>${rows.map((r) =>
      `<tr class="ltbl-row${r.is_user ? ' ucl' : ''}" style="cursor:default">
        <td class="pos" style="border-left:3px solid ${zone(r.rank)}">${r.rank}</td>
        <td class="tcell">${r.logo ? `<img src="${esc(r.logo)}" alt="" loading="lazy" style="width:18px;height:18px;vertical-align:middle;margin-right:6px">` : ''}<span class="tn">${r.is_user ? '<b>' + esc(r.team) + '</b>' : esc(r.team)}</span></td>
        <td>${r.played ?? 0}</td>
        <td class="${r.gd > 0 ? 'pos-n' : r.gd < 0 ? 'neg-n' : ''}">${r.gd > 0 ? '+' : ''}${r.gd}</td>
        <td><b>${r.pts}</b></td>
      </tr>`).join('')}</tbody></table></div>
    <p class="muted" style="font-size:12px;margin-top:6px">
      <span style="color:var(--green)">▌</span> 1–8 Round of 16 &nbsp;
      <span style="color:var(--amber, #e0a800)">▌</span> 9–24 playoff &nbsp; 25+ out.
      Other clubs show their real current record.</p>`;
}

// A completed knockout tie, from ucl.history -- see webapp/career.py's
// _resolve_tie for the shape (round/opponent/agg/extra_time/pens/won).
function tieHistoryRow(t) {
  let detail = `${t.agg.us}–${t.agg.them}`;
  if (t.extra_time) detail += ' aet';
  if (t.pens) detail += `, ${t.pens.us}–${t.pens.them} pens`;
  return `<div class="cr-tie-row ${t.won ? 'win' : 'loss'}" style="display:flex;justify-content:space-between;
      padding:8px 0;border-bottom:1px solid var(--border)">
      <span>${esc(t.round)} <span class="muted">vs ${esc(t.opponent)}</span></span>
      <b style="color:${t.won ? 'var(--green)' : 'var(--red)'}">${t.won ? 'Won' : 'Lost'} ${esc(detail)}</b>
    </div>`;
}

// Everything below the single evolving record row: bracket progress once
// the league phase is behind the club, or the terminal outcome.
function uclStatusHTML(ucl) {
  const history = (ucl.history || []).map(tieHistoryRow).join('');
  if (ucl.stage === 'league_phase') {
    return ucl.league_phase_complete
      ? '<p class="muted" style="margin-top:10px">League phase complete.</p>' : '';
  }
  if (ucl.stage === 'eliminated_league_phase') {
    return `<p class="muted" style="margin-top:10px">Out in the league phase — ${esc(ucl.bracket_path)}.</p>`;
  }
  let banner = '';
  if (ucl.stage === 'champion') {
    banner = '<div class="card" style="padding:14px;margin-top:10px;border-left:4px solid var(--gold)">' +
      '<b>🏆 Champions of Europe</b></div>';
  } else if (ucl.stage === 'eliminated_knockout') {
    const last = (ucl.history || [])[ucl.history.length - 1];
    banner = `<p class="muted" style="margin-top:10px">Eliminated in the ${esc((last || {}).round || 'knockout stage')}.</p>`;
  } else if (ucl.current_tie) {
    const t = ucl.current_tie;
    const leg = t.one_off ? 'Final' : `Leg ${t.legs.length + 1} of 2`;
    banner = `<p class="muted" style="margin-top:10px">${esc(t.round)} vs ${esc(t.opponent)} — ${esc(leg)}</p>`;
  }
  return `${history ? `<div style="margin-top:10px">${history}</div>` : ''}${banner}`;
}

// ---------------- lineup editor ----------------
function roleOptions(family, selected) {
  const names = Object.keys((SQUAD.roles || {})[family] || {});
  return names.map((n) => `<option value="${esc(n)}"${n === selected ? ' selected' : ''}>${esc(n)}</option>`).join('');
}
function playerOptions(selectedName) {
  return (SQUAD.squad || []).map((p) =>
    `<option value="${esc(p.player)}"${p.player === selectedName ? ' selected' : ''}>${esc(p.player)} (${p.rating})</option>`
  ).join('');
}
function lineupHTML() {
  const rows = XI.map((slot, i) => {
    const name = slot.player ? slot.player.player : '';
    return `<div class="cr-slot">
        <span class="cr-slot-pos">${esc(slot.family)}</span>
        <select data-i="${i}" class="cr-slot-player">
          <option value="">— empty —</option>${playerOptions(name)}
        </select>
        <select data-i="${i}" class="cr-slot-role">${roleOptions(slot.family, slot.role)}</select>
      </div>`;
  }).join('');
  const sliders = (SQUAD.tactic_keys || []).map((k) => `<div class="tl-slider">
      <div class="tl-slabel"><span>${TACTIC_LABELS[k] || k}</span><b id="crVal_${k}">${TACTICS[k]}</b></div>
      <input type="range" min="0" max="100" value="${TACTICS[k]}" data-k="${k}" class="cr-tactic">
    </div>`).join('');
  return `<div class="cr-lineup">
      <div class="cr-lineup-xi">${rows}</div>
      <div class="cr-lineup-tac">${sliders}</div>
    </div>`;
}
function wireLineupEditor() {
  document.querySelectorAll('.cr-slot-player').forEach((sel) => {
    sel.onchange = () => {
      const i = +sel.dataset.i;
      const name = sel.value;
      const p = (SQUAD.squad || []).find((x) => x.player === name);
      XI[i].player = p ? { player: p.player, rating: p.rating, position: p.position,
        photo: p.photo, breakout: p.breakout } : null;
    };
  });
  document.querySelectorAll('.cr-slot-role').forEach((sel) => {
    sel.onchange = () => { XI[+sel.dataset.i].role = sel.value; };
  });
  document.querySelectorAll('.cr-tactic').forEach((inp) => {
    inp.oninput = () => {
      TACTICS[inp.dataset.k] = +inp.value;
      document.getElementById('crVal_' + inp.dataset.k).textContent = inp.value;
    };
  });
}

// ---------------- dashboard ----------------
async function renderDashboard() {
  const s = STATE;
  if (s.season_complete) { renderSeasonComplete(s); return; }

  // Seed the lineup editor from the last lineup played, or a fresh auto-XI the first time.
  if (!SQUAD) {
    let sq;
    try { sq = await api('/api/tactics/squad?team=' + encodeURIComponent(s.team)); }
    catch { sq = null; }
    if (!sq || !sq.available) {
      body().innerHTML = `<div class="empty-state">Could not load ${esc(s.team)}'s squad right now — try again shortly.</div>`;
      return;
    }
    SQUAD = sq;
    XI = s.last_xi || sq.xi;
    TACTICS = s.last_tactics || sq.tactic_defaults;
  }

  const track = s.next_track || 'domestic';         // which track "Play Matchday" advances
  const nf = track === 'ucl' ? (s.ucl && s.ucl.next_fixture) : s.domestic.next_fixture;
  let fixtureLabel = `Matchday ${s.domestic.matchday + 1} of ${s.domestic.total_matchdays}`;
  if (track === 'ucl' && nf) {
    fixtureLabel = nf.round
      ? `Champions League · ${esc(nf.round)}${nf.legs_total > 1 ? ` · Leg ${nf.leg} of ${nf.legs_total}` : ''}`
      : 'Champions League';
  }
  const fixtureCard = nf
    ? `<div class="card" style="padding:16px;margin-bottom:16px">
        <div class="muted">${fixtureLabel}</div>
        <h3 style="margin:4px 0">${nf.is_home ? esc(s.team) + ' vs ' + esc(nf.opponent)
                                               : esc(nf.opponent) + ' vs ' + esc(s.team)}</h3>
      </div>`
    : '';

  const uclPanel = s.ucl ? `<div class="card" style="padding:16px;margin-top:16px">
      <h3 style="margin-top:0">Champions League</h3>
      ${uclTable(s.ucl, s.team)}
      ${uclStatusHTML(s.ucl)}
    </div>` : '';

  body().innerHTML = `
    <div class="cmp-board">
      <div>
        ${fixtureCard}
        <div class="card" style="padding:16px">
          <h3 style="margin-top:0">Lineup &amp; Tactics</h3>
          ${lineupHTML()}
          <button class="btn btn-primary" id="crPlay" style="margin-top:14px">▶ Play Matchday</button>
          <div id="crPlayErr" class="muted" style="margin-top:10px;color:var(--red)"></div>
        </div>
      </div>
      <div>
        <div class="card" style="padding:16px">
          <h3 style="margin-top:0">${esc(s.league_key)}</h3>
          ${standingsTable(s.domestic.standings, s.team_id)}
          <button class="btn btn-ghost btn-sm" id="crDelete" style="margin-top:14px">Delete career &amp; restart</button>
        </div>
        ${uclPanel}
      </div>
    </div>
    <div id="crResult"></div>`;
  wireLineupEditor();
  document.getElementById('crPlay').onclick = playMatchday;
  document.getElementById('crDelete').onclick = async () => {
    if (!confirm('Delete this career? This can’t be undone.')) return;
    await apiPost('/api/career/delete', {});
    STATE = null; SQUAD = null; XI = null; TACTICS = null;
    await renderStart();
  };
}

async function playMatchday() {
  const btn = document.getElementById('crPlay');
  btn.disabled = true; btn.textContent = 'Simulating…';
  let res;
  try {
    res = await apiPost('/api/career/advance', { xi: XI, tactics: TACTICS });
    if (!res.available) throw new Error(res.error || 'Could not play the matchday.');
  } catch (e) {
    document.getElementById('crPlayErr').textContent = e.message;
    btn.disabled = false; btn.textContent = '▶ Play Matchday';
    return;
  }
  renderResult(res);
}

// ---------------- result screen ----------------
function otherResultsHTML(others, standingsByIdBefore) {
  if (!others.length) return '';
  return `<div class="cr-others">${others.map((o) => {
    const h = (standingsByIdBefore[o.home_team_id] || {}).team || 'Home';
    const a = (standingsByIdBefore[o.away_team_id] || {}).team || 'Away';
    return `<div class="cr-other-row"><span>${esc(h)}</span><b>${o.home_goals}–${o.away_goals}</b><span>${esc(a)}</span></div>`;
  }).join('')}</div>`;
}

// After a knockout leg completes its tie (last leg played, result decided) --
// see webapp/career.py's _resolve_tie. null for every other matchday,
// including the first leg of a still-open two-legged tie.
function tieDecisionHTML(td) {
  if (!td) return '';
  let detail = `${td.agg.us}–${td.agg.them} on aggregate`;
  if (td.extra_time) detail += ' (after extra time)';
  if (td.pens) detail += `, ${td.won ? 'won' : 'lost'} ${td.pens.us}–${td.pens.them} on penalties`;
  return `<div class="card" style="padding:16px;margin-top:12px;border-left:4px solid ${td.won ? 'var(--green)' : 'var(--red)'}">
      <b>${td.won ? '✅ Through' : '❌ Eliminated'}</b> — ${esc(detail)}
    </div>`;
}

function renderResult(res) {
  const r = res.user_result;
  const byId = {}; (STATE.domestic.standings || []).forEach((row) => { byId[row.team_id] = row; });
  const evs = (r.events || []).length ? r.events.map((e) => `<div class="tl-ev ${esc(e.side)} ${esc(e.type)}">
        <span class="tl-evl">${e.side === 'home' ? evText(e) : ''}</span>
        <span class="tl-evm">${_EVICON[e.type] || '•'}<i>${esc(e.label)}</i></span>
        <span class="tl-evr">${e.side === 'away' ? evText(e) : ''}</span></div>`).join('')
    : '<div class="tl-noweak">A goalless, incident-free 90 minutes.</div>';
  const m = r.motm;
  const motm = m ? `<div class="tl-motm"><span class="tl-lph">${m.photo ? `<img src="${esc(m.photo)}" alt="" loading="lazy">` : ''}</span>
      <div><div class="tl-motmt">⭐ Man of the match</div>
        <b>${esc(m.player)}</b> <span class="muted">${m.goals ? `${m.goals} goal${m.goals > 1 ? 's' : ''}` : ''}${m.assists ? ` · ${m.assists} assist${m.assists > 1 ? 's' : ''}` : ''}</span></div></div>` : '';

  document.getElementById('crResult').innerHTML = `<section class="card" style="padding:16px;margin-top:16px">
      <div class="tl-mscore"><span class="tl-mteam you">${esc(r.home)}</span>
        <span class="tl-mnum">${r.score.home}<i>–</i>${r.score.away}</span>
        <span class="tl-mteam opp">${esc(r.away)}</span></div>
      <div class="tl-mstory">${esc(r.story || '')}</div>
      ${motm}
      <div class="tl-sechdr">⏱ Match events</div>
      <div class="tl-evs">${evs}</div>
      <div class="tl-sechdr">📊 Match stats</div>
      <div class="tl-mstats">${(r.stats || []).map(statRow).join('')}</div>
      ${(res.other_results || []).length ? `<div class="tl-sechdr">Elsewhere this matchday</div>
      ${otherResultsHTML(res.other_results, byId)}` : ''}
      ${(res.skipped_ucl_opponents || []).length ? `<p class="muted" style="margin-top:10px">
        Couldn't field ${res.skipped_ucl_opponents.map(esc).join(', ')} — skipped, no data available for
        that squad.</p>` : ''}
      ${tieDecisionHTML(res.tie_decision)}
      <button class="btn btn-primary" id="crContinue" style="margin-top:16px">
        ${res.season_complete ? 'See final standings →'
          : res.ucl_stage === 'knockout' || res.ucl_stage === 'champion' ? 'Continue →'
          : 'Continue to next matchday →'}</button>
    </section>`;

  SQUAD = null; XI = null; TACTICS = null;     // re-seed from the freshly-played lineup next render
  document.getElementById('crContinue').onclick = async () => {
    // Re-fetch rather than patch STATE in place: simpler than threading the
    // just-played xi/tactics back into a synthetic state object, and this
    // button is clicked once per matchday, not a hot path.
    let st;
    try { st = await api('/api/career/state'); } catch { st = null; }
    if (!st || !st.available) { await renderStart(); return; }
    STATE = st;
    await renderDashboard();
  };
  document.getElementById('crResult').scrollIntoView({ behavior: 'smooth' });
}

function renderSeasonComplete(s) {
  const uclBit = s.ucl
    ? `<h3 style="margin-top:20px">Champions League</h3>${uclTable(s.ucl, s.team)}
       ${uclStatusHTML(s.ucl)}`
    : '';
  body().innerHTML = `<section class="card" style="padding:24px">
      <h3 style="margin-top:0">🏆 Season complete</h3>
      <p class="muted">Final standing for ${esc(s.team)}.</p>
      ${standingsTable(s.domestic.standings, s.team_id)}
      ${uclBit}
      <button class="btn btn-primary" id="crRestart" style="margin-top:16px">Start a new career</button>
    </section>`;
  document.getElementById('crRestart').onclick = async () => {
    await apiPost('/api/career/delete', {});
    STATE = null; SQUAD = null; XI = null; TACTICS = null;
    await renderStart();
  };
}

// ---------------- boot ----------------
async function boot() {
  await Auth.me();
  if (!Auth.user) {
    body().innerHTML = `<section class="card" style="padding:24px;max-width:480px">
        <h3 style="margin-top:0">Sign in to play</h3>
        <p class="muted">A career is a persistent save tied to your account.</p>
        <button class="btn btn-primary" id="crSignIn">Sign in</button>
      </section>`;
    document.getElementById('crSignIn').onclick = () => openAuthModal('login');
    return;
  }
  let st;
  try { st = await api('/api/career/state'); } catch { st = { available: false }; }
  if (!st.available) { await renderStart(); return; }
  STATE = st;
  await renderDashboard();
}
boot();

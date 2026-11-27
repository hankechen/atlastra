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
let FORMATION = null;    // formation dropdown value ('Custom' once players are dragged off a preset)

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
// Same pitch view as Tactics Lab (webapp/frontend/js/tactics.js: chipHTML,
// fieldSVG, openSlotEditor, drag-to-swap), reusing its .tl-* CSS. A local copy
// rather than loading tactics.js, which is one page-local closure that boots
// its own page on load. XI slots are the same wire shape both pages send to
// the engine ({id, family, line, x, y, role, player}).
const _SEASON_TAG = /\s*\((\d{4}\/\d{2})\)\s*$/;
const stripSeason = (n) => (n || '').replace(_SEASON_TAG, '');
const surname = (n) => stripSeason(n).split(' ').slice(-1)[0];

function chipHTML(s) {
  const p = s.player, nm = p ? surname(p.player) : '—';
  const ph = p && p.photo ? `<img src="${esc(p.photo)}" alt="" loading="lazy" draggable="false">` : '';
  const brk = p && p.breakout
    ? (p.breakout > 0 ? '<i class="tl-brk" title="Breakout season">⚡</i>'
                      : '<i class="tl-brk down" title="Below his usual level this season">↓</i>')
    : '';
  return `<button class="tl-chip" style="left:${s.x}%;bottom:${s.y}%" data-slot="${esc(s.id)}">
      <span class="tl-phwrap"><span class="tl-ph">${ph}</span><i class="tl-rt">${p ? p.rating : '-'}</i>${brk}</span>
      <span class="tl-nm">${esc(nm)}</span>
      <span class="tl-role">${esc(s.role)}</span></button>`;
}
function fieldSVG() {
  return `<svg class="tl-field" viewBox="0 0 100 130" preserveAspectRatio="none" aria-hidden="true">
    <g fill="none" stroke="#dfeee5" stroke-opacity="0.16" stroke-width="0.5">
      <line x1="0" y1="65" x2="100" y2="65"/><circle cx="50" cy="65" r="11"/>
      <rect x="26" y="0" width="48" height="17"/><rect x="38" y="0" width="24" height="6.5"/>
      <path d="M39.5 17 A 10 10 0 0 0 60.5 17"/>
      <rect x="26" y="113" width="48" height="17"/><rect x="38" y="123.5" width="24" height="6.5"/>
      <path d="M39.5 113 A 10 10 0 0 1 60.5 113"/></g>
    <g fill="#dfeee5" fill-opacity="0.18" stroke="none">
      <circle cx="50" cy="65" r="0.8"/><circle cx="50" cy="11.5" r="0.8"/><circle cx="50" cy="118.5" r="0.8"/></g>
    <g stroke="#dfeee5" stroke-opacity="0.4" stroke-width="1.4">
      <line x1="43" y1="0.5" x2="57" y2="0.5"/><line x1="43" y1="129.5" x2="57" y2="129.5"/></g>
  </svg>`;
}
function renderPitch() {
  const el = document.getElementById('crPitch');
  if (!el) return;
  el.innerHTML = fieldSVG() + XI.map(chipHTML).join('');
  el.querySelectorAll('.tl-chip').forEach((c) => c.addEventListener('pointerdown', (e) => chipDown(e, c)));
}
const _wireP = (p) => (p ? { player: p.player, rating: p.rating, position: p.position,
  photo: p.photo, breakout: p.breakout } : null);

function openSlotEditor(slotId) {
  closePop();
  const s = XI.find((x) => x.id === slotId); if (!s) return;
  const roles = (SQUAD.roles || {})[s.family] || {};
  const roleOpts = Object.keys(roles).map((rn) => `<option${rn === s.role ? ' selected' : ''}>${esc(rn)}</option>`).join('');
  const used = new Set(XI.map((x) => x.player && x.player.player));
  const swap = [...(SQUAD.squad || [])].sort((x, y) => y.rating - x.rating).map((p) =>
    `<option value="${esc(p.player)}"${s.player && p.player === s.player.player ? ' selected' : ''}>${esc(p.player)} · ${esc(p.position || '')} · ${p.rating}${used.has(p.player) && (!s.player || p.player !== s.player.player) ? ' (in XI)' : ''}</option>`).join('');
  const pop = document.createElement('div'); pop.className = 'tl-pop'; pop.id = 'tlPop';
  pop.innerHTML = `<div class="tl-pop-bd">
      <div class="tl-pop-h"><b>${esc(s.player ? s.player.player : s.id)}</b><button class="tl-pop-x">✕</button></div>
      <div class="tl-bio">${s.player ? esc((s.player.position || '') + ' · rating ' + s.player.rating) : ''}</div>
      <label class="tl-pf"><span>Role</span><select id="popRole">${roleOpts}</select></label>
      <div class="tl-rnote" id="popNote">${esc((roles[s.role] || {}).note || '')}</div>
      <label class="tl-pf"><span>Player</span><select id="popSwap">${swap}</select></label></div>`;
  document.body.appendChild(pop);
  document.getElementById('popRole').onchange = (e) => {
    s.role = e.target.value;
    document.getElementById('popNote').textContent = (roles[s.role] || {}).note || '';
    renderPitch();
  };
  document.getElementById('popSwap').onchange = (e) => {
    const np = (SQUAD.squad || []).find((p) => p.player === e.target.value);
    const oth = XI.find((x) => x !== s && x.player && x.player.player === e.target.value);
    if (oth) oth.player = s.player;                 // already in the XI -> swap places
    s.player = _wireP(np);
    renderPitch(); closePop();
  };
  pop.querySelector('.tl-pop-x').onclick = closePop;
  pop.onclick = (e) => { if (e.target === pop) closePop(); };
}
function closePop() { const p = document.getElementById('tlPop'); if (p) p.remove(); }
document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') closePop(); });

// drag-to-swap / reposition (pointer events: mouse + touch)
let _drag = null;
function chipDown(e, el) {
  if (e.button != null && e.button !== 0) return;
  _drag = { slot: el.dataset.slot, el, x0: e.clientX, y0: e.clientY, moved: false, ghost: null };
}
function targetChip(x, y) {
  const el = document.elementFromPoint(x, y);
  return el && el.closest ? el.closest('.tl-chip') : null;
}
function familyFromPos(x, y) {
  if (y < 13) return { family: 'GK', line: 'GK' };
  const wide = x <= 21 || x >= 79;
  if (y < 36) return { family: wide ? 'FB' : 'CB', line: 'DEF' };
  if (y < 64) {
    if (wide) return y < 46 ? { family: 'FB', line: 'MID' } : { family: 'WM', line: 'MID' };
    if (y < 46) return { family: 'DM', line: 'MID' };
    if (y < 56) return { family: 'CM', line: 'MID' };
    return { family: 'AM', line: 'MID' };
  }
  return { family: wide ? 'W' : 'ST', line: 'ATT' };
}
document.addEventListener('pointermove', (e) => {
  if (!_drag) return;
  if (!_drag.moved && Math.hypot(e.clientX - _drag.x0, e.clientY - _drag.y0) < 6) return;
  if (!_drag.moved) {
    _drag.moved = true;
    _drag.el.classList.add('tl-dragging');
    const g = document.createElement('div'); g.className = 'tl-ghost';
    g.appendChild(_drag.el.querySelector('.tl-ph').cloneNode(true));
    document.body.appendChild(g); _drag.ghost = g;
  }
  _drag.ghost.style.left = e.clientX + 'px'; _drag.ghost.style.top = e.clientY + 'px';
  document.querySelectorAll('.tl-chip.tl-drop').forEach((c) => c.classList.remove('tl-drop'));
  const t = targetChip(e.clientX, e.clientY);
  if (t && t !== _drag.el) t.classList.add('tl-drop');
  e.preventDefault();
}, { passive: false });
function _endDrag() {
  if (!_drag) return null;
  const d = _drag; _drag = null;
  if (d.ghost) d.ghost.remove();
  d.el.classList.remove('tl-dragging');
  document.querySelectorAll('.tl-chip.tl-drop').forEach((c) => c.classList.remove('tl-drop'));
  return d;
}
document.addEventListener('pointercancel', _endDrag);
document.addEventListener('pointerup', (e) => {
  const d = _endDrag(); if (!d) return;
  if (!d.moved) { openSlotEditor(d.slot); return; }          // a tap -> open the editor
  const a = XI.find((s) => s.id === d.slot);
  const t = targetChip(e.clientX, e.clientY);
  if (t && t.dataset.slot && t.dataset.slot !== d.slot) {     // dropped on a player -> swap
    const b = XI.find((s) => s.id === t.dataset.slot);
    if (a && b) { const tmp = a.player; a.player = b.player; b.player = tmp; renderPitch(); }
    return;
  }
  // dropped on open grass -> reposition, and re-derive the role family from the new spot
  const pitch = document.getElementById('crPitch');
  if (!a || !pitch) return;
  const rect = pitch.getBoundingClientRect();
  if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) return;
  a.x = Math.round(Math.max(4, Math.min(96, (e.clientX - rect.left) / rect.width * 100)));
  a.y = Math.round(Math.max(3, Math.min(96, (rect.bottom - e.clientY) / rect.height * 100)));
  let fam = a.family === 'GK' ? { family: 'GK', line: 'GK' } : familyFromPos(a.x, a.y);
  if (fam.family === 'GK' && a.family !== 'GK') fam = { family: 'CB', line: 'DEF' };   // one keeper only
  if (fam.family !== a.family) {
    a.family = fam.family; a.line = fam.line;
    a.role = (SQUAD.role_defaults || {})[fam.family] || Object.keys((SQUAD.roles || {})[fam.family] || {})[0] || '';
  }
  setFormation('Custom');                                     // no longer a stock shape
  renderPitch();
});

// Formation dropdown -- same behaviour as Tactics Lab's: picking a preset rebuilds the
// best XI for that shape from the squad; dragging a player off it flips it to 'Custom'.
function formationOptions() {
  const list = [...(SQUAD.formations || [])];
  if (FORMATION && !list.includes(FORMATION)) list.push(FORMATION);
  return list.map((f) => `<option${f === FORMATION ? ' selected' : ''}>${esc(f)}</option>`).join('');
}
function setFormation(v) {
  FORMATION = v;
  const fs = document.getElementById('crFormSel');
  if (!fs) return;
  if (!Array.from(fs.options).some((o) => o.value === v)) fs.add(new Option(v, v));
  fs.value = v;
}
async function changeFormation(v) {
  if (v === 'Custom') return;
  const fs = document.getElementById('crFormSel');
  fs.disabled = true;
  let r;
  try { r = await api(`/api/tactics/squad?team=${encodeURIComponent(STATE.team)}&formation=${encodeURIComponent(v)}`); }
  catch { r = null; }
  fs.disabled = false;
  if (!r || !r.available || !(r.xi || []).length) { setFormation(FORMATION); return; }
  XI = r.xi; SQUAD.squad = r.squad || SQUAD.squad;
  setFormation(r.formation || v);
  renderPitch();
}

function lineupHTML() {
  const sliders = (SQUAD.tactic_keys || []).map((k) => `<div class="tl-slider">
      <div class="tl-slabel"><span>${TACTIC_LABELS[k] || k}</span><b id="crVal_${k}">${TACTICS[k]}</b></div>
      <input type="range" min="0" max="100" value="${TACTICS[k]}" data-k="${k}" class="cr-tactic">
    </div>`).join('');
  return `<div class="cr-lineup">
      <label class="tl-ctl" style="max-width:220px"><span>Formation</span>
        <select id="crFormSel">${formationOptions()}</select></label>
      <div class="muted" style="font-size:12px">Drag to reposition · drop on a player to swap · tap to change role or player</div>
      <div class="tl-pitch" id="crPitch"></div>
      <div class="cr-lineup-tac">${sliders}</div>
    </div>`;
}
function wireLineupEditor() {
  renderPitch();
  document.getElementById('crFormSel').onchange = (e) => changeFormation(e.target.value);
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
    // Which preset the saved lineup is, for the dropdown: saved explicitly since this
    // feature; for older saves, it's the default shape if the slots still line up with it.
    const sameShape = (a, b) => a && b && a.length === b.length &&
      a.every((x, i) => x.id === b[i].id && x.x === b[i].x && x.y === b[i].y);
    FORMATION = s.last_xi ? (s.last_formation || (sameShape(s.last_xi, sq.xi) ? sq.formation : 'Custom'))
                          : sq.formation;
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
    res = await apiPost('/api/career/advance', { xi: XI, tactics: TACTICS, formation: FORMATION });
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

  SQUAD = null; XI = null; TACTICS = null; FORMATION = null;     // re-seed from the freshly-played lineup next render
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

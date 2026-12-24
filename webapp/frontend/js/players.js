renderSidebar('Players');

const GROUPS = [['all', 'All'], ['FWD', 'Forwards'], ['MID', 'Midfield'], ['DEF', 'Defenders'], ['GK', 'Goalkeepers']];
const SCOPES = [['league', 'Top 5 Leagues'], ['ucl', 'Champions League'], ['wc', 'World Cup'], ['former', 'Former Players']];
let group = 'all', search = '', scope = 'league';
const _q = new URLSearchParams(location.search);
const _sp = _q.get('scope');   // ?scope=former deep-link
if (SCOPES.some(([s]) => s === _sp)) scope = _sp;
if (['FWD', 'MID', 'DEF', 'GK'].includes(_q.get('group'))) group = _q.get('group');

// ---- recruitment filters (Top 5 Leagues only), mirrored in the URL so a
// filtered list can be bookmarked or shared ---- //
const FIND_KEYS = ['pos', 'role', 'league', 'min_age', 'max_age', 'min_minutes', 'max_value', 'unvalued', 'sort'];
const find = Object.fromEntries(FIND_KEYS.map((k) => [k, _q.get(k) || '']));
const POS_BY_GROUP = { all: ['ST', 'W', 'AM', 'CM', 'DM', 'FB', 'CB', 'GK'], FWD: ['ST', 'W'],
  MID: ['AM', 'CM', 'DM'], DEF: ['FB', 'CB'], GK: ['GK'] };
const POS_LABEL = { ST: 'Striker', W: 'Winger', AM: 'Attacking mid', CM: 'Central mid',
  DM: 'Defensive mid', FB: 'Full-back', CB: 'Centre-back', GK: 'Goalkeeper' };
let findMeta = { roles: [], leagues: [] };
const opt = (v, label, cur) => `<option value="${v}"${String(cur) === String(v) ? ' selected' : ''}>${label}</option>`;
function drawFindBar() {
  const bar = document.getElementById('findBar');
  bar.hidden = scope !== 'league';
  if (bar.hidden) return;
  if (!POS_BY_GROUP[group].includes(find.pos)) find.pos = '';
  if (find.role && !findMeta.roles.includes(find.role)) find.role = '';
  bar.innerHTML = `
    <label>League<select data-k="league">${opt('', 'All five', find.league)}${findMeta.leagues.map((l) => opt(l.key, l.label, find.league)).join('')}</select></label>
    <label>Position<select data-k="pos">${opt('', 'Any', find.pos)}${POS_BY_GROUP[group].map((p) => opt(p, POS_LABEL[p], find.pos)).join('')}</select></label>
    <label>Role<select data-k="role">${opt('', 'Any', find.role)}${findMeta.roles.map((r) => opt(r, r, find.role)).join('')}</select></label>
    <label>Age<span class="fb-range"><input type="number" data-k="min_age" min="15" max="45" placeholder="min" value="${find.min_age}"><input type="number" data-k="max_age" min="15" max="45" placeholder="max" value="${find.max_age}"></span></label>
    <label>Min. minutes<select data-k="min_minutes">${[['', 'Any (600+)'], [900, '900+'], [1350, '1,350+'], [1800, '1,800+'], [2700, '2,700+']].map(([v, l]) => opt(v, l, find.min_minutes)).join('')}</select></label>
    <label>Max. value<select data-k="max_value">${[['', 'Any'], [5, '€5m'], [10, '€10m'], [20, '€20m'], [40, '€40m'], [80, '€80m']].map(([v, l]) => opt(v, l, find.max_value)).join('')}</select></label>
    <label>Sort<select data-k="sort">${[['rating', 'Rating'], ['value', 'Value (low first)'], ['age', 'Age (young first)'], ['minutes', 'Minutes']].map(([v, l]) => opt(v, l, find.sort || 'rating')).join('')}</select></label>
    <button type="button" class="fb-reset" id="fbReset">Reset</button>`;
  bar.querySelectorAll('[data-k]').forEach((el) => {
    el.onchange = () => { find[el.dataset.k] = el.value; if (el.dataset.k === 'pos') find.role = ''; render(); };
  });
  document.getElementById('fbReset').onclick = () => { FIND_KEYS.forEach((k) => { find[k] = ''; }); render(); };
}
function syncUrl() {
  const u = new URLSearchParams();
  if (scope !== 'league') u.set('scope', scope);
  if (group !== 'all') u.set('group', group);
  if (scope === 'league') FIND_KEYS.forEach((k) => { if (find[k]) u.set(k, find[k]); });
  history.replaceState(null, '', location.pathname + (u.toString() ? '?' + u : ''));
}

// Top-5-leagues / UCL / Former toggle — switches which players + which rating show
const scopeEl = document.getElementById('dirScope');
scopeEl.innerHTML = SCOPES.map(([s, n]) =>
  `<button class="ds-btn ${s === scope ? 'active' : ''}" data-s="${s}">${n}</button>`).join('');
scopeEl.querySelectorAll('.ds-btn').forEach(b => b.onclick = () => {
  scopeEl.querySelectorAll('.ds-btn').forEach(x => x.classList.remove('active'));
  b.classList.add('active'); scope = b.dataset.s; render();
});

const filtersEl = document.getElementById('filters');
filtersEl.innerHTML = GROUPS.map(([g, n]) =>
  `<span class="pill ${g === group ? 'active' : ''}" data-g="${g}">${n}</span>`).join('');
filtersEl.querySelectorAll('.pill').forEach(p => p.onclick = () => {
  filtersEl.querySelectorAll('.pill').forEach(x => x.classList.remove('active'));
  p.classList.add('active'); group = p.dataset.g; render();
});

// classification -> colour tier (gold/violet/blue/green/slate/bronze). Check
// "above"/"below" before "average" since both contain it.
function clsTier(c) {
  c = (c || '').toLowerCase();
  if (!c) return '';
  if (c.includes('best in')) return 'bip';
  if (c.includes('world')) return 'wc';
  if (c.includes('elite')) return 'elite';
  if (c.includes('above')) return 'aa';
  if (c.includes('below')) return 'ba';
  if (c.includes('average')) return 'avg';
  return '';
}
const tierClass = (p) => { const t = clsTier(p.classification); return t ? ' t-' + t : ''; };

const card = (p) => `
  <div class="pcard${tierClass(p)}" onclick="location.href='/player.html?name=${encodeURIComponent(p.player)}'">
    <div class="top">
      <div class="photo">${avatarHTML(p.photo, p.player)}</div>
      <div class="rt">${p.rating ?? '—'}</div>
    </div>
    <div class="nm">${p.player}${hlBadge(p.player)}</div>
    <div class="sub">${crestHTML(p.team_logo, 'crest-sm')}${p.team} · ${p.position}</div>
    <span class="cls">${p.classification ?? ''}</span>
    ${p.rank_label ? `<div class="prank">${p.rank_label}</div>` : ''}
    ${p.minutes != null ? `<div class="pmeta">${p.age != null ? `Age ${p.age} · ` : ''}${p.minutes.toLocaleString()} min${p.confidence ? ` · <span class="conf-dot conf-${p.confidence.level.toLowerCase()}" title="${p.confidence.level} confidence rating">${p.confidence.level}</span>` : ''}${p.role ? `<br>${p.role}` : ''}</div>` : ''}
    <div class="row">
      <div class="x"><span>Goals</span><b>${p.goals ?? '—'}</b></div>
      <div class="x"><span>Assists</span><b>${p.assists ?? '—'}</b></div>
      <div class="x"><span>Value</span><b>${eurM(p.market_value_eur)}</b></div>
    </div>
  </div>`;

// Former players: peak former season + advanced stats; click deep-links to that
// season on the profile (the season selector reads ?season=).
const formerCard = (p) => `
  <div class="pcard${tierClass(p)}" onclick="location.href='/player.html?name=${encodeURIComponent(p.player)}&season=${p.season_code}'">
    <div class="top">
      <div class="photo">${avatarHTML(p.photo, p.player)}</div>
      <div class="rt">${p.rating ?? '—'}</div>
    </div>
    <div class="nm">${p.player}${hlBadge(p.player)}</div>
    <div class="sub">${crestHTML(p.team_logo, 'crest-sm')}${p.team} · ${p.position}</div>
    <span class="cls">${p.classification ?? ''} · ${p.season}</span>
    <div class="rsplit">League <b>${p.rating_league ?? '—'}</b>${p.rating_ucl != null ? ` · UCL <b>${p.rating_ucl}</b>` : ''} <span class="cmb">→ combined ${p.rating ?? '—'}</span></div>
    <div class="row r4">
      <div class="x"><span>Goals</span><b>${p.goals ?? '—'}</b></div>
      <div class="x"><span>Assists</span><b>${p.assists ?? '—'}</b></div>
      <div class="x"><span>xG</span><b>${p.xg ?? '—'}</b></div>
      <div class="x"><span>xA</span><b>${p.xa ?? '—'}</b></div>
    </div>
  </div>`;

// World Cup: national-team players ranked by their stats-based Atlas WC rating,
// with the country flag (home nations by name) in place of a club crest.
const wcFlagFor = (name, cc) => (HOME_NATION[name] ? flagEmoji(HOME_NATION[name]) : flagISO2(cc)) || '';
const wcCard = (p) => `
  <div class="pcard${tierClass(p)}" onclick="location.href='/player.html?name=${encodeURIComponent(p.player)}'">
    <div class="top">
      <div class="photo">${avatarHTML(p.photo, p.player)}</div>
      <div class="rt">${p.rating ?? '—'}</div>
    </div>
    <div class="nm">${p.player}${hlBadge(p.player)}</div>
    <div class="sub"><span style="margin-right:5px">${wcFlagFor(p.team, p.cc)}</span>${p.team} · ${p.position}</div>
    <span class="cls">${p.classification ?? ''}</span>
    <div class="row">
      <div class="x"><span>Goals</span><b>${p.goals ?? '—'}</b></div>
      <div class="x"><span>Assists</span><b>${p.assists ?? '—'}</b></div>
    </div>
  </div>`;

let timer;
const NOTES = {
  ucl: 'Champions League players ranked by their UCL rating, with their UCL goals & assists. Click any card for the full profile.',
  wc: 'The top-rated players of the latest World Cup, ranked by their stats-based Atlas WC rating (0–99), shown with their tournament goals & assists. Click any card for the full profile.',
  former: 'Notable players who have left the big five leagues (transferred abroad or retired), ranked by their best season here — the headline number is the combined League + UCL rating (minutes-weighted), shown with that season and its advanced stats. Players who did not feature in the Champions League that season have a league-only rating and are listed after the UCL players. Click a card to open that season on their profile.',
  league: "Top-rated players across Europe's big five leagues. Click any card for the full profile.",
};
let _seq = 0;
async function render() {
  const seq = ++_seq;
  document.getElementById('dirNote').textContent = NOTES[scope] || NOTES.league;
  syncUrl();
  const countEl = document.getElementById('findCount');
  let players;
  if (scope === 'league') {
    const u = new URLSearchParams({ group, limit: 60 });
    FIND_KEYS.forEach((k) => { if (find[k]) u.set(k, find[k]); });
    const r = await api('/api/players/find?' + u);
    if (seq !== _seq) return;                       // a newer filter change won
    findMeta = { roles: r.roles || [], leagues: r.leagues || [] };
    drawFindBar();
    players = r.players || [];
    const val = find.max_value
      ? (find.unvalued === '1'
        ? ' · including players with no market value'
        : (r.hidden_unvalued ? ` · ${r.hidden_unvalued} hidden with no market value <a href="#" id="fbUnval">show them</a>` : ''))
      : '';
    countEl.innerHTML = `${r.total.toLocaleString()} of ${r.pool.toLocaleString()} rated players (${r.season_label}, 600+ league min)${r.total > players.length ? ` · showing top ${players.length}` : ''}${val}`;
    const uv = document.getElementById('fbUnval');
    if (uv) uv.onclick = (e) => { e.preventDefault(); find.unvalued = '1'; render(); };
  } else {
    document.getElementById('findBar').hidden = true;
    countEl.innerHTML = '';
    const qs = `group=${group}&scope=${scope}&limit=30` + (search ? `&search=${encodeURIComponent(search)}` : '');
    players = await api('/api/players?' + qs);
    if (seq !== _seq) return;
  }
  const draw = scope === 'former' ? formerCard : scope === 'wc' ? wcCard : card;
  document.getElementById('grid').innerHTML =
    players.length ? players.map(draw).join('') : `<div class="empty">No players found.</div>`;
}

// topbar search = the global player/team/match dropdown (same as Home), not a
// directory filter, so the search behaves consistently across the app.
attachSearchDropdown(document.getElementById('searchBox'));

render();

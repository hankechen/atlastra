renderSidebar('Shortlist');
renderSubtabs('Shortlist');
attachSearchDropdown(document.getElementById('searchBox'));

// Recruitment shortlist: position + role + budget -> ranked candidates, each with
// the four score components, a valuation RANGE and a short rule-based report.
// Every input lives in the URL so a shortlist can be shared or bookmarked.
const $ = (id) => document.getElementById(id);
const esc = (t) => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
const POS = [['ST', 'Striker'], ['W', 'Winger'], ['AM', 'Attacking mid'], ['CM', 'Central mid'],
  ['DM', 'Defensive mid'], ['FB', 'Full-back'], ['CB', 'Centre-back'], ['GK', 'Goalkeeper']];
const RC_LEAGUES = [['', 'All five'], ['EPL', 'Premier League'], ['LIGA', 'La Liga'], ['SA', 'Serie A'],
  ['BUN', 'Bundesliga'], ['L1', 'Ligue 1']];
const PART_LABEL = { quality: 'Rating', fit: 'Role fit', value: 'Value for money', age: 'Age' };
const PART_HELP = {
  quality: 'League-rating percentile among players in this position this season',
  fit: 'Average percentile on the chosen role\'s signature stats',
  value: 'How far the rating beats what players at this price usually rate',
  age: '100 at 21 or younger, falling to 0 at 33',
};

const q = new URLSearchParams(location.search);
const st = {
  pos: q.get('pos') || 'CB', role: q.get('role') || '', budget: q.get('budget') || '',
  max_age: q.get('max_age') || '', min_minutes: q.get('min_minutes') || '900',
  league: q.get('league') || '', preset: q.get('preset') || 'balanced',
};
let meta = { roles: [], presets: [] };

const eur = (v) => v == null ? '—' : '€' + (v >= 1e6 ? (v / 1e6).toFixed(v >= 1e7 ? 0 : 1) + 'm' : Math.round(v / 1e3) + 'k');
const opt = (v, l, cur) => `<option value="${esc(v)}"${String(v) === String(cur) ? ' selected' : ''}>${esc(l)}</option>`;

function drawForm() {
  $('rcForm').innerHTML = `
    <label>Position<select data-k="pos">${POS.map(([v, l]) => opt(v, l, st.pos)).join('')}</select></label>
    <label>Role<select data-k="role">${opt('', 'Any role', st.role)}${meta.roles.map((r) => opt(r, r, st.role)).join('')}</select></label>
    <label>Budget<select data-k="budget">${[['', 'No limit'], [2, '€2m'], [5, '€5m'], [10, '€10m'], [20, '€20m'], [35, '€35m'], [50, '€50m'], [80, '€80m']].map(([v, l]) => opt(v, l, st.budget)).join('')}</select></label>
    <label>Max. age<select data-k="max_age">${[['', 'Any'], [21, '21'], [23, '23'], [25, '25'], [27, '27'], [30, '30']].map(([v, l]) => opt(v, l, st.max_age)).join('')}</select></label>
    <label>Min. minutes<select data-k="min_minutes">${[[600, '600+'], [900, '900+'], [1350, '1,350+'], [1800, '1,800+']].map(([v, l]) => opt(v, l, st.min_minutes)).join('')}</select></label>
    <label>League<select data-k="league">${RC_LEAGUES.map(([v, l]) => opt(v, l, st.league)).join('')}</select></label>
    <div class="rc-presets" role="group" aria-label="Priority">${meta.presets.map((p) =>
      `<button type="button" data-p="${p.key}" class="${p.key === st.preset ? 'on' : ''}">${esc(p.label)}</button>`).join('')}</div>`;
  $('rcForm').querySelectorAll('[data-k]').forEach((el) => el.onchange = () => {
    st[el.dataset.k] = el.value;
    if (el.dataset.k === 'pos') st.role = '';
    load();
  });
  $('rcForm').querySelectorAll('[data-p]').forEach((b) => b.onclick = () => { st.preset = b.dataset.p; load(); });
}

const bar = (v) => `<span class="rc-bar"><i style="width:${Math.max(2, v ?? 0)}%"></i></span>`;

function card(p, i, r) {
  const v = p.value;
  const range = v && v.lower != null ? `${eur(v.lower)}–${eur(v.upper)}` : '';
  const rep = p.report || {};
  const list = (title, items, cls) => items && items.length
    ? `<div class="rc-rep ${cls}"><b>${title}</b><ul>${items.map((x) => `<li>${esc(x)}</li>`).join('')}</ul></div>` : '';
  return `<article class="card rc-card">
    <div class="rc-top">
      <div class="rc-rank">${i + 1}</div>
      <div class="rc-photo">${avatarHTML(p.photo, p.player)}</div>
      <div class="rc-id">
        <a class="rc-name" href="/player.html?name=${encodeURIComponent(p.player)}">${esc(p.player)}</a>
        <div class="rc-sub">${crestHTML(p.team_logo, 'crest-sm')}${esc(p.team || '')}${p.league ? ' · ' + p.league : ''}${p.age != null ? ' · ' + p.age + ' yrs' : ''}${p.archetype ? ' · ' + esc(p.archetype) : ''}</div>
        <div class="rc-sub">Rating <b>${p.rating}</b> <span class="conf-dot conf-${(p.confidence?.level || '').toLowerCase()}">${p.confidence?.level || ''} confidence</span> · ${p.minutes?.toLocaleString()} min${p.contract_end ? ' · contract to ' + p.contract_end.slice(0, 7) : ''}</div>
      </div>
      <div class="rc-score" title="Weighted score, 0–100"><b>${p.score ?? '—'}</b><span>score</span></div>
    </div>
    <div class="rc-body">
      <div class="rc-parts">${Object.entries(p.parts).map(([k, val]) =>
        `<div title="${esc(PART_HELP[k])}"><span>${PART_LABEL[k]} <em>${r.weights[k]}%</em></span>${bar(val)}<b>${val ?? '—'}</b></div>`).join('')}</div>
      <div class="rc-val">
        <div class="rc-v-main">${v ? eur(v.eur) : 'No valuation'}${p.stretch ? ' <span class="rc-stretch">stretch</span>' : ''}</div>
        ${range ? `<div class="rc-v-range">range ${range}</div>` : ''}
        ${v ? `<div class="rc-v-src">${esc(v.source)}${v.as_of ? ', ' + v.as_of : ''}</div>` : ''}
        ${p.value_resid != null ? `<div class="rc-v-src">${p.value_resid >= 0 ? '+' : ''}${p.value_resid} rating vs. price</div>` : ''}
      </div>
    </div>
    <div class="rc-reps">${list('Strengths', rep.strengths, 'good')}${list('Concerns', rep.concerns, 'bad')}${list('Risks', rep.risks, 'warn')}</div>
  </article>`;
}

let seq = 0;
async function load() {
  const my = ++seq;
  const u = new URLSearchParams();
  Object.entries(st).forEach(([k, v]) => { if (v) u.set(k, v); });
  history.replaceState(null, '', location.pathname + '?' + u);
  $('rcList').innerHTML = '<div class="placeholder-note">Building shortlist…</div>';
  const r = await api('/api/recruit?' + u).catch(() => null);
  if (my !== seq) return;
  if (!r || !r.available) { $('rcList').innerHTML = '<div class="empty">Shortlist unavailable.</div>'; return; }
  meta = { roles: r.roles, presets: r.presets };
  if (st.role && !r.roles.includes(st.role)) st.role = '';
  drawForm();
  const w = Object.entries(r.weights).map(([k, v]) => `${PART_LABEL[k]} ${v}%`).join(' · ');
  $('rcMeta').innerHTML = `${r.players.length ? `Top ${r.players.length}` : 'No'} ${esc(r.pos_label)}${r.role ? ' for the ' + esc(r.role) + ' role' : ''}
    out of ${r.pool} rated this season (${esc(r.season_label)}). Score weights: ${w}.`;
  $('rcList').innerHTML = r.players.length ? r.players.map((p, i) => card(p, i, r)).join('')
    : '<div class="empty">No players match. Try a higher budget, a wider age limit or fewer minutes.</div>';
  $('rcFoot').innerHTML = `Valuations are SciSports estimates via FotMob (with their range); a few fall back to Transfermarkt (no range).
    A <b>stretch</b> is a player whose estimate is above budget but whose low end is within it.
    Reports are generated from the rating breakdown, not written by hand or by AI.`;
}

drawForm();
load();

renderSidebar('Evaluation Lab');
attachSearchDropdown(document.getElementById('searchBox'));

const SITE = 'Site blend (what the site shows)';
const f4 = (v) => v.toFixed(3);

function ciCell(ci) {
  if (!ci) return '<td>baseline</td>';
  const [d, lo, hi] = ci;
  const cls = hi < 0 ? 'ev-good' : (lo > 0 ? 'ev-bad' : '');
  const word = hi < 0 ? 'better' : (lo > 0 ? 'worse' : 'no clear difference');
  return `<td class="${cls}">${d > 0 ? '+' : ''}${d.toFixed(4)}<span class="ev-ci">95%: ${lo.toFixed(4)} to ${hi.toFixed(4)} · ${word}</span></td>`;
}

function table(models) {
  return `<table class="ev-tbl"><thead><tr><th>Model</th><th>Log loss</th><th>Brier</th><th>Top pick right</th><th>Log loss vs Elo</th></tr></thead><tbody>
    ${models.map(m => `<tr class="${m.model === SITE ? 'ev-site' : ''}"><td>${m.model}</td>
      <td>${f4(m.log_loss)}</td><td>${f4(m.brier)}</td><td>${m.accuracy.toFixed(1)}%</td>${ciCell(m.vs_elo_log_loss)}</tr>`).join('')}
  </tbody></table>`;
}

function verdict(b) {
  const by = Object.fromEntries(b.models.map(m => [m.model, m]));
  const full = Object.fromEntries(b.ml_vs_elo_full.models.map(m => [m.model, m]));
  const site = by[SITE], ml = full['Results-only ML'], elo = full['Elo only'];
  const [d, lo, hi] = site.vs_elo_log_loss;
  const mlci = ml.vs_elo_log_loss;
  const pts = [];
  pts.push(`The site's prediction picks the right result <b>${site.accuracy.toFixed(1)}%</b> of the time. Picking the home team every match gets ${by['Always home'].accuracy.toFixed(1)}%.`);
  pts.push(hi < 0
    ? `It beats an Elo-only model, and the 95% interval stays below zero.`
    : `It edges an Elo-only model (log loss ${Math.abs(d).toFixed(4)} lower), but the 95% interval (${lo.toFixed(4)} to ${hi.toFixed(4)}) touches zero, so that edge isn't proven yet.`);
  pts.push(mlci[2] < 0
    ? `The results-only ML model beats Elo by itself.`
    : `The results-only ML model on its own does <b>not</b> beat Elo (log loss ${ml.log_loss.toFixed(4)} vs ${elo.log_loss.toFixed(4)} over ${b.ml_vs_elo_full.n.toLocaleString()} matches). Its form features add little on top of Elo. Most of the blend's edge comes from mixing in the Tactics Lab squad engine.`);
  const cal = b.calibration[SITE] || [];
  const top = cal.filter(c => c.predicted >= 0.6);
  if (top.length) {
    const t = top[top.length - 1];
    if (t.actual - t.predicted > 0.04)
      pts.push(`It's too cautious about big favourites: when it says about ${Math.round(t.predicted * 100)}%, it happens ${Math.round(t.actual * 100)}% of the time.`);
  }
  return `<ul class="ev-verdict">${pts.map(p => `<li>${p}</li>`).join('')}</ul>`;
}

function calChart(el, cal) {
  const colors = { [SITE]: '#4f8cff', 'Results-only ML': '#22c55e', 'Elo only': '#f59e0b' };
  const ds = Object.entries(cal).map(([k, rows]) => ({
    label: k === SITE ? 'Site blend' : k, data: rows.map(r => ({ x: r.predicted * 100, y: r.actual * 100, n: r.n })),
    borderColor: colors[k], backgroundColor: colors[k], showLine: true, pointRadius: 4, tension: 0,
  }));
  ds.push({ label: 'Perfect', data: [{ x: 0, y: 0 }, { x: 100, y: 100 }], borderColor: '#8890a0',
    borderDash: [5, 5], pointRadius: 0, showLine: true });
  new Chart(el, {
    type: 'scatter', data: { datasets: ds },
    options: {
      plugins: { tooltip: { callbacks: { label: (c) => c.raw.n ? `${c.dataset.label}: said ${c.raw.x.toFixed(0)}%, happened ${c.raw.y.toFixed(0)}% (n=${c.raw.n})` : '' } } },
      scales: { x: { min: 0, max: 100, title: { display: true, text: 'Predicted chance (%)' } },
                y: { min: 0, max: 100, title: { display: true, text: 'Actually happened (%)' } } },
    },
  });
}

async function load() {
  const out = document.getElementById('ev-out');
  let d;
  try { d = await api('/api/evaluation'); } catch (e) { out.innerHTML = '<div class="card">Could not load the evaluation.</div>'; return; }
  const b = d.backtest, lv = d.live;
  if (!b) { out.innerHTML = '<div class="card">No evaluation has been run yet.</div>'; return; }
  const seasons = b.test_seasons.map(s => `20${s.slice(0, 2)}/${s.slice(2)}`).join(', ');
  out.innerHTML = `
    <div class="card"><div class="ev-h">The verdict</div>${verdict(b)}</div>
    <div class="ev-grid">
      <div class="card"><div class="ev-h">Backtest: ${b.n.toLocaleString()} matches the models never saw</div>
        ${table(b.models)}
        <p class="ev-note">Trained on seasons up to 20${b.train_through.slice(0, 2)}/${b.train_through.slice(2)}, scored on ${seasons}.
        Lower log loss and Brier are better. "Vs Elo" is the difference from an Elo-only model on the same matches (negative = better), with a 95% interval from 2,000 bootstrap resamples.
        Caveat: the Tactics Lab engine, and so the site blend, builds each side from today's squad rather than the XI that played, which gives those two a little hindsight.</p></div>
      <div class="card"><div class="ev-h">Calibration: when it says 60%, does it happen 60% of the time?</div>
        <canvas id="evCal" height="260"></canvas>
        <p class="ev-note">Every home, draw and away probability is grouped into 10% bands. Points on the dashed line are perfectly calibrated. Above the line means too cautious, below means overconfident.</p></div>
    </div>
    <div class="card" style="margin-top:16px"><div class="ev-h">Live predictions</div>
      ${lv.n ? `<p class="ev-note" style="margin-top:0">${lv.n} graded matches so far. Each prediction is saved before kickoff and scored after full time.${lv.n < 200 ? ' That sample is still far too small to judge the models, so treat these numbers as early.' : ''}</p>${table(lv.models)}`
             : '<p class="ev-note">Predictions are saved before kickoff and scored after full time. None have been graded yet.</p>'}
    </div>`;
  calChart(document.getElementById('evCal'), b.calibration);
}
load();

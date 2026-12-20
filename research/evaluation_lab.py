"""
Evaluation Lab: are Atlastra's match predictions any good, and better than dumb
baselines?

Two sources, scored the same way:

1. Held-out backtest (the big sample). The results-only ML model is refit on
   seasons <= TRAIN_THROUGH (2022/23) only and scored on every later top-5 match
   it never saw (2023/24 to 2025/26). Next to it on the SAME matches:
     * site blend    50/50 Tactics Lab + ML: what a match page shows
     * Tactics Lab   the card-based engine alone
     * ML model      results-only HistGradientBoosting (Elo + form)
     * Elo only      multinomial logistic regression on the pre-match Elo gap,
                     fitted on the same training seasons. The baseline that
                     matters: if the ML model can't beat Elo by itself, the form
                     features add nothing.
     * base rates    the training seasons' H/D/A split, same for every match
     * always home   ~100% home win
   Caveat: Tactics Lab (and so the blend) builds each side from TODAY's squad,
   not the XI that played, so those two get some hindsight. ML, Elo and the
   baselines use pre-match information only.

2. Live log. Every pre-kickoff prediction the site actually showed
   (data/predictions.sqlite, logged before kickoff, graded after full time).
   Small until it has a few hundred matches; reported with its n.

Metrics (lower is better except accuracy):
   log loss  -mean log P(actual outcome)
   Brier     mean over matches of sum over H/D/A of (p - outcome)^2
   accuracy  % of matches where the most likely outcome happened
95% intervals: paired bootstrap over matches (2,000 resamples) on the
difference vs Elo only, so "beats Elo" means the interval stays below 0.

Calibration: every (match, outcome) probability pooled into 10% bins:
predicted mean vs how often it actually happened.

    python -m research.evaluation_lab            # writes data/evaluation_lab.json
"""
import json
import math
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DATA_DIR                                   # noqa: E402

OUT = DATA_DIR / "evaluation_lab.json"
PRED_DB = DATA_DIR / "predictions.sqlite"
CLASSES = ["H", "D", "A"]
RNG = np.random.default_rng(11)
N_BOOT = 2000


# --------------------------------------------------------------------------- scoring
def _per_match(P: np.ndarray, y: np.ndarray):
    """P: (n,3) probs in H,D,A order; y: (n,) labels. -> per-match ll, brier, hit."""
    idx = np.array([CLASSES.index(v) for v in y])
    p_act = np.clip(P[np.arange(len(y)), idx], 1e-12, 1)
    onehot = np.zeros_like(P)
    onehot[np.arange(len(y)), idx] = 1
    return -np.log(p_act), ((P - onehot) ** 2).sum(axis=1), (P.argmax(axis=1) == idx).astype(float)


def _summary(P, y, ref=None):
    ll, br, hit = _per_match(P, y)
    out = {"n": int(len(y)), "log_loss": round(float(ll.mean()), 4),
           "brier": round(float(br.mean()), 4), "accuracy": round(float(hit.mean()) * 100, 1)}
    if ref is not None:                       # paired bootstrap vs the reference model
        rll, rbr, _ = _per_match(ref, y)
        dll, dbr = ll - rll, br - rbr
        b = RNG.integers(0, len(y), size=(N_BOOT, len(y)))
        out["vs_elo_log_loss"] = [round(float(dll.mean()), 4),
                                  *[round(float(v), 4) for v in np.percentile(dll[b].mean(axis=1), [2.5, 97.5])]]
        out["vs_elo_brier"] = [round(float(dbr.mean()), 4),
                               *[round(float(v), 4) for v in np.percentile(dbr[b].mean(axis=1), [2.5, 97.5])]]
    return out


def _calibration(P, y, min_n=20):
    idx = np.array([CLASSES.index(v) for v in y])
    onehot = np.zeros_like(P)
    onehot[np.arange(len(y)), idx] = 1
    p, o = P.ravel(), onehot.ravel()
    bins = np.clip((p * 10).astype(int), 0, 9)
    return [{"bin": f"{b*10}-{b*10+10}%", "n": int((bins == b).sum()),
             "predicted": round(float(p[bins == b].mean()), 3),
             "actual": round(float(o[bins == b].mean()), 3)}
            for b in range(10) if (bins == b).sum() >= min_n]


# --------------------------------------------------------------------------- backtest
def backtest() -> dict:
    from sklearn.linear_model import LogisticRegression
    from analytics.queries import SoccerDB
    from ml.train_match_outcome import TRAIN_THROUGH, fit_held_out
    from tools import backtest as BT
    from webapp import tactics as T

    db = SoccerDB(read_only=True)
    model, df, X, y, tr, te, classes, *_ = fit_held_out(db.con)
    order = [classes.index(c) for c in CLASSES]
    P_ml = model.predict_proba(X[te].values)[:, order]

    elo = LogisticRegression(max_iter=1000).fit(df.loc[tr, ["elo_diff"]].values, y[tr])
    eorder = [list(elo.classes_).index(c) for c in CLASSES]
    P_elo = elo.predict_proba(df.loc[te, ["elo_diff"]].values)[:, eorder]
    # saved so live() can score the same Elo-only model on the graded live log
    elo_lr = {"classes": [str(c) for c in elo.classes_],
              "coef": [float(v[0]) for v in elo.coef_], "intercept": [float(v) for v in elo.intercept_]}

    c = Counter(y[tr])
    base = np.array([c[k] / tr.sum() for k in CLASSES])

    dft = df[te].reset_index(drop=True)
    key = {(r.season, int(r.home_team_id), int(r.away_team_id)): i for i, r in enumerate(dft.itertuples())}

    # Tactics Lab card engine on the same matches (only where both sides build an XI)
    D = T.DEFAULT_TACTICS
    rows_i, card = [], []
    for season in sorted(dft["season"].unique()):
        rows = BT._matches(db, season)
        units = BT._squads(db, rows)
        for r in rows:
            u, ou = units.get(r["home"]), units.get(r["away"])
            if not u or not ou:
                continue
            i = key.get((season, db.find_team_id(r["home"]), db.find_team_id(r["away"])))
            if i is None:
                continue
            xh = T._metrics(u, D, ou, D)["xg"] * T._UCL_HOME_XG
            xa = T._metrics(ou, D, u, D)["xg"] * T._UCL_AWAY_XG
            w = T._win_probs(xh, xa, T._XG_SHAPE)
            rows_i.append(i)
            card.append([w["home"] / 100, w["draw"] / 100, w["away"] / 100])
    rows_i = np.array(rows_i)
    P_card = np.array(card)
    P_card = P_card / P_card.sum(axis=1, keepdims=True)
    yt = y[te][rows_i]
    sub = {
        "Site blend (what the site shows)": 0.5 * P_card + 0.5 * P_ml[rows_i],
        "Tactics Lab engine": P_card,
        "Results-only ML": P_ml[rows_i],
        "Elo only": P_elo[rows_i],
        "Base rates": np.tile(base, (len(rows_i), 1)),
        "Always home": np.tile([0.998, 0.001, 0.001], (len(rows_i), 1)),
    }
    ref = sub["Elo only"]
    models = [{"model": k, **_summary(v, yt, None if k == "Elo only" else ref)} for k, v in sub.items()]

    # ML vs Elo on the FULL held-out set too (no squad needed, so bigger n)
    full = [{"model": "Results-only ML", **_summary(P_ml, y[te], P_elo)},
            {"model": "Elo only", **_summary(P_elo, y[te])}]

    split = Counter(yt)
    return {
        "train_through": TRAIN_THROUGH,
        "elo_lr": elo_lr,
        "test_seasons": sorted(dft["season"].unique().tolist()),
        "n": int(len(yt)),
        "actual_split": {k: round(split[k] / len(yt) * 100, 1) for k in CLASSES},
        "models": models,
        "ml_vs_elo_full": {"n": int(te.sum()), "models": full},
        "calibration": {k: _calibration(sub[k], yt) for k in
                        ("Site blend (what the site shows)", "Results-only ML", "Elo only")},
        "per_season": [
            {"season": s, "n": int(m.sum()),
             **{k: _summary(sub[k][m], yt[m])["log_loss"] for k in
                ("Site blend (what the site shows)", "Results-only ML", "Elo only", "Base rates")}}
            for s in sorted(dft["season"].unique()) for m in [dft["season"].values[rows_i] == s]],
    }


# --------------------------------------------------------------------------- live log
def live(path: Path = PRED_DB) -> dict:
    if not path.exists():
        return {"n": 0, "models": []}
    con = sqlite3.connect(str(path))
    rows = con.execute(
        "SELECT p_home,p_draw,p_away, tac_home,tac_draw,tac_away, ml_home,ml_draw,ml_away,"
        " h_elo, a_elo, outcome, competition FROM prediction_log "
        "WHERE outcome IS NOT NULL AND COALESCE(knockout,0)=0").fetchall()
    con.close()
    if not rows:
        return {"n": 0, "models": []}
    y = np.array([r[11] for r in rows])
    out = {"n": len(rows), "competitions": dict(Counter(r[12] for r in rows)), "models": []}
    for label, a in (("Site blend (what the site shows)", 0), ("Tactics Lab engine", 3),
                     ("Results-only ML", 6)):
        ok = [i for i, r in enumerate(rows) if r[a] is not None]
        if ok:
            P = np.array([[rows[i][a], rows[i][a + 1], rows[i][a + 2]] for i in ok], float)
            P = P / P.sum(axis=1, keepdims=True)
            out["models"].append({"model": label, **_summary(P, y[ok])})
    # baselines on the same graded matches: Elo-only (the backtest's fitted
    # logistic regression, applied to the Elo logged before kickoff) and always-home
    lr = None
    try:
        lr = json.loads(OUT.read_text())["backtest"].get("elo_lr")
    except (OSError, ValueError, KeyError):
        pass
    if lr:
        ok = [i for i, r in enumerate(rows) if r[9] is not None and r[10] is not None]
        if ok:
            d = np.array([rows[i][9] - rows[i][10] for i in ok], float)[:, None]
            z = d * np.array(lr["coef"])[None, :] + np.array(lr["intercept"])[None, :]
            z = np.exp(z - z.max(axis=1, keepdims=True))
            Pe = z / z.sum(axis=1, keepdims=True)
            Pe = Pe[:, [lr["classes"].index(c) for c in CLASSES]]
            out["models"].append({"model": "Elo only", **_summary(Pe, y[ok])})
    P_home = np.tile([1 - 2e-3, 1e-3, 1e-3], (len(y), 1))
    out["models"].append({"model": "Always home", **_summary(P_home, y)})
    out["actual_split"] = {k: round(float((y == k).mean()) * 100, 1) for k in CLASSES}
    return out


def run() -> dict:
    res = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
           "backtest": backtest(), "live": live()}
    OUT.write_text(json.dumps(res, indent=1))
    return res


if __name__ == "__main__":
    r = run()
    b = r["backtest"]
    print(f"held-out {'+'.join(b['test_seasons'])}: {b['n']} matches (trained <= {b['train_through']})")
    print(f"{'model':<36}{'log loss':>9}{'Brier':>8}{'acc':>7}   d log loss vs Elo [95% CI]")
    for m in b["models"]:
        ci = m.get("vs_elo_log_loss")
        print(f"{m['model']:<36}{m['log_loss']:>9.4f}{m['brier']:>8.4f}{m['accuracy']:>6.1f}%"
              + (f"   {ci[0]:+.4f} [{ci[1]:+.4f}, {ci[2]:+.4f}]" if ci else ""))
    f = b["ml_vs_elo_full"]
    print(f"\nfull held-out ({f['n']}): " + "  ".join(
        f"{m['model']} {m['log_loss']:.4f}" + (f" (d {m['vs_elo_log_loss']})" if 'vs_elo_log_loss' in m else "")
        for m in f["models"]))
    print("\ncalibration, site blend:")
    for c in b["calibration"]["Site blend (what the site shows)"]:
        print(f"  {c['bin']:<8} n={c['n']:>5}  predicted {c['predicted']:.3f}  actual {c['actual']:.3f}")
    print(f"\nlive log: n={r['live']['n']}")
    for m in r["live"]["models"]:
        print(f"  {m['model']:<36}{m['log_loss']:>9.4f}{m['brier']:>8.4f}{m['accuracy']:>6.1f}%")

"""
Research: what happens to a player's League rating after he moves between the
top-5 leagues?

Unit: one player, two consecutive completed seasons (t, t+1), a League rating
(player_ratings_combined, scope='league', 600+ min) in both, and exactly ONE
top-5 league in each season (winter movers excluded). "Mover" = league(t) !=
league(t+1); "stayer" = same league.

Confound: clubs buy players after good seasons, so a mover's rating would drift
back toward average even without moving. Baseline = what STAYERS with the same
starting rating band, age band and position did the next season (mean change in
that cell). Excess change = mover's actual change - that baseline. Uncertainty =
95% bootstrap interval over movers (2,000 resamples).

    python -m research.league_transfers [db_path]
"""
import json
import sys

import duckdb
import numpy as np
import pandas as pd

LG = {"ENG-Premier League": "Premier League", "ESP-La Liga": "La Liga",
      "ITA-Serie A": "Serie A", "GER-Bundesliga": "Bundesliga", "FRA-Ligue 1": "Ligue 1"}
SEASONS = ["1415", "1516", "1617", "1718", "1819", "1920", "2021", "2122",
           "2223", "2324", "2425", "2526"]                   # completed only
RNG = np.random.default_rng(7)


def load(db) -> pd.DataFrame:
    c = duckdb.connect(db, read_only=True)
    df = c.execute("""
        WITH lg AS (   -- exactly one top-5 league in the season
            SELECT player_id, season, any_value(league_key) AS league_key, sum(minutes) AS mins
            FROM player_season_stats GROUP BY 1, 2 HAVING count(DISTINCT league_key) = 1)
        SELECT r.player_id, p.player_name, r.season, r.position_group,
               -- the UNADJUSTED rating: this study is what estimates the league
               -- adjustment, so measuring it on adjusted ratings would be circular
               COALESCE(r.rating_unadj, r.rating) AS rating, r.minutes,
               lg.league_key, TRY_CAST(b.date_of_birth AS DATE) AS dob
        FROM player_ratings_combined r
        JOIN lg ON lg.player_id = r.player_id AND lg.season = r.season
        JOIN players p ON p.player_id = r.player_id
        LEFT JOIN player_bio b ON b.player_id = r.player_id
        WHERE r.scope = 'league' AND r.position_group <> 'GK'""").df()
    c.close()
    df = df[df.season.isin(SEASONS)].drop_duplicates(["player_id", "season"])
    start = pd.to_datetime("20" + df.season.str[:2] + "-08-01")
    df["age"] = ((start - pd.to_datetime(df.dob)).dt.days / 365.25).round(1)
    return df


def pairs(df: pd.DataFrame) -> pd.DataFrame:
    nxt = {a: b for a, b in zip(SEASONS, SEASONS[1:])}
    a = df.assign(season_next=df.season.map(nxt)).dropna(subset=["season_next"])
    m = a.merge(df, left_on=["player_id", "season_next"], right_on=["player_id", "season"],
                suffixes=("", "_2"))
    m["delta"] = m.rating_2 - m.rating
    m["mover"] = m.league_key != m.league_key_2
    m["rbin"] = pd.cut(m.rating, [0, 45, 55, 62, 68, 74, 80, 100], right=False)
    m["abin"] = pd.cut(m.age, [0, 22, 25, 28, 31, 50], right=False)
    return m


def baseline(m: pd.DataFrame) -> pd.DataFrame:
    """Expected change for each mover = mean change of stayers in the same
    (rating band, age band, position) cell; falls back to (rating band, position)
    and then rating band alone when a cell has < 15 stayers."""
    st = m[~m.mover]
    keys = [["rbin", "abin", "position_group"], ["rbin", "position_group"], ["rbin"]]
    tabs = [st.groupby(k, observed=True).delta.agg(["mean", "count"]) for k in keys]
    exp = []
    for r in m.itertuples():
        e = None
        for k, t in zip(keys, tabs):
            idx = tuple(getattr(r, x) for x in k)
            idx = idx[0] if len(idx) == 1 else idx
            if idx in t.index and t.loc[idx, "count"] >= 15:
                e = t.loc[idx, "mean"]; break
        exp.append(e)
    m = m.assign(expected=exp)
    m["excess"] = m.delta - m.expected
    return m


def ci(x, n=2000):
    x = np.asarray(x, dtype=float)
    x = x[~np.isnan(x)]
    if len(x) < 2:
        return (np.nan, np.nan)
    b = RNG.choice(x, size=(n, len(x)), replace=True).mean(axis=1)
    return tuple(np.percentile(b, [2.5, 97.5]).round(1))


def summarise(m: pd.DataFrame) -> dict:
    mv, st = m[m.mover], m[~m.mover]
    out = {"n_pairs": len(m), "n_movers": len(mv), "n_stayers": len(st),
           "stayer_mean_delta": round(st.delta.mean(), 2),
           "mover_mean_delta": round(mv.delta.mean(), 2),
           "mover_mean_excess": round(mv.excess.mean(), 2), "mover_excess_ci": ci(mv.excess),
           "mover_start_rating": round(mv.rating.mean(), 1),
           "stayer_start_rating": round(st.rating.mean(), 1)}
    rows = []
    for to in LG:                                          # by destination
        g = mv[mv.league_key_2 == to]
        rows.append({"to": LG[to], "n": len(g), "excess": round(g.excess.mean(), 1),
                     "ci": ci(g.excess)})
    out["by_destination"] = rows
    rows = []
    for fr in LG:                                          # by origin
        g = mv[mv.league_key == fr]
        rows.append({"from": LG[fr], "n": len(g), "excess": round(g.excess.mean(), 1),
                     "ci": ci(g.excess)})
    out["by_origin"] = rows
    mat = mv.groupby(["league_key", "league_key_2"]).excess.agg(["mean", "count"]).reset_index()
    out["matrix"] = [{"from": LG[a], "to": LG[b], "excess": round(e, 1), "n": int(n)}
                     for a, b, e, n in mat.itertuples(index=False)]
    rows = []
    for pos, g in mv.groupby("position_group"):
        rows.append({"pos": pos, "n": len(g), "excess": round(g.excess.mean(), 1), "ci": ci(g.excess)})
    out["by_position"] = rows
    rows = []
    for ab, g in mv.groupby("abin", observed=True):
        rows.append({"age": str(ab), "n": len(g), "excess": round(g.excess.mean(), 1), "ci": ci(g.excess)})
    out["by_age"] = rows
    # does the drop persist into the second season after the move?
    out["examples_down"] = (mv.sort_values("excess").head(8)
                            [["player_name", "season", "league_key", "league_key_2", "rating", "rating_2", "excess"]]
                            .assign(league_key=lambda d: d.league_key.map(LG), league_key_2=lambda d: d.league_key_2.map(LG))
                            .round(1).to_dict("records"))
    out["examples_up"] = (mv.sort_values("excess", ascending=False).head(8)
                          [["player_name", "season", "league_key", "league_key_2", "rating", "rating_2", "excess"]]
                          .assign(league_key=lambda d: d.league_key.map(LG), league_key_2=lambda d: d.league_key_2.map(LG))
                          .round(1).to_dict("records"))
    return out


if __name__ == "__main__":
    db = sys.argv[1] if len(sys.argv) > 1 else "data/warehouse/soccer.duckdb"
    m = baseline(pairs(load(db)))
    print(json.dumps(summarise(m), indent=1, default=str))


def robustness(m: pd.DataFrame, db: str) -> dict:
    """The checks the article relies on: the effect in each half of the sample,
    among players who played 1,800+ min both seasons (so it isn't lost minutes),
    and in raw xG+xA per 90 for attackers (so it isn't an artefact of the rating)."""
    def dest(mm):
        mm = baseline(mm.drop(columns=["expected", "excess"]))
        mv = mm[mm.mover]
        return {LG[t]: (round(mv[mv.league_key_2 == t].excess.mean(), 1),
                        int((mv.league_key_2 == t).sum())) for t in LG}
    out = {"early": dest(m[m.season < "2021"]), "late": dest(m[m.season >= "2021"]),
           "full_minutes": dest(m[(m.minutes >= 1800) & (m.minutes_2 >= 1800)]),
           "n_full_minutes": int(((m.minutes >= 1800) & (m.minutes_2 >= 1800) & m.mover).sum())}
    c = duckdb.connect(db, read_only=True)
    v = c.execute("""SELECT player_id, season, (xg + xa) * 90 / NULLIF(minutes, 0) AS o90
                     FROM v_player_season_stats WHERE minutes >= 900""").df()
    c.close()
    a = (m[m.position_group.isin(["ST", "W", "AM"])].merge(v, on=["player_id", "season"])
         .merge(v.rename(columns={"season": "season_next", "o90": "o90_2"}), on=["player_id", "season_next"]))
    a["d"] = a.o90_2 - a.o90
    a["ob"] = pd.qcut(a.o90, 5, duplicates="drop")
    exp = a[~a.mover].groupby("ob", observed=True).d.mean()
    a["ex"] = a.d - a.ob.map(exp).astype(float)
    mv = a[a.mover]
    out["xgxa90"] = {LG[t]: (round(mv[mv.league_key_2 == t].ex.mean(), 3),
                             int((mv.league_key_2 == t).sum())) for t in LG}
    out["xgxa90_mean"] = round(a[~a.mover].o90.mean(), 3)
    out["stayer_minutes"] = (round(m[~m.mover].minutes.mean()), round(m[~m.mover].minutes_2.mean()))
    out["mover_minutes"] = (round(m[m.mover].minutes.mean()), round(m[m.mover].minutes_2.mean()))
    return out


def fit_league_offsets(m: pd.DataFrame, n_boot: int = 1000) -> dict:
    """Joint least-squares fit: each mover's excess change = s[to] - s[from].
    Offsets centred so the MINUTES-WEIGHTED average league-season is 0 (the
    average player keeps his number; only the cross-league gaps change).
    Returned in rating points: s[L] = how much LOWER the same player rates in
    league L than average (so adjusted = rating - s[L]... see sign below)."""
    mv = m[m.mover].dropna(subset=["excess"])
    leagues = list(LG)
    idx = {l: i for i, l in enumerate(leagues)}

    def solve(d):
        X = np.zeros((len(d), len(leagues)))
        X[np.arange(len(d)), d.league_key_2.map(idx).values] += 1
        X[np.arange(len(d)), d.league_key.map(idx).values] -= 1
        # identifiability: add a soft sum-to-zero row (centred below anyway)
        X = np.vstack([X, np.ones(len(leagues)) * 10])
        y = np.concatenate([d.excess.values, [0]])
        return np.linalg.lstsq(X, y, rcond=None)[0]

    s = solve(mv)
    w = m.groupby("league_key").minutes.sum().reindex(leagues).values
    centre = lambda v: v - np.average(v, weights=w)
    s = centre(s)
    boots = np.array([centre(solve(mv.sample(len(mv), replace=True, random_state=i)))
                      for i in range(n_boot)])
    lo, hi = np.percentile(boots, [2.5, 97.5], axis=0)
    # s[L] > 0 means players rate HIGHER after joining L -> the league inflates
    # ratings; the adjustment SUBTRACTS it.
    return {LG[l]: {"inflation": round(float(s[i]), 2), "ci": (round(float(lo[i]), 2), round(float(hi[i]), 2))}
            for l, i in idx.items()}

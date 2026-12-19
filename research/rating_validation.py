"""
Rating validation study: does the Atlastra League rating behave like a real
measure of player quality?

  1. Stability: for players who stay in the same league, how well does one
     season's rating predict the next (Pearson r), by position. A reliable
     rating should be fairly stable; we compare it against a raw stat (xG+xA
     per 90 for attackers) as a reference point.
  2. Positional bias: among regular starters in the last completed season, is
     any position rated systematically higher (mean, share 80+, share of the
     top 50 vs share of the pool)?
  3. Similarity bias: do each player's 5 "similar players" come from his own
     league / club more often than chance would give (chance = that league's /
     club's share of the comparison pool)?

    python -m research.rating_validation <db_path> [out.json]
"""
import json
import sys

import duckdb
import numpy as np
import pandas as pd

COMPLETED = ["1415", "1516", "1617", "1718", "1819", "1920", "2021", "2122", "2223", "2324", "2425", "2526"]
LAST = "2526"
POS_ORDER = ["ST", "W", "AM", "CM", "DM", "FB", "CB", "GK"]


def _boot_r(x, y, n=2000, seed=11):
    rng = np.random.default_rng(seed)
    x, y = np.asarray(x), np.asarray(y)
    idx = rng.integers(0, len(x), (n, len(x)))
    rs = [np.corrcoef(x[i], y[i])[0, 1] for i in idx]
    return [round(float(v), 2) for v in np.percentile(rs, [2.5, 97.5])]


def _one_league(con):
    return con.execute("""SELECT v.player_id, v.season, any_value(t.league_key) AS league_key,
                                 any_value(v.team) AS team
                          FROM v_player_season_stats v JOIN teams t ON t.team_name = v.team
                          GROUP BY 1, 2 HAVING count(DISTINCT t.league_key) = 1""").df()


def stability(con) -> dict:
    r = con.execute(f"""SELECT player_id, season, position_group AS pos,
                               COALESCE(rating_unadj, rating) AS rating, minutes
                        FROM player_ratings_combined
                        WHERE scope = 'league' AND season IN ({",".join("'"+s+"'" for s in COMPLETED)})""").df()
    lg = _one_league(con)
    r = r.merge(lg, on=["player_id", "season"])
    nxt = {a: b for a, b in zip(COMPLETED, COMPLETED[1:])}
    r["season_next"] = r.season.map(nxt)
    nx = r[["player_id", "season", "rating", "minutes", "league_key", "pos"]].rename(
        columns={"season": "season_next", "rating": "rating_2", "minutes": "minutes_2",
                 "league_key": "league_2", "pos": "pos_2"})
    p = r.merge(nx,
                on=["player_id", "season_next"])
    p = p[(p.league_key == p.league_2) & (p.pos == p.pos_2) & (p.minutes >= 900) & (p.minutes_2 >= 900)]
    out = {"n": len(p), "overall": round(float(p.rating.corr(p.rating_2)), 2),
           "overall_ci": _boot_r(p.rating, p.rating_2), "by_position": []}
    for pos in POS_ORDER:
        g = p[p.pos == pos]
        if len(g) >= 30:
            out["by_position"].append({"pos": pos, "n": len(g), "r": round(float(g.rating.corr(g.rating_2)), 2),
                                       "ci": _boot_r(g.rating, g.rating_2)})
    # minutes: does a bigger sample make it more stable?
    p["mb"] = pd.cut(np.minimum(p.minutes, p.minutes_2), [900, 1800, 2700, 5000], right=False)
    out["by_minutes"] = [{"min_minutes": str(k), "n": len(g), "r": round(float(g.rating.corr(g.rating_2)), 2)}
                         for k, g in p.groupby("mb", observed=True)]
    # reference: a raw attacking stat for the same attackers
    v = con.execute("SELECT player_id, season, (xg + xa) * 90 / NULLIF(minutes, 0) AS o90 "
                    "FROM v_player_season_stats WHERE minutes >= 900").df()
    a = p[p.pos.isin(["ST", "W", "AM"])].merge(v, on=["player_id", "season"]).merge(
        v.rename(columns={"season": "season_next", "o90": "o90_2"}), on=["player_id", "season_next"])
    out["attackers_rating_r"] = round(float(a.rating.corr(a.rating_2)), 2)
    out["attackers_xgxa90_r"] = round(float(a.o90.corr(a.o90_2)), 2)
    out["attackers_n"] = len(a)
    return out


def positional_bias(con) -> dict:
    r = con.execute("""SELECT player_id, position_group AS pos, rating, minutes
                       FROM player_ratings_combined
                       WHERE scope = 'league' AND season = ? AND minutes >= 1800""", [LAST]).df()
    top = r.nlargest(50, "rating")
    rows = []
    for pos in POS_ORDER:
        g = r[r.pos == pos]
        if g.empty:
            continue
        rows.append({"pos": pos, "n": len(g), "mean": round(float(g.rating.mean()), 1),
                     "sd": round(float(g.rating.std()), 1),
                     "share_80": round(float((g.rating >= 80).mean() * 100), 1),
                     "pool_share": round(len(g) / len(r) * 100, 1),
                     "top50_share": round(float((top.pos == pos).mean() * 100), 1)})
    return {"season": LAST, "n": len(r), "rows": rows}


def similarity_bias(con) -> dict:
    sim = con.execute("SELECT player_id, rank, similar_player_id FROM player_similar WHERE rank <= 5").df()
    season = con.execute("SELECT max(season) FROM player_radar_metrics").fetchone()[0] \
        if "season" in [c[0] for c in con.execute("DESCRIBE player_radar_metrics").fetchall()] else None
    lg = _one_league(con)
    s = season or lg.season.max()
    lg = lg[lg.season == s][["player_id", "league_key", "team"]]
    pos = con.execute("SELECT DISTINCT player_id, position_group FROM player_radar_metrics").df()
    pool = pos.merge(lg, on="player_id")
    d = sim.merge(pool.rename(columns={"position_group": "pg"}), on="player_id").merge(
        pool[["player_id", "league_key", "team"]].rename(
            columns={"player_id": "similar_player_id", "league_key": "league_s", "team": "team_s"}),
        on="similar_player_id")
    d["same_league"] = d.league_key == d.league_s
    d["same_team"] = d.team == d.team_s
    # chance: the share of OTHER pool players in the same position group from his league / team
    lg_n = pool.groupby(["position_group", "league_key"]).size()
    tm_n = pool.groupby(["position_group", "team"]).size()
    grp_n = pool.groupby("position_group").size()
    d["p_league"] = [(lg_n[(g, l)] - 1) / (grp_n[g] - 1) for g, l in zip(d.pg, d.league_key)]
    d["p_team"] = [(tm_n[(g, t)] - 1) / (grp_n[g] - 1) for g, t in zip(d.pg, d.team)]
    per_league = []
    for l, g in d.groupby("league_key"):
        per_league.append({"league": l, "n": len(g), "observed": round(float(g.same_league.mean() * 100), 1),
                           "expected": round(float(g.p_league.mean() * 100), 1)})
    return {"season": s, "links": len(d),
            "same_league_observed": round(float(d.same_league.mean() * 100), 1),
            "same_league_expected": round(float(d.p_league.mean() * 100), 1),
            "same_team_observed": round(float(d.same_team.mean() * 100), 2),
            "same_team_expected": round(float(d.p_team.mean() * 100), 2),
            "per_league": per_league}


def run(db: str) -> dict:
    con = duckdb.connect(db, read_only=True)
    try:
        return {"stability": stability(con), "positional_bias": positional_bias(con),
                "similarity_bias": similarity_bias(con)}
    finally:
        con.close()


if __name__ == "__main__":
    res = run(sys.argv[1])
    print(json.dumps(res, indent=1, default=str))
    if len(sys.argv) > 2:
        json.dump(res, open(sys.argv[2], "w"), indent=1, default=str)

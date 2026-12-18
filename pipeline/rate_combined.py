"""
Combined-data ratings: ONE League rating and ONE UCL rating per player, both
computed from the metrics common to Understat+FotMob (domestic) and SofaScore
(UCL) -- so the two numbers are directly comparable.

Why a separate engine: the main rating (pipeline.rate / player_ratings_v2) uses
datamb progressive/SCA metrics that exist ONLY for the domestic leagues, so it
cannot be computed for the UCL. This engine instead uses the ~13 stats present in
BOTH sources (goals, assists, xG, shots, chances created, big chances created,
dribbles, tackles, interceptions, passes completed, and the pass/dribble/duel
success rates) off the canonical `v_stats_combined` view. Coarser than the main
rating, but it works identically for league and UCL.

Scope:
  league = the 5 domestic competitions (summed per player), min 600 min
  ucl    = the UEFA Champions League,                      min 270 min
Position groups are the FINE groups (ST/W/AM/CM/DM/FB/CB) from datamb's position,
falling back to a coarse->fine guess if datamb has no position. GKs are rated on
a separate keeper vector (save% / goals conceded / clean sheets / saves) sourced
outside v_stats_combined -- league from datamb player_wyscout, UCL derived from
ucl_player_stats -- since the canonical outfield metric set has no GK stats.

Writes `player_ratings_combined` (player_id, season, scope, ...). Run after
pipeline.build_views:
    python -m pipeline.rate_combined
"""
import sys

import duckdb
import numpy as np
import pandas as pd

from pipeline.rate import _zscore, _classify

try:
    from config import DB_PATH, FOCUS_SEASON
except ModuleNotFoundError:  # pragma: no cover
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config import DB_PATH, FOCUS_SEASON

# scope -> (shrinkage K, minimum minutes)
SCOPES = {"league": (600, 600), "ucl": (300, 270)}

# Partial-season compression. Each player's composite is shrunk by
# minutes/(minutes+K), but the group is then re-standardised against ITSELF --
# so when everyone is shrunk alike (half a season in), the re-standardisation
# cancels the shrinkage and a December pool gets exactly the full-season spread
# (2026/27 in Dec: avg 981 league min vs ~1,800, same SD 12.1, same 85+ share).
# Fix: scale the spread by the pool's mean shrink relative to a full season's.
# FULL_SEASON_SHRINK sits just under the LOWEST outfield pool mean of any completed
# season (league 1415-2526: 0.718-0.728, COVID 19/20 lowest at 0.7177; UCL:
# 0.616-0.649), so every completed season keeps factor 1 exactly and only a season
# still in progress is compressed -- the factor climbs back to 1 as minutes build.
FULL_SEASON_SHRINK = {"league": 0.715, "ucl": 0.61}

# League-strength adjustment (League scope, outfield only), in rating points.
# The rating compares players across all five leagues as if they were equally
# hard; they aren't. Estimated from 921 moves between the top-5 leagues,
# 2014/15-2025/26 (research/league_transfers.py: fit_league_offsets): each
# mover's rating change beyond matched stayers = s[to] - s[from], fitted jointly,
# centred so the minutes-weighted average player is unchanged. s > 0 means the
# same player rates HIGHER in that league, so it is SUBTRACTED. 95% CIs:
# PL [-3.8,-2.1], LL [-2.0,-0.3], SA [-0.9,0.9], BUN [1.3,3.4], L1 [1.8,3.5].
# Stable across 2014-20 vs 2020-26 and for 1,800+ minute players. Applied in
# score space (points / CURVE_SLOPE) before the soft-knee curve, so the top end
# stays compressed. Keepers weren't in the study and stay unadjusted. Re-fit
# with the research script before changing these.
LEAGUE_INFLATION = {"ENG-Premier League": -2.95, "ESP-La Liga": -1.19,
                    "ITA-Serie A": -0.01, "GER-Bundesliga": 2.36, "FRA-Ligue 1": 2.65}
_INFL_CASE = ("CASE competition " + " ".join(
    f"WHEN '{k}' THEN {v}" for k, v in LEAGUE_INFLATION.items()) + " ELSE 0 END")


def _season_factor(scope: str, minutes, K: int) -> float:
    m = pd.to_numeric(minutes, errors="coerce").fillna(0)
    if not len(m):
        return 1.0
    return float(min(1.0, (m / (m + K)).mean() / FULL_SEASON_SHRINK[scope]))

# canonical metric -> (per_90?, invert?)
METRICS = {
    "goals": (True, False), "assists": (True, False), "xg": (True, False),
    "shots": (True, False), "chances_created": (True, False),
    "big_chances_created": (True, False), "dribbles_completed": (True, False),
    "tackles": (True, False), "interceptions": (True, False),
    "passes_completed": (True, False), "pass_accuracy_pct": (False, False),
    "dribble_success_pct": (False, False), "duels_won_pct": (False, False),
}

# FINE-position weight vectors over the common metrics (auto-normalised in code).
# Wingers split from strikers; AM from CM from DM; FB from CB. GK not rated.
WEIGHTS = {
    "ST": {"goals": .24, "xg": .18, "shots": .12, "dribbles_completed": .08,
           "big_chances_created": .08, "assists": .08, "chances_created": .06,
           "duels_won_pct": .06, "pass_accuracy_pct": .06, "dribble_success_pct": .04},
    "W":  {"dribbles_completed": .16, "chances_created": .14, "assists": .14, "xg": .12,
           "goals": .10, "big_chances_created": .08, "dribble_success_pct": .08,
           "shots": .08, "pass_accuracy_pct": .06, "duels_won_pct": .04},
    "AM": {"chances_created": .16, "assists": .16, "big_chances_created": .10, "xg": .10,
           "dribbles_completed": .10, "goals": .08, "passes_completed": .08,
           "pass_accuracy_pct": .08, "dribble_success_pct": .06, "interceptions": .04, "duels_won_pct": .04},
    "CM": {"passes_completed": .14, "chances_created": .12, "assists": .12, "pass_accuracy_pct": .12,
           "tackles": .10, "interceptions": .10, "duels_won_pct": .08, "xg": .06,
           "goals": .06, "dribbles_completed": .06, "big_chances_created": .04},
    "DM": {"tackles": .18, "interceptions": .18, "passes_completed": .16, "pass_accuracy_pct": .14,
           "duels_won_pct": .12, "chances_created": .06, "dribbles_completed": .06,
           "big_chances_created": .04, "assists": .04, "goals": .02},
    "FB": {"tackles": .14, "interceptions": .12, "chances_created": .12, "assists": .12,
           "dribbles_completed": .12, "duels_won_pct": .10, "passes_completed": .10,
           "pass_accuracy_pct": .08, "big_chances_created": .06, "goals": .04},
    # Rebalanced 2026-06-18: raw tackles/interceptions VOLUME (was .40 combined)
    # buried CBs on possession-dominant teams (Saliba/Gabriel/van Dijk make few
    # defensive actions because their team concedes little) and inflated weak-team
    # CBs (Eric García). Now leans on the duel-WIN RATE and build-up passing; raw
    # defensive volume cut to .20. Mirrors the same fix made to the datamb CB vector.
    "CB": {"duels_won_pct": .26, "pass_accuracy_pct": .22, "passes_completed": .18,
           "tackles": .10, "interceptions": .10, "chances_created": .06,
           "goals": .04, "assists": .04},
}

# Per-scope weight overrides: a fine position can use a different vector in the UCL
# than in the league. UCL wingers lean more on goals and less on dribble/shot volume
# (knockout finishing matters more than the league sample suggests). Falls back to
# WEIGHTS[grp] for any (scope, group) not listed here.
SCOPE_WEIGHTS = {
    "ucl": {
        "W": {"dribbles_completed": .14, "chances_created": .14, "assists": .14, "xg": .12,
              "goals": .14, "big_chances_created": .08, "dribble_success_pct": .08,
              "shots": .06, "pass_accuracy_pct": .06, "duels_won_pct": .04},
    },
}

# GKs can't be rated on the outfield common metrics, so they get their own vector
# over keeper stats that exist in BOTH sources: save% / goals conceded / clean
# sheets / saves (league from player_wyscout, UCL derived from ucl_player_stats).
# These columns are pre-computed as rates in _gk_league_df / _gk_ucl_df, so the
# only per-90 (rate+volume blend) metric here is clean_sheets.
GK_METRICS = {
    "save_percentage_pct": (False, False), "goals_conceded_per_90": (False, True),
    "clean_sheets": (True, False), "saves_per_90": (False, False),
}
GK_WEIGHTS = {"save_percentage_pct": .35, "goals_conceded_per_90": .30,
              "clean_sheets": .20, "saves_per_90": .15}

# --- rating scale (recalibrated 2026-06-18) -----------------------------------
# Map the within-group z-score S -> 0..99 via a soft-knee curve: linear in the
# body (so the 80s fill out), then hyperbolically compressed above the knee so
# 95+ is scarce and 99 is reserved for a singular season. Replaces the old flat
# `50 + 15*S` which clipped a pile of players at 99 and left the 80s near-empty.
CURVE_CENTER, CURVE_SLOPE, CURVE_KNEE, CURVE_COMP = 55.0, 14.0, 78.0, 0.050

# Per-position calibration: the common metrics measure attackers well (goals/xG/
# assists) but defenders crudely (tackles/passes/duels), so defensive leaders
# pile up at the top. These BASE gains scale each group's S so a rating means
# roughly the same across positions (gain<1 dampens an over-rewarded group's
# spread, >1 widens an under-spread one). Hand-tuned so the 95+ tier is elite
# attackers only and the best FB/CB/DM/GK top out ~88-92 instead of 95-99. At
# runtime these are then LIGHTLY nudged by market value (see _market_gain_mult).
BASE_GAIN = {"ST": 1.00, "W": 1.00, "AM": 0.98, "CM": 0.94,
             "DM": 0.86, "FB": 0.80, "CB": 0.80, "GK": 1.10}

# Market-value calibration: multiply each group's gain by (its elite market value
# / the cross-position geomean) ^ MV_CALIB_ALPHA, so positions the market prizes
# (W/AM/ST) rate a touch higher and cheap ones (GK/DM) a touch lower -- anchored
# to an external reference, not pure judgment. ALPHA is small on purpose: this
# shifts ratings a little, it doesn't redraw them. The signal is the median value
# of each group's top-N most valuable players (top-by-VALUE, so it's independent
# of our own ratings); a group with too few priced players is left at mult 1.0.
MV_CALIB_ALPHA = 0.15
MV_CALIB_TOPN = 15
MV_CALIB_MIN_SAMPLES = 5


def _market_gain_mult(con, season: str, pid2fine: dict) -> dict:
    mv = con.execute(
        "SELECT player_id, market_value_eur AS mv FROM player_market_value "
        "WHERE season = ? AND market_value_eur IS NOT NULL", [season]).df()
    mv["grp"] = [pid2fine.get(int(p)) for p in mv["player_id"]]
    mv = mv.dropna(subset=["grp"])
    meds = {}
    for g in BASE_GAIN:
        top = mv.loc[mv["grp"] == g, "mv"].sort_values(ascending=False).head(MV_CALIB_TOPN)
        if len(top) >= MV_CALIB_MIN_SAMPLES:
            meds[g] = float(top.median())
    if len(meds) < 2:                                    # not enough data -> no-op
        return {g: 1.0 for g in BASE_GAIN}
    geo = float(np.exp(np.mean(np.log(list(meds.values())))))
    return {g: (meds[g] / geo) ** MV_CALIB_ALPHA if g in meds else 1.0 for g in BASE_GAIN}


def _curve(S):
    """Soft-knee map from standardized score S to a 1-99 rating."""
    base = CURVE_CENTER + CURVE_SLOPE * S
    out = np.where(base > CURVE_KNEE,
                   CURVE_KNEE + (base - CURVE_KNEE) / (1 + CURVE_COMP * (base - CURVE_KNEE)),
                   base)
    return np.clip(np.round(out), 1, 99)

AGG = """
WITH base AS (
    SELECT player_id,
           CASE WHEN competition = 'UCL' THEN 'ucl' ELSE 'league' END AS scope,
           games, minutes, goals, assists, xg, shots, chances_created,
           big_chances_created, dribbles_completed, tackles, interceptions,
           passes_completed, pass_accuracy_pct, dribble_success_pct, duels_won_pct,
           {INFL_CASE} AS league_infl
    FROM v_stats_combined
    WHERE player_id IS NOT NULL AND season = ?
)
SELECT b.player_id, b.scope, p.player_name,
       p.position_group AS understat_group, f.fine AS datamb_fine,
       SUM(b.minutes) AS minutes, SUM(b.games) AS games,
       SUM(b.goals) AS goals, SUM(b.assists) AS assists, SUM(b.xg) AS xg,
       SUM(b.shots) AS shots, SUM(b.chances_created) AS chances_created,
       SUM(b.big_chances_created) AS big_chances_created,
       SUM(b.dribbles_completed) AS dribbles_completed, SUM(b.tackles) AS tackles,
       SUM(b.interceptions) AS interceptions, SUM(b.passes_completed) AS passes_completed,
       SUM(b.pass_accuracy_pct * b.minutes) / NULLIF(SUM(b.minutes), 0) AS pass_accuracy_pct,
       SUM(b.dribble_success_pct * b.minutes) / NULLIF(SUM(b.minutes), 0) AS dribble_success_pct,
       SUM(b.duels_won_pct * b.minutes) / NULLIF(SUM(b.minutes), 0) AS duels_won_pct,
       COALESCE(SUM(b.league_infl * b.minutes) / NULLIF(SUM(b.minutes), 0), 0) AS league_infl
FROM base b JOIN players p USING (player_id)
LEFT JOIN ({FINE_SRC}) f USING (player_id)
GROUP BY b.player_id, b.scope, p.player_name, p.position_group, f.fine
"""

# Fallback when a player has no datamb fine position (rare: in Understat but not
# datamb) -> map Understat's coarse group to a representative fine group.
COARSE_FALLBACK = {"FWD": "ST", "MID": "CM", "DEF": "CB"}


def _gk_league_df(con, season: str, min_min: int) -> pd.DataFrame:
    """League keepers from `gk_season_stats` (SofaScore, 2015/16 onward), already
    crosswalked to Understat player_id by pipeline.load_sofa_gk. One row per
    player_id with the GK_METRICS columns as rates.

    This used to read datamb/`player_wyscout`, which publishes the CURRENT season
    only -- so keepers were rated in 2025/26 and in no other season, and no keeper
    had a season-to-season transition anywhere in the warehouse. SofaScore carries
    the same four metrics for every season, and using it for *all* seasons rather
    than splicing it onto a wyscout 2025/26 keeps the series internally
    consistent: a rating that changes because the source changed is worse than no
    rating, and the season boundary would land exactly where a trajectory is read.

    Falls back to wyscout when SofaScore has nothing for the season -- which today
    means 2014/15, the one season SofaScore does not populate for the top five.
    """
    df = con.execute("""
        SELECT player_id, minutes, save_percentage_pct,
               goals_conceded_per_90, clean_sheets, saves_per_90
        FROM gk_season_stats
        WHERE season = ? AND minutes >= ? AND save_percentage_pct IS NOT NULL
    """, [season, min_min]).df() if _has_table(con, "gk_season_stats") else pd.DataFrame()
    if not df.empty:
        df["player_id"] = df["player_id"].astype("int64")
        return df.sort_values("minutes", ascending=False).drop_duplicates("player_id")

    from pipeline.profile import _datamb_to_understat  # reuse the datamb->id matcher
    df = con.execute("""
        SELECT player, team_within_selected_timeframe AS team,
               minutes_played AS minutes, save_percentage_pct,
               goals_conceded_per_90, clean_sheets, saves_per_90
        FROM player_wyscout
        WHERE season = ? AND main_position = 'GK' AND datamb_position = main_position
          AND in_top5 AND minutes_played >= ? AND save_percentage_pct IS NOT NULL
    """, [season, min_min]).df()
    if df.empty:
        return df
    xwalk = _datamb_to_understat(con, list(zip(df["player"], df["team"])), season)
    df["player_id"] = [xwalk.get((p, t)) for p, t in zip(df["player"], df["team"])]
    df = df[df["player_id"].notna()].copy()
    df["player_id"] = df["player_id"].astype("int64")
    # The name matcher can land a keeper on an outfielder with a similar name
    # (Malaga's Alfonso Herrero -> Understat's "Alfonso", i.e. Alfonso Pedraza,
    # who then got a GK rating next to his FB one). Only accept GK targets.
    gk_ids = {r[0] for r in con.execute(
        "SELECT player_id FROM players WHERE position_group = 'GK'").fetchall()}
    df = df[df["player_id"].isin(gk_ids)]
    # one row per id (keepers who switched clubs): keep the max-minutes spell
    return df.sort_values("minutes", ascending=False).drop_duplicates("player_id")


def _has_table(con, name: str) -> bool:
    return bool(con.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = ?", [name]).fetchone())


def _gk_ucl_df(con, season: str, min_min: int) -> pd.DataFrame:
    """UCL keepers from ucl_player_stats. saves/clean_sheet/goals_conceded exist
    for every player there (team stats for outfielders), so restrict to GKs via
    the crosswalk -> players.position_group, and derive the rate metrics."""
    df = con.execute("""
        SELECT x.player_id,
               CAST(u.minutes_played AS DOUBLE) AS minutes,
               CAST(u.saves AS DOUBLE) AS saves,
               CAST(u.clean_sheet AS DOUBLE) AS clean_sheets,
               CAST(COALESCE(u.goals_conceded_inside_the_box, 0)
                  + COALESCE(u.goals_conceded_outside_the_box, 0) AS DOUBLE) AS goals_conceded
        FROM ucl_player_stats u
        JOIN ucl_understat_xwalk x
          ON x.sofascore_player_id = u.sofascore_player_id AND x.season = u.season
        JOIN players p ON p.player_id = x.player_id AND p.position_group = 'GK'
        WHERE u.season = ? AND u.minutes_played >= ? AND u.saves IS NOT NULL
    """, [season, min_min]).df()
    if df.empty:
        return df
    mins = df["minutes"].replace(0, np.nan)
    faced = df["saves"] + df["goals_conceded"]
    df["save_percentage_pct"] = (df["saves"] / faced.replace(0, np.nan) * 100).fillna(0)
    df["saves_per_90"] = df["saves"] / mins * 90
    df["goals_conceded_per_90"] = df["goals_conceded"] / mins * 90
    return df


def _rate_group(g: pd.DataFrame, group_label: str, weights: dict,
                metrics: dict, K: int, gain: float = 1.0,
                season_factor: float = 1.0, league_infl=None) -> pd.DataFrame:
    """Returns (ratings, explain): `explain` is the per-player, per-metric breakdown
    of the SAME computation (weight, value, signed z, weighted contribution, rank
    within the group) -- what the profile's "How this rating works" panel shows,
    so the explanation can't drift from the number."""
    w = weights
    total = sum(w.values())
    C = pd.Series(0.0, index=g.index)
    mins = pd.to_numeric(g["minutes"], errors="coerce").fillna(0)
    ex = []
    for m, (per90, inv) in metrics.items():
        if m not in w:
            continue
        x = pd.to_numeric(g[m], errors="coerce")     # totals for counts, % for rates
        if per90:                                    # 50% per-90 + 50% cumulative
            s90 = x / mins.replace(0, np.nan) * 90
            z = 0.5 * _zscore(s90) + 0.5 * _zscore(x)
            shown = s90
        else:
            z = _zscore(x)
            shown = x
        zs = -z if inv else z
        C = C + (w[m] / total) * zs
        ex.append(pd.DataFrame({
            "player_id": g["player_id"].values, "metric": m, "per90": per90, "lower_better": inv,
            "weight": round(w[m] / total, 4), "value": shown.round(3).values,
            "z": zs.where(x.notna()).round(3).values,
            "contrib": ((w[m] / total) * zs).round(4).values,
            # a missing stat scores neutral (z=0) in the rating, but the breakdown
            # must say "no data", not show it as a measured ~50th percentile
            "pct": (zs.where(x.notna()).rank(pct=True) * 100).round(1).values}))
    shrink = mins / (mins + K)
    C_adj = shrink * C
    mu, sigma = C_adj.mean(), C_adj.std(ddof=0)
    # per-position gain scales the spread (calibration); soft-knee curve maps to 1-99
    S = ((C_adj - mu) / sigma if sigma else C_adj * 0) * gain * season_factor
    # league-strength adjustment, points -> score units (linear part of the curve)
    adj_pts = (-pd.to_numeric(league_infl, errors="coerce").fillna(0.0) * season_factor
               if league_infl is not None else pd.Series(0.0, index=g.index))
    S_unadj = S
    S = S + adj_pts / CURVE_SLOPE
    rating = pd.Series(_curve(S.values), index=g.index)
    out = pd.DataFrame({
        "player_id": g["player_id"].values, "player": g["player_name"].values,
        "position_group": group_label, "minutes": mins.astype(int).values,
        "rating": rating.astype(int).values, "composite_adj": S.round(5).values,
        "rating_unadj": pd.Series(_curve(S_unadj.values), index=g.index).astype(int).values,
        "league_adj": adj_pts.round(2).values,
        "shrink": shrink.round(3).values, "season_factor": round(season_factor, 3),
    # ties on the rounded rating break on the unrounded score, then id -- was an
    # unstable sort on rating alone, so WHICH tied player was rank 1 (and so got
    # "Best In Position") could change between identical runs
    }).sort_values(["rating", "composite_adj", "player_id"], ascending=[False, False, True],
                   kind="mergesort").reset_index(drop=True)
    out["rank_in_group"] = np.arange(1, len(out) + 1)
    n = len(out)
    pr = out["composite_adj"].rank(method="min") - 1
    out["percentile"] = (pr / (n - 1) * 100).round(1) if n > 1 else 50.0
    out["classification"] = [_classify(r, k) for r, k in zip(out["rating"], out["rank_in_group"])]
    out["group_size"] = n
    explain = pd.concat(ex, ignore_index=True) if ex else pd.DataFrame()
    if not explain.empty:
        explain["position_group"] = group_label
    return out.drop(columns="composite_adj"), explain


# Manual overrides for the DISPLAYED (combined-League) rating, keyed by Understat
# player_id -> rating. Reputation boosts the common-metric engine can't capture
# (e.g. elite defenders on possession-dominant teams). Classification is recomputed.
LEAGUE_RATING_OVERRIDES = {
    6888: 83,   # William Saliba
    8824: 83,   # Jude Bellingham
}


def _fine_src(con) -> str:
    """Fine (datamb) position per player: the current analysis season's, falling back
    to the previous season's frozen snapshot for players not (yet) in the current
    600-min pool -- otherwise a player who'd barely played this season would lose his
    fine group and drop to the coarse->fine guess."""
    cur = "SELECT DISTINCT player_id, position_group AS fine FROM player_profile_metrics"
    snap = "player_profile_metrics_2526_snapshot"
    if not con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name=?",
                       [snap]).fetchone()[0]:
        return cur
    return (f"{cur} UNION ALL SELECT DISTINCT player_id, position_group FROM {snap} "
            f"WHERE player_id NOT IN (SELECT player_id FROM player_profile_metrics "
            f"WHERE player_id IS NOT NULL)")


def _rate_one_season(con, season: str) -> pd.DataFrame:
    """Build the League + UCL common-metric ratings for ONE season. Position:
    the CURRENT season uses player_profile_metrics (official FotMob fine, aligned
    with the rest of the current-season analysis); PAST seasons use the stat-derived
    per-season fine position from `player_position_history` so a player is rated in
    the role he actually played that year (e.g. Mbappé as a Winger in 21/22, not the
    Striker he is now) -- fixing the old carry-back mismatch. Where a past season has
    no fine split (pre-2020/21), it falls back to the carried-back current fine, then
    a coarse->fine guess. Market-value calibration falls back to 1.0 for seasons with
    no market data (see _market_gain_mult)."""
    df = con.execute(AGG.replace("{FINE_SRC}", _fine_src(con)).replace("{INFL_CASE}", _INFL_CASE),
                     [season]).df()
    if df.empty:
        return pd.DataFrame()
    # past seasons: override the carried-back current position with that season's
    # actual position. Use the stat-derived FINE split where we have one, else map
    # the season's COARSE group to a default fine -- crucially NOT the player's
    # LATEST career group (carried back from players.position_group), which mis-rated
    # role-changers, e.g. an ex-winger who finished as a wing-back had his earlier
    # forward seasons graded in the CB cohort and topped it (Rashica/Bamba 91).
    if season != FOCUS_SEASON:
        pph = con.execute(
            "SELECT player_id, fine_position, coarse_group FROM player_position_history "
            "WHERE season = ?", [season]).df()
        pmap = {}
        for r in pph.itertuples():
            pos = r.fine_position if pd.notna(r.fine_position) else COARSE_FALLBACK.get(r.coarse_group)
            if pos:
                pmap[int(r.player_id)] = pos
        df["datamb_fine"] = [pmap.get(int(p), f)
                             for p, f in zip(df["player_id"], df["datamb_fine"])]
    # A season with no per-season position history (the live one -- that table is
    # Understat-derived and Understat has no current-season data) falls back to
    # FotMob's official position BEFORE the coarse Understat guess. Without it a
    # player outside the datamb pool fell to Understat's career-latest coarse
    # bucket: Ndary Adopo (FotMob: central mid) was rated as a CB and his
    # midfield passing/tackling volume topped that cohort (89).
    # FotMob's CMID band doesn't split DM/CM -> CM, as COARSE_FALLBACK does for MID.
    if not con.execute("SELECT count(*) FROM player_position_history WHERE season = ?",
                       [season]).fetchone()[0]:
        fm = dict(con.execute("SELECT player_id, fotmob_group FROM player_position "
                              "WHERE fotmob_group IS NOT NULL").fetchall())
        df["datamb_fine"] = [f if f in WEIGHTS else
                             ("CM" if fm.get(int(p)) == "CMID" else fm.get(int(p), f))
                             for p, f in zip(df["player_id"], df["datamb_fine"])]
    # prefer the fine position; fall back to a coarse->fine guess if missing
    df["position_group"] = [fine if fine in WEIGHTS else COARSE_FALLBACK.get(ug)
                            for fine, ug in zip(df["datamb_fine"], df["understat_group"])]
    # player_id -> fine group (outfield from datamb; GKs straight from players),
    # used to attach a position to each priced player for the market calibration.
    pid2fine = {int(p): g for p, g in zip(df["player_id"], df["position_group"]) if g}
    for (pid,) in con.execute(
            "SELECT player_id FROM players WHERE position_group = 'GK'").fetchall():
        pid2fine[int(pid)] = "GK"
    mv_mult = _market_gain_mult(con, season, pid2fine)
    gain = {g: BASE_GAIN[g] * mv_mult[g] for g in BASE_GAIN}

    frames, explains = [], []
    for scope, (K, min_min) in SCOPES.items():
        s = df[(df["scope"] == scope) & (pd.to_numeric(df["minutes"]) >= min_min)
               & df["position_group"].isin(WEIGHTS.keys())]
        sf = _season_factor(scope, s["minutes"], K)       # outfield pool; GKs share it
        for grp, g in s.groupby("position_group"):
            w = SCOPE_WEIGHTS.get(scope, {}).get(grp, WEIGHTS[grp])
            r, e = _rate_group(g, grp, w, METRICS, K, gain.get(grp, 1.0), sf,
                               g["league_infl"] if scope == "league" else None)
            r["scope"] = scope
            frames.append(r)
            if not e.empty:
                e["scope"] = scope
                explains.append(e)
        # GKs: own vector over keeper stats, sourced per scope (see _gk_*_df)
        gk = (_gk_league_df(con, season, min_min) if scope == "league"
              else _gk_ucl_df(con, season, min_min))
        if len(gk) >= 2:
            names = dict(con.execute(
                "SELECT player_id, player_name FROM players").fetchall())
            gk = gk.copy()
            gk["player_name"] = [names.get(int(p)) for p in gk["player_id"]]
            r, e = _rate_group(gk, "GK", GK_WEIGHTS, GK_METRICS, K, gain["GK"], sf)
            r["scope"] = scope
            frames.append(r)
            if not e.empty:
                e["scope"] = scope
                explains.append(e)
    if not frames:
        return pd.DataFrame(), pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    out["season"] = season
    ex = pd.concat(explains, ignore_index=True) if explains else pd.DataFrame()
    if not ex.empty:
        ex["season"] = season
    return out, ex


def rate_combined(season: str = FOCUS_SEASON, all_seasons: bool = True) -> None:
    """Rate every season present in v_stats_combined_player (all_seasons=True, the
    default, so the player profile's season selector can show comparable gauges
    for past seasons) or just `season`."""
    con = duckdb.connect(str(DB_PATH))
    if all_seasons:
        seasons = [r[0] for r in con.execute(
            "SELECT DISTINCT season FROM v_stats_combined_player ORDER BY season").fetchall()]
    else:
        seasons = [season]
    res = [_rate_one_season(con, s) for s in seasons]
    out = pd.concat([o for o, _ in res if not o.empty], ignore_index=True)
    explain = pd.concat([e for _, e in res if not e.empty], ignore_index=True)
    out["raw_rating"] = out["rating"]             # before any reputation pin below

    # Reputation pins apply ONLY to the current season (they're a "this season"
    # judgement, not a claim about the player's whole history).
    if LEAGUE_RATING_OVERRIDES:
        m = ((out["season"] == FOCUS_SEASON) & (out["scope"] == "league")
             & out["player_id"].isin(LEAGUE_RATING_OVERRIDES))
        out.loc[m, "rating"] = out.loc[m, "player_id"].map(LEAGUE_RATING_OVERRIDES).astype(int)
        out.loc[m, "classification"] = [_classify(r, k) for r, k in
                                        zip(out.loc[m, "rating"], out.loc[m, "rank_in_group"])]

    con.execute("BEGIN TRANSACTION")
    con.execute("DROP TABLE IF EXISTS player_ratings_combined")
    con.execute("""CREATE TABLE player_ratings_combined AS SELECT
        player_id, season, scope, position_group, minutes, rating,
        rank_in_group, percentile, classification,
        raw_rating, shrink, group_size, season_factor, rating_unadj, league_adj FROM out""")
    con.execute("DROP TABLE IF EXISTS player_rating_explain")
    con.execute("""CREATE TABLE player_rating_explain AS SELECT
        player_id, season, scope, position_group, metric, per90, lower_better,
        weight, value, z, contrib, pct FROM explain""")
    con.execute("COMMIT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_prc ON player_ratings_combined(player_id, season)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_pre ON player_rating_explain(player_id, season, scope)")
    n_l = (out["scope"] == "league").sum()
    n_u = (out["scope"] == "ucl").sum()
    con.close()
    n_gk = (out["position_group"] == "GK").sum()
    print(f"player_ratings_combined: {n_l} league + {n_u} UCL ratings across "
          f"{out['season'].nunique()} seasons "
          f"(common-metric, fine ST/W/AM/CM/DM/FB/CB + GK; {n_gk} GK rows).")


if __name__ == "__main__":
    rate_combined()

"""
THE Atlastra rating: one League rating and one UCL rating per player (0-99).
The League number is the headline everywhere on the site -- gauge, rank,
percentile, lists. (pipeline.rate still builds the Wyscout radar/SWOT inputs, but
its own 0-99 number is never displayed.)

How a rating is built, within a season, scope and position:
  1. every stat is per 90 (or already a %). Season totals are NOT used: minutes are
     handled once, by the shrinkage in step 3.
  2. z-score against the position (+-3 cap), weighted sum (WEIGHTS). A stat with no
     data scores 0, i.e. average.
  3. shrink by minutes/(minutes+K), standardise, league-strength adjustment (League
     only), soft-knee curve.
No reputation pins, and no per-position gain or market-value input: if a position or a
player looks wrong, the weights are wrong.

Midfielders, full-backs and centre-backs are each scored on the jobs they actually do: see
ROLE_POOLS and _rate_by_role. CM + DM share ONE pool: position_group still says CM or DM
(that's his listed position); rank_in_group, percentile and group_size are over the whole
midfield pool.

Stat definitions that differ from the raw feed:
  np_goals / np_xg      penalties removed (see _outfield_extras)
  *_padj                tackles / interceptions / recoveries scaled to a team with
                        50% of the ball: x * 0.5 / (1 - possession)
  progressive_*, aerial Wyscout, 2025/26 onward (earlier seasons: no data -> neutral)
  goals_prevented_per_90  shot-quality faced minus goals conceded; best source per
                        season, see _gk_league_df / _gk_ucl_df

Scope:
  league = the 5 domestic competitions (summed per player), min 600 min
  ucl    = the UEFA Champions League,                      min 270 min
Position groups are the FINE groups (ST/W/AM/CM/DM/FB/CB) from datamb's position,
falling back to a coarse->fine guess if datamb has no position.

Writes `player_ratings_combined` and `player_rating_explain`. Run after
pipeline.profile and pipeline.build_views:
    python -m pipeline.rate_combined
"""
import sys
from typing import NamedTuple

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
# PL [-3.8,-2.1], LL [-1.9,0.0], SA [-0.6,1.5], BUN [0.5,3.0], L1 [1.7,3.7].
# Re-fitted 2026-12-23 on the current weights.
# Stable across 2014-20 vs 2020-26 and for 1,800+ minute players. Applied in
# score space (points / CURVE_SLOPE) before the soft-knee curve, so the top end
# stays compressed. Keepers weren't in the study and stay unadjusted. Re-fit
# with the research script before changing these.
LEAGUE_INFLATION = {"ENG-Premier League": -2.97, "ESP-La Liga": -1.00,
                    "ITA-Serie A": 0.35, "GER-Bundesliga": 1.72, "FRA-Ligue 1": 2.64}
_INFL_CASE = ("CASE competition " + " ".join(
    f"WHEN '{k}' THEN {v}" for k, v in LEAGUE_INFLATION.items()) + " ELSE 0 END")


def _season_factor(scope: str, minutes, K: int) -> float:
    m = pd.to_numeric(minutes, errors="coerce").fillna(0)
    if not len(m):
        return 1.0
    return float(min(1.0, (m / (m + K)).mean() / FULL_SEASON_SHRINK[scope]))

# metric -> (per_90?, invert?). per_90 metrics arrive as season sums and are divided by
# minutes here; the rest arrive as rates.
METRICS = {
    "np_xg": (True, False), "np_goals": (True, False), "shots": (True, False),
    "xa": (True, False), "chances_created": (True, False),
    "big_chances_created": (True, False), "assists": (True, False),
    "dribbles_completed": (True, False), "dribble_success_pct": (False, False),
    "progressive_passes_per_90": (False, False), "progressive_carries_per_90": (False, False),
    "passes_completed": (True, False), "pass_accuracy_pct": (False, False),
    "tackles_padj": (True, False), "interceptions_padj": (True, False),
    "recoveries_padj": (True, False),
    "duels_won_pct": (False, False), "aerial_duels_won_pct": (False, False),
    # how a defender plays, not how well: these pick his role and are never scored
    "clearances_padj_per_90": (False, False), "blocks_padj_per_90": (False, False),
    "aerial_duels_per_90": (False, False),
}

# Weights per position, in % (normalised in code). Rebuilt 2026-12-23. What drove them:
# how well each stat repeats the next season for the same player and position (2020/21
# on). npxG .61 vs goals .55 (ST); xA .67 vs assists .49 (AM); CB duel % .12 vs aerial %
# .71 and progressive passes .68. So chance QUALITY leads over finishing, chance creation
# over assists, and centre-back weight is spread. Second check: each stat against market
# value with age, league and team points held constant (2025/26 + 2026/27). For centre-backs
# tackles (-.07) and interceptions (.01) say nothing about quality even possession-adjusted,
# recoveries (.24) and passing (.26-.30) do. Market value picks no player's number here;
# it was only used to sanity-check the weights.
WEIGHTS = {
    "ST": {"np_xg": 33, "np_goals": 16, "dribbles_completed": 7, "xa": 9,
           "chances_created": 8, "duels_won_pct": 6, "shots": 5, "big_chances_created": 5,
           "pass_accuracy_pct": 5, "assists": 3, "dribble_success_pct": 3},
    "W":  {"np_xg": 16, "xa": 16, "dribbles_completed": 16, "chances_created": 14,
           "np_goals": 8, "progressive_carries_per_90": 8, "big_chances_created": 6,
           "dribble_success_pct": 6, "assists": 4, "shots": 4, "duels_won_pct": 2},
    # AM: 8% progressive carries, taken evenly from the rest (tested 2026-12-24: AM
    # year-to-year r .774 -> .778; 12% was no better, +4 goals from npxG was .770)
    "AM": {"xa": 16.6, "chances_created": 14.7, "np_xg": 12.9, "dribbles_completed": 9.2,
           "progressive_carries_per_90": 8, "np_goals": 6.4, "progressive_passes_per_90": 6.4,
           "big_chances_created": 5.5, "passes_completed": 5.5, "assists": 4.6,
           "pass_accuracy_pct": 4.6, "dribble_success_pct": 2.8, "duels_won_pct": 2.8},
}

# Midfield. "Central mid" and "defensive mid" say where a player lines up, not what he does
# (FotMob tags both men of a double pivot CDM), so midfielders share a pool and are scored on
# three jobs, blended by how much of each he does. Tested 2026-12-24 on 518 player-season
# pairs (same league, 900+ min, 2020/21 on): next-season r .71 against .66 for the old
# CM/DM formulas, and 64% keep the same main role the next season (33% by chance).
MIDFIELD = ("CM", "DM")
MID_ROLES = {
    "Deep playmaker": {
        "progressive_passes_per_90": 26, "passes_completed": 16, "pass_accuracy_pct": 14,
        "chances_created": 10, "xa": 8, "interceptions_padj": 8,
        "progressive_carries_per_90": 8, "duels_won_pct": 5, "dribbles_completed": 5},
    "Ball-winner": {
        "tackles_padj": 22, "interceptions_padj": 22, "recoveries_padj": 16,
        "duels_won_pct": 12, "passes_completed": 8, "pass_accuracy_pct": 8,
        "progressive_passes_per_90": 8, "dribbles_completed": 4},
    "Attacking midfielder": {
        "xa": 18, "np_xg": 18, "chances_created": 16, "dribbles_completed": 12,
        "progressive_carries_per_90": 10, "np_goals": 5, "big_chances_created": 5,
        "progressive_passes_per_90": 5, "tackles_padj": 4, "interceptions_padj": 4,
        "assists": 3}}
# What tells the roles apart: how OFTEN he does each kind of thing, never how well.
MID_STYLE = {
    "Deep playmaker": ["passes_completed", "progressive_passes_per_90"],
    "Ball-winner": ["tackles_padj", "interceptions_padj", "recoveries_padj"],
    "Attacking midfielder": ["chances_created", "shots", "dribbles_completed"]}

# Defenders, same idea (2026-12-25). One formula per position marked down anyone who mostly
# defends: about 65% of the full-back score was attacking and passing, 40% of the
# centre-back one was passing, and in 2025/26 + 2026/27 not one of the quarter who do that
# least reached 75. Good defenders who offer little on the ball averaged 54 (FB and CB)
# against 61 / 58 for the reverse; now 61 / 60 against 60 / 56 (2025/26). Next-season r is
# level on 2020/21-2024/25 (FB .655 vs .654, CB .676 vs .684), lower on the one pair with
# Wyscout data (FB .65 vs .72, CB .54 vs .59). The link to market value holds for CBs and
# slips for FBs (.39 -> .32 on 2025/26 ratings, unchanged on 2026/27).
# Clearances and blocks aren't scored: volume mostly says how much a team defends.
FB_ROLES = {
    "Attacking full-back": {
        "chances_created": 18, "xa": 18, "dribbles_completed": 13,
        "progressive_carries_per_90": 10, "progressive_passes_per_90": 9,
        "passes_completed": 6, "big_chances_created": 5, "np_xg": 5, "tackles_padj": 5,
        "interceptions_padj": 4, "duels_won_pct": 4, "assists": 3},
    "Defensive full-back": {
        "duels_won_pct": 24, "tackles_padj": 17, "interceptions_padj": 17,
        "recoveries_padj": 12, "pass_accuracy_pct": 10, "passes_completed": 8,
        "progressive_passes_per_90": 8, "progressive_carries_per_90": 4}}
FB_STYLE = {
    "Attacking full-back": ["chances_created", "dribbles_completed", "progressive_carries_per_90"],
    "Defensive full-back": ["tackles_padj", "interceptions_padj", "clearances_padj_per_90",
                            "blocks_padj_per_90"]}
CB_ROLES = {
    "Ball-playing centre-back": {
        "progressive_passes_per_90": 24, "passes_completed": 15, "pass_accuracy_pct": 13,
        "recoveries_padj": 13, "aerial_duels_won_pct": 12, "interceptions_padj": 8,
        "duels_won_pct": 8, "chances_created": 4, "np_xg": 3},
    "Stopper": {
        "aerial_duels_won_pct": 26, "duels_won_pct": 18, "recoveries_padj": 16,
        "interceptions_padj": 12, "pass_accuracy_pct": 10, "progressive_passes_per_90": 8,
        "tackles_padj": 6, "np_xg": 4}}
CB_STYLE = {
    "Ball-playing centre-back": ["passes_completed", "progressive_passes_per_90"],
    "Stopper": ["clearances_padj_per_90", "blocks_padj_per_90", "aerial_duels_per_90",
                "tackles_padj"]}


class RolePool(NamedTuple):
    roles: dict         # role -> its weights
    style: dict         # role -> the stats that say how much of it he does
    sharpness: float    # how firmly a player is put in one role
    # The volume stats that set the role also sit in that role's score, so a specialist
    # would score well just for being one. This share of what his role mix alone predicts
    # is taken off. Midfield: of 0 / 25 / 50 / 75 / 100%, 75% was the steadiest that also
    # kept the specialist bonus small (r .13) and no role reaching 80+ at more than twice
    # the rate of another. Centre-backs: anything above 0 marked down the ball-players.
    style_adj: float
    allround: tuple     # (biggest role below this share, -> this label)


ROLE_POOLS = {
    "MID": RolePool(MID_ROLES, MID_STYLE, 1.5, 0.75, (0.45, "All-round midfielder")),
    "FB": RolePool(FB_ROLES, FB_STYLE, 0.75, 0.25, (0.60, "All-round full-back")),
    "CB": RolePool(CB_ROLES, CB_STYLE, 0.75, 0.0, (0.60, "All-round centre-back")),
}
POSITIONS = {*WEIGHTS, *MIDFIELD, "FB", "CB"}

# Keepers: goals prevented leads. Goals conceded and clean sheets are out -- they
# mostly measure the ten players in front of him (the old vector's year-to-year r of .37
# was largely that: it tracked team points at .55). Shot-stopping barely repeats from one
# season to the next in any source (r ~.2), so keeper ratings are the least certain here.
GK_METRICS = {
    "goals_prevented_per_90": (False, False), "save_percentage_pct": (False, False),
}
GK_WEIGHTS = {"goals_prevented_per_90": 55, "save_percentage_pct": 45}

PENALTY_XG = 0.79          # Opta/FotMob value of one penalty
PADJ_CLIP = (0.65, 1.6)    # bounds on the possession multiplier (thin team samples)

# --- rating scale (recalibrated 2026-06-18) -----------------------------------
# Map the within-group z-score S -> 0..99 via a soft-knee curve: linear in the
# body (so the 80s fill out), then hyperbolically compressed above the knee so
# 95+ is scarce and 99 is reserved for a singular season. Replaces the old flat
# `50 + 15*S` which clipped a pile of players at 99 and left the 80s near-empty.
CURVE_CENTER, CURVE_SLOPE, CURVE_KNEE, CURVE_COMP = 55.0, 14.0, 78.0, 0.050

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
    """League keepers: `gk_season_stats` (SofaScore, 2015/16 - 2025/26), or
    `player_wyscout` for a season SofaScore doesn't cover (the live one).

    goals_prevented_per_90, one definition per season so keepers in the same pool are
    always compared on the same thing:
      2025/26 on   post-shot xG faced minus goals conceded (Wyscout)
      before that  the team's xG against per match minus his goals conceded per 90.
                   Coarser (xG, not post-shot), but still nets out the defence. It
                   agrees with the real one at r 0.70 in 2025/26.
    """
    df = con.execute("""
        SELECT g.player_id, g.minutes, g.save_percentage_pct, g.saves_per_90,
               t.xg_against / NULLIF(t.matches_played, 0) - g.goals_conceded_per_90
                   AS goals_prevented_per_90
        FROM gk_season_stats g
        LEFT JOIN (SELECT player_id, season, league_key, arg_max(team_id, minutes) AS team_id
                   FROM player_season_stats GROUP BY 1, 2, 3) s
               ON s.player_id = g.player_id AND s.season = g.season AND s.league_key = g.league_key
        LEFT JOIN team_season_stats t
               ON t.team_id = s.team_id AND t.season = g.season AND t.league_key = g.league_key
        WHERE g.season = ? AND g.minutes >= ? AND g.save_percentage_pct IS NOT NULL
    """, [season, min_min]).df() if _has_table(con, "gk_season_stats") else pd.DataFrame()
    if not df.empty:
        df["player_id"] = df["player_id"].astype("int64")
        df = df.sort_values("minutes", ascending=False).drop_duplicates("player_id")
        real = _profile_metric(con, season, "PSxG_GA")
        got = df["player_id"].map(real)
        if got.notna().mean() >= 0.5:            # post-shot data exists for this season
            df["goals_prevented_per_90"] = got
        return df

    from pipeline.profile import _datamb_to_understat  # reuse the datamb->id matcher
    df = con.execute("""
        SELECT player, team_within_selected_timeframe AS team,
               minutes_played AS minutes, save_percentage_pct, saves_per_90,
               prevented_goals_per_90 AS goals_prevented_per_90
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
    """UCL keepers from ucl_player_stats, restricted to GKs via the crosswalk ->
    players.position_group.

    goals_prevented_per_90: FotMob's own number when the season has it (the live one).
    SofaScore seasons don't carry it, but do split shots on target by inside/outside
    the box, so there it's expected goals conceded from that split (at the season's
    own conversion rates) minus the actual."""
    cols = {r[0] for r in con.execute("DESCRIBE ucl_player_stats").fetchall()}
    gp = "u.goals_prevented" if "goals_prevented" in cols else "NULL"
    df = con.execute(f"""
        SELECT x.player_id,
               CAST(u.minutes_played AS DOUBLE) AS minutes,
               CAST(u.saves AS DOUBLE) AS saves,
               CAST(u.saved_shots_from_inside_the_box AS DOUBLE) AS sv_in,
               CAST(u.saved_shots_from_outside_the_box AS DOUBLE) AS sv_out,
               CAST(COALESCE(u.goals_conceded_inside_the_box, 0) AS DOUBLE) AS gc_in,
               CAST(COALESCE(u.goals_conceded_outside_the_box, 0) AS DOUBLE) AS gc_out,
               CAST({gp} AS DOUBLE) AS goals_prevented
        FROM ucl_player_stats u
        JOIN ucl_understat_xwalk x
          ON x.sofascore_player_id = u.sofascore_player_id AND x.season = u.season
        JOIN players p ON p.player_id = x.player_id AND p.position_group = 'GK'
        WHERE u.season = ? AND u.minutes_played >= ? AND u.saves IS NOT NULL
    """, [season, min_min]).df()
    if df.empty:
        return df
    mins = df["minutes"].replace(0, np.nan)
    conceded = df["gc_in"] + df["gc_out"]
    faced = df["saves"] + conceded
    df["save_percentage_pct"] = (df["saves"] / faced.replace(0, np.nan) * 100).fillna(0)
    df["saves_per_90"] = df["saves"] / mins * 90
    if df["goals_prevented"].notna().mean() < 0.5:
        r_in = df["gc_in"].sum() / max(1.0, (df["gc_in"] + df["sv_in"]).sum())
        r_out = df["gc_out"].sum() / max(1.0, (df["gc_out"] + df["sv_out"]).sum())
        expected = (df["gc_in"] + df["sv_in"]) * r_in + (df["gc_out"] + df["sv_out"]) * r_out
        df["goals_prevented"] = expected - conceded
    df["goals_prevented_per_90"] = df["goals_prevented"] / mins * 90
    return df


def _profile_metric(con, season: str, metric: str) -> dict:
    """player_id -> value of one Wyscout metric, for the live season or the frozen
    2025/26 one. Empty for seasons Wyscout was never loaded for."""
    out = {}
    for t in ("player_profile_metrics_2526_snapshot", "player_profile_metrics"):
        if _has_table(con, t):
            out.update(con.execute(
                f"SELECT player_id, value FROM {t} WHERE season = ? AND metric = ? "
                "AND player_id IS NOT NULL AND value IS NOT NULL", [season, metric]).fetchall())
    return out


def _tendency(con, season: str, name: str) -> dict:
    """Same, for the per-90 action table, which covers every position."""
    out = {}
    for t in ("player_tendencies_2526_snapshot", "player_tendencies"):
        if _has_table(con, t):
            out.update(con.execute(
                f"SELECT player_id, value FROM {t} WHERE season = ? AND tendency = ?",
                [season, name]).fetchall())
    return out


def _outfield_extras(con, season: str) -> pd.DataFrame:
    """Per (player_id, scope): penalties removed, possession-adjusted defending, xA and
    the Wyscout progression/aerial stats -- everything the canonical view doesn't carry."""
    # Possession per team, from completed passes per player-minute against the average of
    # its competition (no source gives possession for every season). Per minute, not a team
    # sum, so clubs whose squad is only partly covered aren't read as having no ball.
    # Checked against Wyscout's own possession adjustment for 2026/27: r 0.75 by team.
    d = con.execute("""
        WITH s AS (
            SELECT v.player_id, v.team, v.competition, v.minutes, v.tackles, v.interceptions,
                   v.passes_completed, e.recoveries, v.aerial_duels_won_pct
            FROM v_stats_combined v
            LEFT JOIN player_enrichment e
                   ON e.player_id = v.player_id AND e.season = v.season
                  AND e.league_key = v.competition AND e.source = 'fotmob'
            WHERE v.season = ?),
        t AS (SELECT competition, team, sum(passes_completed) * 1.0 / NULLIF(sum(minutes), 0) AS r
              FROM s WHERE passes_completed IS NOT NULL AND minutes > 0 GROUP BY 1, 2),
        p AS (SELECT competition, team, r / NULLIF(r + avg(r) OVER (PARTITION BY competition), 0) AS poss
              FROM t)
        SELECT s.*, p.poss FROM s LEFT JOIN p USING (competition, team)
        WHERE s.player_id IS NOT NULL""", [season]).df()
    d["scope"] = np.where(d["competition"] == "UCL", "ucl", "league")
    d["k"] = k = (0.5 / (1 - pd.to_numeric(d["poss"], errors="coerce"))).clip(*PADJ_CLIP).fillna(1.0)
    for m in ("tackles", "interceptions", "recoveries"):
        d[f"{m}_padj"] = pd.to_numeric(d[m], errors="coerce") * k
    out = d.groupby(["player_id", "scope"], as_index=False)[
        ["tackles_padj", "interceptions_padj", "recoveries_padj"]].sum(min_count=1)
    aer = d[d["scope"] == "ucl"].groupby("player_id")["aerial_duels_won_pct"].max()

    # league: xA and non-penalty numbers. Understat has them outright; the live season's
    # rows (FotMob) don't, so take the penalties off using Wyscout's penalty counts.
    lg = con.execute("""
        SELECT player_id, sum(goals) AS goals, sum(xg) AS xg, sum(xa) AS xa,
               sum(np_goals) AS np_goals, sum(np_xg) AS np_xg
        FROM player_season_stats WHERE season = ? GROUP BY 1""", [season]).df().set_index("player_id")
    pens = {}
    if _has_table(con, "player_profile_metrics"):
        pens = {r[0]: (r[1] or 0, r[2] or 0) for r in con.execute("""
            SELECT m.player_id, max(w.penalties_attempted), max(w.penalties_scored)
            FROM player_wyscout w
            JOIN (SELECT DISTINCT player_id, player, team, season FROM player_profile_metrics) m
              ON m.player = w.player AND m.team = w.team_within_selected_timeframe
             AND m.season = w.season
            WHERE w.season = ? AND m.player_id IS NOT NULL GROUP BY 1""", [season]).fetchall()}
    tried = pd.Series({k_: v[0] for k_, v in pens.items()}, dtype=float).reindex(lg.index).fillna(0)
    scored = pd.Series({k_: v[1] for k_, v in pens.items()}, dtype=float).reindex(lg.index).fillna(0)
    lg["np_goals"] = lg["np_goals"].fillna((lg["goals"] - scored).clip(lower=0))
    lg["np_xg"] = lg["np_xg"].fillna((lg["xg"] - PENALTY_XG * tried).clip(lower=0))

    # UCL: penalties are in the feed; xA only in the live season's
    cols = {r[0] for r in con.execute("DESCRIBE ucl_player_stats").fetchall()}
    xa = "sum(u.expected_assists)" if "expected_assists" in cols else "NULL"
    uc = con.execute(f"""
        SELECT x.player_id, {xa} AS xa,
               greatest(sum(u.goals) - sum(COALESCE(u.penalty_goals, 0)), 0) AS np_goals,
               greatest(sum(u.expected_goals)
                        - {PENALTY_XG} * sum(COALESCE(u.penalties_taken, u.penalty_goals, 0)), 0) AS np_xg
        FROM ucl_player_stats u
        JOIN ucl_understat_xwalk x
          ON x.sofascore_player_id = u.sofascore_player_id AND x.season = u.season
        WHERE u.season = ? GROUP BY 1""", [season]).df().set_index("player_id")

    is_lg = out["scope"] == "league"
    for m in ("xa", "np_goals", "np_xg"):
        out[m] = np.where(is_lg, out["player_id"].map(lg[m]),
                          pd.to_numeric(out["player_id"].map(uc[m]), errors="coerce"))
    # Wyscout is domestic only: never mix a league rate into the UCL rating
    for col, src in (("progressive_passes_per_90", _tendency(con, season, "Line-breaking passes")),
                     ("progressive_carries_per_90", _tendency(con, season, "Ball carrying"))):
        out[col] = pd.to_numeric(out["player_id"].map(src).where(is_lg), errors="coerce")
    # his team's possession factor, for the Wyscout counts (already per 90)
    d["w"] = pd.to_numeric(d["minutes"], errors="coerce").fillna(0)
    d["kw"] = d["k"] * d["w"]
    tot = d[d["scope"] == "league"].groupby("player_id")[["kw", "w"]].sum()
    factor = out["player_id"].map(tot["kw"] / tot["w"].replace(0, np.nan)).fillna(1.0)
    for col, src, f in (("clearances_padj_per_90", "Clearances", factor),
                        ("blocks_padj_per_90", "Blocks", factor),
                        ("aerial_duels_per_90", "Aerial duels", 1.0)):
        out[col] = f * pd.to_numeric(
            out["player_id"].map(_tendency(con, season, src)).where(is_lg), errors="coerce")
    out["aerial_duels_won_pct"] = pd.to_numeric(
        out["player_id"].map(_profile_metric(con, season, "aerial_pct")).where(
            is_lg, out["player_id"].map(aer)), errors="coerce")
    return out


def _rate_group(g: pd.DataFrame, group_label: str, weights: dict,
                metrics: dict, K: int,
                season_factor: float = 1.0, league_infl=None) -> tuple:
    """Returns (ratings, explain): `explain` is the per-player, per-metric breakdown
    of the SAME computation (weight, value, signed z, weighted contribution, rank
    within the group) -- what the profile's "How this rating works" panel shows,
    so the explanation can't drift from the number."""
    # a stat nobody in the pool has data for (e.g. Wyscout before 2025/26) takes no part:
    # its weight goes to the others, and the breakdown doesn't list it
    w = {m: v for m, v in weights.items() if m in g and pd.to_numeric(g[m], errors="coerce").notna().any()}
    total = sum(w.values())
    C = pd.Series(0.0, index=g.index)
    mins = pd.to_numeric(g["minutes"], errors="coerce").fillna(0)
    ex = []
    for m, (per90, inv) in metrics.items():
        if m not in w:
            continue
        x = pd.to_numeric(g[m], errors="coerce")     # totals for counts, % for rates
        shown = x / mins.replace(0, np.nan) * 90 if per90 else x
        z = _zscore(shown)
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
    out = _finish(g, group_label, C, mins, K, season_factor, league_infl)
    explain = pd.concat(ex, ignore_index=True) if ex else pd.DataFrame()
    if not explain.empty:
        explain["position_group"] = group_label
    return out, explain


def _finish(g: pd.DataFrame, group_label, C: pd.Series, mins: pd.Series, K: int,
            season_factor: float, league_infl) -> pd.DataFrame:
    """Weighted score -> rating: shrink by minutes, standardise, adjust for the league,
    put on the 0-99 curve, rank. `group_label` is one label, or one per row."""
    shrink = mins / (mins + K)
    C_adj = shrink * C
    mu, sigma = C_adj.mean(), C_adj.std(ddof=0)
    S = ((C_adj - mu) / sigma if sigma else C_adj * 0) * season_factor
    # league-strength adjustment, points -> score units (linear part of the curve)
    adj_pts = (-pd.to_numeric(league_infl, errors="coerce").fillna(0.0) * season_factor
               if league_infl is not None else pd.Series(0.0, index=g.index))
    S_unadj = S
    S = S + adj_pts / CURVE_SLOPE
    rating = pd.Series(_curve(S.values), index=g.index)
    out = pd.DataFrame({
        "player_id": g["player_id"].values, "player": g["player_name"].values,
        "position_group": getattr(group_label, "values", group_label), "minutes": mins.astype(int).values,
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
    return out.drop(columns="composite_adj")


def _rate_by_role(g: pd.DataFrame, pool: RolePool, K: int, season_factor: float = 1.0,
                  league_infl=None) -> tuple:
    """Like _rate_group, but score every player on each of the pool's roles, then blend the
    scores by how much of each job he does.

    A season without passing or defending numbers (before 2020/21, and early UCL ones)
    can't tell the jobs apart: there every role counts equally and `role` stays empty."""
    mins = pd.to_numeric(g["minutes"], errors="coerce").fillna(0)
    X, shown, Z = {}, {}, {}
    for m, (per90, _) in METRICS.items():
        x = pd.to_numeric(g[m], errors="coerce") if m in g else pd.Series(dtype=float)
        if x.notna().any():
            X[m] = x
            shown[m] = x / mins.replace(0, np.nan) * 90 if per90 else x
            Z[m] = _zscore(shown[m])
    roles = list(pool.roles)
    known = all(any(m in Z for m in ms) for ms in pool.style.values())
    if known:
        idx = pd.DataFrame({r: _zscore(sum(Z[m] for m in ms if m in Z))
                            for r, ms in pool.style.items()})
        W = np.exp(pool.sharpness * idx.sub(idx.mean(axis=1), axis=0))
    else:
        W = pd.DataFrame(1.0, index=g.index, columns=roles)
    W = W.div(W.sum(axis=1), axis=0)

    C = pd.Series(0.0, index=g.index)
    weight = {m: pd.Series(0.0, index=g.index) for m in Z}
    contrib = {m: pd.Series(0.0, index=g.index) for m in Z}
    for r in roles:
        w = {m: v for m, v in pool.roles[r].items() if m in Z}
        if not w:
            continue
        tot = sum(w.values())
        c = sum(v / tot * Z[m] for m, v in w.items())
        # centred and scaled among those who do the job, by how much they do it, so no
        # job is easier to score well in than another
        mu = np.average(c, weights=W[r])
        sd = np.sqrt(np.average((c - mu) ** 2, weights=W[r])) or 1.0
        C = C + W[r] * (c - mu) / sd
        for m, v in w.items():
            weight[m] = weight[m] + W[r] * v / tot
            contrib[m] = contrib[m] + W[r] * v / tot * Z[m] / sd
    has = X["passes_completed"].notna() if "passes_completed" in X else pd.Series(False, index=g.index)
    if known and has.sum() > 10:
        A = np.column_stack([np.ones(len(W)), *(W[r] for r in roles[:-1]), W.max(axis=1)])
        b = np.linalg.lstsq(A[has.values], C[has].values, rcond=None)[0]
        C = C - pool.style_adj * pd.Series(A @ b, index=g.index).where(has, 0.0)

    out = _finish(g, g["position_group"], C, mins, K, season_factor, league_infl)
    if known:
        share, label = pool.allround
        role = W.idxmax(axis=1).where(W.max(axis=1) >= share, label)
        role = role.where(has, None)
        out["role"] = out["player_id"].map(dict(zip(g["player_id"], role)))
        mix = [", ".join(f"{v:.0%} {r.lower()}" for r, v in row.sort_values(ascending=False).items())
               if h else None for (_, row), h in zip(W.iterrows(), has)]
        out["role_mix"] = out["player_id"].map(dict(zip(g["player_id"], mix)))
    ex = [pd.DataFrame({
        "player_id": g["player_id"].values, "metric": m, "per90": METRICS[m][0],
        "lower_better": METRICS[m][1], "weight": weight[m].round(4).values,
        "value": shown[m].round(3).values, "z": Z[m].where(X[m].notna()).round(3).values,
        "contrib": contrib[m].round(4).values,
        "pct": (Z[m].where(X[m].notna()).rank(pct=True) * 100).round(1).values,
        "position_group": g["position_group"].values}) for m in Z]
    ex = pd.concat(ex, ignore_index=True)
    return out, ex[ex["weight"] >= 0.005]        # skip stats that barely count for him


def _fine_src(con, season: str) -> str:
    """Fine position per player: the current analysis season's (player_profile_metrics),
    then the previous season's frozen snapshot for anyone not in the current 600-min pool.
    The snapshot's own season reads it first, so refreshing this season's positions
    doesn't rewrite the role a player was rated in last season."""
    cur, snap = "player_profile_metrics", "player_profile_metrics_2526_snapshot"
    q = "SELECT DISTINCT player_id, position_group AS fine FROM {}"
    if not _has_table(con, snap):
        return q.format(cur)
    first, second = (snap, cur) if season == FOCUS_SEASON else (cur, snap)
    return (f"{q.format(first)} UNION ALL {q.format(second)} WHERE player_id NOT IN "
            f"(SELECT player_id FROM {first} WHERE player_id IS NOT NULL)")


def _rate_one_season(con, season: str) -> pd.DataFrame:
    """Build the League + UCL common-metric ratings for ONE season. Position:
    the CURRENT season uses player_profile_metrics (official FotMob fine, aligned
    with the rest of the current-season analysis); PAST seasons use the stat-derived
    per-season fine position from `player_position_history` so a player is rated in
    the role he actually played that year (e.g. Mbappé as a Winger in 21/22, not the
    Striker he is now) -- fixing the old carry-back mismatch. Where a past season has
    no fine split (pre-2020/21), it falls back to the carried-back current fine, then
    a coarse->fine guess."""
    df = con.execute(AGG.replace("{FINE_SRC}", _fine_src(con, season)).replace("{INFL_CASE}", _INFL_CASE),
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
    # Players outside the datamb pool (live season and the frozen one) take FotMob's official
    # position BEFORE the coarse Understat guess, which calls every defender a CB and every
    # midfielder a CM: Ndary Adopo (FotMob: central mid) was rated as a CB and his passing
    # volume topped that cohort (89), and ~50 full-backs sat in the 2025/26 CB pool.
    # The season's own Understat-derived history only fills in for players FotMob lacks: it
    # calls Adopo, Adingra and Tella full-backs. CMID = no DM/CM label -> CM.
    if season >= FOCUS_SEASON:
        fm = {p: "CM" if g == "CMID" else g for p, g in con.execute(
            "SELECT player_id, fotmob_group FROM player_position "
            "WHERE fotmob_group IS NOT NULL").fetchall()}
        hist = dict(con.execute("SELECT player_id, fine_position FROM player_position_history "
                                "WHERE season = ? AND fine_position IS NOT NULL", [season]).fetchall())
        df["datamb_fine"] = [f if f in POSITIONS else fm.get(int(p)) or hist.get(int(p)) or f
                             for p, f in zip(df["player_id"], df["datamb_fine"])]
    # prefer the fine position; fall back to a coarse->fine guess if missing
    df["position_group"] = [fine if fine in POSITIONS else COARSE_FALLBACK.get(ug)
                            for fine, ug in zip(df["datamb_fine"], df["understat_group"])]
    df = df.merge(_outfield_extras(con, season), on=["player_id", "scope"], how="left")

    frames, explains = [], []
    for scope, (K, min_min) in SCOPES.items():
        s = df[(df["scope"] == scope) & (pd.to_numeric(df["minutes"]) >= min_min)
               & df["position_group"].isin(POSITIONS)]
        sf = _season_factor(scope, s["minutes"], K)       # outfield pool; GKs share it
        for grp, g in s.groupby(s["position_group"].replace(dict.fromkeys(MIDFIELD, "MID"))):
            infl = g["league_infl"] if scope == "league" else None
            r, e = (_rate_by_role(g, ROLE_POOLS[grp], K, sf, infl) if grp in ROLE_POOLS else
                    _rate_group(g, grp, WEIGHTS[grp], METRICS, K, sf, infl))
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
            r, e = _rate_group(gk, "GK", GK_WEIGHTS, GK_METRICS, K, sf)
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
    out = out.reindex(columns=[*out.columns.union(["role", "role_mix"], sort=False)])
    con.execute("BEGIN TRANSACTION")
    con.execute("DROP TABLE IF EXISTS player_ratings_combined")
    con.execute("""CREATE TABLE player_ratings_combined AS SELECT
        player_id, season, scope, position_group, minutes, rating,
        rank_in_group, percentile, classification,
        shrink, group_size, season_factor, rating_unadj, league_adj,
        CAST(role AS VARCHAR) AS role, CAST(role_mix AS VARCHAR) AS role_mix FROM out""")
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

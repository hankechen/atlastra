"""
World Cup stats-based ratings.

Unlike the first cut (a flat linear map of SofaScore's average match rating), this
grades each player on their ACTUAL tournament output -- goals, xG, assists, chances
created, dribbles, tackles, interceptions, passing volume + accuracy, duel win rate
(and, for keepers, save% / goals conceded / clean sheets / saves) -- the same
metric family and machinery as pipeline.rate_combined (the League/UCL common-metric
engine), so a World Cup number reads on the same 0-99 Atlastra scale.

Positions are the COARSE SofaScore lines (G / D / M / F): most World Cup squads are
players outside the top-5 leagues, so we have no fine ST/W/AM/CM/DM/FB/CB split for
them -- everyone is graded against tournament peers in their own line.

A World Cup is a tiny sample (3-7 games), so minutes shrinkage is strong (K below)
and the minutes floor is low: a player is pulled hard toward the pool mean until he
has real tournament minutes, so nobody rates elite off one match.

Pure function `compute(players)`: takes the scraped per-player stat dicts and returns
{(season, player_id): {"rating", "classification", "rank", "n"}}. Runs on the
scraping machine (needs numpy/pandas); the server only stores/reads the result.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from pipeline.rate import _zscore, _classify

# metric -> (per_90?, invert?). Everything is per 90 or a %; minutes are handled once, by
# the shrinkage below. No award floors, hand-set ratings or per-position gain.
METRICS = {
    "np_xg": (True, False), "np_goals": (True, False), "assists": (True, False),
    "shots": (True, False), "chances_created": (True, False),
    "big_chances_created": (True, False), "dribbles_completed": (True, False),
    "tackles_padj": (True, False), "interceptions_padj": (True, False),
    "passes_completed": (True, False), "pass_accuracy_pct": (False, False),
    "duels_won_pct": (False, False),
}

# COARSE position weights, in %. F = all forwards (ST + wingers), M = all midfielders,
# D = all defenders (FB + CB). Same principles as rate_combined.WEIGHTS: chance quality
# over finishing, chance creation over assists, defending adjusted for possession.
WEIGHTS = {
    "F": {"np_xg": 24, "np_goals": 16, "chances_created": 14, "dribbles_completed": 12,
          "big_chances_created": 10, "assists": 6, "shots": 5, "duels_won_pct": 5,
          "pass_accuracy_pct": 4, "interceptions_padj": 4},
    "M": {"chances_created": 16, "passes_completed": 12, "pass_accuracy_pct": 10,
          "interceptions_padj": 10, "dribbles_completed": 10, "np_xg": 10,
          "big_chances_created": 8, "tackles_padj": 8, "assists": 6, "duels_won_pct": 6,
          "np_goals": 4},
    "D": {"passes_completed": 18, "duels_won_pct": 16, "pass_accuracy_pct": 14,
          "interceptions_padj": 12, "tackles_padj": 10, "chances_created": 10,
          "dribbles_completed": 8, "big_chances_created": 4, "np_xg": 4, "assists": 4},
}

# Keepers: goals PREVENTED (post-shot xG minus goals conceded) and save %. Editions
# before 2022 have no goals prevented, so there it is save % alone. Penalty-shootout
# saves aren't in any open-play stat, so they don't count.
GK_METRICS = {"goals_prevented": (True, False), "save_percentage_pct": (False, False)}
GK_WEIGHTS = {"goals_prevented": 60, "save_percentage_pct": 40}

PENALTY_XG = 0.79

# Tournament-scale shrinkage, the only place minutes count. A WC max is ~690 min: a
# 450-min player keeps ~0.53 of his signal, a one-game player ~0.18. (Was 200 while season
# totals also rewarded minutes; per-90 alone needs the stronger pull or cameos top the list.)
K_SHRINK = 400
MIN_MINUTES = 90            # need ~one full match before a rating is emitted

# soft-knee 0-99 curve, same shape as rate_combined
CURVE_CENTER, CURVE_SLOPE, CURVE_KNEE, CURVE_COMP = 55.0, 14.0, 78.0, 0.050


def _curve(S):
    base = CURVE_CENTER + CURVE_SLOPE * S
    out = np.where(base > CURVE_KNEE,
                   CURVE_KNEE + (base - CURVE_KNEE) / (1 + CURVE_COMP * (base - CURVE_KNEE)),
                   base)
    return np.clip(np.round(out), 1, 99)


def _rate_group(g: pd.DataFrame, weights: dict, metrics: dict) -> pd.DataFrame:
    total = sum(weights.values())
    C = pd.Series(0.0, index=g.index)
    mins = pd.to_numeric(g["minutes"], errors="coerce").fillna(0)
    for m, (per90, inv) in metrics.items():
        if m not in weights:
            continue
        x = pd.to_numeric(g.get(m), errors="coerce")
        if per90:
            z = _zscore(x / mins.replace(0, np.nan) * 90)
        else:
            z = _zscore(x)
        C = C + (weights[m] / total) * (-z if inv else z)
    C_adj = mins / (mins + K_SHRINK) * C
    mu, sigma = C_adj.mean(), C_adj.std(ddof=0)
    S = ((C_adj - mu) / sigma if sigma else C_adj * 0)
    out = g[["season", "player_id"]].copy()
    out["rating"] = pd.Series(_curve(np.asarray(S)), index=g.index).astype(int)
    out["_c"] = C_adj.values
    out = out.sort_values("rating", ascending=False).reset_index(drop=True)
    out["rank"] = np.arange(1, len(out) + 1)
    out["n"] = len(out)
    out["classification"] = [_classify(r, k) for r, k in zip(out["rating"], out["rank"])]
    return out.drop(columns="_c")


def _derive(df: pd.DataFrame) -> pd.DataFrame:
    """Non-penalty goals/xG (where the feed has penalties) and possession-adjusted
    tackles/interceptions. Possession = the team's completed passes per player-minute
    against that edition's average, as in rate_combined."""
    df = df.copy()
    num = lambda c: pd.to_numeric(df[c], errors="coerce") if c in df else pd.Series(np.nan, index=df.index)
    pens = num("penalty_goals").fillna(0)
    df["np_goals"] = (num("goals") - pens).clip(lower=0)
    df["np_xg"] = (num("xg") - PENALTY_XG * pens).clip(lower=0)
    key = [df["season"], df["team"]]
    rate = num("passes_completed").groupby(key).transform("sum") / df["minutes"].groupby(key).transform("sum")
    avg = rate.groupby(df["season"]).transform("mean")
    k = (0.5 / (1 - rate / (rate + avg))).clip(0.65, 1.6).fillna(1.0)
    for m in ("tackles", "interceptions"):
        df[f"{m}_padj"] = num(m) * k
    return df


def compute(players: list[dict]) -> dict:
    """players: scraped per-player stat dicts (canonical metric names, plus season /
    position / player_id / minutes). Returns {(season, player_id): {...rating...}}."""
    if not players:
        return {}
    df = pd.DataFrame(players)
    df["minutes"] = pd.to_numeric(df["minutes"], errors="coerce").fillna(0)
    df = _derive(df)
    df = df[df["minutes"] >= MIN_MINUTES]
    if df.empty:
        return {}
    frames = []
    for (season, pos), g in df.groupby(["season", "position"]):
        if pos == "G":
            gg = g.copy()
            saves = pd.to_numeric(gg.get("saves"), errors="coerce").fillna(0)
            conc = pd.to_numeric(gg.get("goals_conceded"), errors="coerce").fillna(0)
            faced = (saves + conc).replace(0, np.nan)
            gg["save_percentage_pct"] = (saves / faced * 100).fillna(0)
            if len(gg) >= 2:
                frames.append(_rate_group(gg, GK_WEIGHTS, GK_METRICS))
        elif pos in WEIGHTS and len(g) >= 2:
            frames.append(_rate_group(g, WEIGHTS[pos], METRICS))
    if not frames:
        return {}
    out = pd.concat(frames, ignore_index=True)
    return {(r.season, int(r.player_id)): {"rating": int(r.rating),
            "classification": r.classification, "rank": int(r.rank), "n": int(r.n)}
            for r in out.itertuples()}

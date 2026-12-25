"""
The rating formula: weights are well formed, nothing is hand-set, and the site shows one
number. The DB checks skip when the warehouse predates the current formula.
"""
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from analytics.queries import RATING_METRIC_LABEL, SoccerDB  # noqa: E402
from pipeline import rate, rate_combined, rate_wc  # noqa: E402


@pytest.mark.parametrize("mod", [rate_combined, rate_wc])
def test_weights_are_well_formed(mod):
    for grp, w in mod.WEIGHTS.items():
        assert sum(w.values()) == 100, grp
        assert set(w) <= set(mod.METRICS), grp
        assert not {"goals", "xg", "tackles", "interceptions"} & set(w), \
            f"{grp}: use the non-penalty / possession-adjusted versions"
    assert sum(mod.GK_WEIGHTS.values()) == 100
    assert max(mod.GK_WEIGHTS, key=mod.GK_WEIGHTS.get).startswith("goals_prevented")


def test_nothing_is_hand_set():
    for mod in (rate, rate_combined, rate_wc, SoccerDB):
        bad = [n for n in dir(mod) if any(k in n.upper() for k in
               ("RATING_OVERRIDE", "MANUAL_OVERRIDE", "AWARD", "BASE_GAIN", "MV_CALIB"))]
        assert not bad, bad


def test_every_rated_stat_has_a_label():
    used = {m for d in (rate_combined.WEIGHTS, *(p.roles for p in rate_combined.ROLE_POOLS.values()))
            for w in d.values() for m in w}
    used |= set(rate_combined.GK_WEIGHTS)
    assert used <= set(RATING_METRIC_LABEL)


def _pool(**cols):
    n = len(next(iter(cols.values())))
    return pd.DataFrame({"player_id": range(n), "player_name": [str(i) for i in range(n)], **cols})


def test_playing_time_counts_once():
    """Same per-90 output on more minutes: closer to its raw score, nothing extra."""
    g = _pool(minutes=[900, 1800, 1800, 1800], np_xg=[10, 20, 5, 5])
    out, ex = rate_combined._rate_group(g, "ST", {"np_xg": 100}, rate_combined.METRICS, 600)
    z = ex.set_index("player_id").z
    assert z[0] == z[1]
    r = out.set_index("player_id").rating
    assert r[1] > r[0] > r[2]


def test_roles_are_well_formed():
    rc = rate_combined
    assert not {"CM", "DM", "FB", "CB"} & set(rc.WEIGHTS)
    for pool in rc.ROLE_POOLS.values():
        assert set(pool.roles) == set(pool.style)
        for role, w in pool.roles.items():
            assert sum(w.values()) == 100, role
            assert set(w) | set(pool.style[role]) <= set(rc.METRICS), role
            assert not {"clearances_padj_per_90", "blocks_padj_per_90", "aerial_duels_per_90"} & set(w)


def _midfield(n=60, **override):
    rng = __import__("numpy").random.default_rng(0)
    g = _pool(minutes=[1800] * n, position_group=["CM", "DM"] * (n // 2))
    for m, (per90, _) in rate_combined.METRICS.items():
        g[m] = rng.normal(40, 8, n).clip(1)
    for m, v in override.items():
        g.loc[0, m] = v
    return g


def test_midfielders_share_one_pool_and_get_a_role():
    g = _midfield(tackles_padj=90, interceptions_padj=90, recoveries_padj=90)
    out, ex = rate_combined._rate_by_role(g, rate_combined.ROLE_POOLS["MID"], 600)
    assert sorted(out.rank_in_group) == list(range(1, 61)) and set(out.group_size) == {60}
    assert set(out.position_group) == {"CM", "DM"}
    me = out.set_index("player_id").loc[0]
    assert me.role == "Ball-winner" and me.role_mix.startswith("9")
    w = ex[ex.player_id == 0].set_index("metric").weight
    assert abs(w.sum() - 1) < .02 and w["tackles_padj"] > w.get("np_xg", 0)


@pytest.mark.parametrize("grp,good,job", [
    ("FB", ["tackles_padj", "interceptions_padj", "duels_won_pct", "recoveries_padj"], "Defensive full-back"),
    ("CB", ["aerial_duels_won_pct", "duels_won_pct", "tackles_padj", "recoveries_padj"], "Stopper")])
def test_a_defender_who_just_defends_can_rate_highly(grp, good, job):
    """Top of the pool at defending, well below average at everything else."""
    pool = rate_combined.ROLE_POOLS[grp]
    low = {"chances_created", "xa", "dribbles_completed", "progressive_carries_per_90",
           "progressive_passes_per_90", "passes_completed"}
    vol = {"clearances_padj_per_90", "blocks_padj_per_90", "aerial_duels_per_90"}
    g = _midfield(**{m: 58 for m in {*good, *vol}}, **{m: 32 for m in low}).assign(position_group=grp)
    out, _ = rate_combined._rate_by_role(g, pool, 600)
    me = out.set_index("player_id").loc[0]
    assert me.role == job and me.percentile >= 85


def test_midfield_without_passing_data_has_no_roles():
    g = _midfield().drop(columns=["passes_completed", "progressive_passes_per_90"])
    out, _ = rate_combined._rate_by_role(g, rate_combined.ROLE_POOLS["MID"], 600)
    assert "role" not in out and out.rating.between(1, 99).all()


def test_a_stat_nobody_has_is_left_out():
    g = _pool(minutes=[900, 1800, 1800], np_xg=[1, 9, 5], shots=[None, None, None])
    _, ex = rate_combined._rate_group(g, "ST", {"np_xg": 50, "shots": 50}, rate_combined.METRICS, 600)
    assert set(ex.metric) == {"np_xg"} and (ex.weight == 1).all()


@pytest.fixture(scope="module")
def d():
    with SoccerDB(read_only=True) as conn:
        cols = [r[0] for r in conn.con.execute("DESCRIBE player_ratings_combined").fetchall()]
        if "raw_rating" in cols:
            pytest.skip("warehouse still holds ratings from the previous formula")
        yield conn


def test_headline_is_the_league_rating(d):
    for name in ("Pedri", "Virgil van Dijk", "Erling Haaland"):
        p = d.web_player(name)
        lg = p["ratings"].get("league")
        if not lg:
            continue
        assert (p["rating"], p["rank_in_group"], p["percentile"], p["classification"]) == \
               (lg["rating"], lg["rank"], lg["percentile"], lg["classification"])
        assert d.web_rating_explain(name, p["season"])["rating"] == lg["rating"]
    n = d.con.execute("""SELECT count(*) FROM v_player_profile f JOIN player_ratings_combined c
        ON c.player_id = f.player_id AND c.season = f.season AND c.scope = 'league'
        WHERE f.rating IS DISTINCT FROM c.rating""").fetchone()[0]
    assert n == 0


def test_midfield_ranks_cover_cm_and_dm_together(d):
    rows = d.con.execute("""SELECT season, scope, count(*), max(rank_in_group), min(group_size),
        max(group_size) FROM player_ratings_combined WHERE position_group IN ('CM', 'DM')
        GROUP BY 1, 2""").fetchall()
    assert rows and all(n == top == lo == hi for _, _, n, top, lo, hi in rows)
    p = d.web_player("Rodri")
    assert p["ratings"]["league"]["rank_label"].endswith("midfielders") and p["ratings"]["league"]["role"]


def test_every_position_reaches_the_top(d):
    """With no per-position gain, a completed season's best defender should land in the
    same range as its best attacker."""
    top = dict(d.con.execute("""SELECT position_group, max(rating) FROM player_ratings_combined
        WHERE season = '2526' AND scope = 'league' GROUP BY 1""").fetchall())
    assert min(top.values()) >= 82 and max(top.values()) - min(top.values()) <= 10, top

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
        if mod is rate_combined and grp == "CM":
            continue                    # CM deliberately keeps the previous formula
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
    used = {m for w in rate_combined.WEIGHTS.values() for m in w} | set(rate_combined.GK_WEIGHTS)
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


def test_only_cm_counts_season_totals():
    assert rate_combined.VOLUME_GROUPS == {"CM"}
    g = _pool(minutes=[900, 1800, 1800, 1800], assists=[10, 20, 5, 5])
    _, ex = rate_combined._rate_group(g, "CM", {"assists": 100}, rate_combined.METRICS, 600)
    z = ex.set_index("player_id").z
    assert z[1] > z[0] > z[2]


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


def test_every_position_reaches_the_top(d):
    """With no per-position gain, a completed season's best defender should land in the
    same range as its best attacker."""
    top = dict(d.con.execute("""SELECT position_group, max(rating) FROM player_ratings_combined
        WHERE season = '2526' AND scope = 'league' GROUP BY 1""").fetchall())
    assert min(top.values()) >= 82 and max(top.values()) - min(top.values()) <= 10, top

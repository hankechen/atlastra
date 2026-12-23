"""FotMob -> player_id matching must not hand one player's season to another."""
import duckdb
import pytest

from config import FOCUS_SEASON
from pipeline.load_enrich import id_conflict, known_fotmob_ids, same_person_name
from pipeline.load_player_season_fotmob import _match_league

LG = "ESP-La Liga"


@pytest.mark.parametrize("ours,theirs,same", [
    ("florentino luis", "florentino", True),
    ("naif aguerd", "nayef aguerd", True),
    ("eren sami dinkci", "eren dinkci", True),
    ("adria alti", "adria altimira", True),
    ("ramon martinez", "toni martinez", False),
    ("andres castrin", "andres martin", False),
    ("adrian rodriguez", "rafa rodriguez", False),
    ("lucas rosier", "lucas maronnier", False),
    ("nicolas", "nicolas galazzi", False),
])
def test_same_person_name(ours, theirs, same):
    assert same_person_name(ours, theirs) is same


@pytest.fixture
def con():
    c = duckdb.connect()
    c.execute("CREATE TABLE players(player_id INT, player_name VARCHAR)")
    c.execute("CREATE TABLE player_season_stats(player_id INT, team_id INT, league_key VARCHAR, season VARCHAR)")
    c.execute("CREATE TABLE player_enrichment(player_id INT, season VARCHAR, fotmob_player_id INT, "
              "match_confidence DOUBLE, minutes_played INT)")
    c.executemany("INSERT INTO players VALUES (?,?)",
                  [(1, "Alfonso"), (2, "Ramón Martínez"), (3, "Matthew Cash"), (4, "Weak Link")])
    c.executemany("INSERT INTO player_season_stats VALUES (?,?,?,?)",
                  [(i, 10 + i, LG, FOCUS_SEASON) for i in (1, 2, 3, 4)])
    c.executemany("INSERT INTO player_enrichment VALUES (?,?,?,?,?)",
                  [(1, FOCUS_SEASON, 629594, 100, 1690), (4, FOCUS_SEASON, 999, 81, 500),
                   (1, "9899", 616538, 100, 5000)])   # current season's own row must not count
    return c


def _match(con, rows):
    fm = [(fid, {"player_name": n, "fotmob_team_id": t}) for fid, n, t in rows]
    out = _match_league(con, LG, fm, {}, known_fotmob_ids(con, "2627"), {500 + i: 10 + i for i in range(9)})
    return {r["player_name"]: pid for pid, r in out}


def test_known_ids_trusted_only(con):
    assert known_fotmob_ids(con, "2627") == {629594: 1}
    assert id_conflict(616538, 1, {1: 629594}) and not id_conflict(5, 2, {1: 629594})


def test_namesake_cannot_claim_established_player(con):
    assert _match(con, [(616538, "Alfonso Herrero", 505)]) == {}
    assert _match(con, [(616538, "Alfonso", 505)]) == {}
    # both present, wrong one listed first
    assert _match(con, [(616538, "Alfonso", 505), (629594, "Alfonso Pedraza", 506)]) == {"Alfonso Pedraza": 1}


def test_weak_match_needs_club_or_same_name(con):
    assert _match(con, [(7, "Toni Martínez", 508)]) == {}
    assert _match(con, [(8, "Matty Cash", 503)]) == {"Matty Cash": 3}

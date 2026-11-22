"""
Manager Career Mode -- play through a real season, matchday by matchday,
controlling one club's lineup/tactics while every other club's result that
matchday is auto-simulated. No new prediction model: the user's own match
reuses the exact same Tactics Lab match engine already live (see
webapp/server.py's _play_tactics_match, shared with POST /api/tactics/match
-- that route was factored specifically so there's one implementation, not
a fork), and every OTHER club's domestic result for the matchday is drawn
ONCE from the exact same blended Elo/form + card-based model the Monte
Carlo season simulator (webapp/season_sim.py) already draws from 10,000x
per fixture -- here, just once.

Persistence: one row per user in a dedicated `manager_career` sqlite table
(DATA_DIR -- same file-per-feature convention as scout_reports.sqlite/
weekly_recap.sqlite), not the shared `user_data` blob auth.py already has --
this is a growing structured log (a season's worth of results), not a
small preference blob. ONE active career per user for v1; starting a new
one overwrites.

Matchday grouping (domestic): team_fixtures_fotmob carries no round number,
so rounds are computed structurally, once, at career creation, and frozen
into the save: sort each team's own remaining fixtures by kickoff timestamp
(match_ts), and round N = the Nth fixture in that order for EVERY team --
deduped by fotmob_match_id, since a fixture is simultaneously both sides'
"index N" fixture. Verified against real Premier League data (252 remaining
fixtures, 19 resolvable teams): round 0 came back as exactly 10 clean
fixtures, matching a 20-club round-robin. Not guaranteed to match FotMob's
own matchday numbering exactly (a postponed/rescheduled match can shift one
pairing out of a round) -- acceptable for a game feature, not chased
further.

Standings fork from the REAL live table (team_standings_fotmob) once, at
creation, and are never re-read from live standings again -- today's real
results should never retroactively change an in-progress career. Everything
after that point evolves purely from this module's own simulated results.

Tactics Lab's match engine is venue-neutral (webapp/tactics.py's
_base_xg gives BOTH sides an equal flat home term, by design -- it's a
sandbox for "side A vs side B", not a real-fixture predictor with a venue
edge; that's /api/match/prediction's job, a separate model). Career mode
inherits that: who's "really" home/away in the fixture list only affects
which side a result is credited to in the standings, never the simulation
inputs. Consistent with how "Simulate in Tactics Lab" already treats any
two sides.

UCL TRACK (added alongside domestic): a career's club gets a SECOND,
independent track if it's actually in this season's real Champions League
field (checked against webapp.server._live_ucl_table() at creation; None
if not). Deliberately NOT grouped into league-wide "rounds" the way
domestic is -- team_ucl_fixtures_fotmob only has OUR club's own remaining
fixtures (the pipeline loops over the 91 team_logos clubs, not all 36 UCL
clubs; most UCL opponents -- Bodø/Glimt, Club Brugge, ... -- aren't in
team_logos at all), so there's no "every other tracked club's fixture
this round" data to group against the way domestic rounds have. Instead:
the user's own remaining UCL fixtures are just a flat, date-sorted list,
played one at a time; only the USER'S OWN evolving record (pts/gd/played)
is tracked, not a full 36-club table. Once the user has played all of
their own remaining league-phase fixtures, the REAL live UCL table is
re-fetched (by then, real-world UCL matchdays -- which ARE synchronized
across the whole competition, unlike domestic scheduling -- have usually
caught up too) and the user's simulated points/GD are substituted for
their real row, exactly the substitution webapp.tactics.simulate_ucl()
itself already does for its own (hypothetical) campaigns. This sidesteps
ever needing to simulate the other 35 clubs' league-phase fixtures at all.
The two tracks advance independently: "next matchday" is whichever track's
next fixture has the earlier real kickoff date; playing one never moves
the other's clock. Knockout-stage bracket construction/play -- Phase B,
not yet implemented.
"""
import datetime
import json
import random
import sqlite3
import sys
from pathlib import Path

try:
    from config import DATA_DIR, DATAMB_SEASON
except ModuleNotFoundError:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config import DATA_DIR, DATAMB_SEASON

DB_PATH = DATA_DIR / "manager_career.sqlite"


def _conn():
    con = sqlite3.connect(str(DB_PATH))
    con.execute("""CREATE TABLE IF NOT EXISTS manager_career (
        user_id INTEGER PRIMARY KEY, team_id INTEGER, team_name TEXT,
        league_key TEXT, season TEXT, state TEXT,
        created_at TEXT, updated_at TEXT)""")
    return con


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _build_rounds(fixture_rows) -> list:
    """fixture_rows: [(fotmob_match_id, side_a, side_b, match_ts), ...] -- side_a/
    side_b just need to be hashable per-side keys (our team_id for domestic).
    Returns [{"match_ts": <representative kickoff, for cross-track date
    comparison>, "fixtures": [(fid, a, b), ...]}, ...].

    Greedy interval-graph-coloring grouping, NOT "round N = the Nth fixture
    per side" (that earlier approach had a real bug, caught empirically while
    testing the UCL dual-track dispatch: it assumes every side's own index-N
    fixture lines up with every other side's, which fails whenever two clubs
    have a different number of already-played games -- confirmed on real
    data, where Real Madrid's "round 1" ended up containing BOTH its fixture
    vs Real Sociedad (Real Sociedad's own 2nd remaining fixture) AND vs
    Athletic Club (Athletic Club's own 2nd, but Real Madrid's own 3rd) --
    i.e. the same club appearing twice in one simulated matchday while a
    real fixture silently got skipped into a later round).

    Processes fixtures in GLOBAL chronological order; each one is placed
    into the EARLIEST existing round where NEITHER side has appeared yet
    (opening a new round only when no existing one qualifies). Because
    fixtures are processed oldest-first and a side is only ever added to a
    round once, a side's own fixtures land in rounds in the same relative
    (non-decreasing) order as their real kickoff dates -- just not
    necessarily the same round INDEX as any other side's, which is fine:
    nothing downstream compares round indices across sides, only within
    one side's own sequence (_domestic_next walks a side's own next round)."""
    fx = sorted(fixture_rows, key=lambda r: (r[3] is None, r[3]))
    rounds: list = []                                    # [{"teams": set, "fixtures": [...], "ts": [...]}]
    for fid, a, b, ts in fx:
        for rnd in rounds:
            if a not in rnd["teams"] and b not in rnd["teams"]:
                rnd["teams"].add(a); rnd["teams"].add(b)
                rnd["fixtures"].append((fid, a, b))
                rnd["ts"].append(ts)
                break
        else:
            rounds.append({"teams": {a, b}, "fixtures": [(fid, a, b)], "ts": [ts]})
    out = []
    for rnd in rounds:
        tss = [t for t in rnd["ts"] if t is not None]
        out.append({"match_ts": (min(tss) if tss else None), "fixtures": rnd["fixtures"]})
    return out


def _apply_result(standings: dict, home_id: str, away_id: str, hg: int, ag: int) -> None:
    """Fold one fixture's result into the save's standings dict in place."""
    sh, sa = standings.get(home_id), standings.get(away_id)
    if sh is None or sa is None:                       # a side with no live-standings row
        return                                          # -- "absent rather than wrong"
    sh["gf"] += hg; sh["ga"] += ag; sh["gd"] = sh["gf"] - sh["ga"]; sh["played"] = sh.get("played", 0) + 1
    sa["gf"] += ag; sa["ga"] += hg; sa["gd"] = sa["gf"] - sa["ga"]; sa["played"] = sa.get("played", 0) + 1
    if hg > ag:
        sh["pts"] += 3; rh, ra = "W", "L"
    elif hg < ag:
        sa["pts"] += 3; rh, ra = "L", "W"
    else:
        sh["pts"] += 1; sa["pts"] += 1; rh, ra = "D", "D"
    sh["form"] = (sh.get("form") or [])[-4:] + [rh]
    sa["form"] = (sa.get("form") or [])[-4:] + [ra]


def _apply_result_row(row: dict, gf: int, ga: int) -> None:
    """Same arithmetic as _apply_result, for a single evolving record (the
    user's own UCL standings row -- there's no second side to update since
    the other 35 clubs' records aren't tracked here, see module docstring)."""
    row["gf"] += gf; row["ga"] += ga; row["gd"] = row["gf"] - row["ga"]
    row["played"] = row.get("played", 0) + 1
    if gf > ga:
        row["pts"] += 3; res = "W"
    elif gf < ga:
        res = "L"
    else:
        row["pts"] += 1; res = "D"
    row["form"] = (row.get("form") or [])[-4:] + [res]


def _sorted_standings(standings: dict) -> list:
    table = sorted(standings.items(), key=lambda kv: (-kv[1]["pts"], -kv[1]["gd"]))
    return [{"team_id": int(tid), **row} for tid, row in table]


def _start_ucl_track(d, team_name: str) -> dict | None:
    """Fork a UCL track for this club if it's actually in this season's real
    Champions League field -- None otherwise (no invented participation).
    See module docstring for why this tracks only the user's own evolving
    record + their own remaining fixtures, not a full 36-club table."""
    from webapp.server import _live_ucl_table
    field = _live_ucl_table()
    mine = next((r for r in field if r["name"].strip().lower() == team_name.strip().lower()), None)
    if not mine:
        return None
    rows = d.con.execute(
        "SELECT fotmob_match_id, is_home, opp_name, opp_fotmob_id, match_ts "
        "FROM team_ucl_fixtures_fotmob WHERE team_id = ? ORDER BY match_ts",
        [d.find_team_id(team_name)]).fetchall()
    fixtures = [{"fotmob_match_id": fid, "is_home": bool(is_home), "opp_name": opp_name,
                "opp_fotmob_id": opp_fid, "match_ts": ts}
               for fid, is_home, opp_name, opp_fid, ts in rows]
    return {
        "fotmob_id": mine["id"],
        "standings_row": {"pts": mine["pts"], "gd": mine["gd"],
                          "gf": 0, "ga": 0, "played": mine["played"], "form": []},
        "fixtures": fixtures, "played_idx": 0, "results_log": [],
        "stage": "league_phase",
    }


def start_career(d, user_id: int, team_name: str) -> dict:
    """Fork a new career from the REAL live standings/fixtures for
    team_name's league (plus a UCL track, if this club is actually in this
    season's Champions League field). Overwrites any existing career for
    this user (one active career per user, v1 scope)."""
    con = d.con
    tid = d.find_team_id(team_name)
    if not tid:
        return {"available": False, "error": f"No club matching {team_name!r}."}
    row = con.execute(
        "SELECT t.team_name, tl.league_key FROM teams t JOIN team_logos tl USING(team_id) "
        "WHERE t.team_id = ?", [tid]).fetchone()
    if not row or not row[1]:
        return {"available": False, "error": f"{team_name!r} has no league on record."}
    real_name, league_key = row

    cur = con.execute("""
        SELECT tl.team_id, t.team_name, f.points, f.goal_difference, f.goals_for, f.goals_against,
               f.played
        FROM team_standings_fotmob f
        JOIN team_logos tl ON tl.fotmob_team_id = f.fotmob_team_id AND tl.league_key = f.league_key
        JOIN teams t ON t.team_id = tl.team_id
        WHERE f.league_key = ?
    """, [league_key]).fetchall()
    if not cur:
        return {"available": False, "error": f"No live standings for {league_key!r} right now."}
    standings = {str(r[0]): {"team": r[1], "pts": r[2], "gd": r[3], "gf": r[4], "ga": r[5],
                             "played": r[6], "form": []} for r in cur}
    if str(tid) not in standings:
        return {"available": False,
                "error": f"{real_name} has no live standings row yet -- try again shortly."}

    dom_rows = con.execute(
        "SELECT fotmob_match_id, home_team_id, away_team_id, match_ts "
        "FROM team_fixtures_fotmob WHERE league_key = ?", [league_key]).fetchall()
    dom_rounds = _build_rounds(dom_rows)
    if not dom_rounds:
        return {"available": False, "error": f"No remaining fixtures on record for {league_key!r}."}

    # The real season this career forks from -- DATAMB_SEASON is the live
    # current season (team_standings_fotmob/team_fixtures_fotmob are both
    # current-season-only data, same convention as webapp/season_sim.py).
    season = DATAMB_SEASON

    state = {
        "domestic": {"standings": standings, "rounds": dom_rounds, "matchday": 0,
                    "results_log": []},
        "ucl": _start_ucl_track(d, real_name),
        "last_xi": None, "last_tactics": None,
    }
    now = _now()
    scon = _conn()
    scon.execute(
        "INSERT OR REPLACE INTO manager_career VALUES (?,?,?,?,?,?,?,?)",
        [user_id, tid, real_name, league_key, season, json.dumps(state), now, now])
    scon.commit()
    scon.close()
    return get_career(user_id)


def _domestic_next(dom: dict, team_id: int) -> dict | None:
    if dom["matchday"] >= len(dom["rounds"]):
        return None
    rnd = dom["rounds"][dom["matchday"]]
    for fid, h, a in rnd["fixtures"]:
        if h == team_id or a == team_id:
            is_home = h == team_id
            opp_id = a if is_home else h
            return {"fotmob_match_id": fid, "is_home": is_home, "opponent_team_id": opp_id,
                    "opponent": (dom["standings"].get(str(opp_id)) or {}).get("team"),
                    "match_ts": rnd["match_ts"]}
    return None


def _ucl_next(ucl: dict | None) -> dict | None:
    if not ucl or ucl["stage"] != "league_phase" or ucl["played_idx"] >= len(ucl["fixtures"]):
        return None
    fx = ucl["fixtures"][ucl["played_idx"]]
    return {"fotmob_match_id": fx["fotmob_match_id"], "is_home": fx["is_home"],
            "opponent": fx["opp_name"], "match_ts": fx["match_ts"]}


def get_career(user_id: int) -> dict:
    scon = _conn()
    row = scon.execute(
        "SELECT team_id, team_name, league_key, season, state, updated_at "
        "FROM manager_career WHERE user_id = ?", [user_id]).fetchone()
    scon.close()
    if not row:
        return {"available": False}
    team_id, team_name, league_key, season, state_raw, updated_at = row
    state = json.loads(state_raw)
    dom, ucl = state["domestic"], state.get("ucl")

    dom_next, ucl_next = _domestic_next(dom, team_id), _ucl_next(ucl)
    # Whichever track's next fixture is chronologically sooner is "next" overall --
    # ties and missing dates fall back to domestic first, arbitrarily but
    # deterministically (real UCL fixtures always carry a date in practice).
    track = "domestic"
    if ucl_next and (not dom_next or (ucl_next["match_ts"] or 0) < (dom_next["match_ts"] or 0)):
        track = "ucl"

    ucl_out = None
    if ucl:
        ucl_out = {"stage": ucl["stage"], "standings_row": ucl["standings_row"],
                  "next_fixture": ucl_next, "results_log": ucl["results_log"],
                  "league_phase_complete": ucl["played_idx"] >= len(ucl["fixtures"])}

    dom_season_complete = dom["matchday"] >= len(dom["rounds"])
    return {"available": True, "team_id": team_id, "team": team_name, "league_key": league_key,
            "season": season,
            "season_complete": dom_season_complete and not (ucl and ucl["stage"] == "league_phase"),
            "domestic": {"matchday": dom["matchday"], "total_matchdays": len(dom["rounds"]),
                        "season_complete": dom_season_complete,
                        "standings": _sorted_standings(dom["standings"]),
                        "next_fixture": dom_next, "results_log": dom["results_log"]},
            "ucl": ucl_out, "next_track": track if (dom_next or ucl_next) else None,
            "last_xi": state.get("last_xi"), "last_tactics": state.get("last_tactics"),
            "updated_at": updated_at}


def delete_career(user_id: int) -> bool:
    scon = _conn()
    cur = scon.execute("DELETE FROM manager_career WHERE user_id = ?", [user_id])
    scon.commit()
    ok = cur.rowcount > 0
    scon.close()
    return ok


def _play_domestic_round(d, con, team_id, team_name, league_key, dom, xi_wire, tactics_body):
    """Play the user's own domestic fixture this round via the real engine,
    auto-simulate every other fixture in the round once, fold every result
    into dom['standings'] in place. Returns (user_result, other_results) or
    (None, None) if the user's club isn't in this round at all (a schedule
    gap -- see the plan's known-limitation note)."""
    from webapp.server import _play_tactics_match, _auto_xi_wire
    from joblib import load
    from webapp.season_sim import ART, _prefetch_form, simulate_one_fixture

    round_fixtures = dom["rounds"][dom["matchday"]]["fixtures"]
    art = load(ART)
    model, feats, elo = art["model"], art["feats"], art["elo"]
    venue_map, any_map = _prefetch_form(con)
    tid_to_fotmob = dict(con.execute(
        "SELECT team_id, fotmob_team_id FROM team_logos WHERE league_key = ?",
        [league_key]).fetchall())
    rng = random.Random()

    user_result, other_results = None, []
    for fid, h, a in round_fixtures:
        if team_id not in (h, a):
            hg, ag, _outcome = simulate_one_fixture(
                model, feats, elo, venue_map, any_map, h, a, tid_to_fotmob, rng=rng)
            other_results.append({"fotmob_match_id": fid, "home_team_id": h,
                                  "away_team_id": a, "home_goals": hg, "away_goals": ag})
            _apply_result(dom["standings"], str(h), str(a), hg, ag)
            continue
        is_home = h == team_id
        opp_id = a if is_home else h
        opp_name = (dom["standings"].get(str(opp_id)) or {}).get("team") or "Opponent"
        opp_xi, opp_tactics = _auto_xi_wire(d, opp_name)
        res = _play_tactics_match(d, team_name, xi_wire, tactics_body,
                                  {"team": opp_name, "xi": opp_xi, "tactics": opp_tactics})
        if not res:
            return "error", f"Could not build {opp_name}'s side."
        user_goals, opp_goals = res["score"]["home"], res["score"]["away"]
        if is_home:
            _apply_result(dom["standings"], str(team_id), str(opp_id), user_goals, opp_goals)
        else:
            _apply_result(dom["standings"], str(opp_id), str(team_id), opp_goals, user_goals)
        user_result = {**res, "fotmob_match_id": fid, "is_home": is_home, "opponent": opp_name}
    return user_result, other_results


def _play_ucl_fixture(d, team_name, ucl, xi_wire, tactics_body):
    """Play the user's next UCL league-phase fixture via the real engine.
    No 'other fixtures' to simulate this round -- see module docstring for
    why the UCL track only holds the user's own remaining fixtures."""
    from webapp.server import _play_tactics_match, _auto_xi_wire_by_id

    fx = ucl["fixtures"][ucl["played_idx"]]
    opp_xi, opp_tactics = _auto_xi_wire_by_id(d, fx["opp_name"], fx["opp_fotmob_id"])
    res = _play_tactics_match(d, team_name, xi_wire, tactics_body,
                              {"team": fx["opp_name"], "xi": opp_xi, "tactics": opp_tactics})
    if not res:
        return "error", f"Could not build {fx['opp_name']}'s side."
    user_goals, opp_goals = res["score"]["home"], res["score"]["away"]
    _apply_result_row(ucl["standings_row"], user_goals, opp_goals)
    user_result = {**res, "fotmob_match_id": fx["fotmob_match_id"],
                   "is_home": fx["is_home"], "opponent": fx["opp_name"]}
    return user_result, None


def advance_matchday(d, user_id: int, xi_wire: list, tactics_body: dict) -> dict:
    """Play whichever track (domestic or UCL) has the chronologically sooner
    next fixture for this club. See module docstring for the dual-track
    design and why UCL's 'other fixtures' aren't simulated."""
    con = d.con
    scon = _conn()
    row = scon.execute(
        "SELECT team_id, team_name, league_key, state FROM manager_career "
        "WHERE user_id = ?", [user_id]).fetchone()
    if not row:
        scon.close()
        return {"available": False, "error": "No active career. Start one first."}
    team_id, team_name, league_key, state_raw = row
    state = json.loads(state_raw)
    dom, ucl = state["domestic"], state.get("ucl")

    dom_next, ucl_next = _domestic_next(dom, team_id), _ucl_next(ucl)
    if not dom_next and not ucl_next:
        scon.close()
        return {"available": False, "error": "Season complete."}
    track = "ucl" if (ucl_next and (not dom_next or
                      (ucl_next["match_ts"] or 0) < (dom_next["match_ts"] or 0))) else "domestic"

    if track == "domestic":
        user_result, other_results = _play_domestic_round(
            d, con, team_id, team_name, league_key, dom, xi_wire, tactics_body)
        if user_result == "error":
            scon.close()
            return {"available": False, "error": other_results}
        if user_result is None:
            # Shouldn't happen on a clean round-robin schedule (verified on real
            # data -- see module docstring), but a postponed/rescheduled fixture
            # could in theory leave this round without the user's club in it.
            scon.close()
            return {"available": False,
                   "error": "No fixture found for your club this matchday -- schedule gap."}
        dom["results_log"].append({"matchday": dom["matchday"], "user_result": user_result,
                                   "other_results": other_results})
        dom["matchday"] += 1
        matchday_played = dom["matchday"] - 1
    else:
        user_result, _ = _play_ucl_fixture(d, team_name, ucl, xi_wire, tactics_body)
        if user_result == "error":
            scon.close()
            return {"available": False, "error": _}
        other_results = []
        ucl["results_log"].append({"matchday": ucl["played_idx"], "user_result": user_result})
        ucl["played_idx"] += 1
        matchday_played = ucl["played_idx"] - 1
        if ucl["played_idx"] >= len(ucl["fixtures"]):
            ucl["stage"] = "league_phase_complete"   # Phase B: bracket construction hooks in here

    state["last_xi"], state["last_tactics"] = xi_wire, tactics_body
    scon.execute("UPDATE manager_career SET state = ?, updated_at = ? WHERE user_id = ?",
                [json.dumps(state), _now(), user_id])
    scon.commit()
    scon.close()

    season_complete = (dom["matchday"] >= len(dom["rounds"]) and
                      not (ucl and ucl["stage"] == "league_phase"))
    return {"available": True, "track": track, "matchday": matchday_played,
            "user_result": user_result, "other_results": other_results,
            "standings": _sorted_standings(dom["standings"]) if track == "domestic" else None,
            "ucl_standings_row": ucl["standings_row"] if (ucl and track == "ucl") else None,
            "season_complete": season_complete}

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

Matchday grouping (domestic): "matchday" indexes dom['my_fixtures'] -- the
user's OWN remaining fixtures, date-sorted, computed once at creation and
frozen into the save. A separate dom['rounds'] (see _build_rounds) greedily
groups the WHOLE league's remaining fixtures so no club repeats within a
round, purely to answer "who else plays alongside my fixture this round"
for the bulk auto-sim step (_round_for_fixture looks up whichever round
contains the user's specific next fixture). These two were conflated in an
earlier version -- "matchday" indexed dom['rounds'] directly, which
happened to work for the first ~20 rounds of testing but could land on a
round that simply didn't include this club at all, permanently stranding
the season (confirmed via a full-season playthrough test that got stuck at
matchday 20/27 and wrongly reported "Season complete"). Not guaranteed to
match FotMob's own matchday numbering exactly -- acceptable for a game
feature, not chased further.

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
the other's clock -- UNTIL the UCL track enters its knockout stage, at
which point it takes priority over domestic every time (see _ucl_next):
there's no real fixture date for a knockout leg to compare against (the
tie itself is drawn, not scheduled), and the real UCL knockout rounds are
sparse enough (one tie every ~2-3 weeks) that "play it out before more
league games" is a reasonable approximation, not chased further.

KNOCKOUT BRACKET: once the user's own remaining league-phase fixtures are
exhausted, _start_ucl_bracket re-fetches the live UCL table, substitutes
the user's simulated points/GD for their real row (same trick as the
league-phase note above), re-sorts to find their real final rank, and
seeds them into the knockout per UEFA's real bands (_UCL_TOP8 /
_UCL_PLAYOFF_LAST, imported from webapp.tactics). Deliberately does NOT
build a literal parallel bracket for all ~24 surviving clubs -- there's no
squad data for most of the non-top-5-league clubs in that field to begin
with (see above), and tactics.py's own existing "play a UCL campaign"
feature (simulate_ucl) already settled for the same simplification: at
each round, ONE plausible seeded opponent is drawn probabilistically from
the round's rank band (tactics._ucl_pick -- the exact function the
existing campaign simulator uses), rather than resolving a genuine 36-club
tree. The user never sees the other bracket's results either way, so this
is behaviorally indistinguishable from a true full-bracket sim while being
far less engineering for data that's mostly unavailable anyway.

Each leg of the user's own tie is played for real via _play_tactics_match
(_play_ucl_knockout_leg), exactly like every other matchday. After the
required legs are in (one for a one-off Final, two otherwise), _resolve_tie
aggregates the two real scores and, ONLY if level, calls tactics.py's
EXISTING _ucl_extra_time + _shootout unmodified -- reusing UEFA's actual
rules (no away goals, 30 cagier extra-time minutes, then penalties
weighted by each side's best five finishers) rather than re-deriving any
of it. A loss ends the UCL track (stage: "eliminated_knockout"); a win
calls _advance_ucl_bracket again for the next round; winning the Final
sets stage: "champion". Domestic play is entirely unaffected either way.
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
    # A pre-dual-track deploy (c76ce29) created this table with an extra
    # `matchday` column, since folded into state.domestic.matchday -- an
    # existing prod file still has it (CREATE TABLE IF NOT EXISTS is a
    # no-op once the table exists), which breaks every later INSERT (column
    # count mismatch). Drop it once so the schema matches the code.
    cols = [r[1] for r in con.execute("PRAGMA table_info(manager_career)").fetchall()]
    if "matchday" in cols:
        con.execute("ALTER TABLE manager_career DROP COLUMN matchday")
        con.commit()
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
    tid = d.find_team_id(team_name)
    # Match on FotMob's own team id, not the name: our names come from
    # Understat and differ from FotMob's for several real UCL clubs
    # ("Bayern Munich" vs "Bayern München", "Paris Saint Germain" vs
    # "Paris Saint-Germain", "Atletico Madrid", "RasenBallsport Leipzig"),
    # which silently gave those clubs no Champions League track at all.
    fm = d.con.execute("SELECT fotmob_team_id FROM team_logos WHERE team_id = ?",
                       [tid]).fetchone()
    fm_id = int(fm[0]) if fm and fm[0] is not None else None
    mine = next((r for r in field if fm_id is not None and int(r["id"]) == fm_id), None) \
        or next((r for r in field if r["name"].strip().lower() == team_name.strip().lower()), None)
    if not mine:
        return None
    rows = d.con.execute(
        "SELECT fotmob_match_id, is_home, opp_name, opp_fotmob_id, match_ts "
        "FROM team_ucl_fixtures_fotmob WHERE team_id = ? ORDER BY match_ts",
        [tid]).fetchall()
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
    # The user's OWN remaining fixtures, date-sorted -- see _domestic_next's
    # docstring for why "matchday" indexes THIS, not dom_rounds directly.
    my_fixtures = sorted(
        ([fid, h, a, ts] for fid, h, a, ts in dom_rows if tid in (h, a)),
        key=lambda r: (r[3] is None, r[3]))

    # The real season this career forks from -- DATAMB_SEASON is the live
    # current season (team_standings_fotmob/team_fixtures_fotmob are both
    # current-season-only data, same convention as webapp/season_sim.py).
    season = DATAMB_SEASON

    state = {
        "domestic": {"standings": standings, "rounds": dom_rounds, "my_fixtures": my_fixtures,
                    "matchday": 0, "results_log": []},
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
    """'matchday' indexes dom['my_fixtures'] -- the user's OWN remaining
    fixtures, date-sorted -- NOT dom['rounds'] directly. dom['rounds'] (the
    greedy per-round grouping, used only to find who else to auto-simulate
    alongside a given fixture -- see _play_domestic_round) guarantees no
    team repeats within a round, but NOT that every team appears in every
    round; indexing matchday straight into it could land on a round that
    simply has no fixture for this club at all, permanently stranding the
    season at that point. Confirmed empirically: a full-season playthrough
    test got stuck at matchday 20/27 this exact way before this fix."""
    mf = dom.get("my_fixtures") or []
    if dom["matchday"] >= len(mf):
        return None
    fid, h, a, ts = mf[dom["matchday"]]
    is_home = h == team_id
    opp_id = a if is_home else h
    return {"fotmob_match_id": fid, "is_home": is_home, "opponent_team_id": opp_id,
            "opponent": (dom["standings"].get(str(opp_id)) or {}).get("team"),
            "match_ts": ts}


def _ucl_terminal(ucl: dict | None) -> bool:
    return (not ucl) or ucl["stage"] in ("eliminated_league_phase", "eliminated_knockout", "champion")


def _ucl_next(ucl: dict | None) -> dict | None:
    if not ucl:
        return None
    if ucl["stage"] == "league_phase":
        if ucl["played_idx"] >= len(ucl["fixtures"]):
            return None
        fx = ucl["fixtures"][ucl["played_idx"]]
        return {"fotmob_match_id": fx["fotmob_match_id"], "is_home": fx["is_home"],
                "opponent": fx["opp_name"], "match_ts": fx["match_ts"], "priority": False}
    if ucl["stage"] == "knockout" and ucl.get("current_tie"):
        tie = ucl["current_tie"]
        leg_idx = len(tie["legs"])
        is_home = True if tie["one_off"] else (
            (not tie["second_leg_home"]) if leg_idx == 0 else tie["second_leg_home"])
        return {"is_home": is_home, "opponent": tie["opponent"], "round": tie["round"],
                "leg": leg_idx + 1, "legs_total": 1 if tie["one_off"] else 2,
                "match_ts": None, "priority": True}
    return None


def _pick_track(dom_next, ucl_next) -> str | None:
    """Whichever track plays next. A knockout leg (ucl_next['priority']) always
    wins -- see module docstring. Otherwise whichever fixture has the
    earlier real kickoff date; ties/missing dates fall back to domestic."""
    if ucl_next and ucl_next.get("priority"):
        return "ucl"
    if ucl_next and (not dom_next or (ucl_next["match_ts"] or 0) < (dom_next["match_ts"] or 0)):
        return "ucl"
    if dom_next:
        return "domestic"
    return "ucl" if ucl_next else None


def _ucl_table_view(ucl: dict, team_name: str) -> list:
    """The full 36-club league-phase table for display: the REAL live UCL
    table with the user's own row swapped for their career record, re-sorted
    -- the same substitution _start_ucl_bracket uses to seed the knockout, so
    the rank shown here is the rank the bracket will actually use. Other
    clubs' rows are their real current record (the UCL track doesn't simulate
    other clubs' fixtures -- see module docstring). [] if the live table is
    unavailable, so the page falls back to the single-row view."""
    from webapp.server import _live_ucl_table
    try:
        field = _live_ucl_table()
    except Exception:                                    # noqa: BLE001
        field = []
    if not field:
        return []
    sr = ucl["standings_row"]
    rows = []
    for r in field:
        mine = r.get("id") == ucl.get("fotmob_id")
        rows.append({"team": team_name if mine else r["name"], "logo": r.get("logo"),
                     "played": sr["played"] if mine else r.get("played") or 0,
                     "gd": sr["gd"] if mine else r.get("gd") or 0,
                     "pts": sr["pts"] if mine else r.get("pts") or 0,
                     "form": sr.get("form", [])[-5:] if mine else [],
                     "is_user": mine})
    rows.sort(key=lambda r: (-r["pts"], -r["gd"], r["team"]))
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows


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
    if "domestic" not in state:
        # A save from before the dual-track (domestic + UCL) refactor --
        # its state has no "domestic"/"ucl" keys at all and can't be read
        # forward. Treat it as gone rather than crashing the page.
        delete_career(user_id)
        return {"available": False}
    dom, ucl = state["domestic"], state.get("ucl")

    dom_next, ucl_next = _domestic_next(dom, team_id), _ucl_next(ucl)
    track = _pick_track(dom_next, ucl_next)

    ucl_out = None
    if ucl:
        ucl_out = {"stage": ucl["stage"], "standings_row": ucl["standings_row"],
                  "table": _ucl_table_view(ucl, team_name),
                  "next_fixture": ucl_next, "results_log": ucl["results_log"],
                  "league_phase_complete": ucl["played_idx"] >= len(ucl["fixtures"]),
                  "rank": ucl.get("rank"), "bracket_path": ucl.get("bracket_path"),
                  "current_tie": ucl.get("current_tie"), "history": ucl.get("history", [])}

    dom_season_complete = dom["matchday"] >= len(dom["my_fixtures"])
    return {"available": True, "team_id": team_id, "team": team_name, "league_key": league_key,
            "season": season,
            "season_complete": dom_season_complete and _ucl_terminal(ucl),
            "domestic": {"matchday": dom["matchday"], "total_matchdays": len(dom["my_fixtures"]),
                        "season_complete": dom_season_complete,
                        "standings": _sorted_standings(dom["standings"]),
                        "next_fixture": dom_next, "results_log": dom["results_log"]},
            "ucl": ucl_out, "next_track": track,
            "last_xi": state.get("last_xi"), "last_tactics": state.get("last_tactics"),
            "last_formation": state.get("last_formation"),
            "updated_at": updated_at}


def delete_career(user_id: int) -> bool:
    scon = _conn()
    cur = scon.execute("DELETE FROM manager_career WHERE user_id = ?", [user_id])
    scon.commit()
    ok = cur.rowcount > 0
    scon.close()
    return ok


def _round_for_fixture(rounds: list, fid) -> list:
    """The greedy round (see _build_rounds) that happens to contain this
    specific real fixture -- i.e. who else to auto-simulate alongside it.
    Falls back to just the fixture itself if somehow not found (shouldn't
    happen: every real fixture is placed into exactly one round at
    creation), so a lookup miss degrades to "play my match, skip bulk sim
    this once" rather than crashing."""
    for rnd in rounds:
        for f, h, a in rnd["fixtures"]:
            if f == fid:
                return rnd["fixtures"]
    return None


def _play_domestic_round(d, con, team_id, team_name, league_key, dom, xi_wire, tactics_body):
    """Play the user's own next domestic fixture via the real engine,
    auto-simulate every other fixture in the SAME greedy round once (see
    _round_for_fixture), fold every result into dom['standings'] in place.
    Returns (user_result, other_results)."""
    from webapp.server import _play_tactics_match, _auto_xi_wire
    from joblib import load
    from webapp.season_sim import ART, _prefetch_form, simulate_one_fixture

    my_fid = dom["my_fixtures"][dom["matchday"]][0]
    round_fixtures = _round_for_fixture(dom["rounds"], my_fid)
    if round_fixtures is None:
        fid, h, a, _ts = dom["my_fixtures"][dom["matchday"]]
        round_fixtures = [(fid, h, a)]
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


def _advance_ucl_bracket(d, ucl: dict, team_name: str) -> None:
    """Pop the next round off ucl['remaining_seq'] and draw a seeded opponent
    for it -- tactics._ucl_pick, the exact probabilistic draw the existing
    UCL campaign simulator already uses (see module docstring for why this
    doesn't try to resolve a genuine parallel bracket for the rest of the
    field). Sets ucl['current_tie'], or declares the user champion if the
    sequence is exhausted (they just won the Final)."""
    from webapp import tactics as tac

    if not ucl.get("remaining_seq"):
        ucl["stage"] = "champion"
        ucl["current_tie"] = None
        return
    rnd, (lo, hi), sharp, home2 = ucl["remaining_seq"].pop(0)
    rng = random.Random()

    def build(row):
        from webapp.server import _tac_squad
        return bool(_tac_squad(d, row["name"], tid=row.get("id")))

    row = tac._ucl_pick(rng, ucl["bracket_rows"], ucl["taken"], lo, hi, sharp, build)
    if not row:
        # Band exhausted (shouldn't happen this deep in a 36-club field, but
        # degrade gracefully rather than crash) -- treat it as a bye.
        _advance_ucl_bracket(d, ucl, team_name)
        return
    ucl["taken"].append(row["name"])
    if home2 is None:
        home2 = rng.random() < 0.5
    ucl["current_tie"] = {"round": rnd, "opponent": row["name"],
                          "opponent_fotmob_id": row.get("id"),
                          "one_off": rnd == "Final", "second_leg_home": bool(home2), "legs": []}


def _start_ucl_bracket(d, team_name: str, ucl: dict) -> None:
    """Called once the user has played all their own remaining league-phase
    fixtures: seed them into the real knockout per UEFA's bands, from their
    REAL simulated final standing (substituted into the live table, same
    trick tactics.simulate_ucl already uses for its own campaigns)."""
    from webapp.server import _live_ucl_table
    from webapp import tactics as tac

    field = _live_ucl_table()
    if not field:
        return                                           # try again on the next advance call
    rows = [dict(r) for r in field]
    mine = next((r for r in rows if r.get("id") == ucl.get("fotmob_id")), None)
    if mine is None:
        mine = next((r for r in rows
                    if r["name"].strip().lower() == team_name.strip().lower()), None)
    for r in rows:
        r["is_user"] = False
    if mine is not None:
        mine["pts"] = ucl["standings_row"]["pts"]
        mine["gd"] = ucl["standings_row"]["gd"]
        mine["is_user"] = True
    rows.sort(key=lambda r: (-r["pts"], -(r.get("gd") or 0), r["name"]))
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    rank = next((r["rank"] for r in rows if r["is_user"]), len(rows))
    ucl["rank"] = rank

    if rank <= tac._UCL_TOP8:
        ucl["bracket_path"] = "Straight to the Round of 16"
    elif rank <= tac._UCL_PLAYOFF_LAST:
        ucl["bracket_path"] = "Into the knockout playoff"
    else:
        ucl["bracket_path"] = "Eliminated in the league phase"
        ucl["stage"] = "eliminated_league_phase"
        return

    seq = []
    if rank > tac._UCL_TOP8:
        band = (17, 24) if rank <= 16 else (9, 16)
        seq.append(("Knockout playoff", band, 9.0, rank <= 16))
    seq.append(("Round of 16", (9, 24) if rank <= tac._UCL_TOP8 else (1, 8), 8.0,
               rank <= tac._UCL_TOP8))
    seq.append(("Quarter-final", (1, 24), 7.0, None))
    seq.append(("Semi-final", (1, 24), 5.5, None))
    seq.append(("Final", (1, 24), 4.5, None))

    ucl["bracket_rows"] = rows
    ucl["remaining_seq"] = seq
    ucl["taken"] = [team_name]
    ucl["history"] = []
    ucl["stage"] = "knockout"
    _advance_ucl_bracket(d, ucl, team_name)


def _play_ucl_knockout_leg(d, team_name, ucl, xi_wire, tactics_body):
    """Play one leg of the user's current knockout tie via the real engine."""
    from webapp.server import _play_tactics_match, _auto_xi_wire_by_id

    tie = ucl["current_tie"]
    leg_idx = len(tie["legs"])
    is_home = True if tie["one_off"] else (
        (not tie["second_leg_home"]) if leg_idx == 0 else tie["second_leg_home"])
    opp_xi, opp_tactics = _auto_xi_wire_by_id(d, tie["opponent"], tie["opponent_fotmob_id"])
    res = _play_tactics_match(d, team_name, xi_wire, tactics_body,
                              {"team": tie["opponent"], "xi": opp_xi, "tactics": opp_tactics})
    if not res:
        return "error", f"Could not build {tie['opponent']}'s side."
    us, them = res["score"]["home"], res["score"]["away"]
    tie["legs"].append({"is_home": is_home, "us": us, "them": them})
    user_result = {**res, "is_home": is_home, "opponent": tie["opponent"], "round": tie["round"],
                   "leg_number": leg_idx + 1, "legs_total": 1 if tie["one_off"] else 2}
    return user_result, None


def _resolve_tie(d, team_name: str, ucl: dict, xi_wire: list, tactics_body: dict) -> dict | None:
    """After the user's latest leg, decide the tie if it's actually finished
    (the required leg count is in): aggregate the two real scores and, ONLY
    if level, call tactics.py's EXISTING _ucl_extra_time + _shootout
    unmodified -- UEFA's real rules (no away goals, 30 cagier extra-time
    minutes, then penalties weighted by each side's best five finishers),
    reused rather than re-derived. Returns None if the tie isn't finished
    yet (first leg of a two-legged tie) -- just keep playing."""
    tie = ucl["current_tie"]
    legs = tie["legs"]
    needed = 1 if tie["one_off"] else 2
    if len(legs) < needed:
        return None

    agg_us = sum(leg["us"] for leg in legs)
    agg_them = sum(leg["them"] for leg in legs)
    extra_time, pens = False, None
    if agg_us == agg_them:
        from webapp import tactics as tac
        from webapp.server import _tac_rebuild, _auto_xi_wire_by_id

        rng = random.Random()
        xi, _ = _tac_rebuild(d, team_name, xi_wire)
        opp_xi_wire, opp_tactics = _auto_xi_wire_by_id(d, tie["opponent"], tie["opponent_fotmob_id"])
        opp_xi, _ = _tac_rebuild(d, tie["opponent"], opp_xi_wire)
        t = {**tac.DEFAULT_TACTICS, **(tactics_body or {})}
        ot = {**tac.DEFAULT_TACTICS, **(opp_tactics or {})}
        chem = tac._chemistry(xi, t)
        A = {"name": team_name, "xi": xi, "tactics": t, "units": tac._units(xi), "form": 0.0,
             "chem_mult": max(0.90, min(1.10, 1 + 0.006 * (chem["score"] - tac._CHEM_BASE)))}
        B = {"name": tie["opponent"], "xi": opp_xi, "tactics": ot, "units": tac._units(opp_xi),
             "form": 0.0}
        efa, efb, _evs = tac._ucl_extra_time(rng, A, B, "N", set())
        extra_time = True
        agg_us += efa
        agg_them += efb
        if agg_us == agg_them:
            pa, pb = tac._shootout(rng, xi, opp_xi)
            pens = {"us": pa, "them": pb}

    won = (pens["us"] > pens["them"]) if pens else (agg_us > agg_them)
    decision = {"round": tie["round"], "opponent": tie["opponent"],
                "agg": {"us": agg_us, "them": agg_them}, "extra_time": extra_time,
                "pens": pens, "won": won}
    ucl["history"].append(decision)
    if won:
        _advance_ucl_bracket(d, ucl, team_name)
    else:
        ucl["stage"] = "eliminated_knockout"
        ucl["current_tie"] = None
    return decision


def advance_matchday(d, user_id: int, xi_wire: list, tactics_body: dict,
                     formation: str | None = None) -> dict:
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

    # Retry the league-phase -> knockout transition if a prior attempt never
    # got as far as changing ucl['stage'] (e.g. the live UCL table fetch
    # failed at the time) -- without this, a one-off fetch failure would
    # permanently strand the UCL track with no fixture left to play and no
    # bracket built. Idempotent: _start_ucl_bracket only runs this check's
    # condition true once, since a successful call always changes the stage.
    if ucl and ucl["stage"] == "league_phase" and ucl["played_idx"] >= len(ucl["fixtures"]):
        _start_ucl_bracket(d, team_name, ucl)

    # League-phase fixtures are the club's REAL remaining schedule, fixed in
    # advance -- unlike the knockout draw (tactics._ucl_pick already skips
    # any opponent whose squad can't be resolved before ever returning it),
    # there's no "try a different opponent" option here. Some real UCL clubs
    # outside the top 5 leagues genuinely have no resolvable squad at all
    # (confirmed empirically: Shakhtar Donetsk comes back an empty squad,
    # not a transient fetch failure) -- bounded retry loop so one such
    # opponent skips that single fixture rather than hard-failing the whole
    # career. Bounded by the UCL league phase's own fixture count (8 max),
    # so this can never spin.
    track = tie_decision = user_result = other_results = matchday_played = None
    skipped_ucl_opponents = []
    for _ in range(9):
        dom_next, ucl_next = _domestic_next(dom, team_id), _ucl_next(ucl)
        track = _pick_track(dom_next, ucl_next)
        if track is None:
            scon.close()
            return {"available": False, "error": "Season complete."}

        if track == "domestic":
            user_result, other_results = _play_domestic_round(
                d, con, team_id, team_name, league_key, dom, xi_wire, tactics_body)
            if user_result == "error":
                scon.close()
                return {"available": False, "error": other_results}
            if user_result is None:
                # Can't actually happen anymore -- _play_domestic_round now starts
                # from dom['my_fixtures'][matchday], the user's own real next
                # fixture, so it's always present in whatever round it looks up
                # (see _domestic_next's docstring for the bug this replaced: the
                # OLD code indexed dom['rounds'][matchday] directly, which could
                # land on a round that simply didn't include this club at all and
                # get permanently stuck -- confirmed by a full-season playthrough
                # test). Left as a defensive fallback, not a reachable path.
                scon.close()
                return {"available": False, "error": "Internal error: no fixture resolved."}
            dom["results_log"].append({"matchday": dom["matchday"], "user_result": user_result,
                                       "other_results": other_results})
            dom["matchday"] += 1
            matchday_played = dom["matchday"] - 1
            break
        elif ucl["stage"] == "league_phase":
            user_result, err = _play_ucl_fixture(d, team_name, ucl, xi_wire, tactics_body)
            if user_result == "error":
                skipped_ucl_opponents.append(ucl["fixtures"][ucl["played_idx"]]["opp_name"])
                ucl["played_idx"] += 1
                if ucl["played_idx"] >= len(ucl["fixtures"]):
                    _start_ucl_bracket(d, team_name, ucl)
                continue
            other_results = []
            ucl["results_log"].append({"matchday": ucl["played_idx"], "user_result": user_result})
            ucl["played_idx"] += 1
            matchday_played = ucl["played_idx"] - 1
            if ucl["played_idx"] >= len(ucl["fixtures"]):
                _start_ucl_bracket(d, team_name, ucl)
            break
        else:                                             # ucl knockout stage
            user_result, err = _play_ucl_knockout_leg(d, team_name, ucl, xi_wire, tactics_body)
            if user_result == "error":
                scon.close()
                return {"available": False, "error": err}
            other_results = []
            matchday_played = len(ucl["history"])
            tie_decision = _resolve_tie(d, team_name, ucl, xi_wire, tactics_body)
            break
    else:
        scon.close()
        return {"available": False,
               "error": "Could not resolve any remaining Champions League opponent right now."}

    state["last_xi"], state["last_tactics"] = xi_wire, tactics_body
    # Display-only: which formation dropdown entry to show next matchday
    # ("Custom" once players were dragged off a preset shape).
    state["last_formation"] = str(formation)[:20] if formation else None
    scon.execute("UPDATE manager_career SET state = ?, updated_at = ? WHERE user_id = ?",
                [json.dumps(state), _now(), user_id])
    scon.commit()
    scon.close()

    season_complete = dom["matchday"] >= len(dom["my_fixtures"]) and _ucl_terminal(ucl)
    return {"available": True, "track": track, "matchday": matchday_played,
            "user_result": user_result, "other_results": other_results,
            "tie_decision": tie_decision, "skipped_ucl_opponents": skipped_ucl_opponents,
            "standings": _sorted_standings(dom["standings"]) if track == "domestic" else None,
            "ucl_standings_row": ucl["standings_row"] if ucl else None,
            "ucl_stage": ucl["stage"] if ucl else None,
            "season_complete": season_complete}

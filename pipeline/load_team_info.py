"""
Team manager + venue + squad from FotMob -> tables `team_meta` / `team_squad_fotmob`
(use case 7), plus a daily-appended `team_injury_history` snapshot.

Understat (our domestic spine) has no manager/stadium and its squad snapshot is
only as fresh as the last manual scrape, but FotMob's team endpoint has all of
it live: overview.coachHistory[-1] is the current manager, overview.venue carries
the stadium name/city/capacity/opened/surface, and `squad` is today's actual
roster (transfers included, and each member's `injury` field -- null when fit,
an {id, expectedReturn} object otherwise). We already store each club's FotMob
id in `team_logos` (see load_team_logos), so we hit /api/data/teams?id=<fotmob_id>
once per linked club (~96 calls) and pull all of it out of that single response.
`team_injury_history` appends one row per player per day (not a wholesale
replace like the other two tables) so a real longitudinal injury record builds
up over time for a future ml/train_match_outcome.py feature -- see the comment
at its INSERT below for why that can't just use today's snapshot retroactively.

Run after load_team_logos:  python -m pipeline.load_team_info
"""
import sys
import time
from datetime import date, datetime, timezone

try:
    from config import DB_PATH, FOTMOB_LEAGUE_IDS, FOTMOB_UCL_LEAGUE_ID
    from analytics.queries import connect_retry
    from pipeline.fotmob_auth import FotmobAuth
except ModuleNotFoundError:  # pragma: no cover
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config import DB_PATH, FOTMOB_LEAGUE_IDS, FOTMOB_UCL_LEAGUE_ID
    from analytics.queries import connect_retry
    from pipeline.fotmob_auth import FotmobAuth

RATE_LIMIT_SEC = 0.4

# FotMob squad group title -> our position_group convention (skip "coach": that's
# the manager, captured separately in team_meta).
_POS_GROUP = {"keepers": "GK", "defenders": "DEF", "midfielders": "MID", "attackers": "FWD"}


def _extract(d: dict) -> dict:
    ov = d.get("overview", {}) or {}
    ch = ov.get("coachHistory") or []
    manager = ch[-1].get("name") if ch else None          # latest season = current
    ven = (ov.get("venue") or {})
    w = ven.get("widget", {}) or {}
    stat = {k: v for k, v in (ven.get("statPairs") or [])}
    def _int(x):
        try:
            return int(x)
        except (TypeError, ValueError):
            return None
    return {
        "manager": manager,
        "venue": w.get("name"),
        "city": w.get("city"),
        "capacity": _int(stat.get("Capacity")),
        "opened": _int(stat.get("Opened")),
        "surface": stat.get("Surface"),
    }


def _extract_results(d: dict, fotmob_id: int, team_id: int, limit: int = 8) -> list:
    """This club's most recently FINISHED matches, real-time -- date/opponent/
    score/venue, from the same /api/data/teams response's overview.overviewFixtures
    (no extra call). No xG: FotMob's basic fixtures list doesn't carry it, and
    web_team() used to pair a LIVE record/squad with a STALE prior-season xG match
    log (team_match_stats, Understat, only as fresh as the last manual pipeline
    run) -- e.g. a season-finale result from six months ago sitting under a squad
    and league position that are both already into the NEXT season. This table
    is the fix: real current results, score-only, no mismatched timeframe.

    `fotmob_id` and `team_id` are deliberately separate: the fixture payload's
    home/away "id" fields are FotMob's OWN numeric ids (fotmob_id's namespace),
    not our warehouse team_id -- comparing home.get("id") against team_id
    directly silently matched nothing, which made is_home always False and
    "opponent" sometimes come out as the club's own name."""
    rows = []
    for f in reversed((d.get("overview") or {}).get("overviewFixtures") or []):
        st = f.get("status") or {}
        if not st.get("finished"):
            continue
        home, away = f.get("home") or {}, f.get("away") or {}
        is_home = home.get("id") == fotmob_id
        gf = (home if is_home else away).get("score")
        ga = (away if is_home else home).get("score")
        if gf is None or ga is None:
            continue
        rows.append((team_id, _iso_ts(st.get("utcTime")), "H" if is_home else "A",
                     (away if is_home else home).get("name"), int(gf), int(ga),
                     "W" if gf > ga else "D" if gf == ga else "L"))
        if len(rows) >= limit:
            break
    return rows


def _extract_fixtures(d: dict, league_key: str, fid_to_tid: dict) -> list:
    """This club's remaining (not-yet-played) fixtures in its OWN domestic league
    only, from the same /api/data/teams response (no extra call) -- built for the
    season Monte Carlo simulator (see memory monte-carlo-season-sim). Filtered by
    tournament.leagueId against FOTMOB_LEAGUE_IDS so cup/continental fixtures
    (EFL Cup, Champions League) don't leak into a league-table simulation -- a
    club's overviewFixtures mixes every competition it's in with no separate
    list per competition, confirmed e.g. Arsenal's: 32 remaining Premier League
    fixtures vs 6 Champions League vs 1 EFL Cup, otherwise indistinguishable
    without this filter.

    Both sides resolved to OUR team_id via fid_to_tid (the same team_logos
    crosswalk load_team_info already builds for _extract_results) -- a fixture
    against a club we can't resolve (no team_logos link, e.g. Coventry City,
    see memory team-season-mixing-fix) is simply skipped, same "absent rather
    than wrong" convention league_standings' live overlay already uses.

    Keyed by FotMob's own match id (f["id"]) so the caller can dedupe: this
    function runs once per club, and a shared fixture appears in BOTH sides'
    own fixture lists.

    Also carries a kickoff timestamp (match_ts, same status.utcTime field
    _extract_results reads for finished matches) -- not used by the Monte
    Carlo season simulator, but needed by webapp/career.py's Manager Career
    Mode to group remaining fixtures into real matchdays (sort each team's
    own remaining fixtures by match_ts; round N = index N for every team)."""
    want_league_id = FOTMOB_LEAGUE_IDS.get(league_key)
    if want_league_id is None:
        return []
    rows = []
    for f in (d.get("overview") or {}).get("overviewFixtures") or []:
        st = f.get("status") or {}
        if st.get("finished"):
            continue
        if (f.get("tournament") or {}).get("leagueId") != want_league_id:
            continue
        fid = f.get("id")
        home, away = f.get("home") or {}, f.get("away") or {}
        h_tid, a_tid = fid_to_tid.get(home.get("id")), fid_to_tid.get(away.get("id"))
        if fid is None or h_tid is None or a_tid is None:
            continue
        rows.append((int(fid), league_key, h_tid, a_tid, _iso_ts(st.get("utcTime"))))
    return rows


def _extract_ucl_fixtures(d: dict, fotmob_id: int, team_id: int) -> list:
    """This club's remaining Champions League fixtures, from the SAME
    overviewFixtures list _extract_fixtures reads (no extra call) -- just the
    opposite filter: league phase ONLY (tournament.leagueId ==
    FOTMOB_UCL_LEAGUE_ID), where _extract_fixtures deliberately excludes it.

    `fotmob_id`/`team_id` deliberately separate -- same reason as
    _extract_results above: the fixture payload's home/away "id" is FotMob's
    OWN numeric id, not our warehouse team_id, so matching "is this us" has
    to compare against fotmob_id, not team_id.

    Anchored to OUR club only (team_id, used for the output row), with the
    OPPONENT described by name + FotMob id directly rather than resolved to
    our own team_id -- confirmed via webapp/server.py's existing
    _ucl_opponent() that most Champions League opponents (Bodø/Glimt, Club
    Brugge, ...) have no team_logos/team_id entry at all (that crosswalk only
    covers the 5 domestic leagues). Built for webapp/career.py's Manager
    Career Mode UCL track -- see memory manager-career-mode / the
    UCL-alongside-domestic plan."""
    rows = []
    for f in (d.get("overview") or {}).get("overviewFixtures") or []:
        st = f.get("status") or {}
        if st.get("finished"):
            continue
        if (f.get("tournament") or {}).get("leagueId") != FOTMOB_UCL_LEAGUE_ID:
            continue
        fid = f.get("id")
        home, away = f.get("home") or {}, f.get("away") or {}
        is_home = home.get("id") == fotmob_id
        opp = away if is_home else home
        if fid is None or opp.get("id") is None:
            continue
        rows.append((int(fid), team_id, is_home, opp.get("name"), int(opp["id"]),
                    _iso_ts(st.get("utcTime"))))
    return rows


def _iso_ts(s):
    if not s:
        return None
    try:
        return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ")
                   .replace(tzinfo=timezone.utc).timestamp())
    except (ValueError, TypeError):
        return None


def _extract_squad(d: dict, team_id: int) -> list:
    """Squad rows for one team from the same /api/data/teams response.
    Note the nesting: d["squad"] is {"squad": [...groups], "isNationalTeam": bool},
    not the group list itself."""
    rows = []
    for grp in ((d.get("squad") or {}).get("squad") or []):
        pg = _POS_GROUP.get(grp.get("title"))
        if not pg:
            continue                                     # skip "coach"
        for m in (grp.get("members") or []):
            fid = m.get("id")
            if fid is None:
                continue
            rows.append((team_id, int(fid), m.get("name"), pg, m.get("shirtNumber"),
                         m.get("age"), m.get("cname"), m.get("goals"), m.get("assists"),
                         m.get("ycards"), m.get("rcards"), bool(m.get("injury"))))
    return rows


def load_team_info() -> None:
    # Read the team list and release the connection immediately -- the ~96
    # throttled FotMob calls below take ~40s, and holding a DuckDB connection
    # open for that long would lock out the server/other refreshers (same
    # reasoning as pipeline/load_live_fotmob.py's fetch/write split). Opened
    # read_only=False (even though this call only reads) because DuckDB
    # refuses a second in-process connection to the same file whose config
    # differs from one already open -- the server's own pool holds it
    # read-write whenever this runs as a background thread.
    con = connect_retry(DB_PATH, read_only=False)
    try:
        teams = con.execute(
            "SELECT team_id, fotmob_team_id, team_name, league_key FROM team_logos "
            "WHERE team_id IS NOT NULL AND fotmob_team_id IS NOT NULL"
        ).fetchall()
    finally:
        con.close()

    # FotMob team id -> our team_id, for resolving fixture opponents (see
    # _extract_fixtures) without a second DB round-trip per club.
    fid_to_tid = {int(fid): int(tid) for tid, fid, _, _ in teams}

    auth = FotmobAuth()
    rows, squad_rows, result_rows, fixture_rows, seen_fixture_ids, ucl_fixture_rows, ok = \
        [], [], [], [], set(), [], 0
    for tid, fid, tname, league_key in teams:
        try:
            d = auth.get(f"/api/data/teams?id={int(fid)}")
            m = _extract(d)
        except Exception as e:  # noqa: BLE001
            print(f"  {tname}: failed ({repr(e)[:50]})")
            continue
        rows.append((int(tid), m["manager"], m["venue"], m["city"],
                     m["capacity"], m["opened"], m["surface"]))
        squad_rows.extend(_extract_squad(d, int(tid)))
        result_rows.extend(_extract_results(d, int(fid), int(tid)))
        for fx in _extract_fixtures(d, league_key, fid_to_tid):
            if fx[0] in seen_fixture_ids:          # shared fixture, already
                continue                           # seen from the other side
            seen_fixture_ids.add(fx[0])
            fixture_rows.append(fx)
        ucl_fixture_rows.extend(_extract_ucl_fixtures(d, int(fid), int(tid)))
        ok += 1
        time.sleep(RATE_LIMIT_SEC)

    # Every table below is dropped and rebuilt wholesale, so a run where FotMob
    # mostly failed (e.g. the Nov 2026 signing break) used to replace good data
    # with nothing -- empty squads, team pages, and no fixtures, which broke
    # Manager Career Mode and Season Sim sitewide. Keep the last good snapshot
    # unless nearly every club actually came back.
    if ok < 0.8 * len(teams):
        print(f"team info: only {ok}/{len(teams)} clubs fetched -- keeping previous "
              f"tables untouched.", flush=True)
        return

    con = connect_retry(DB_PATH, read_only=False)
    # One transaction for the whole rebuild: the old autocommitted DROP/CREATE/INSERT
    # sequence left team pages reading missing or empty tables for seconds each run.
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute("DROP TABLE IF EXISTS team_meta")
        con.execute("""CREATE TABLE team_meta
            (team_id BIGINT, manager VARCHAR, venue VARCHAR, city VARCHAR,
             capacity BIGINT, opened BIGINT, surface VARCHAR)""")
        if rows:
            con.executemany("INSERT INTO team_meta VALUES (?,?,?,?,?,?,?)", rows)

        con.execute("DROP TABLE IF EXISTS team_squad_fotmob")
        con.execute("""CREATE TABLE team_squad_fotmob
            (team_id BIGINT, fotmob_player_id BIGINT, player_name VARCHAR,
             position_group VARCHAR, shirt_number INTEGER, age INTEGER,
             nationality VARCHAR, goals INTEGER, assists INTEGER,
             yellow_cards INTEGER, red_cards INTEGER, injured BOOLEAN)""")
        if squad_rows:
            con.executemany(
                "INSERT INTO team_squad_fotmob VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", squad_rows)

        con.execute("DROP TABLE IF EXISTS team_results_fotmob")
        con.execute("""CREATE TABLE team_results_fotmob
            (team_id BIGINT, match_ts BIGINT, venue VARCHAR, opponent VARCHAR,
             gf INTEGER, ga INTEGER, result VARCHAR)""")
        if result_rows:
            con.executemany(
                "INSERT INTO team_results_fotmob VALUES (?,?,?,?,?,?,?)", result_rows)

        # Remaining league fixtures -- the input to the season Monte Carlo simulator
        # (see memory monte-carlo-season-sim) and to Manager Career Mode's matchday
        # grouping (webapp/career.py). One row per real fixture (deduped above),
        # both sides already resolved to our own team_id.
        con.execute("DROP TABLE IF EXISTS team_fixtures_fotmob")
        con.execute("""CREATE TABLE team_fixtures_fotmob
            (fotmob_match_id BIGINT, league_key VARCHAR,
             home_team_id BIGINT, away_team_id BIGINT, match_ts BIGINT)""")
        if fixture_rows:
            con.executemany(
                "INSERT INTO team_fixtures_fotmob VALUES (?,?,?,?,?)", fixture_rows)

        # Remaining Champions League league-phase fixtures, for the SAME Manager
        # Career Mode UCL track -- see _extract_ucl_fixtures. Anchored to our own
        # club only (team_id); the opponent is described by name+FotMob id since
        # most Champions League clubs have no team_logos/team_id entry at all.
        con.execute("DROP TABLE IF EXISTS team_ucl_fixtures_fotmob")
        con.execute("""CREATE TABLE team_ucl_fixtures_fotmob
            (fotmob_match_id BIGINT, team_id BIGINT, is_home BOOLEAN,
             opp_name VARCHAR, opp_fotmob_id BIGINT, match_ts BIGINT)""")
        if ucl_fixture_rows:
            con.executemany(
                "INSERT INTO team_ucl_fixtures_fotmob VALUES (?,?,?,?,?,?)", ucl_fixture_rows)

        # team_squad_fotmob above is a pure snapshot (dropped and rebuilt every run), so it can
        # never answer "who was out for a match six months ago" -- there's no history to add as
        # a feature to ml/train_match_outcome.py's historical Elo/form classifier. This table is
        # the fix, piggybacking on the FotMob calls this function already makes (no extra
        # scraping): one row per player per DAY, appended rather than replaced, so a real
        # longitudinal injury record accumulates for free as this refresher keeps running every
        # 6h. Once there's a season or so of it, a genuinely backtestable injury feature becomes
        # possible; today's live-only use (excluding injured players from the auto-XI a match
        # prediction is built from) is in webapp/live_feed_fotmob.py's _squad_units.
        con.execute("""CREATE TABLE IF NOT EXISTS team_injury_history
            (snapshot_date DATE, team_id BIGINT, fotmob_player_id BIGINT,
             player_name VARCHAR, injured BOOLEAN)""")
        today = date.today()
        con.execute("DELETE FROM team_injury_history WHERE snapshot_date = ?", [today])
        if squad_rows:
            con.executemany(
                "INSERT INTO team_injury_history VALUES (?,?,?,?,?)",
                [(today, r[0], r[1], r[2], r[11]) for r in squad_rows])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        con.close()
        raise

    n_mgr = sum(1 for r in rows if r[1])
    n_ven = sum(1 for r in rows if r[2])
    con.close()
    print(f"team_meta: {ok} teams ({n_mgr} with manager, {n_ven} with venue); "
          f"team_squad_fotmob: {len(squad_rows)} players; "
          f"team_results_fotmob: {len(result_rows)} finished matches; "
          f"team_fixtures_fotmob: {len(fixture_rows)} remaining league fixtures; "
          f"team_ucl_fixtures_fotmob: {len(ucl_fixture_rows)} remaining UCL fixtures; "
          f"team_injury_history: +{sum(1 for r in squad_rows if r[11])} injured today.")


if __name__ == "__main__":
    load_team_info()

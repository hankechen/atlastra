"""
Current-season team results + xG from FotMob -> `matches`, `team_match_stats`,
`team_season_stats` (same tables/shapes pipeline.load fills from Understat).

Why: Understat has no 2026/27 data at all, so every team-level feature that
reads these tables (league tables with xG/xPts, team form, team style,
projected table, season dropdowns) stopped at 2025/26. FotMob's league
endpoint lists every fixture + score, and one signed matchDetails call per
finished match gives xG and non-penalty xG for both sides.

- Incremental: a finished match whose team_match_stats rows already carry xG
  is never fetched again, so after the first run each refresh only costs one
  detail call per newly finished match.
- Ids: FotMob match ids (millions) are used as game_id; Understat game ids are
  < 100k, so the two never collide. A league-season Understat already covers
  is skipped entirely (no duplicate fixtures under two id schemes).
- PPDA / deep completions: FotMob has no equivalent -> NULL (readers already
  filter `ppda IS NOT NULL`).
- expected_points: Poisson on each side's xG (Understat's xPts idea).
- league_position: FotMob's official table (team_standings_fotmob), which
  applies head-to-head tiebreaks a points/GD sort can't.
- One transaction per run; a failed league fetch leaves that league alone.

    python -m pipeline.load_team_matches_fotmob
"""
import math
import sys
import time
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DB_PATH, FOTMOB_LEAGUE_IDS, DATAMB_SEASON
from analytics.queries import connect_retry
from pipeline.fotmob_auth import FotmobAuth

_auth = FotmobAuth()
DETAIL_SLEEP = 0.25
UNDERSTAT_MAX_ID = 1_000_000      # Understat game ids live far below this


def _season_code(matches: list) -> str | None:
    """'2627' from the earliest fixture date (seasons start Jul/Aug)."""
    dates = [m.get("status", {}).get("utcTime") for m in matches]
    dates = sorted(d for d in dates if d)
    if not dates:
        return None
    y = int(dates[0][:4])
    return f"{y % 100:02d}{(y + 1) % 100:02d}"


def _score(m: dict):
    s = (m.get("status") or {}).get("scoreStr") or ""
    try:
        h, a = (int(x.strip()) for x in s.split("-"))
        return h, a
    except ValueError:
        return None, None


def _xg(match_id: str):
    """(home_xg, away_xg, home_npxg, away_npxg) from matchDetails, or Nones."""
    d = _auth.get(f"/api/data/matchDetails?matchId={int(match_id)}")
    vals = {}
    try:
        groups = d["content"]["stats"]["Periods"]["All"]["stats"]
    except (KeyError, TypeError):
        return None, None, None, None
    for g in groups:
        for s in g.get("stats") or []:
            k, st = s.get("key"), s.get("stats")
            if k in ("expected_goals", "expected_goals_non_penalty") and st and st[0] is not None:
                vals.setdefault(k, st)
    def f(k, i):
        try:
            return float(vals[k][i])
        except (KeyError, TypeError, ValueError, IndexError):
            return None
    return f("expected_goals", 0), f("expected_goals", 1), \
        f("expected_goals_non_penalty", 0), f("expected_goals_non_penalty", 1)


def _xpts(xg_for, xg_against) -> float | None:
    """Expected points from independent Poisson goals with the two xGs as means."""
    if xg_for is None or xg_against is None:
        return None
    pf = [math.exp(-xg_for) * xg_for ** k / math.factorial(k) for k in range(11)]
    pa = [math.exp(-xg_against) * xg_against ** k / math.factorial(k) for k in range(11)]
    win = sum(pf[i] * pa[j] for i in range(11) for j in range(11) if i > j)
    draw = sum(pf[i] * pa[i] for i in range(11))
    return round(3 * win + draw, 4)


def _points(gf, ga):
    return 3 if gf > ga else 1 if gf == ga else 0


STANDINGS_SQL = """
    INSERT INTO team_season_stats
    SELECT * FROM (SELECT team_id, league_key, season, count(*),
           sum(CASE WHEN goals_for > goals_against THEN 1 ELSE 0 END),
           sum(CASE WHEN goals_for = goals_against THEN 1 ELSE 0 END),
           sum(CASE WHEN goals_for < goals_against THEN 1 ELSE 0 END),
           sum(goals_for), sum(goals_against), sum(goals_for) - sum(goals_against),
           round(sum(xg_for), 2), round(sum(xg_against), 2), sum(points),
           round(sum(expected_points), 2),
           row_number() OVER (PARTITION BY league_key, season
                              ORDER BY sum(points) DESC, sum(goals_for) - sum(goals_against) DESC,
                                       sum(goals_for) DESC)
    FROM team_match_stats
    WHERE goals_for IS NOT NULL AND season = ? AND league_key = ?
    GROUP BY team_id, league_key, season)
    ON CONFLICT DO UPDATE SET matches_played = EXCLUDED.matches_played, wins = EXCLUDED.wins,
        draws = EXCLUDED.draws, losses = EXCLUDED.losses, goals_for = EXCLUDED.goals_for,
        goals_against = EXCLUDED.goals_against, goal_difference = EXCLUDED.goal_difference,
        xg_for = EXCLUDED.xg_for, xg_against = EXCLUDED.xg_against, points = EXCLUDED.points,
        expected_points = EXCLUDED.expected_points, league_position = EXCLUDED.league_position
"""
# (upsert, then prune: DuckDB rejects DELETE + re-INSERT of the same key in one
# transaction -- see memory atomic-refreshes-dec12)


def refresh(max_details: int | None = None) -> int:
    con = connect_retry(DB_PATH, read_only=False)
    total_new = 0
    try:
        team_map = {int(f): int(t) for t, f in con.execute(
            "SELECT team_id, fotmob_team_id FROM team_logos "
            "WHERE team_id IS NOT NULL AND fotmob_team_id IS NOT NULL").fetchall()}
        for league_key, league_id in FOTMOB_LEAGUE_IDS.items():
            try:
                data = _auth.get(f"/api/data/leagues?id={league_id}")
                allm = (data.get("fixtures") or {}).get("allMatches") or []
            except Exception as e:                      # noqa: BLE001
                print(f"  ! {league_key}: league fetch failed ({type(e).__name__}) -- left as is")
                continue
            season = _season_code(allm)
            if not season:
                continue
            if season != DATAMB_SEASON:
                print(f"  ! {league_key}: FotMob season {season} != live {DATAMB_SEASON} -- skipped")
                continue
            if con.execute("SELECT count(*) FROM matches WHERE league_key = ? AND season = ? "
                           "AND game_id < ?", [league_key, season, UNDERSTAT_MAX_ID]).fetchone()[0]:
                print(f"  {league_key} {season}: Understat already covers it -- skipped")
                continue
            have_xg = {int(r[0]) for r in con.execute(
                "SELECT game_id FROM team_match_stats WHERE league_key = ? AND season = ? "
                "AND xg_for IS NOT NULL GROUP BY game_id HAVING count(*) = 2",
                [league_key, season]).fetchall()}

            match_rows, tms_rows, unmapped, fetched = [], [], set(), 0
            for m in allm:
                st = m.get("status") or {}
                if st.get("cancelled"):
                    continue
                hid, aid = (m.get("home") or {}).get("id"), (m.get("away") or {}).get("id")
                h_t, a_t = team_map.get(int(hid or 0)), team_map.get(int(aid or 0))
                if h_t is None or a_t is None:
                    unmapped.update(x["name"] for x, t in ((m["home"], h_t), (m["away"], a_t)) if t is None)
                    continue
                gid = int(m["id"])
                when = datetime.strptime(st["utcTime"][:19], "%Y-%m-%dT%H:%M:%S") if st.get("utcTime") else None
                finished = bool(st.get("finished")) and not st.get("awarded")
                hg, ag = _score(m) if finished else (None, None)
                if not finished or hg is None:
                    match_rows.append((gid, league_key, season, when, h_t, a_t, None, None, None, None, False))
                    continue
                hx = ax = hnp = anp = None
                if gid in have_xg:
                    r = con.execute("SELECT xg_for, xg_against, np_xg_for FROM team_match_stats "
                                    "WHERE game_id = ? AND is_home", [gid]).fetchone()
                    r2 = con.execute("SELECT np_xg_for FROM team_match_stats "
                                     "WHERE game_id = ? AND NOT is_home", [gid]).fetchone()
                    hx, ax, hnp, anp = r[0], r[1], r[2], (r2[0] if r2 else None)
                elif max_details is None or fetched < max_details:
                    try:
                        hx, ax, hnp, anp = _xg(m["id"])
                    except Exception:                   # noqa: BLE001
                        pass                            # keep the result, retry xG next run
                    fetched += 1
                    time.sleep(DETAIL_SLEEP)
                match_rows.append((gid, league_key, season, when, h_t, a_t, hg, ag, hx, ax, True))
                for is_home, t, o, gf, ga, xf, xa, npx in (
                        (True, h_t, a_t, hg, ag, hx, ax, hnp), (False, a_t, h_t, ag, hg, ax, hx, anp)):
                    tms_rows.append((gid, t, league_key, season, when, is_home, o, gf, ga, xf, xa,
                                     npx, _points(gf, ga), _xpts(xf, xa), None, None))

            con.execute("BEGIN TRANSACTION")
            try:
                if match_rows:
                    con.executemany("INSERT OR REPLACE INTO matches (game_id, league_key, season, match_date, "
                                    "home_team_id, away_team_id, home_goals, away_goals, home_xg, away_xg, "
                                    "is_result) VALUES (?,?,?,?,?,?,?,?,?,?,?)", match_rows)
                if tms_rows:
                    con.executemany("INSERT OR REPLACE INTO team_match_stats (game_id, team_id, league_key, "
                                    "season, match_date, is_home, opponent_team_id, goals_for, goals_against, "
                                    "xg_for, xg_against, np_xg_for, points, expected_points, ppda, "
                                    "deep_completions) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", tms_rows)
                con.execute(STANDINGS_SQL, [season, league_key])
                con.execute("""DELETE FROM team_season_stats WHERE season = ? AND league_key = ?
                               AND team_id NOT IN (SELECT team_id FROM team_match_stats
                                   WHERE season = ? AND league_key = ? AND goals_for IS NOT NULL)""",
                            [season, league_key, season, league_key])
                # official table order (head-to-head tiebreaks) where FotMob has it
                con.execute("""
                    UPDATE team_season_stats s SET league_position = f.position
                    FROM team_standings_fotmob f JOIN team_logos l ON l.fotmob_team_id = f.fotmob_team_id
                    WHERE l.team_id = s.team_id AND f.league_key = s.league_key
                      AND f.played = s.matches_played          -- only a table as fresh as ours
                      AND s.season = ? AND s.league_key = ?""", [season, league_key])
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            done = sum(1 for r in match_rows if r[-1])
            print(f"  {league_key} {season}: {done} results ({fetched} new xG fetches), "
                  f"{len(match_rows) - done} fixtures"
                  + (f"; unmapped clubs: {sorted(unmapped)}" if unmapped else ""))
            total_new += fetched
    finally:
        con.close()
    return total_new


if __name__ == "__main__":
    n = refresh()
    print(f"team matches (FotMob): {n} new xG fetches")

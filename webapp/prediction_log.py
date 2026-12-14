"""
Pre-match prediction log -- the raw material for judging the match models.

Every fixture the site predicts is logged ONCE, inside the last few hours before
kickoff and never after it, with exactly what the match page shows (the blended
H/D/A) plus each component (the Tactics Lab engine, the results-only ML model)
and both sides' Elo, so later evaluation can compare the blend against its parts
and against an Elo-only baseline. After full time the row is graded with the
real score. Rows are never updated except to add the result: a prediction that
could be revised after the fact would make the whole log worthless.

Separate sqlite file (like atlastra_users.sqlite): outside the DuckDB warehouse,
so warehouse rebuilds and its single-writer lock can't touch it.
"""
import math
import sqlite3
import threading
import time
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "predictions.sqlite"
LOG_WINDOW_S = 3 * 3600          # log when kickoff is at most this far away
GRADE_AFTER_S = int(2.5 * 3600)  # try grading once kickoff is this far in the past
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS prediction_log (
    match_id      INTEGER PRIMARY KEY,   -- FotMob match id
    competition   TEXT, comp_group TEXT,
    home TEXT, away TEXT, home_fotmob_id INTEGER, away_fotmob_id INTEGER,
    kickoff_ts    INTEGER NOT NULL,
    logged_ts     INTEGER NOT NULL,
    source        TEXT,                  -- fitted+ml / fitted / rating ...
    knockout      INTEGER,               -- 1 when P(draw) was forced to 0
    p_home REAL, p_draw REAL, p_away REAL,          -- what the site showed (blend)
    tac_home REAL, tac_draw REAL, tac_away REAL,    -- Tactics Lab / rating engine
    ml_home REAL, ml_draw REAL, ml_away REAL,       -- results-only ML model
    h_elo REAL, a_elo REAL,
    model_version TEXT,
    home_goals INTEGER, away_goals INTEGER, home_pens INTEGER, away_pens INTEGER,
    outcome TEXT,                        -- H / D / A on the scoreline
    graded_ts INTEGER
);
"""


def _con():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB_PATH), timeout=10)
    c.execute(SCHEMA)
    return c


def log_prediction(row: dict) -> bool:
    """Insert once; an existing row for the match is never overwritten. Refuses
    anything at or after kickoff. Returns True if a new row was written."""
    now = int(time.time())
    if not row.get("kickoff_ts") or now >= int(row["kickoff_ts"]):
        return False
    cols = ["match_id", "competition", "comp_group", "home", "away", "home_fotmob_id",
            "away_fotmob_id", "kickoff_ts", "source", "knockout", "p_home", "p_draw",
            "p_away", "tac_home", "tac_draw", "tac_away", "ml_home", "ml_draw", "ml_away",
            "h_elo", "a_elo", "model_version"]
    vals = [row.get(c) for c in cols] + [now]
    with _lock, _con() as c:
        cur = c.execute(f"INSERT OR IGNORE INTO prediction_log ({','.join(cols)}, logged_ts) "
                        f"VALUES ({','.join('?' * (len(cols) + 1))})", vals)
        return cur.rowcount == 1


def logged_ids(ids) -> set:
    ids = [int(i) for i in ids]
    if not ids:
        return set()
    with _lock, _con() as c:
        q = f"SELECT match_id FROM prediction_log WHERE match_id IN ({','.join('?' * len(ids))})"
        return {r[0] for r in c.execute(q, ids).fetchall()}


def ungraded(now: int | None = None) -> list:
    now = now or int(time.time())
    with _lock, _con() as c:
        return [r[0] for r in c.execute(
            "SELECT match_id FROM prediction_log WHERE graded_ts IS NULL AND kickoff_ts < ? "
            "ORDER BY kickoff_ts", [now - GRADE_AFTER_S]).fetchall()]


def grade(match_id: int, hg: int, ag: int, hp=None, ap=None) -> None:
    outcome = "H" if hg > ag else "A" if ag > hg else "D"
    with _lock, _con() as c:
        c.execute("UPDATE prediction_log SET home_goals=?, away_goals=?, home_pens=?, "
                  "away_pens=?, outcome=?, graded_ts=? WHERE match_id=? AND graded_ts IS NULL",
                  [hg, ag, hp, ap, outcome, int(time.time()), match_id])


def _brier(p, o):
    t = {"H": (1, 0, 0), "D": (0, 1, 0), "A": (0, 0, 1)}[o]
    return sum((pi - ti) ** 2 for pi, ti in zip(p, t))


def summary() -> dict:
    """Counts + a first Brier / log-loss read on graded league fixtures (knockouts
    excluded: their draw is forced to 0, a different question). The real
    evaluation lab builds on this table; this is the health check."""
    with _lock, _con() as c:
        n = c.execute("SELECT count(*), sum(graded_ts IS NOT NULL), min(logged_ts), "
                      "max(logged_ts) FROM prediction_log").fetchone()
        rows = c.execute("SELECT p_home,p_draw,p_away,tac_home,tac_draw,tac_away,ml_home,"
                         "ml_draw,ml_away,outcome FROM prediction_log WHERE outcome IS NOT NULL "
                         "AND coalesce(knockout,0)=0").fetchall()
    out = {"logged": n[0] or 0, "graded": n[1] or 0, "first_logged": n[2], "last_logged": n[3],
           "graded_non_knockout": len(rows), "models": {}}
    for name, sl in (("blend", slice(0, 3)), ("tactics", slice(3, 6)), ("ml", slice(6, 9))):
        ps = [(r[sl], r[9]) for r in rows if all(v is not None for v in r[sl])]
        if ps:
            br = sum(_brier(p, o) for p, o in ps) / len(ps)
            ll = -sum(math.log(max(1e-6, p["HDA".index(o)])) for p, o in ps) / len(ps)
            out["models"][name] = {"n": len(ps), "brier": round(br, 4), "log_loss": round(ll, 4)}
    return out

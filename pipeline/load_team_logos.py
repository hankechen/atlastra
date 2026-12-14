"""
Team crest IDs from FotMob -> table `team_logos`.

FotMob serves every club crest at a stable URL keyed by its team id:
    https://images.fotmob.com/image_resources/logo/teamlogo/<fotmob_team_id>.png
We already hit the league-table endpoint in scrape_fotmob_positions to discover
team ids; here we persist them. Each league's table gives {fotmob_id: name}; we
fuzzy-match that name to our canonical `teams` row (same league) so the crest is
keyed by our team_id. Player photos need no scrape -- player_enrichment already
carries fotmob_player_id (playerimages/<id>.png).

Run after the teams table exists (any time):  python -m pipeline.load_team_logos
"""
import sys
import unicodedata

import duckdb
from rapidfuzz import fuzz, process

try:
    from config import DB_PATH, FOTMOB_LEAGUE_IDS, FOCUS_SEASON, fotmob_season
    from pipeline.fotmob_auth import FotmobAuth
except ModuleNotFoundError:  # pragma: no cover
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config import DB_PATH, FOTMOB_LEAGUE_IDS, FOCUS_SEASON, fotmob_season
    from pipeline.fotmob_auth import FotmobAuth

MATCH_THRESHOLD = 78
# FotMob name -> our `teams.team_name`, for clubs the fuzzy matcher can't bridge
# (different language / legal name). Add here when the "unmatched" warning names one.
ALIASES = {
    "1. FC Köln": "FC Cologne",
}
# Unmatched clubs scoring >= this against ANY existing team are NOT auto-created
# (could be a naming mismatch -> duplicate team); they're reported for an alias.
NEW_TEAM_GUARD = 88
# words shared by many unrelated clubs -- not evidence of a naming mismatch
# ("Coventry City" vs "Manchester City")
_GENERIC = {"city", "united", "town", "real", "club", "sporting", "athletic", "atletico",
            "racing", "olympique", "borussia", "rovers", "wanderers", "county", "albion",
            "deportivo", "hotspur", "stade", "inter", "calcio", "sport", "1899", "1900"}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    # fold all punctuation (hyphens, &, .) to spaces so "Paris Saint-Germain"
    # tokenises the same as "Paris Saint Germain"
    s = "".join(c if (c.isalnum() or c.isspace()) else " " for c in s)
    for junk in (" fc", " cf", " afc", " calcio", " 1899"):
        s = s.replace(junk, " ")
    return " ".join(s.split())


def _team_table(auth: FotmobAuth, league_id: int, season: str) -> dict:
    yr = fotmob_season(season).replace("/", "%2F")
    lg = auth.get(f"/api/data/leagues?id={league_id}&season={yr}")
    return {t["id"]: t["name"] for t in lg["table"][0]["data"]["table"]["all"]}


def _alias_or_new(con, fname: str, league_key: str):
    """(team_id, team_name) for a FotMob club the fuzzy pass left unmatched:
    an explicit ALIAS, else a newly registered `teams` row for a club that has
    never been in our warehouse (promoted sides like Coventry, Elversberg) --
    unless it resembles ANY existing team, which is reported instead (likely a
    naming mismatch that needs an ALIASES entry, not a duplicate team)."""
    if fname in ALIASES:
        r = con.execute("SELECT team_id, team_name FROM teams WHERE team_name = ?",
                        [ALIASES[fname]]).fetchone()
        if r:
            return int(r[0]), r[1]
    r = con.execute("SELECT team_id, team_name FROM teams WHERE team_name = ?", [fname]).fetchone()
    if r:                                         # registered by an earlier run
        return int(r[0]), r[1]
    fn = _norm(fname)
    words = {w for w in fn.split() if len(w) >= 4} - _GENERIC
    close = []
    for (n,) in con.execute("SELECT team_name FROM teams").fetchall():
        nn = _norm(n)
        score = fuzz.token_set_ratio(fn, nn)
        # a shared real word ("Santander") or a near-identical string; plain
        # character overlap on short names ("Le Mans" vs "Lens") is not evidence
        if (words & ({w for w in nn.split() if len(w) >= 4} - _GENERIC)) or score >= NEW_TEAM_GUARD:
            close.append((n, score))
    if close:
        print(f"  ! {league_key}: '{fname}' unmatched but resembles {sorted(close, key=lambda c: -c[1])[:3]}"
              " -- add it to ALIASES")
        return None, None
    tid = con.execute("SELECT coalesce(max(team_id), 0) + 1 FROM teams").fetchone()[0]
    code = "".join(ch for ch in _norm(fname).upper() if ch.isalpha())[:3]
    con.execute("INSERT INTO teams (team_id, team_name, team_code, league_key) VALUES (?, ?, ?, ?)",
                [tid, fname, code, league_key])
    print(f"  + {league_key}: registered new club '{fname}' as team_id {tid}")
    return int(tid), fname


def load_team_logos(season: str = FOCUS_SEASON) -> None:
    con = duckdb.connect(str(DB_PATH))
    auth = FotmobAuth()
    rows = []
    for lk, lid in FOTMOB_LEAGUE_IDS.items():
        fm = _team_table(auth, lid, season)                       # {fotmob_id: name}
        ours = con.execute(
            "SELECT team_id, team_name FROM teams WHERE league_key = ?", [lk]).fetchall()
        norm_to_team = {_norm(n): (tid, n) for tid, n in ours}
        keys = list(norm_to_team)
        # GLOBAL best assignment: token_set handles subset names (Brighton in
        # "Brighton & Hove Albion"), but ties on token_set (Paris FC vs Paris
        # Saint-Germain both score 100 against each other once "FC" is stripped)
        # are broken by token_sort, which penalises length mismatch -> the exact
        # pair wins. Score = token_set*1000 + token_sort, claimed greedily by
        # descending score so each club takes its true counterpart, not a swap.
        cands = []
        for fid, fname in fm.items():
            fn = _norm(fname)
            for k in keys:
                setr = fuzz.token_set_ratio(fn, k)
                if setr >= MATCH_THRESHOLD:
                    cands.append((setr * 1000 + fuzz.token_sort_ratio(fn, k),
                                  setr, int(fid), fname, k))
        cands.sort(key=lambda c: -c[0])
        used_fm, used_k, matched = set(), set(), 0
        for _, setr, fid, fname, k in cands:
            if fid in used_fm or k in used_k:
                continue
            used_fm.add(fid); used_k.add(k)
            tid, tname = norm_to_team[k]
            matched += 1
            rows.append((tid, tname, fid, fname, lk, float(setr)))
        for fid, fname in fm.items():               # unmatched FotMob clubs
            if int(fid) in used_fm:
                continue
            tid, tname = _alias_or_new(con, fname, lk)
            if tid is not None:
                matched += 1
            rows.append((tid, tname, int(fid), fname, lk, 100.0 if tid is not None else 0.0))
        print(f"  {lk}: matched {matched}/{len(fm)} crests")

    # atomic swap: now also called from a server background thread, so live
    # requests joining team_logos must never see it missing/empty
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute("DROP TABLE IF EXISTS team_logos")
        con.execute("""CREATE TABLE team_logos
            (team_id BIGINT, team_name VARCHAR, fotmob_team_id BIGINT,
             fotmob_name VARCHAR, league_key VARCHAR, match_confidence DOUBLE)""")
        con.executemany("INSERT INTO team_logos VALUES (?,?,?,?,?,?)", rows)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    n = con.execute("SELECT COUNT(*) FROM team_logos WHERE team_id IS NOT NULL").fetchone()[0]
    con.close()
    print(f"team_logos: {n} crests linked to a team_id "
          f"({len(rows)} FotMob teams seen).")


if __name__ == "__main__":
    load_team_logos()

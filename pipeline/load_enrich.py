"""
Load FotMob enrichment Parquet into `player_enrichment`, resolving each FotMob
player to an Understat `player_id` by fuzzy (accent-folded) name matching,
scoped per league.

Safe to run even if no enrichment file exists yet -- it no-ops with a message.
Run after pipeline.scrape_enrich (and after the main load):
    python -m pipeline.load_enrich
"""
import sys
import unicodedata
import warnings

import duckdb
import pandas as pd
from rapidfuzz import fuzz, process

try:
    from config import DB_PATH, RAW_DIR, FOCUS_SEASON
except ModuleNotFoundError:  # pragma: no cover
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config import DB_PATH, RAW_DIR, FOCUS_SEASON

warnings.filterwarnings("ignore")

FOTMOB_RAW = RAW_DIR.parent / "fotmob"
MATCH_THRESHOLD = 80    # phase 1: min token_sort score to accept a name match
RECOVER_THRESHOLD = 90  # phase 2: min token_set score for leftover recovery

# columns in the parquet that map 1:1 into player_enrichment
ENRICH_COLS = [
    "big_chances_created", "big_chances_missed", "chances_created",
    "dribbles_completed", "tackles", "interceptions", "recoveries",
    "passes_completed", "duels_won", "dribbles_per90", "dribble_success_pct",
    "tackles_per90", "interceptions_per90", "recoveries_per90",
    "pass_accuracy_pct", "duels_won_pct", "fotmob_rating",
    "minutes_played", "matches_played",
]
INT_COLS = {"big_chances_created", "big_chances_missed", "chances_created",
            "dribbles_completed", "tackles", "interceptions", "recoveries",
            "passes_completed", "duels_won", "minutes_played", "matches_played"}


def _norm(name: str) -> str:
    """Lowercase + strip accents so 'Mbappé' and 'Mbappe' match."""
    s = unicodedata.normalize("NFKD", str(name))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return "".join(c for c in s.lower() if c.isalnum() or c == " ").strip()


def _val(v, col):
    if pd.isna(v):
        return None
    return int(round(float(v))) if col in INT_COLS else float(v)


def _name_compatible(a: str, b: str) -> bool:
    """Guard for phase-2 recovery: accept only when one name's tokens are a
    subset of the other (e.g. 'Ezri Konsa' vs 'Ezri Konsa Ngoyo') or the
    surnames match. Blocks spurious single-shared-token matches."""
    ta, tb = a.split(), b.split()
    if not ta or not tb:
        return False
    sa, sb = set(ta), set(tb)
    return sa <= sb or sb <= sa or ta[-1] == tb[-1]


def known_fotmob_ids(con, before_season: str) -> dict:
    """fotmob_player_id -> player_id, as established by seasons BEFORE
    `before_season`. Ids identify people; names don't: matching on names alone
    handed Malaga keeper Alfonso Herrero's season to Alfonso Pedraza (listed as
    just "Alfonso"), Sangare's to Mamadou Sarr, Lucchesi's to Lorenzo Lucca...

    Only trusted links (confidence >= RECOVER_THRESHOLD) count, one id per player
    and one player per id (most seasons, then most minutes), so an old weak match
    neither claims a player nor blocks a better one."""
    known, taken = {}, set()
    for fid, pid in con.execute(
            """SELECT fotmob_player_id, player_id FROM player_enrichment
               WHERE season < ? AND fotmob_player_id IS NOT NULL AND match_confidence >= ?
               GROUP BY 1, 2
               ORDER BY count(DISTINCT season) DESC, sum(COALESCE(minutes_played, 0)) DESC, 1, 2""",
            [before_season, RECOVER_THRESHOLD]).fetchall():
        fid, pid = int(fid), int(pid)
        if fid in known or pid in taken:
            continue
        known[fid] = pid
        taken.add(pid)
    return known


def id_conflict(fid, player_id: int, id_of: dict) -> bool:
    """True when player_id is already established under a DIFFERENT FotMob id."""
    return player_id in id_of and id_of[player_id] != fid


def same_person_name(ours: str, theirs: str) -> bool:
    """Do two _norm'd names read as one person's? Stricter than the fuzzy score,
    which gives 'Ramon Martinez' / 'Toni Martinez' 81. Used for weak matches that
    nothing else (club, minutes) backs up."""
    a, b = ours.split(), theirs.split()
    if not a or not b:
        return False
    # one name contained in the other ('Florentino' / 'Florentino Luis'), except
    # when OURS is the bare single name: that would swallow any namesake
    if set(b) <= set(a) or (len(a) > 1 and set(a) <= set(b)):
        return True
    if len(a) == 1 or len(b) == 1:
        return False
    x, y = sorted((a[-1], b[-1]), key=len)
    surname = x == y or (len(x) >= 4 and y.startswith(x))     # 'Alti' / 'Altimira'
    return surname and fuzz.ratio(a[0], b[0]) >= 60           # 'Naif' / 'Nayef'


def _mkrow(r, player_id, league_key, season, score):
    vals = [_val(getattr(r, c, None), c) for c in ENRICH_COLS]
    fid = int(r.fotmob_player_id) if pd.notna(r.fotmob_player_id) else None
    return (player_id, league_key, season, fid, float(score), *vals)


def _load_enrichment_frames() -> pd.DataFrame:
    """Concatenate every per-season player_enrichment_<season>.parquet."""
    files = sorted(FOTMOB_RAW.glob("player_enrichment_*.parquet"))
    if not files:
        return pd.DataFrame()
    frames = [pd.read_parquet(f) for f in files]
    fot = pd.concat(frames, ignore_index=True)
    # back-compat: older focus-only files had no season column
    if "season" not in fot.columns:
        fot["season"] = FOCUS_SEASON
    return fot


def _load_duels() -> pd.DataFrame:
    """Concatenate per-season duels files; tag season if absent."""
    files = sorted(FOTMOB_RAW.glob("player_duels_*.parquet"))
    frames = []
    for f in files:
        d = pd.read_parquet(f)
        if "season" not in d.columns:
            # filename is player_duels_<season>.parquet
            d["season"] = f.stem.rsplit("_", 1)[-1]
        frames.append(d)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def load_enrich() -> None:
    fot = _load_enrichment_frames()
    if fot.empty:
        print("No enrichment files found -- run `python -m pipeline.scrape_enrich` first. Skipping.")
        return

    duels = _load_duels()
    if not duels.empty:
        fot = fot.merge(duels, on=["fotmob_player_id", "season"], how="left")
        print(f"merged duels for {duels['duels_won'].notna().sum()} player-seasons")
    else:
        fot["duels_won"] = None
        fot["duels_won_pct"] = None
        print("no duels parquet yet -- run `python -m pipeline.scrape_duels` (duels will be NULL)")

    con = duckdb.connect(str(DB_PATH))

    # Understat players per (league, season), for scoped fuzzy matching.
    us = con.execute(
        """
        SELECT ps.player_id, p.player_name, ps.league_key, ps.season, sum(ps.minutes) AS minutes
        FROM player_season_stats ps JOIN players p USING(player_id)
        GROUP BY ALL
        """
    ).df()
    pools = {
        key: ([int(r.player_id) for r in g.itertuples()],
              [_norm(r.player_name) for r in g.itertuples()],
              [float(r.minutes or 0) for r in g.itertuples()])
        for key, g in us.groupby(["league_key", "season"])
    }

    rows, matched, recovered, unmatched = [], 0, 0, 0
    for (league_key, season), grp in fot.groupby(["league_key", "season"]):
        ids, names, mins = pools.get((league_key, season), ([], [], []))
        used, leftover = set(), []
        known = known_fotmob_ids(con, season)
        id_of = {pid: fid for fid, pid in known.items()}
        pool_ids = set(ids)

        def weak_ok(r, target, i):
            """A below-RECOVER_THRESHOLD name match needs similar minutes or a
            name that is clearly the same person's."""
            m = getattr(r, "minutes_played", None)
            close = pd.notna(m) and abs(float(m) - mins[i]) <= max(100, 0.15 * mins[i])
            return close or same_person_name(names[i], target)

        # --- phase 0: FotMob id already established in an earlier season ---
        todo = []
        for r in grp.itertuples():
            fid = int(r.fotmob_player_id) if pd.notna(r.fotmob_player_id) else None
            player_id = known.get(fid)
            if player_id in pool_ids and player_id not in used:
                used.add(player_id)
                matched += 1
                rows.append(_mkrow(r, player_id, league_key, season, 100.0))
            else:
                todo.append((r, fid))
        # --- phase 1: high-precision token_sort match (best per FotMob row) ---
        for r, fid in todo:
            target = _norm(getattr(r, "player_name", ""))
            if not target or not names:
                unmatched += 1
                continue
            best = process.extractOne(target, names, scorer=fuzz.token_sort_ratio)
            if not best or best[1] < MATCH_THRESHOLD:
                leftover.append((r, fid, target))
                continue
            player_id = ids[best[2]]
            # one FotMob row per player, and never a player known under another id
            if (player_id in used or id_conflict(fid, player_id, id_of)
                    or (best[1] < RECOVER_THRESHOLD and not weak_ok(r, target, best[2]))):
                leftover.append((r, fid, target))
                continue
            used.add(player_id)
            matched += 1
            rows.append(_mkrow(r, player_id, league_key, season, best[1]))

        # --- phase 2: recover leftovers via token_set (handles longer/shorter
        # name forms, e.g. 'Ezri Konsa' <-> 'Ezri Konsa Ngoyo'). Globally assign
        # by descending score so the strongest pairing wins each contested id. ---
        cands = []
        for r, fid, target in leftover:
            for i, ut in enumerate(names):
                if ids[i] in used or id_conflict(fid, ids[i], id_of):
                    continue
                score = fuzz.token_set_ratio(target, ut)
                if score >= RECOVER_THRESHOLD and _name_compatible(target, ut):
                    cands.append((score, id(r), r, ids[i]))
        cands.sort(key=lambda c: -c[0])
        claimed = set()
        for score, rid, r, player_id in cands:
            if rid in claimed or player_id in used:
                continue
            claimed.add(rid)
            used.add(player_id)
            recovered += 1
            rows.append(_mkrow(r, player_id, league_key, season, score))
        unmatched += len(leftover) - len(claimed)

    # only replace the seasons we actually have files for: prod carries no raw
    # FotMob history, so an unscoped DELETE there would wipe 2020/21-2025/26
    seasons = sorted(fot["season"].dropna().unique().tolist())
    con.execute(f"DELETE FROM player_enrichment WHERE source='fotmob' AND season IN "
                f"({','.join('?' * len(seasons))})", seasons)
    if rows:
        cols = "player_id, league_key, season, fotmob_player_id, match_confidence, " + ", ".join(ENRICH_COLS)
        ph = ",".join(["?"] * (5 + len(ENRICH_COLS)))
        con.executemany(
            f"INSERT OR REPLACE INTO player_enrichment ({cols}, source) VALUES ({ph}, 'fotmob')",
            rows,
        )
    con.close()
    print(f"player_enrichment: matched {matched} (token_sort>={MATCH_THRESHOLD}) "
          f"+ {recovered} recovered (token_set>={RECOVER_THRESHOLD}), unmatched {unmatched} "
          f"({len(fot)} FotMob rows across {fot['season'].nunique()} seasons).")


if __name__ == "__main__":
    load_enrich()

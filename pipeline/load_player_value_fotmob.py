"""
Market value WITH a range + contract end, for every rated player.

Transfermarkt (pipeline/scrape_transfermarkt.py) only ever gave the ~100 most
valuable players per league (all >= EUR15m) and now answers scrapers with a bot
challenge. FotMob's playerData carries SciSports' model valuation for everyone,
cheap players included, with SciSports' own lower/upper bound -- which is the
"value as a range" the recruitment shortlist needs -- plus the contract end date.

Scope: every player with a League or UCL rating in the live season (plus anyone
already in the table, so values stay fresh). Incremental: a player fetched within
MAX_AGE_DAYS is skipped, so the biweekly refresh only re-pulls stale rows.

Table player_value_fotmob(player_id PK, fotmob_player_id, value_eur, lower_eur,
upper_eur, value_date, source, contract_end, fetched_at, birth_date).

    python -m pipeline.load_player_value_fotmob [--all]
"""
import sys
import time
from datetime import datetime, timezone

import duckdb

try:
    from config import DB_PATH, DATAMB_SEASON
except ModuleNotFoundError:  # pragma: no cover
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config import DB_PATH, DATAMB_SEASON

from pipeline.fotmob_auth import FotmobAuth

MAX_AGE_DAYS = 12
SLEEP = 0.3

SCHEMA = """CREATE TABLE IF NOT EXISTS player_value_fotmob (
    player_id BIGINT PRIMARY KEY, fotmob_player_id BIGINT,
    value_eur DOUBLE, lower_eur DOUBLE, upper_eur DOUBLE, value_date VARCHAR,
    source VARCHAR, contract_end VARCHAR, fetched_at TIMESTAMP)"""
COLS = ("player_id, fotmob_player_id, value_eur, lower_eur, upper_eur, value_date, "
        "source, contract_end, fetched_at, birth_date")


def _parse(d: dict) -> dict:
    """Latest SciSports point (value + bounds) and the contract end date."""
    vals = [v for v in ((d.get("marketValues") or {}).get("values") or [])
            if v.get("value") is not None]
    last = max(vals, key=lambda v: v.get("date") or "") if vals else {}
    value = last.get("value")
    if value is None:                      # fall back to the info-box headline
        for i in d.get("playerInformation") or []:
            if i.get("title") == "Market value":
                value = (i.get("value") or {}).get("numberValue")
    bd = d.get("birthDate")
    if isinstance(bd, dict):
        bd = bd.get("utcTime")
    ce = d.get("contractEnd")
    if isinstance(ce, dict):
        ce = ce.get("utcTime")
    return {"value_eur": value, "lower_eur": last.get("lowerBound"),
            "upper_eur": last.get("upperBound"), "value_date": (last.get("date") or "")[:10] or None,
            "source": last.get("source") or ("fotmob" if value is not None else None),
            "contract_end": (ce or "")[:10] or None, "birth_date": (bd or "")[:10] or None}


def refresh(force: bool = False, limit: int | None = None) -> int:
    con = duckdb.connect(str(DB_PATH))
    con.execute(SCHEMA)
    con.execute("ALTER TABLE player_value_fotmob ADD COLUMN IF NOT EXISTS birth_date VARCHAR")
    # an id that changed was a corrected mismatch: the stored value is someone else's
    due = "" if force else f"""HAVING max(v.fetched_at) IS NULL
            OR max(v.fetched_at) < now() - INTERVAL {MAX_AGE_DAYS} DAY
            OR max(v.fotmob_player_id) <> max(e.fotmob_player_id)"""
    todo = con.execute(f"""
        WITH want AS (
            SELECT DISTINCT player_id FROM player_ratings_combined WHERE season = ?
            UNION SELECT player_id FROM player_value_fotmob)
        SELECT w.player_id, max(e.fotmob_player_id) AS fpid
        FROM want w JOIN player_enrichment e ON e.player_id = w.player_id
        LEFT JOIN player_value_fotmob v ON v.player_id = w.player_id
        WHERE e.fotmob_player_id IS NOT NULL
        GROUP BY w.player_id {due}
        ORDER BY w.player_id""", [DATAMB_SEASON]).fetchall()
    con.close()                            # don't hold the warehouse during the HTTP loop
    if limit:
        todo = todo[:limit]
    auth, rows, fails = FotmobAuth(), [], 0
    for i, (pid, fpid) in enumerate(todo, 1):
        try:
            r = _parse(auth.get(f"/api/data/playerData?id={int(fpid)}"))
            rows.append((int(pid), int(fpid), r["value_eur"], r["lower_eur"], r["upper_eur"],
                         r["value_date"], r["source"], r["contract_end"],
                         datetime.now(timezone.utc).replace(tzinfo=None), r["birth_date"]))
        except Exception as e:             # noqa: BLE001
            fails += 1
            if fails <= 5:
                print(f"  playerData {fpid}: {type(e).__name__} {str(e)[:80]}", flush=True)
            if fails >= 25 and fails > i // 2:
                print("  too many failures -- stopping (FotMob signing broken?)", flush=True)
                break
        if i % 100 == 0:
            print(f"  {i}/{len(todo)} fetched", flush=True)
        time.sleep(SLEEP)
    if rows:
        con = duckdb.connect(str(DB_PATH))
        con.execute(SCHEMA)
        con.execute("BEGIN TRANSACTION")
        con.execute("ALTER TABLE player_value_fotmob ADD COLUMN IF NOT EXISTS birth_date VARCHAR")
        con.executemany(f"""INSERT INTO player_value_fotmob ({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (player_id) DO UPDATE SET fotmob_player_id=excluded.fotmob_player_id,
              value_eur=excluded.value_eur, lower_eur=excluded.lower_eur,
              upper_eur=excluded.upper_eur, value_date=excluded.value_date,
              source=excluded.source, contract_end=excluded.contract_end,
              fetched_at=excluded.fetched_at, birth_date=excluded.birth_date""", rows)
        con.execute("COMMIT")
        n, nv = con.execute("SELECT count(*), count(value_eur) FROM player_value_fotmob").fetchone()
        con.close()
        print(f"player_value_fotmob: +{len(rows)} fetched ({fails} failed); "
              f"{n} rows, {nv} with a value.", flush=True)
    else:
        print(f"player_value_fotmob: nothing to fetch ({fails} failed).", flush=True)
    return len(rows)


if __name__ == "__main__":
    refresh(force="--all" in sys.argv)

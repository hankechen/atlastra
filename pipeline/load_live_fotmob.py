"""
Live matches + fixtures feed, sourced from FotMob (server-side, NO proxy).

SofaScore's api host hard-403s datacenter IPs, so its live feed can only be
scraped from a residential IP (the Mac push-ingest). FotMob does NOT datacenter-
block — its signed `/api/data/matches` endpoint returns `200` straight from the
EC2 box — so this rebuilds the same `live_matches` table from FotMob and can run
on the server 24/7 with no Mac and no proxy.

It writes the identical schema as pipeline/load_live.py (same DDL/COLS), so
SoccerDB.web_live() and the whole live UI work unchanged.

    python -m pipeline.load_live_fotmob        # one refresh
"""
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import DB_PATH, LIVE_DAYS_BACK, LIVE_DAYS_AHEAD
from analytics.queries import connect_retry
from pipeline.fotmob_auth import FotmobAuth
import pandas as pd
from pipeline.load_live import COLS, _setup   # reuse the live_matches schema + setup

# FotMob league primaryId -> (our key, display name, group). Names/groups match the
# SofaScore feed exactly so team_logo/fifa_rank lookups and live.js compRank agree.
COVERED = {
    77: ("WC", "FIFA World Cup", "International"),
    50: ("EURO", "UEFA EURO", "International"),
    44: ("COPA", "Copa América", "International"),
    # UEFA Nations League: one FotMob primaryId per DIVISION (A/B/C/D), each id
    # spanning all of that division's groups -- confirmed by pulling a real
    # matchday and seeing e.g. id 9808 carry League C's groups 1/2/3/4 together,
    # not a separate id per group. All four share one key/name so the live page
    # shows one "UEFA Nations League" section rather than four.
    9806: ("UNL", "UEFA Nations League", "International"),
    9807: ("UNL", "UEFA Nations League", "International"),
    9808: ("UNL", "UEFA Nations League", "International"),
    9809: ("UNL", "UEFA Nations League", "International"),
    42: ("UCL", "UEFA Champions League", "Champions League"),
    47: ("EPL", "Premier League", "Top 5 Leagues"),
    87: ("LALIGA", "La Liga", "Top 5 Leagues"),
    55: ("SERIEA", "Serie A", "Top 5 Leagues"),
    54: ("BUNDESLIGA", "Bundesliga", "Top 5 Leagues"),
    53: ("LIGUE1", "Ligue 1", "Top 5 Leagues"),
}
# qualifying leagues carry their own primaryId; map onto the parent comp and flag
# the round as "Qualification" so live.js's compLabel/compRank drop them lower.
QUAL = {
    10611: ("UCL", "UEFA Champions League", "Champions League"),   # UCL qualification
}

# knockout stage code -> readable round name
STAGE = {"final": "Final", "1/2": "Semi-final", "1/4": "Quarter-final",
         "1/8": "Round of 16", "1/16": "Round of 32", "1/32": "Round of 64"}

# National-team name -> ISO alpha-2 (for the flag emoji web_live renders). Covers the
# WC/EURO/Copa nations we surface; an unmapped nation just shows no flag (graceful).
NAT_ISO = {
    "USA": "US", "Canada": "CA", "Mexico": "MX", "Costa Rica": "CR", "Panama": "PA",
    "Honduras": "HN", "Jamaica": "JM", "Brazil": "BR", "Argentina": "AR", "Uruguay": "UY",
    "Colombia": "CO", "Chile": "CL", "Peru": "PE", "Ecuador": "EC", "Paraguay": "PY",
    "Venezuela": "VE", "Bolivia": "BO", "England": "GB-ENG", "Scotland": "GB-SCT",
    "Wales": "GB-WLS", "France": "FR", "Spain": "ES", "Portugal": "PT", "Germany": "DE",
    "Italy": "IT", "Netherlands": "NL", "Belgium": "BE", "Croatia": "HR", "Denmark": "DK",
    "Switzerland": "CH", "Austria": "AT", "Poland": "PL", "Ukraine": "UA", "Serbia": "RS",
    "Sweden": "SE", "Norway": "NO", "Czechia": "CZ", "Czech Republic": "CZ", "Turkey": "TR",
    "Türkiye": "TR", "Greece": "GR", "Hungary": "HU", "Romania": "RO", "Slovenia": "SI",
    "Slovakia": "SK", "Republic of Ireland": "IE", "Ireland": "IE", "Iceland": "IS",
    "Finland": "FI", "Albania": "AL", "Morocco": "MA", "Senegal": "SN", "Tunisia": "TN",
    "Algeria": "DZ", "Egypt": "EG", "Nigeria": "NG", "Ghana": "GH", "Cameroon": "CM",
    "Ivory Coast": "CI", "Côte d'Ivoire": "CI", "Mali": "ML", "South Africa": "ZA",
    "Japan": "JP", "South Korea": "KR", "Korea Republic": "KR", "Australia": "AU",
    "Iran": "IR", "Saudi Arabia": "SA", "Qatar": "QA", "Iraq": "IQ", "Uzbekistan": "UZ",
    "Jordan": "JO", "New Zealand": "NZ",
    # UEFA Nations League runs all 55 UEFA members, including the smaller nations
    # that never reach a WC/EURO/Copa field this dict was originally built for.
    "North Macedonia": "MK", "San Marino": "SM", "Belarus": "BY", "Faroe Islands": "FO",
    "Kazakhstan": "KZ", "Moldova": "MD", "Bulgaria": "BG", "Luxembourg": "LU",
    "Estonia": "EE", "Kosovo": "XK", "Israel": "IL", "Lithuania": "LT",
    "Azerbaijan": "AZ", "Gibraltar": "GI", "Andorra": "AD", "Georgia": "GE",
    "Northern Ireland": "GB-NIR", "Bosnia and Herzegovina": "BA", "Armenia": "AM",
    "Montenegro": "ME", "Latvia": "LV", "Cyprus": "CY", "Malta": "MT",
    "Liechtenstein": "LI", "Turkiye": "TR",  # FotMob's own spelling, no diacritic
}

_auth = FotmobAuth()


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _minute(st: dict):
    """Live clock minute from FotMob's liveTime (e.g. short '89’' / long '88:06').
    None at half-time / breaks (no liveTime while play is stopped)."""
    lt = st.get("liveTime") or {}
    for field in ("short", "long"):
        s = str(lt.get(field) or "")
        digits = ""
        for ch in s:
            if ch.isdigit():
                digits += ch
            elif digits:
                break
        if digits:
            return int(digits)
    return None


def _status(st: dict):
    """(status_type, status_desc) in the live_matches vocabulary."""
    reason = (st.get("reason") or {})
    if st.get("finished"):
        return "finished", reason.get("long") or "Full-Time"
    if st.get("started"):
        if st.get("ongoing"):
            return "inprogress", "In progress"
        return "inprogress", "Half-time"           # started, paused, not finished
    return "notstarted", reason.get("long") or "Not started"


def _map(m: dict, key: str, name: str, group: str, is_qual: bool):
    st = m.get("status") or {}
    if st.get("cancelled"):
        return None                                # postponed/cancelled -> drop
    eid = _int(m.get("id"))
    if eid is None:
        return None
    home, away = m.get("home") or {}, m.get("away") or {}
    stype, sdesc = _status(st)
    minute = _minute(st) if stype == "inprogress" else None
    hs, as_ = _int(home.get("score")), _int(away.get("score"))
    if stype not in ("finished", "inprogress"):         # scheduled games have no score
        hs = as_ = None                                 # (FotMob sends 0-0 for not-started)
    winner = None
    if stype == "finished" and hs is not None and as_ is not None:
        winner = 1 if hs > as_ else 2 if as_ > hs else 3
    round_name = "Qualification" if is_qual else STAGE.get(m.get("tournamentStage"))
    ts = m.get("timeTS")
    start_ts = int(ts / 1000) if ts else None
    intl = group == "International"
    hname, aname = home.get("name"), away.get("name")
    # COLS order: event_id, tournament_key/name/group, round_name, start_timestamp,
    # status_type/desc/minute, home_team/id/country, away_team/id/country,
    # home_score, away_score, home_pens, away_pens, winner_code, updated_at
    return (eid, key, name, group, round_name, start_ts, stype, sdesc, minute,
            hname, _int(home.get("id")), NAT_ISO.get(hname) if intl else None,
            aname, _int(away.get("id")), NAT_ISO.get(aname) if intl else None,
            hs, as_, None, None, winner, datetime.utcnow())


def fetch_rows() -> list:
    """All covered matches across the [today-BACK, today+AHEAD] window."""
    return _fetch_rows()[0]


def _page_match(m: dict) -> dict:
    """A public-page fixture -> the /api/data/matches match shape _map() reads
    (score from scoreStr, timeTS from utcTime)."""
    st = dict(m.get("status") or {})
    home, away = dict(m.get("home") or {}), dict(m.get("away") or {})
    sc = re.match(r"\s*(\d+)\s*-\s*(\d+)", st.get("scoreStr") or "")
    if sc:
        home["score"], away["score"] = int(sc.group(1)), int(sc.group(2))
    if st.get("started") and not st.get("finished"):
        st["ongoing"] = True          # pages carry no clock; treat started as in play
    ts = None
    try:
        ts = datetime.fromisoformat(st["utcTime"].replace("Z", "+00:00")).timestamp() * 1000
    except (KeyError, TypeError, ValueError):
        pass
    return {"id": m.get("id"), "home": home, "away": away, "status": st, "timeTS": ts,
            "tournamentStage": None}


def _fetch_rows() -> tuple:
    """(rows, n_failed_pages) for the [today-BACK, today+AHEAD] window, read from
    FotMob's public league pages (pipeline/fotmob_public.py explains why/how)."""
    from pipeline.fotmob_public import league_page
    rows, seen, failed = [], set(), 0
    today = date.today()
    lo = datetime.combine(today - timedelta(days=LIVE_DAYS_BACK), datetime.min.time()).timestamp()
    hi = datetime.combine(today + timedelta(days=LIVE_DAYS_AHEAD + 1), datetime.min.time()).timestamp()
    for lid, (key, name, group) in {**COVERED, **QUAL}.items():
        try:
            fx = (league_page(lid).get("fixtures") or {}).get("allMatches") or []
        except Exception as e:                     # noqa: BLE001
            print(f"  ! league {lid}: {type(e).__name__} {str(e)[:80]}", flush=True)
            failed += 1
            continue
        for raw in fx:
            m = _page_match(raw)
            if not m["timeTS"] or not (lo <= m["timeTS"] / 1000 < hi):
                continue
            row = _map(m, key, name, group, lid in QUAL)
            if row and row[0] not in seen:
                seen.add(row[0])
                rows.append(row)
    return _overlay_live(rows), failed


def _halfs_minute(halfs: dict):
    """Live minute from the match page's half start times ('dd.mm.yyyy HH:MM:SS',
    FotMob's CET). None at a break or when nothing is running."""
    from zoneinfo import ZoneInfo
    def t(k):
        v = (halfs or {}).get(k) or ""
        try:
            return datetime.strptime(v, "%d.%m.%Y %H:%M:%S").replace(
                tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
        except ValueError:
            return None
    now = datetime.now().timestamp()
    for start, end, base in (("secondExtraHalfStarted", None, 105), ("firstExtraHalfStarted",
                             "firstExtraHalfEnded", 90), ("secondHalfStarted", "secondHalfEnded", 45),
                             ("firstHalfStarted", "firstHalfEnded", 0)):
        s0 = t(start)
        if s0:
            if end and t(end):
                return None                      # that half is over -> a break
            return base + int((now - s0) // 60) + 1
    return None


def _overlay_live(rows: list) -> list:
    """Re-read every match that is in play (or past kickoff but still listed as
    not started -- the league page is CDN-cached) from its own public match page:
    current score, status and the live clock (liveTime, else from half start
    times). A few requests per cycle; failures leave the row as it was."""
    from pipeline.fotmob_public import page
    now = datetime.now().timestamp()
    out = []
    for r in rows:
        r = list(r)
        due = r[6] == "inprogress" or (r[6] == "notstarted" and r[5] and r[5] <= now <= r[5] + 4 * 3600)
        if due:
            try:
                pp = page(f"/match/{int(r[0])}", ttl=45)
                st = dict((pp.get("header") or {}).get("status") or {})
                teams = (pp.get("header") or {}).get("teams") or []
                if st.get("started") and not st.get("finished"):
                    st["ongoing"] = True
                stype, sdesc = _status(st)
                r[6], r[7] = stype, sdesc
                if stype == "inprogress":
                    r[8] = _minute(st) or _halfs_minute(st.get("halfs"))
                    if r[8] is None:
                        r[7] = "Half-time"
                if stype in ("inprogress", "finished") and len(teams) == 2:
                    r[15], r[16] = _int(teams[0].get("score")), _int(teams[1].get("score"))
                    if stype == "finished" and None not in (r[15], r[16]):
                        r[19] = 1 if r[15] > r[16] else 2 if r[16] > r[15] else 3
            except Exception as e:               # noqa: BLE001
                print(f"  ! live overlay {r[0]}: {type(e).__name__} {str(e)[:80]}", flush=True)
        out.append(tuple(r))
    return out


def _fetch_rows_api() -> tuple:
    """OLD: signed /api/data/matches (Turnstile-blocked since 2026-12-15; unused)."""
    rows, seen, failed = [], set(), 0
    today = date.today()
    for delta in range(-LIVE_DAYS_BACK, LIVE_DAYS_AHEAD + 1):
        d = today + timedelta(days=delta)
        try:
            data = _auth.get(f"/api/data/matches?date={d:%Y%m%d}")
        except Exception as e:                     # noqa: BLE001
            print(f"  ! {d}: {type(e).__name__} {str(e)[:80]}", flush=True)
            failed += 1
            continue
        for L in (data.get("leagues") or []):
            pid = L.get("primaryId")
            meta = COVERED.get(pid) or QUAL.get(pid)
            if not meta:
                continue
            key, name, group = meta
            for m in (L.get("matches") or []):
                row = _map(m, key, name, group, pid in QUAL)
                if row and row[0] not in seen:     # dedupe by event_id across dates
                    seen.add(row[0])
                    rows.append(row)
    return rows, failed


def refresh() -> tuple:
    """Rebuild live_matches from FotMob. Returns (n_rows, n_live).

    The swap runs in ONE transaction so readers never see a half-built table (the
    old DELETE-then-INSERT autocommitted the DELETE, so /api/live could read zero
    rows mid-refresh -- the canary's "live feed has never updated" false alarms).
    If any day's fetch failed, upsert only and keep existing rows rather than
    wiping matches we simply couldn't re-read this cycle."""
    rows, failed = _fetch_rows()
    if not rows:
        print(f"fotmob live: no rows fetched ({failed} page(s) failed) -- keeping existing feed",
              flush=True)
        return 0, 0
    con = connect_retry(DB_PATH, read_only=False)
    try:
        _setup(con)
        cols = ",".join(COLS)
        con.execute("BEGIN TRANSACTION")
        try:
            # explicit column list -> maps by name (the table's physical order has the
            # penalty columns appended at the end from an old ALTER; COLS differs)
            con.register("_live_new", pd.DataFrame(rows, columns=COLS))
            # upsert (DuckDB rejects delete+reinsert of the same key in one txn)
            assigns = ", ".join(f"{c}=excluded.{c}" for c in COLS if c != "event_id")
            con.execute(f"INSERT INTO live_matches ({cols}) SELECT {cols} FROM _live_new "
                        f"ON CONFLICT (event_id) DO UPDATE SET {assigns}")
            if not failed:   # full, clean fetch -> drop matches that left the window
                con.execute("DELETE FROM live_matches WHERE event_id NOT IN "
                            "(SELECT event_id FROM _live_new)")
            con.execute("COMMIT")
            con.unregister("_live_new")
        except Exception:
            con.execute("ROLLBACK")
            raise
    finally:
        con.close()
    n_live = sum(1 for r in rows if r[6] == "inprogress")
    return len(rows), n_live


if __name__ == "__main__":
    n, live = refresh()
    print(f"FotMob live refresh: {n} matches ({live} in-play)")

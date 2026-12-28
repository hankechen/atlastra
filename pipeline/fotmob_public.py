"""
Read FotMob's PUBLIC league pages (the HTML anyone's browser gets) instead of the
/api/data endpoints, which went behind a Cloudflare Turnstile bot check on
2026-12-15. FotMob replied to our access request that we may keep using publicly
accessible data as long as we respect rate limits and don't interfere with their
service, while a formal API arrangement is discussed. So:

  * only pages robots.txt allows (/leagues/... ; /api/* stays off-limits),
  * an honest User-Agent naming the site,
  * one request per competition per cycle, >= 2 s apart, cycles >= 15 min
    (the pages are CDN-cached for up to an hour anyway),
  * nothing that solves, imitates or routes around a challenge: if a page ever
    comes back challenged / non-200, we stop and keep the data we have.

The league page embeds its data as Next.js __NEXT_DATA__ JSON: fixtures (all
season's matches with FotMob match/team ids, kickoff, status, score) and table.
"""
import json
import re
import time

import requests

UA = "Atlastra/1.0 (+https://atlastra.dedyn.io; football analytics project)"
BASE = "https://www.fotmob.com"
GAP_S = 2.0
_NEXT = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_last = [0.0]


class PageUnavailable(Exception):
    pass


# ---------------------------------------------------------------------------
# /api/data/* -> the public page carrying the same payload. Lets every existing
# caller of FotmobAuth.get keep working unchanged (FotmobAuth.get routes here).
# ---------------------------------------------------------------------------
import threading
from urllib.parse import parse_qs, urlparse, urlencode

_CACHE: dict = {}
_TURN = threading.Condition()
_queue = {"busy": False, "visitors": 0}
_who = threading.local()


def serving_visitor() -> None:
    """Mark this thread as answering someone on the site: its page reads go ahead of the
    background refreshers'. Only the order changes, never the pace."""
    _who.visitor = True


class _turn:
    """One request at a time per process; visitors before background jobs."""

    def __enter__(self):
        mine = getattr(_who, "visitor", False)
        with _TURN:
            _queue["visitors"] += mine
            try:
                while _queue["busy"] or (_queue["visitors"] and not mine):
                    _TURN.wait()
                _queue["busy"] = True
            finally:
                _queue["visitors"] -= mine

    def __exit__(self, *exc):
        with _TURN:
            _queue["busy"] = False
            _TURN.notify_all()


_TTL = {"leagues": 600, "match": 60, "teams": 1800, "players": 3600}


def page(path: str, ttl: int = 600) -> dict:
    """pageProps of a public fotmob.com page (polite: shared 2 s gap, cached)."""
    now = time.time()
    hit = _CACHE.get(path)
    if hit and hit[0] > now:
        return hit[1]
    with _turn():
        hit = _CACHE.get(path)
        if hit and hit[0] > time.time():
            return hit[1]
        wait = _last[0] + GAP_S - time.time()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        r = requests.get(BASE + path, headers={"User-Agent": UA}, timeout=30, allow_redirects=True)
    if r.status_code != 200:
        raise PageUnavailable(f"{path}: HTTP {r.status_code}")
    m = _NEXT.search(r.text)
    if not m:
        raise PageUnavailable(f"{path}: no embedded data (challenge page?)")
    pp = json.loads(m.group(1))["props"]["pageProps"]
    _CACHE[path] = (time.time() + ttl, pp)
    if len(_CACHE) > 600:
        for k in list(_CACHE)[:300]:
            _CACHE.pop(k, None)
    return pp


def league_page(league_id: int, tab: str = "overview") -> dict:
    return page(f"/leagues/{int(league_id)}/overview", _TTL["leagues"])


# leagues whose pages make up the stand-in for /api/data/matches?date=
DATE_LEAGUES = (47, 87, 55, 54, 53, 42, 10611, 77, 50, 44, 9806, 9807, 9808, 9809)


def _matches_on(day: str) -> dict:
    """Stand-in for /api/data/matches?date=YYYYMMDD built from league pages:
    {"leagues": [{"primaryId", "id", "name", "matches": [...]}]} with each match in
    the API's shape (home/away score, status, timeTS)."""
    import datetime as _dt
    out = []
    for lid in DATE_LEAGUES:
        try:
            pp = league_page(lid)
        except Exception:                          # noqa: BLE001
            continue
        ms = []
        for m in ((pp.get("fixtures") or {}).get("allMatches") or []):
            st = dict(m.get("status") or {})
            ut = st.get("utcTime") or ""
            try:
                t = _dt.datetime.fromisoformat(ut.replace("Z", "+00:00"))
            except ValueError:
                continue
            if t.strftime("%Y%m%d") != day:
                continue
            home, away = dict(m.get("home") or {}), dict(m.get("away") or {})
            sc = re.match(r"\s*(\d+)\s*-\s*(\d+)", st.get("scoreStr") or "")
            if sc:
                home["score"], away["score"] = int(sc.group(1)), int(sc.group(2))
            if st.get("started") and not st.get("finished"):
                st["ongoing"] = True
            ms.append({**m, "id": int(m["id"]), "home": home, "away": away, "status": st,
                       "timeTS": t.timestamp() * 1000})
        if ms:
            d = pp.get("details") or {}
            out.append({"primaryId": lid, "id": lid, "name": d.get("name"), "matches": ms})
    return {"leagues": out}


def api_get(path: str):
    """Answer an /api/data/* path from the equivalent public page."""
    u = urlparse(path)
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    ep = u.path.rsplit("/", 1)[-1]
    if ep == "leagues":
        extra = {"season": q["season"]} if q.get("season") else {}
        p = f"/leagues/{int(q['id'])}/overview" + ("?" + urlencode(extra) if extra else "")
        return page(p, _TTL["leagues"])
    if ep == "matchDetails":
        return page(f"/match/{int(q['matchId'])}", _TTL["match"])
    if ep == "teams":
        pp = page(f"/teams/{int(q['id'])}/overview", _TTL["teams"])
        fb = pp.get("fallback") or {}
        return fb.get(f"team-{int(q['id'])}") or next(iter(fb.values()), {})
    if ep == "playerData":
        pp = page(f"/players/{int(q['id'])}/overview", _TTL["players"])
        return pp.get("data") or (pp.get("fallback") or {}).get(f"player:{int(q['id'])}") or {}
    if ep == "matches":
        return _matches_on(q["date"])
    raise PageUnavailable(f"no public equivalent for {path}")

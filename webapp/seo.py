"""
Search-engine plumbing for the Atlastra webapp (stdlib-only, no deps).

The frontend is JavaScript-rendered: every .html file ships an empty shell that
JS fills after fetching /api/*. Crawlers that don't run JS (and Google's first
indexing pass) therefore see a blank page with a generic <title> and no
description -- so nothing ranks and the long tail of player/team pages is never
even discovered (they live behind a JS search box, with no crawlable links).

This module fixes that without an SSR rewrite:
  * robots_txt()  -- crawl guidance + sitemap pointer
  * sitemap_xml() -- every player and team URL, generated from the warehouse so
                     Google can discover the pages it otherwise can't find
  * inject_head() -- rewrites each served HTML page's <head> with a real,
                     page-specific <title>, meta description, canonical URL and
                     Open Graph/Twitter cards. For a player/team page the copy is
                     built from that entity's actual stats, so the search snippet
                     is meaningful even before any JavaScript runs.

Everything derives from ONE canonical origin (SITE_URL) regardless of which host
served the request, so hits to the raw IP/sslip.io host don't fragment ranking
signals across duplicate URLs.
"""
import html
import os
import threading
import time
from urllib.parse import quote

from config import DB_PATH

# Canonical public origin. Every canonical link, sitemap entry and OG url points
# here no matter which host answered, consolidating SEO onto one domain. Override
# with ATLASTRA_SITE_URL when the domain changes (e.g. a real atlastra.com).
SITE_URL = (os.environ.get("ATLASTRA_SITE_URL") or "https://atlastra.duckdns.org").rstrip("/")
SITE_NAME = "Atlastra"

# Google Search Console's HTML-tag verification method wants exactly this meta tag
# on the home page (the "content" value it gives you when you add a URL-prefix
# property, WITHOUT the surrounding "google-site-verification=" prefix -- Search
# Console's copy-paste snippet already has the tag written out; take just the
# content="..." value from it). Unset until configured -- no-ops (tag omitted)
# rather than shipping an empty/placeholder tag that would fail verification.
GOOGLE_SITE_VERIFICATION = os.environ.get("ATLASTRA_GOOGLE_SITE_VERIFICATION")

# Per-page copy for the fixed (non-entity) pages. Title is the full <title>; the
# suffix " | Atlastra" is added automatically except on the home page.
PAGE_META = {
    "index.html": ("Atlastra — Football Intelligence",
        "Player ratings, scouting reports, live scores and analytics for Europe's "
        "top-5 leagues, the Champions League and the World Cup.", True),
    "players.html": ("Player Ratings & Profiles",
        "Browse Atlastra's 0–99 player ratings and profiles across Europe's top "
        "leagues — filter by position, club and form.", False),
    "teams.html": ("Team Ratings & Standings",
        "Team ratings, league standings and squad analysis for the top-5 European "
        "leagues and the Champions League.", False),
    "search.html": ("Search Players, Teams & Matches",
        "Search Atlastra for any player or team, or look up a head-to-head match "
        "between two sides.", False),
    "leaders.html": ("Stat Leaders",
        "This season's leaders for goals, assists and advanced metrics across "
        "Europe's top leagues.", False),
    "evaluation.html": ("Evaluation Lab: How Accurate Are Our Predictions?",
        "Atlastra's match predictions scored on thousands of unseen results against "
        "Elo and simple baselines, with a calibration curve.", False),
    "rankings.html": ("Player Rankings",
        "The top-rated players by position and league on Atlastra's rating engine.", False),
    "compare.html": ("Compare Players",
        "Compare any two players head-to-head across ratings, stats and play style.", False),
    "archetypes.html": ("Player Archetypes & Scouting Roles",
        "Explore scouting archetypes — find players who fit a role and see their "
        "closest stylistic matches.", False),
    "scout.html": ("Scouting Explorer",
        "Filter and shortlist players by role fit, stats and market value.", False),
    "recruit.html": ("Recruitment Shortlist",
        "Build a ranked transfer shortlist for any position: rating, role fit, value "
        "for money and age, with valuation ranges and contract dates.", False),
    "worldcup.html": ("World Cup Hub",
        "World Cup fixtures, results, bracket, standings and player ratings.", False),
    "ucl.html": ("Champions League Hub",
        "UEFA Champions League fixtures, results, bracket and player ratings back "
        "to 2008/09.", False),
    "live.html": ("Live Scores & Fixtures",
        "Live football scores and fixtures for the top-5 leagues, the Champions "
        "League and international tournaments.", False),
    "bestxi.html": ("Team of the Week & Best XI",
        "The best XI by Atlastra ratings, plus tournament teams of the week.", False),
    "trajectory.html": ("Risers & Fallers — Next-Season Projections",
        "Which players are projected to improve or decline next season, plus the "
        "measured aging curve by position.", False),
    "squadplan.html": ("Squad Planner — Where a Club Needs Signings",
        "Position-by-position squad gaps for any top-5 club, today and once the "
        "current squad has aged, with suggested targets.", False),
    "daily.html": ("Daily Football Challenge",
        "A new football puzzle every day: guess the player from their real stats "
        "and share your result.", False),
    "mystery.html": ("Guess the Player",
        "Guess the mystery footballer from their real season stats, club and "
        "position clues.", False),
    "guess.html": ("Guess the Rating",
        "How well do you know players? Guess their Atlastra 0–99 rating from "
        "their real stats.", False),
    "higherlower.html": ("Higher or Lower: Football Stats",
        "Higher or lower with real player stats from Europe's top leagues. How "
        "long can your streak go?", False),
    "draft.html": ("Draft Battle",
        "Draft a football XI from real rated players and battle another squad.", False),
    "predict.html": ("Score Predictor",
        "Predict scores for upcoming top-5 league and Champions League fixtures "
        "and compare with the model.", False),
    "styles.html": ("Team Playing Styles",
        "How every top-5 league club plays: possession, pressing, directness and "
        "chance creation, side by side.", False),
    "buildplayer.html": ("Build a Player",
        "Build your ideal footballer from real players' best attributes and see "
        "the rating it earns.", False),
}

# Private/per-user pages -> never indexed (also blocked in robots.txt).
NOINDEX_PAGES = {"admin.html", "profile.html", "card.html"}

# ---- warehouse-backed entity index (players + teams), cached ----------------
# Loaded once and refreshed on a long TTL: the underlying stats only change when
# the pipeline reruns, so a per-request DB hit would be pure waste. A player-name
# lookup on the hot path is then just a dict get.
_TTL = 6 * 3600
_lock = threading.Lock()
_cache = {"ts": 0.0, "players": {}, "teams": set(), "squads": {}, "aliases": {}, "taliases": {},
          "lastmod": None}

# Must match the server's own DB mode: DuckDB won't open the same file read-only in
# one handle while another holds it read-write, so a mismatch would fail the load
# and silently shrink the sitemap to just the static pages. server.configure() sets
# this from DB_READ_ONLY at startup; the read-only default suits standalone use.
_READ_ONLY = True


def configure(read_only: bool) -> None:
    """Align seo's warehouse connection with the server's DB mode (call at startup)."""
    global _READ_ONLY
    _READ_ONLY = read_only


def _refresh(force: bool = False) -> dict:
    now = time.time()
    with _lock:
        if not force and _cache["players"] and now - _cache["ts"] < _TTL:
            return _cache
    # short-lived connection, opened at most once per TTL, in the server's DB mode.
    players, teams, aliases, taliases = {}, set(), {}, {}
    try:
        from analytics.queries import SoccerDB
        with SoccerDB(read_only=_READ_ONLY) as db:
            # Full name from `players`, not datamb's own `player` column: datamb
            # abbreviates most names ("B. Saka"), which the profile API can't
            # resolve, so ~1,180 sitemap URLs were empty pages Google wouldn't index.
            rows = db.con.execute(
                "SELECT pl.player_name, f.player, f.team, f.main_position, f.rating, "
                "f.classification FROM v_player_profile_full f "
                "JOIN players pl USING(player_id) WHERE pl.player_name IS NOT NULL").fetchall()
            # datamb's club names ("Leeds United", "Olympique Marseille") aren't the
            # ones the team page resolves ("Leeds", "Marseille"), so 10 sitemap team
            # URLs were empty pages (Search Console "soft 404"). Map each datamb club
            # to the warehouse name most of its players' latest seasons sit under.
            tmap = dict(db.con.execute("""
                WITH t AS (SELECT ps.player_id, arg_max(tm.team_name, ps.season) tn
                           FROM player_season_stats ps JOIN teams tm USING(team_id)
                           GROUP BY 1)
                SELECT team, arg_max(tn, n) FROM (
                    SELECT f.team, t.tn, count(*) n FROM v_player_profile_full f
                    JOIN t USING(player_id) GROUP BY 1, 2) GROUP BY 1""").fetchall())
            # The profile gauge + directory card lead with the COMBINED league
            # rating; the summary must show the same number (it said 99 vs a 92 gauge).
            comb = dict(((n, (r, c)) for n, r, c in db.con.execute("""
                SELECT pl.player_name, arg_max(c.rating, c.season), arg_max(c.classification, c.season)
                FROM player_ratings_combined c JOIN players pl USING(player_id)
                WHERE c.scope = 'league' GROUP BY 1""").fetchall()))
        for name, short, team, pos, rating, cls in rows:
            if name in comb:
                rating, cls = comb[name]
            if tmap.get(team) and tmap[team] != team:
                taliases[team] = tmap[team]
            team = tmap.get(team) or team
            players[name] = {"team": team, "pos": pos, "rating": rating, "cls": cls}
            if short and short != name:
                aliases[short] = name
            if team:
                teams.add(team)
    except Exception:                                     # noqa: BLE001 -- SEO is best-effort
        pass
    try:
        lastmod = time.strftime("%Y-%m-%d", time.gmtime(os.path.getmtime(DB_PATH)))
    except OSError:
        lastmod = None
    squads: dict = {}
    for nm, p in sorted(players.items(), key=lambda kv: -(kv[1]["rating"] or 0)):
        if p["team"]:
            squads.setdefault(p["team"], []).append(nm)
    with _lock:
        _cache.update(ts=now, players=players, teams=teams, squads=squads, aliases=aliases,
                      taliases=taliases,
                      lastmod=lastmod)
        return _cache


# ---- robots.txt -------------------------------------------------------------
def robots_txt() -> bytes:
    """Allow crawling of pages, keep bots out of the JSON API and private areas,
    and point them at the sitemap."""
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        # Google renders our JS pages, and the renderer obeys robots.txt for the
        # fetch() calls too -- with all of /api/ blocked it saw every player/team
        # page as the same empty shell ("— — —", "Nothing to show here") and left
        # ~1,400 of them out of the index as thin/duplicate. Let it fetch the
        # read-only data those pages need; the AI/write endpoints stay blocked.
        "Allow: /api/player\n"
        "Allow: /api/team\n"
        "Allow: /api/availability\n"
        "Allow: /api/big_game\n"
        "Allow: /api/finishing\n"
        "Allow: /api/trajectory\n"
        "Allow: /api/value_model\n"
        "Allow: /api/search\n"
        "Disallow: /api/player_video\n"
        "Disallow: /admin.html\n"
        # private/per-user pages: keep Google from fetching them at all, so they
        # stop showing up as "Excluded by noindex" in Search Console
        "Disallow: /profile.html\n"
        "Disallow: /card.html\n"
        "Disallow: /t/\n"                     # share aliases; the page itself is crawlable
        f"\nSitemap: {SITE_URL}/sitemap.xml\n"
    )
    return body.encode()


# ---- sitemap.xml ------------------------------------------------------------
def _url(path: str, lastmod: str | None, priority: str) -> str:
    loc = html.escape(f"{SITE_URL}{path}", quote=False)
    lm = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
    return f"  <url><loc>{loc}</loc>{lm}<priority>{priority}</priority></url>"


def sitemap_xml() -> bytes:
    """Full URL set: the fixed pages plus every player and team page, so Google can
    discover the entity pages that have no crawlable inbound links."""
    c = _refresh()
    lm = c["lastmod"]
    urls = [_url("/", lm, "1.0")]
    for page in ("players.html", "teams.html", "search.html", "leaders.html",
                 "rankings.html", "evaluation.html", "archetypes.html", "compare.html", "scout.html", "recruit.html",
                 "worldcup.html", "ucl.html", "live.html", "bestxi.html",
                 "trajectory.html", "squadplan.html", "styles.html", "daily.html",
                 "mystery.html", "guess.html", "higherlower.html", "draft.html",
                 "predict.html", "buildplayer.html"):
        urls.append(_url("/" + page, lm, "0.8"))
    for name in sorted(c["players"]):
        urls.append(_url(f"/player.html?name={quote(name, safe='')}", lm, "0.6"))
    for team in sorted(c["teams"]):
        urls.append(_url(f"/team.html?name={quote(team, safe='')}", lm, "0.6"))
    doc = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           + "\n".join(urls) + "\n</urlset>\n")
    return doc.encode()


# ---- per-page <head> injection ----------------------------------------------
def _meta_block(title: str, desc: str, canonical: str, noindex: bool) -> str:
    """The tags injected before </head>: description, canonical, robots, Open Graph
    and Twitter card. Title is swapped separately."""
    t, d = html.escape(title), html.escape(desc)
    can = html.escape(canonical, quote=True)
    img = html.escape(f"{SITE_URL}/favicon.svg", quote=True)
    tags = [f'<meta name="description" content="{d}">',
            f'<link rel="canonical" href="{can}">']
    if GOOGLE_SITE_VERIFICATION:
        tags.append(f'<meta name="google-site-verification" content="{html.escape(GOOGLE_SITE_VERIFICATION, quote=True)}">')
    if noindex:
        tags.append('<meta name="robots" content="noindex, follow">')
    tags += [
        '<meta property="og:type" content="website">',
        f'<meta property="og:site_name" content="{SITE_NAME}">',
        f'<meta property="og:title" content="{t}">',
        f'<meta property="og:description" content="{d}">',
        f'<meta property="og:url" content="{can}">',
        f'<meta property="og:image" content="{img}">',
        '<meta name="twitter:card" content="summary">',
        f'<meta name="twitter:title" content="{t}">',
        f'<meta name="twitter:description" content="{d}">',
    ]
    return "".join(tags)


def _entity_meta(page: str, query: dict) -> tuple[str, str] | None:
    """(title, description) for a player/team page built from real stats, or None
    if this isn't an entity page (falls back to the page default)."""
    name = (query.get("name") or [""])[0]
    if page == "player.html" and name:
        p = _refresh()["players"].get(name)
        if p:
            role = f"{name}, {p['pos']}" if p["pos"] else name
            club = f" for {p['team']}" if p["team"] else ""
            rat = f" Atlastra rating {p['rating']}" if p["rating"] is not None else ""
            cls = f" ({p['cls']})" if p["cls"] else ""
            title = f"{name}{(' — ' + p['team']) if p['team'] else ''}"
            desc = (f"{role}{club}.{rat}{cls}. Season stats, scouting report, "
                    f"market value, play style and similar players on Atlastra.")
            return title, desc
        return name, (f"{name} — player profile, ratings, stats and scouting report "
                      f"on Atlastra.")
    if page == "team.html" and name:
        return (f"{name} — Squad & Ratings",
                f"{name} squad ratings, league standing, form and performance "
                f"analysis on Atlastra.")
    if page == "blogpost.html":
        slug = (query.get("slug") or [""])[0]
        if slug:
            try:
                from webapp.blog import get_post
                r = get_post(slug)
            except Exception:                                 # noqa: BLE001 -- SEO is best-effort
                r = {"available": False}
            if r.get("available"):
                p = r["post"]
                title = p.get("title") or slug
                desc = p.get("subtitle") or f"{title} on Atlastra."
                return title, desc
    return None


def _own_title(text: str) -> str | None:
    """The page's own shipped <title>, for pages with no PAGE_META entry. Without
    this, inject_head's old fallback replaced a real, page-specific title (e.g.
    "Atlastra — Tactics Lab") with the same generic "Atlastra | Atlastra" on
    every uncovered page -- a real regression caught by diffing local vs. prod
    titles across all 44 pages (tactics/value/dnamap/predict/biggame/draft/
    mystery/guess/higherlower/daily/findnext/blog/buildplayer/highlights/admin/
    ask/offline/match/blogpost/profile/styles/card all affected, several of them
    NOT noindexed so it was actively hurting search snippets too). Strips the
    "Atlastra — " prefix every page shell already uses, since the caller
    re-appends " | Atlastra" as a suffix instead."""
    lo = text.lower()
    i, j = lo.find("<title"), lo.find("</title>")
    if not (0 <= i < j):
        return None
    k = text.find(">", i)
    if k < 0 or k >= j:
        return None
    raw = html.unescape(text[k + 1:j]).strip()
    for sep in (" — ", " - "):
        if raw.lower().startswith("atlastra" + sep):
            return raw[len("atlastra" + sep):].strip() or None
    return raw if raw and raw.lower() != "atlastra" else None


def inject_head(body: bytes, page: str, query: dict, req_path: str) -> bytes:
    """Rewrite a served HTML page's <title> and inject SEO meta tags. Best-effort:
    any failure returns the original bytes unchanged."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return body
    ent = _entity_meta(page, query)
    if ent:
        raw_title, desc = ent
        noindex = False
    else:
        meta = PAGE_META.get(page)
        if meta:
            raw_title, desc, _home = meta
        else:                 # no registry entry -> keep the page's own title
            raw_title = _own_title(text) or SITE_NAME
            desc = PAGE_META["index.html"][1]
        noindex = page in NOINDEX_PAGES
    is_home = bool(PAGE_META.get(page, (None, None, False))[2])
    title = raw_title if is_home else f"{raw_title} | {SITE_NAME}"

    # canonical: home -> origin; entity pages keep their ?name= so each is distinct;
    # everything else is the bare page path (drops tracking/query noise).
    if page == "index.html":
        canonical = SITE_URL + "/"
    elif ent:
        qkey = "slug" if page == "blogpost.html" else "name"
        canonical = f"{SITE_URL}/{page}?{qkey}={quote((query.get(qkey) or [''])[0], safe='')}"
    else:
        canonical = f"{SITE_URL}/{page}"

    block = _meta_block(title, desc, canonical, noindex)
    esc_title = html.escape(title)
    # swap the existing <title>…</title> (present on every page), else prepend one.
    lo = text.lower()
    i, j = lo.find("<title"), lo.find("</title>")
    if 0 <= i < j:
        j += len("</title>")
        text = text[:i] + f"<title>{esc_title}</title>" + text[j:]
    k = text.lower().find("</head>")
    if k >= 0:
        text = text[:k] + block + text[k:]
    if ent and page in ("player.html", "team.html"):
        text = _inject_summary(text, page, query)
    elif page in ("players.html", "teams.html"):
        text = _inject_directory(text, page)
    return text.encode("utf-8")


# ---- server-rendered summary for entity pages --------------------------------
# Everything on a player/team page is drawn by JS from /api/ calls, so the raw
# HTML Google downloads had no player-specific text and no links between pages
# (it only found player URLs through the sitemap, which it treats as a weak
# signal). This puts a short real-data paragraph, schema.org JSON-LD and plain
# <a> links to the club / squad into the HTML itself.
def _plink(name: str) -> str:
    return (f'<a href="/player.html?name={quote(name, safe="")}">{html.escape(name)}</a>')


def _tlink(team: str) -> str:
    return (f'<a href="/team.html?name={quote(team, safe="")}">{html.escape(team)}</a>')


def _entity_summary(page: str, query: dict) -> tuple[str, dict] | None:
    name = (query.get("name") or [""])[0]
    if not name:
        return None
    c = _refresh()
    if page == "player.html":
        p = c["players"].get(name)
        if not p:
            return None
        bits = [f"{html.escape(name)}"]
        if p["pos"]:
            bits.append(f" plays {html.escape(str(p['pos']))}")
        if p["team"]:
            bits.append(f" for {_tlink(p['team'])}")
        txt = "".join(bits) + "."
        if p["rating"] is not None:
            txt += f" Atlastra rating: {p['rating']}"
            txt += f" ({html.escape(str(p['cls']))})." if p["cls"] else "."
        mates = [m for m in c["squads"].get(p["team"], []) if m != name][:8]
        if mates:
            txt += " Teammates: " + ", ".join(_plink(m) for m in mates) + "."
        ld = {"@context": "https://schema.org", "@type": "Person", "name": name,
              "url": f"{SITE_URL}/player.html?name={quote(name, safe='')}"}
        if p["team"]:
            ld["memberOf"] = {"@type": "SportsTeam", "name": p["team"],
                              "url": f"{SITE_URL}/team.html?name={quote(p['team'], safe='')}"}
        return txt, ld
    if page == "team.html":
        squad = c["squads"].get(name)
        if not squad:
            return None
        txt = (f"{html.escape(name)} squad on Atlastra: " +
               ", ".join(_plink(m) for m in squad[:30]) + ".")
        ld = {"@context": "https://schema.org", "@type": "SportsTeam", "name": name,
              "sport": "Soccer", "url": f"{SITE_URL}/team.html?name={quote(name, safe='')}",
              "athlete": [{"@type": "Person", "name": m} for m in squad[:30]]}
        return txt, ld
    return None


def _inject_summary(text: str, page: str, query: dict) -> str:
    try:
        r = _entity_summary(page, query)
    except Exception:                                     # noqa: BLE001 -- SEO is best-effort
        r = None
    if not r:
        return text
    import json
    txt, ld = r
    ld_tag = ('<script type="application/ld+json">' +
              json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>")
    k = text.lower().find("</head>")
    if k >= 0:
        text = text[:k] + ld_tag + text[k:]
    k = text.lower().rfind("</main>")
    if k >= 0:
        text = text[:k] + f'<p class="seo-about muted">{txt}</p>' + text[k:]
    return text


def player_redirect(name: str) -> str | None:
    """Full-name URL for an old abbreviated player link ("B. Saka" -> "Bukayo Saka"),
    or None. The sitemap listed the short forms for months, so Google still has them."""
    full = _refresh()["aliases"].get(name)
    if not full or name in _cache["players"]:
        return None
    return f"/player.html?name={quote(full, safe='')}"


def _inject_directory(text: str, page: str) -> str:
    """Plain-HTML A–Z index on the Players / Teams directory pages, so every
    profile is one normal link away from a page Google already indexes, instead
    of reachable only through the sitemap or JS-drawn lists."""
    try:
        c = _refresh()
        if page == "teams.html":
            items = sorted(c["teams"])
            body = "All clubs: " + ", ".join(_tlink(t) for t in items) + "."
        else:
            items = sorted(c["players"])
            body = "All players A–Z: " + ", ".join(_plink(n) for n in items) + "."
    except Exception:                                     # noqa: BLE001
        return text
    if not items:
        return text
    k = text.lower().rfind("</main>")
    if k < 0:
        return text
    label = "All clubs A–Z" if page == "teams.html" else "All players A–Z"
    return (text[:k] + f'<details class="seo-about muted"><summary>{label}</summary>'
            f'<p>{body}</p></details>' + text[k:])


def team_redirect(name: str) -> str | None:
    """Warehouse-name URL for an old datamb-spelled team link ("Leeds United" ->
    "Leeds"); those were in the sitemap and rendered empty (soft 404)."""
    c = _refresh()
    full = c["taliases"].get(name)
    if not full or name in c["teams"]:
        return None
    return f"/team.html?name={quote(full, safe='')}"

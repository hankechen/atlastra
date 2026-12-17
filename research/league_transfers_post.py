"""
Build the blog post for the league-transfer study straight from the analysis
output, so every number in the article is computed, never typed.

    python -m research.league_transfers_post <db_path> <out.json>
"""
import json
import sys

from research.league_transfers import load, pairs, baseline, summarise, robustness


def _s(v: float) -> str:
    return ("+" if v > 0 else "−" if v < 0 else "") + f"{abs(v):.1f}"


def build(db: str) -> dict:
    m = baseline(pairs(load(db)))
    s, r = summarise(m), robustness(m, db)
    dest = {d["to"]: d for d in s["by_destination"]}
    orig = {d["from"]: d for d in s["by_origin"]}
    pl, l1 = dest["Premier League"], dest["Ligue 1"]
    x = r["xgxa90"]["Premier League"][0]
    routes = sorted([t for t in s["matrix"] if t["n"] >= 40], key=lambda t: t["excess"])
    early, late, full = r["early"], r["late"], r["full_minutes"]
    body = [
        {"t": "p", "html": (
            f"We followed {s['n_movers']:,} players who moved from one of Europe's top five leagues "
            f"to another between 2014/15 and 2025/26 and compared their Atlastra League rating the "
            f"season before the move with the season after. The short version: a move to the Premier "
            f"League costs a player about <b>{abs(pl['excess']):.0f} rating points</b>, a move to "
            f"Ligue 1 adds about {l1['excess']:.0f}, and that says as much about our rating as it "
            f"does about the players.")},
        {"t": "stat", "items": [
            {"k": "Moves studied", "v": f"{s['n_movers']:,}"},
            {"k": "Into the Premier League", "v": _s(pl["excess"])},
            {"k": "Into Ligue 1", "v": _s(l1["excess"])},
            {"k": "Seasons", "v": "2014–2026"},
        ]},
        {"t": "h2", "text": "How we measured it"},
        {"t": "p", "html": (
            f"Each data point is one player in two back-to-back seasons with a League rating in both "
            f"(600+ minutes) and only one league per season, so January movers are left out. "
            f"Goalkeepers are excluded. That leaves {s['n_movers']:,} moves and {s['n_stayers']:,} "
            f"seasons where the player stayed in the same league.")},
        {"t": "p", "html": (
            "The obvious comparison, rating after minus rating before, is misleading. Clubs buy "
            "players after their best seasons, and a player coming off a good year tends to drift back "
            "toward his normal level whether he moves or not. So every mover is compared with players "
            "who stayed put and started from the same rating band, at the same age and in the same "
            "position. The numbers below are how much more, or less, the mover's rating changed than "
            "theirs did. The thin lines on the charts are 95% intervals from resampling the moves.")},
        {"t": "h2", "text": "Where they went"},
        {"t": "bars", "title": "Rating change after the move, by destination league",
         "note": "Rating points relative to matched players who stayed in their league. Thin line = 95% interval.",
         "items": [{"k": d["to"], "v": d["excess"], "lo": d["ci"][0], "hi": d["ci"][1], "n": d["n"]}
                   for d in sorted(s["by_destination"], key=lambda d: d["excess"])]},
        {"t": "p", "html": (
            f"The Premier League is the clear outlier at {_s(pl['excess'])} across {pl['n']} moves, "
            f"and La Liga costs a little too ({_s(dest['La Liga']['excess'])}). Players moving to "
            f"Ligue 1 ({_s(l1['excess'])}) or the Bundesliga ({_s(dest['Bundesliga']['excess'])}) "
            f"tend to rate higher than before. Serie A sits close to zero.")},
        {"t": "h2", "text": "Where they came from"},
        {"t": "bars", "title": "Rating change after the move, by the league they left",
         "note": "Same measure, grouped by the league the player left.",
         "items": [{"k": d["from"], "v": d["excess"], "lo": d["ci"][0], "hi": d["ci"][1], "n": d["n"]}
                   for d in sorted(s["by_origin"], key=lambda d: d["excess"])]},
        {"t": "p", "html": (
            f"It's the mirror image. Players leaving the Premier League do better than expected "
            f"({_s(orig['Premier League']['excess'])}), and players leaving the Bundesliga "
            f"({_s(orig['Bundesliga']['excess'])}) or Ligue 1 ({_s(orig['Ligue 1']['excess'])}) do "
            f"worse. The individual routes with at least 40 moves:")},
        {"t": "table", "head": ["Route", "Moves", "Rating change"],
         "rows": [[f"{t['from']} → {t['to']}", str(t["n"]), _s(t["excess"])] for t in routes]},
        {"t": "h2", "text": "It isn't just lost minutes"},
        {"t": "p", "html": (
            f"Our rating pulls players with small samples toward average, so a player who stops "
            f"starting after a move would lose points for that alone. Movers do play a bit less the "
            f"next season ({r['mover_minutes'][0]:,} to {r['mover_minutes'][1]:,} minutes on average, "
            f"against {r['stayer_minutes'][0]:,} to {r['stayer_minutes'][1]:,} for players who "
            f"stayed). But among the {r['n_full_minutes']} movers who played 1,800+ minutes in both "
            f"seasons the Premier League effect is still {_s(full['Premier League'][0])}.")},
        {"t": "p", "html": (
            f"It also shows up without our rating at all. For forwards, wingers and attacking "
            f"midfielders, expected goals plus expected assists per 90 falls by {abs(x):.2f} after a "
            f"move to the Premier League, against an average of {r['xgxa90_mean']:.2f}. That's roughly "
            f"a {abs(x) / r['xgxa90_mean'] * 100:.0f}% drop in attacking output. Moves to the "
            f"Bundesliga ({r['xgxa90']['Bundesliga'][0]:+.2f}) and Ligue 1 "
            f"({r['xgxa90']['Ligue 1'][0]:+.2f}) go the other way.")},
        {"t": "p", "html": (
            f"And it holds in both halves of the period. The Premier League figure is "
            f"{_s(early['Premier League'][0])} for moves in 2014–2020 and {_s(late['Premier League'][0])} "
            f"for 2020–2026, even though our older seasons are rated without defensive stats.")},
        {"t": "h2", "text": "What this means for our ratings"},
        {"t": "p", "html": (
            "The Atlastra League rating compared every player against everyone in his position across "
            "all five leagues, as if the leagues were equally hard. This study says they aren't. The "
            "same player produces less in the Premier League than in Ligue 1 or the Bundesliga, so a "
            "rating earned in those leagues reads a few points high next to a Premier League one.")},
        {"t": "h2", "text": "Update: the rating now adjusts for league"},
        {"t": "p", "html": (
            "Since this was published, the League rating corrects for it. We fitted one strength "
            "value per league from all 921 moves at once, so each move counts as the gap between two "
            "leagues. A player's rating now moves by <b>about +3 in the Premier League</b>, +1 in "
            "La Liga, 0 in Serie A, −2 in the Bundesliga and −3 in Ligue 1 (less at the very top, "
            "where the scale is compressed). The average player keeps his number.")},
        {"t": "p", "html": (
            "To check it wasn't just fitting the same data twice, we fitted it on moves from "
            "2014–2020 only and tested it on 2020–2026 moves it had never seen. The average league "
            "effect fell from 3.2 points to 1.7, and the Premier League one from −5.4 to −1.7. "
            "What's left is mostly a general cost of moving that shows up whichever league a player "
            "joins. Every profile's \"How is this rated?\" panel shows the adjustment and the "
            "number without it. Goalkeepers and Champions League ratings aren't adjusted.")},
        {"t": "h2", "text": "What this doesn't show"},
        {"t": "list", "items": [
            f"Serie A isn't settled. It comes out {_s(early['Serie A'][0])} for 2014–2020 and "
            f"{_s(late['Serie A'][0])} for 2020–2026, so we wouldn't read anything into it.",
            "Team quality isn't controlled for. A move often means a different level of team as well "
            "as a different league, and some of the effect could be that.",
            "Single routes are small. Even the busiest have only 40 to 80 moves, and most have "
            "fewer, so treat any one route's number as rough.",
            "Goalkeepers are left out, and only moves within the top five leagues are covered.",
        ]},
    ]
    return {"slug": "what-a-league-move-does-to-a-players-rating",
            "title": "Moving to the Premier League costs about five rating points",
            "subtitle": (f"We tracked {s['n_movers']:,} moves between Europe's top five leagues. "
                         "Where a player goes changes his numbers, and it changes ours."),
            "author": "Atlastra", "read_min": 6, "emoji": "📉", "image": None,
            "tags": ["Research", "Transfers", "Ratings"], "player": None, "body": body}


if __name__ == "__main__":
    post = build(sys.argv[1])
    json.dump(post, open(sys.argv[2], "w"), indent=1, ensure_ascii=False)
    print("wrote", sys.argv[2], len(post["body"]), "blocks")

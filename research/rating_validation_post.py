"""
Blog post for the rating validation study, built from the computed output so
every number in it comes from research/rating_validation.py.

    python -m research.rating_validation_post <db_path> <out.json>
"""
import json
import sys

from research.rating_validation import run

POS_NAME = {"ST": "Strikers", "W": "Wingers", "AM": "Attacking mids", "CM": "Central mids",
            "DM": "Defensive mids", "FB": "Full-backs", "CB": "Centre-backs", "GK": "Goalkeepers"}


def build(db: str) -> dict:
    r = run(db)
    st, pb, sb = r["stability"], r["positional_bias"], r["similarity_bias"]
    bp = {x["pos"]: x for x in st["by_position"]}
    rows = {x["pos"]: x for x in pb["rows"]}
    mins = st["by_minutes"]
    cb, gk, stk, cm = bp["CB"], bp["GK"], bp["ST"], bp["CM"]
    ratio_team = sb["same_team_observed"] / sb["same_team_expected"]
    body = [
        {"t": "p", "html": (
            "A player rating is only useful if it measures something real. So we tested ours the way "
            "you'd test any measurement: does it give the same answer twice, does it treat every "
            "position fairly, and are its \"similar players\" actually similar or just nearby? It passes "
            "some of these and not others, and the weak spots are worth knowing about if you use the site.")},
        {"t": "stat", "items": [
            {"k": "Season pairs tested", "v": f"{st['n']:,}"},
            {"k": "Season-to-season r", "v": f"{st['overall']:.2f}"},
            {"k": "Centre-backs", "v": f"{cb['r']:.2f}"},
            {"k": "Strikers", "v": f"{stk['r']:.2f}"},
        ]},
        {"t": "h2", "text": "Does a rating hold up the next season?"},
        {"t": "p", "html": (
            f"We took {st['n']:,} cases of a player staying in the same league and position for two "
            f"seasons in a row (900+ minutes in both, 2014/15 to 2025/26) and checked how well his "
            f"rating in one season matched the next. The correlation is <b>{st['overall']:.2f}</b>. "
            f"That's solid for football, where form, injuries and team changes move a player's numbers "
            f"every year, but it's a long way from perfect.")},
        {"t": "bars", "title": "How well one season's rating predicts the next, by position",
         "note": "Pearson correlation, players staying in the same league and position. Thin line = 95% interval.",
         "dp": 2, "signed": False,
         "items": [{"k": POS_NAME[x["pos"]], "v": x["r"], "lo": x["ci"][0], "hi": x["ci"][1], "n": x["n"]}
                   for x in sorted(st["by_position"], key=lambda x: -x["r"])]},
        {"t": "p", "html": (
            f"The split by position is the real finding. Ratings for central midfielders ({cm['r']:.2f}) "
            f"and strikers ({stk['r']:.2f}) are fairly stable. Ratings for centre-backs ({cb['r']:.2f}) "
            f"and goalkeepers ({gk['r']:.2f}) are not. The stats we have for defenders (tackles, "
            f"interceptions, clearances, duels) depend heavily on how much the team defends, and a "
            f"keeper's save numbers swing with the shots he happens to face. So a centre-back's rating "
            f"tells you less than a striker's does.")},
        {"t": "p", "html": (
            f"Minutes matter too. Players with 900 to 1,800 minutes in a season give a correlation of "
            f"{mins[0]['r']:.2f}; regulars with 2,700+ minutes reach {mins[-1]['r']:.2f}. That's why the "
            f"profile shows a confidence badge next to every rating.")},
        {"t": "p", "html": (
            f"For comparison, the rating of forwards, wingers and attacking midfielders correlates at "
            f"{st['attackers_rating_r']:.2f} year to year, while their raw expected goals plus "
            f"expected assists per 90 manages {st['attackers_xgxa90_r']:.2f}. So for attackers the "
            + ("rating is a little less stable than that one stat, not more. It mixes in finishing, "
               "passing and dribbling numbers that swing more from year to year."
               if st['attackers_rating_r'] < st['attackers_xgxa90_r'] - 0.02 else
               "rating is about as stable as the best single stat, not more."))},
        {"t": "h2", "text": "Does it favour some positions?"},
        {"t": "p", "html": (
            f"Each player is compared only with others in his position, so in theory every position "
            f"should be rated on the same scale. In practice the top of the list leans forward. Among "
            f"the {pb['n']} players with 1,800+ minutes in {pb['season'][:2]}/{pb['season'][2:]}:")},
        {"t": "table", "head": ["Position", "Players", "Average rating", "Rated 80+", "Share of players", "Share of top 50"],
         "rows": [[POS_NAME[x["pos"]], str(x["n"]), f"{x['mean']:.1f}", f"{x['share_80']:.0f}%",
                   f"{x['pool_share']:.0f}%", f"{x['top50_share']:.0f}%"] for x in pb["rows"]]},
        {"t": "p", "html": (
            f"Centre-backs are {rows['CB']['pool_share']:.0f}% of regular starters but only "
            f"{rows['CB']['top50_share']:.0f}% of the top 50, and strikers are {rows['ST']['pool_share']:.0f}% "
            f"of starters but {rows['ST']['top50_share']:.0f}% of the top 50. Part of that is deliberate: "
            f"the rating spreads attackers out more than defenders, because when we calibrated it against "
            f"transfer values the market clearly pays more for an elite forward than an elite defender. "
            f"Part of it isn't: with noisier stats, defenders rarely put together the run of extreme "
            f"numbers needed for a 90.")},
        {"t": "h2", "text": "Are \"similar players\" really similar?"},
        {"t": "p", "html": (
            f"Every profile lists the five players whose stat profiles are closest. If the engine were "
            f"picking up league or club style instead of the player, you'd expect those lists to be full "
            f"of the same league and the same team. Across {sb['links']:,} links, "
            f"{sb['same_league_observed']:.0f}% come from the player's own league, against "
            f"{sb['same_league_expected']:.0f}% you'd get by chance. That's a small lean. Teammates show "
            f"up {ratio_team:.1f} times as often as chance ({sb['same_team_observed']:.1f}% of links "
            f"against {sb['same_team_expected']:.1f}%). That's a real effect, but it starts from a tiny "
            f"base: about one link in fifty is a teammate.")},
        {"t": "p", "html": (
            "The teammate effect makes sense. Players in the same system get the ball in similar places "
            "and do similar things with it, so some of what the engine sees is the team's style. It's "
            "something to keep in mind when two teammates show up as each other's closest match.")},
        {"t": "h2", "text": "What we're doing about it"},
        {"t": "list", "items": [
            "League strength is already corrected for, after our transfer study showed the Premier "
            "League is the hardest league to produce numbers in.",
            "The confidence badge currently goes by minutes played only. Given these results it should "
            "also take position into account, so a centre-back's rating doesn't look as certain as a "
            "striker's with the same minutes.",
            "Defensive stats adjusted for how much the team actually defends (per opponent possession) "
            "are the obvious next step for steadier defender ratings.",
            "We'll rerun these checks each season and publish the numbers, good or bad.",
        ]},
    ]
    return {"slug": "how-reliable-are-our-player-ratings",
            "title": "How reliable are our player ratings?",
            "subtitle": (f"We tested {st['n']:,} season pairs. Attacker ratings hold up; "
                         "defender and keeper ratings are much noisier."),
            "author": "Atlastra", "read_min": 6, "emoji": "🧪", "image": None,
            "tags": ["Research", "Ratings", "Methodology"], "player": None, "body": body}


if __name__ == "__main__":
    post = build(sys.argv[1])
    json.dump(post, open(sys.argv[2], "w"), indent=1, ensure_ascii=False)
    print("wrote", sys.argv[2], len(post["body"]), "blocks")

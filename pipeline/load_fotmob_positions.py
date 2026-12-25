"""
Resolve each player's position from FotMob (the preferred position source --
datamb only has coarse buckets and mis-splits CM/DM/AM). Maps FotMob's primary
positionId to a rating group + side, joined to the Understat player_id, into the
`player_position` table that the rating engines read.

FotMob's first-listed position is authoritative for every group, DM vs CM included.
Only a midfielder with position ids but no text label gets 'CMID', which leaves the
DM-vs-CM call to the rating engine's stats split. See [[positions-use-fotmob]].

Runs BEFORE rate (needs only player_enrichment + the FotMob positions parquet +
the datamb<->Understat name crosswalk). Safe with no scrape file (no-ops).
    python -m pipeline.load_fotmob_positions
"""
import sys

import duckdb
import pandas as pd

from pipeline.profile import _datamb_to_understat   # datamb-name -> Understat player_id

try:
    from config import DATAMB_SEASON, DB_PATH, FOCUS_SEASON, RAW_DIR
except ModuleNotFoundError:  # pragma: no cover
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config import DATAMB_SEASON, DB_PATH, FOCUS_SEASON, RAW_DIR

FOTMOB_RAW = RAW_DIR.parent / "fotmob"

# FotMob primary positionId -> (rating group, side). Side only for W / FB.
# Note 71=RWB and 79=LWB are WING-BACKS -> FB (not central mid); e.g. Dimarco's
# primary 79 was mis-read as CM before this.
GK = {11}
CB = {31, 34, 35, 36, 39}
RB, LB = {32, 33, 71}, {37, 38, 79}
CMID = {64, 65, 66, 72, 73, 74, 75, 76, 77, 78}          # central mid, no text label (DM vs CM -> datamb)
AM = {82, 84, 85, 86, 103}
RW, LW = {83, 88, 92}, {96, 105, 106, 107}
GENERIC_W = {87}
ST = {104, 114, 115}

# Manual overrides, keyed by FotMob player name -> (group, side). Everyone else follows
# FotMob. Bellingham: FotMob lists AM first, CM second; kept at CM by the owner's decision
# (2026-12-24). Manzambi: FotMob lists CDM first, then CAM and LW, but he plays as an AM/LW
# (owner's correction, 2026-12-24). Keep this list to deliberate decisions like that one.
OVERRIDES: dict = {"Jude Bellingham": ("CM", None), "Johan Manzambi": ("AM", None)}

# FotMob positionIdsDesc text token -> (rating group, side). PRIMARY (first) token
# is the main position. This is FotMob's own labelling, so it's authoritative --
# the numeric-id map above was wrong for several ids (e.g. 105 is ST not LW, 103
# is RW not AM), which mis-tagged Dembélé/Diomande etc. CDM/CM used to be merged and
# re-split by how much defending a player's stats show, which put holding midfielders of
# high-possession teams (Rodri) in with the CMs; changed 2026-12-24.
DESC_TO_GROUP = {
    "GK": ("GK", None), "CB": ("CB", None),
    "RB": ("FB", "R"), "LB": ("FB", "L"), "RWB": ("FB", "R"), "LWB": ("FB", "L"),
    "CDM": ("DM", None), "DM": ("DM", None), "CM": ("CM", None),
    "RM": ("W", "R"), "LM": ("W", "L"), "RW": ("W", "R"), "LW": ("W", "L"),
    "CAM": ("AM", None), "AM": ("AM", None),
    "ST": ("ST", None), "CF": ("ST", None),
}


def _fm_group_side(posids):
    if not posids:
        return None, None
    p = posids[0]
    if p in GK:   return "GK", None
    if p in CB:   return "CB", None
    if p in RB:   return "FB", "R"
    if p in LB:   return "FB", "L"
    if p in CMID: return "CMID", None
    if p in AM:   return "AM", None
    if p in RW:   return "W", "R"
    if p in LW:   return "W", "L"
    if p in GENERIC_W: return "W", None
    if p in ST:   return "ST", None
    return None, None


def _desc_group_side(desc, posids):
    """Prefer FotMob's primary positionIdsDesc token; fall back to the numeric map."""
    if desc:
        first = str(desc).split(",")[0].strip().upper()
        if first in DESC_TO_GROUP:
            return DESC_TO_GROUP[first]
    return _fm_group_side(posids)


def load_fotmob_positions(season: str = DATAMB_SEASON) -> None:
    """Current season's squads first; players no longer in a Top-5 squad keep their
    position (and bio) from the previous season's file."""
    prev = f"{int(season[:2]) - 1:02d}{int(season[2:]) - 1:02d}"
    files = [pd.read_parquet(p) for s_ in (season, prev)
             if (p := FOTMOB_RAW / f"positions_{s_}.parquet").exists()]
    if not files:
        print("No FotMob positions file -- run scrape_fotmob_positions. Skipping.")
        return
    pos = pd.concat(files, ignore_index=True)
    # a squad row with no position must not hide the older file's real one
    pos = pos[pos["position_ids"].fillna("").ne("") | pos["position_ids_desc"].notna()]
    pos = pos.drop_duplicates("fotmob_player_id")          # newest file wins
    con = duckdb.connect(str(DB_PATH))

    # fotmob_player_id -> Understat player_id, newest season's link first
    emap = con.execute(
        "SELECT fotmob_player_id, arg_max(player_id, season) AS player_id FROM player_enrichment "
        "WHERE source='fotmob' AND season >= ? AND fotmob_player_id IS NOT NULL GROUP BY 1",
        [prev]).df()
    fm = pos.merge(emap, on="fotmob_player_id")
    desc_col = fm["position_ids_desc"] if "position_ids_desc" in fm.columns \
        else pd.Series([None] * len(fm), index=fm.index)
    gs = [_desc_group_side(desc, [int(x) for x in str(s).split(",") if x])
          for desc, s in zip(desc_col, fm["position_ids"])]
    fm["fotmob_group"] = [g for g, _ in gs]
    fm["side"] = [s for _, s in gs]
    # apply manual overrides (keyed by FotMob player name)
    ov = fm["player_name"].map(OVERRIDES)
    fm["fotmob_group"] = [o[0] if isinstance(o, tuple) else g
                          for o, g in zip(ov, fm["fotmob_group"])]
    fm["side"] = [o[1] if isinstance(o, tuple) else s for o, s in zip(ov, fm["side"])]
    fm = fm.dropna(subset=["fotmob_group"]).drop_duplicates("player_id")

    # datamb (player, team) -> player_id, so the (name-keyed) rating engine can join
    datamb = con.execute(
        "SELECT DISTINCT player, team_within_selected_timeframe AS team "
        "FROM player_wyscout WHERE season=?", [season]).df()
    pairs = list(zip(datamb["player"], datamb["team"]))
    xwalk = _datamb_to_understat(con, pairs, season)
    # same fallback as profile.py: early in a season some players only link via last year
    left = [pr for pr in pairs if pr not in xwalk]
    if left:
        taken = set(xwalk.values())
        xwalk.update({k: v for k, v in _datamb_to_understat(con, left, prev).items() if v not in taken})
    pid_to_pair = {}
    for (name, team), pid in xwalk.items():
        pid_to_pair.setdefault(pid, (name, team))
    fm["datamb_player"] = fm["player_id"].map(lambda p: (pid_to_pair.get(p) or (None, None))[0])
    fm["datamb_team"] = fm["player_id"].map(lambda p: (pid_to_pair.get(p) or (None, None))[1])

    out = fm[["player_id", "datamb_player", "datamb_team", "fotmob_group", "side",
              "position_ids"]].rename(columns={"position_ids": "fotmob_position_ids"})
    con.execute("DROP TABLE IF EXISTS player_position")
    con.execute("CREATE TABLE player_position AS SELECT * FROM out")
    con.execute("CREATE INDEX IF NOT EXISTS idx_pp ON player_position(player_id)")
    matched_names = out["datamb_player"].notna().sum()

    # bio: nationality + birthdate (FotMob), keyed by Understat player_id
    if {"nationality", "country_code", "date_of_birth", "age"} <= set(fm.columns):
        bio = (fm[["player_id", "nationality", "country_code", "date_of_birth", "age"]]
               .rename(columns={"age": "fotmob_age"}).drop_duplicates("player_id"))
        con.execute("DROP TABLE IF EXISTS player_bio")
        con.execute("CREATE TABLE player_bio AS SELECT * FROM bio")
        con.execute("CREATE INDEX IF NOT EXISTS idx_bio ON player_bio(player_id)")
        n_nat = bio["nationality"].notna().sum()
        print(f"player_bio: {len(bio)} players ({n_nat} with nationality).")
    con.close()
    print(f"player_position: {len(out)} players ({matched_names} linked to a datamb name). "
          f"groups: {out['fotmob_group'].value_counts().to_dict()}")


if __name__ == "__main__":
    load_fotmob_positions()

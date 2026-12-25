"""Player names we show differently from how the warehouse stores them.

The stored name is the key for lookups, comment threads, cached reports and highlight
clips, so it stays as it is. Only what a visitor sees changes: to_display() runs on what
the server sends out, to_stored() on the names that come back in. Old links still work.
"""
import re

# stored -> shown
DISPLAY = {"Kylian Mbappe-Lottin": "Kylian Mbappé"}

_STORED = {v: k for k, v in DISPLAY.items()}
# whole names only: "Kylian Mbappé" but never part of a longer word
_OUT = re.compile("|".join(map(re.escape, DISPLAY)))
_IN = re.compile("(?:" + "|".join(map(re.escape, _STORED)) + r")(?!\w)")


def to_display(text: str) -> str:
    return _OUT.sub(lambda m: DISPLAY[m[0]], text)


def to_stored(text: str) -> str:
    return _IN.sub(lambda m: _STORED[m[0]], text)


def query(q: dict) -> dict:
    """parse_qs output with player names in `name` / `target` turned back into stored ones."""
    return {k: [to_stored(v) for v in vs] if k in ("name", "target") else vs
            for k, vs in q.items()}

"""
Ready-made opponents for the Tactics Lab campaigns (Champions League, World Cup).

Building one club or nation means reading its squad and last teamsheet from FotMob's public
pages, which we ask for one at a time, two seconds apart. A campaign meets 9 to 35 sides, so
doing that while someone waited took 12-73 s around half a second of simulation. Here each
side is built once, kept on disk, and refreshed in the background; a campaign only ever
fetches a side nobody has built yet.
"""
import json
import threading
import time
from pathlib import Path

VERSION = 1                    # bump when what a built opponent contains changes
MISS_TTL = 6 * 3600            # a side with no usable squad: don't ask again for this long
KEEP_SHEET = 14 * 86400        # how long a real teamsheet outranks a freshly auto-picked XI


class OpponentStore:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._rows: dict = {}          # key -> (built_at, opponent)
        self._missing: dict = {}       # key -> retry_at
        try:
            raw = json.loads(self.path.read_text())
            if raw.get("version") == VERSION:
                self._rows = {k: (v[0], v[1]) for k, v in raw["rows"].items()}
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            pass                       # none yet, or unreadable: rebuilt as needed

    def age(self, key) -> float:
        """Seconds since this side was built (inf if never). A side we recently failed to
        build counts as fresh, so the warmer leaves it alone too."""
        if self._missing.get(key, 0) > time.time():
            return 0.0
        hit = self._rows.get(key)
        return time.time() - hit[0] if hit else float("inf")

    def get(self, key, build):
        """The stored side whatever its age, else build it now."""
        hit = self._rows.get(key)
        if hit:
            return hit[1]
        if self._missing.get(key, 0) > time.time():
            return None
        return self.refresh(key, build)

    def refresh(self, key, build):
        """Build a side and store it. A failed build, or one that lost the real teamsheet to
        a blip at the source, never replaces a good one."""
        new, old = build(), self._rows.get(key)
        if not new:
            if not old:
                self._missing[key] = time.time() + MISS_TTL
            return old[1] if old else None
        if old and old[1].get("real_xi") and not new.get("real_xi") \
                and time.time() - old[0] < KEEP_SHEET:
            return old[1]
        with self._lock:
            self._rows[key] = (time.time(), new)
            self._missing.pop(key, None)
            tmp = self.path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps({"version": VERSION, "rows": self._rows}))
                tmp.replace(self.path)
            except (OSError, TypeError, ValueError) as e:      # memory still has it
                print(f"[sim opponents] not saved: {str(e)[:80]}")
        return new

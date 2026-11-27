"""Daily FotMob canary, run from the Mac by launchd (com.atlastra.fotmobcheck).

Why: FotMob has reshaped the JS bundle we reverse-engineer request signing
from twice (2026-10-13, 2026-11-26 -- see memory fotmob-signing-break-oct13).
Both times every FotMob-backed feature on prod died silently, and the only
signal was a user noticing a broken page a day later. This checks once a day
and pops a macOS notification if anything is off, so the break gets noticed
the same day.

Checks:
  1. Signing works FROM THE EC2 BOX (ssh in and make a real signed request) --
     the server's IP is what matters, not the Mac's.
  2. The public site actually has the data FotMob feeds: live standings,
     a team page with squad/manager, the live-matches feed being fresh.

Usage: python -m tools.fotmob_check          # check + notify on failure
       python -m tools.fotmob_check --notify-ok   # also notify when healthy
Exit code 0 = healthy, 1 = something failed. Result is appended to
logs/fotmob_check.log.
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = "https://atlastra.dedyn.io"
HOST = "ubuntu@16.59.15.84"
KEY = str(Path.home() / ".ssh" / "atlastra-ec2.pem")
LOG = ROOT / "logs" / "fotmob_check.log"

_REMOTE_SIGNED_CALL = (
    "cd /opt/atlastra && venv/bin/python -c \""
    "from pipeline.fotmob_auth import FotmobAuth; "
    "d = FotmobAuth().get('/api/data/leagues?id=87'); "
    "t = d['table'][0]['data']['table']['all']; "
    "print('SIGNED_OK', len(t))\" 2>&1 | grep -v INFO | tail -3"
)


def _get_json(path: str):
    req = urllib.request.Request(SITE + path, headers={"User-Agent": "atlastra-healthcheck"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def check_signing() -> str | None:
    try:
        out = subprocess.run(
            ["ssh", "-i", KEY, "-o", "ConnectTimeout=20", "-o", "BatchMode=yes", HOST,
             _REMOTE_SIGNED_CALL],
            capture_output=True, text=True, timeout=120).stdout
    except Exception as e:                              # noqa: BLE001
        return f"could not ssh to EC2 to test signing ({type(e).__name__})"
    if "SIGNED_OK" not in out:
        return "signed FotMob request FAILED from EC2: " + out.strip()[-200:]
    return None


def check_site() -> list[str]:
    problems = []
    try:
        rows = _get_json("/api/standings?league=" + urllib.parse.quote("ESP-La Liga"))
        # home-page widget: top 6 only, by design
        if not isinstance(rows, list) or len(rows) < 6 or not rows[0].get("p"):
            problems.append(f"La Liga standings empty/short ({len(rows) if isinstance(rows, list) else rows})")
    except Exception as e:                              # noqa: BLE001
        problems.append(f"standings endpoint error: {e}")
    try:
        t = _get_json("/api/team?name=Barcelona")
        if not t.get("manager") or len(t.get("squad") or []) < 15:
            problems.append("team page data missing (no manager or squad) -- team info refresher failing")
    except Exception as e:                              # noqa: BLE001
        problems.append(f"team endpoint error: {e}")
    try:
        live = _get_json("/api/live")
        ts = live.get("updated_at")
        if not ts:
            problems.append("live feed has never updated")
        else:
            age_h = (datetime.now(timezone.utc).replace(tzinfo=None) - datetime.fromisoformat(ts)).total_seconds() / 3600
            if age_h > 2:
                problems.append(f"live feed stale ({age_h:.1f}h since last update)")
    except Exception as e:                              # noqa: BLE001
        problems.append(f"live endpoint error: {e}")
    return problems


def notify(title: str, msg: str) -> None:
    msg = msg.replace('"', "'")[:240]
    subprocess.run(["osascript", "-e",
                    f'display notification "{msg}" with title "{title}" sound name "Basso"'],
                   check=False)


def main() -> int:
    problems = []
    sig = check_signing()
    if sig:
        problems.append(sig)
    problems += check_site()

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"{stamp}  {'OK' if not problems else 'FAIL: ' + ' | '.join(problems)}\n")

    if problems:
        notify("Atlastra: FotMob check FAILED", "; ".join(problems))
        print("FAIL\n  " + "\n  ".join(problems))
        return 1
    if "--notify-ok" in sys.argv:
        notify("Atlastra: FotMob OK", "Signing + standings + squads + live feed all healthy.")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())

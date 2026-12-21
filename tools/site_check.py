"""Daily sitewide bug check, run from the Mac by launchd (com.atlastra.sitecheck).

What it does (the automated version of the manual sitewide sweeps of Oct 6 / Oct 15):
  1. Opens every public page in headless Chromium against the live site and records
     - the page itself failing to load (non-200),
     - uncaught JS errors and console errors,
     - any same-site /api/ or static request the page makes that fails (4xx/5xx),
     - /api/ JSON that comes back with an "error" key,
     - pages that are still empty after loading (no main content rendered).
     Detail pages (player, team, match, preview, coach, nat, blogpost) are opened with
     real ids picked from the live site, so they test current data.
  2. Server side over ssh: Python tracebacks in the last 24h (broken pipes from
     clients hanging up are ignored), and whether each background refresher has
     logged a successful run recently.
  3. Freshness: the live feed updated in the last 2h.

Problems pop a macOS notification and are appended to logs/site_check.log (full
detail in logs/site_check_last.json). Exit code 0 = clean, 1 = problems found.

Usage: venv/bin/python3 -m tools.site_check              # check + notify on failure
       venv/bin/python3 -m tools.site_check --notify-ok  # also notify when clean
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = "https://atlastra.dedyn.io"
HOST = "ubuntu@16.59.15.84"
KEY = str(Path.home() / ".ssh" / "atlastra-ec2.pem")
LOG = ROOT / "logs" / "site_check.log"
LAST = ROOT / "logs" / "site_check_last.json"
FRONTEND = ROOT / "webapp" / "frontend"

# pages that need a login or are not real pages
SKIP = {"admin.html", "profile.html", "offline.html"}
# pages that need an id: filled in by _detail_urls()
DETAIL = {"player.html", "team.html", "match.html", "preview.html", "coach.html",
          "nat.html", "blogpost.html"}
# refresher -> (log text of a successful run, max hours since last success)
REFRESHERS = {
    "standings": ("standings refresh (FotMob)", 2),
    "player stats": ("player stats refresh (FotMob", 30),
    "UCL stats": ("UCL stats refresh (FotMob", 30),
    "team matches": ("team matches refresh", 8),
}
# console noise that is not ours to fix
IGNORE_CONSOLE = re.compile(
    r"favicon|Failed to load resource: net::ERR_BLOCKED|googletagmanager|"
    r"youtube\.com|ytimg|doubleclick|third-party cookie", re.I)


def _get_json(path: str):
    req = urllib.request.Request(SITE + path, headers={"User-Agent": "atlastra-sitecheck"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def _detail_urls() -> dict[str, str]:
    """Real ids from the live site for the pages that need one."""
    out = {"player.html": "/player.html?name=" + urllib.parse.quote("Kylian Mbappé"),
           "team.html": "/team.html?name=Barcelona"}
    try:
        live = _get_json("/api/live?recent=5&upcoming=5")
        if live.get("recent"):
            out["match.html"] = f"/match.html?id={live['recent'][0]['event_id']}"
        if live.get("upcoming"):
            out["preview.html"] = f"/preview.html?id={live['upcoming'][0]['event_id']}"
    except Exception:                                   # noqa: BLE001
        pass
    try:
        posts = _get_json("/api/blog")
        posts = posts.get("posts", posts) if isinstance(posts, dict) else posts
        if posts:
            out["blogpost.html"] = "/blogpost.html?slug=" + urllib.parse.quote(posts[0]["slug"])
    except Exception:                                   # noqa: BLE001
        pass
    return out


def browser_sweep() -> tuple[list[str], list[dict]]:
    from playwright.sync_api import sync_playwright

    pages = sorted(p.name for p in FRONTEND.glob("*.html") if p.name not in SKIP)
    urls = []
    det = _detail_urls()
    for name in pages:
        if name in DETAIL:
            if name in det:
                urls.append(det[name])
        else:
            urls.append("/" if name == "index.html" else "/" + name)

    problems, report = [], []
    with sync_playwright() as pw:
        br = pw.chromium.launch(headless=True)
        ctx = br.new_context(user_agent="Mozilla/5.0 (Macintosh) atlastra-sitecheck",
                             viewport={"width": 1366, "height": 900})
        queue = list(urls)
        seen = set()
        found_links: dict[str, str] = {}

        def visit(path):
            pg = ctx.new_page()
            errs, bad = [], []
            pg.on("pageerror", lambda e, errs=errs: errs.append(f"JS error: {str(e)[:160]}"))
            pg.on("console", lambda m, errs=errs: errs.append(f"console: {m.text[:160]}")
                  if m.type == "error" and not IGNORE_CONSOLE.search(m.text) else None)

            def on_resp(r, bad=bad):
                u = r.url
                if not u.startswith(SITE):
                    return
                if r.status >= 400:
                    bad.append(f"{r.status} {u[len(SITE):][:120]}")
                elif "/api/" in u and "json" in (r.headers.get("content-type") or ""):
                    try:
                        body = r.json()
                        if isinstance(body, dict) and body.get("error") and len(body) <= 3:
                            bad.append(f"API error {u[len(SITE):][:100]}: {str(body['error'])[:80]}")
                    except Exception:                   # noqa: BLE001
                        pass
            pg.on("response", on_resp)
            t0 = time.time()
            status = None
            try:
                resp = pg.goto(SITE + path, wait_until="load", timeout=60000)
                status = resp.status if resp else None
                try:                                    # let the page's own API calls land;
                    pg.wait_for_load_state("networkidle", timeout=20000)
                except Exception:                       # noqa: BLE001  video embeds never go idle
                    pg.wait_for_timeout(3000)
            except Exception as e:                      # noqa: BLE001
                errs.append(f"load failed: {type(e).__name__}: {str(e)[:120]}")
            secs = round(time.time() - t0, 1)
            text_len = 0
            try:
                text_len = pg.evaluate("() => document.body.innerText.trim().length - [...document.querySelectorAll('nav,aside,.sidebar')].filter(e => !e.parentElement.closest('nav,aside,.sidebar'))"
                                       ".reduce((n, e) => n + e.innerText.trim().length, 0)")
                for kind in ("coach", "nat"):          # pick up a real coach / national-team link
                    if f"{kind}.html" not in found_links:
                        href = pg.evaluate(f"() => (document.querySelector('a[href*=\"{kind}.html?id=\"]') || {{}}).getAttribute && document.querySelector('a[href*=\"{kind}.html?id=\"]').getAttribute('href')")
                        if href:
                            found_links[f"{kind}.html"] = href if href.startswith("/") else "/" + href
                            queue.append(found_links[f"{kind}.html"])
            except Exception:                           # noqa: BLE001
                pass
            pg.close()
            row = {"path": path, "status": status, "secs": secs, "text": text_len,
                   "errors": errs, "failed_requests": bad}
            issues = []
            if status and status >= 400:
                issues.append(f"HTTP {status}")
            issues += errs[:3] + bad[:3]
            if status == 200 and text_len < 200 and not errs:
                issues.append(f"page looks empty ({text_len} chars)")
            if secs > 30:
                issues.append(f"slow load ({secs}s)")
            return row, issues

        while queue:
            path = queue.pop(0)
            if path in seen:
                continue
            seen.add(path)
            row, issues = visit(path)
            if issues:                                  # one retry: ignore one-off stalls
                row2, issues2 = visit(path)
                row2["retried"] = True
                row, issues = (row2, issues2)
            report.append(row)
            if issues:
                problems.append(f"{path}: " + "; ".join(issues))
        br.close()
    for kind in ("coach", "nat"):
        if f"{kind}.html" not in found_links:
            report.append({"path": f"{kind}.html", "note": "no link found to test"})
    return problems, report


_REMOTE = r"""
sudo journalctl -u atlastra --since "-24h" --no-pager -o cat > /tmp/.sc_log
python3 - <<'EOF'
import re, json, subprocess
txt = open('/tmp/.sc_log').read().split('\n')
# final line of each exception (threads interleave tracebacks, so match the
# "SomeError: msg" lines directly); clients hanging up are not bugs
pat = re.compile(r'^([A-Za-z_][\w.]*(Error|Exception)|KeyError|StopIteration)\b')
tb = [l[:200] for l in txt if pat.match(l)
      and not re.match(r'^(BrokenPipeError|ConnectionResetError|ConnectionAbortedError)', l)]
since = subprocess.run(['sudo','journalctl','-u','atlastra','--since','-30h','--no-pager',
                        '-o','short-unix'], capture_output=True, text=True).stdout.split('\n')
started = subprocess.run(['systemctl','show','atlastra','-p','ActiveEnterTimestampMonotonic'],
                         capture_output=True, text=True).stdout
import time
up = float(open('/proc/uptime').read().split()[0])
mono = int(started.strip().split('=')[1] or 0) / 1e6
svc_age_h = (up - mono) / 3600
print(json.dumps({"tracebacks": tb, "svc_age_h": svc_age_h,
                  "lines": [l for l in since if 'refresh' in l][-400:]}))
EOF
rm -f /tmp/.sc_log
"""


def server_checks() -> list[str]:
    try:
        out = subprocess.run(["ssh", "-i", KEY, "-o", "ConnectTimeout=20", "-o", "BatchMode=yes",
                              HOST, _REMOTE], capture_output=True, text=True, timeout=180).stdout
        d = json.loads(out.strip().split("\n")[-1])
    except Exception as e:                              # noqa: BLE001
        return [f"server log check failed ({type(e).__name__})"]
    problems = []
    tbs = d["tracebacks"]
    if tbs:
        uniq = sorted(set(tbs))
        problems.append(f"{len(tbs)} server error(s) in 24h: " + " | ".join(uniq[:4]))
    now = time.time()
    for name, (needle, max_h) in REFRESHERS.items():
        if d["svc_age_h"] < max_h:                      # restarted recently: not due yet
            continue
        ts = [float(l.split()[0]) for l in d["lines"] if needle in l and l.split() and
              l.split()[0].replace(".", "").isdigit()]
        if not ts:
            problems.append(f"{name} refresher: no successful run in {max_h}h")
        elif (now - max(ts)) / 3600 > max_h:
            problems.append(f"{name} refresher: last success {(now - max(ts)) / 3600:.0f}h ago")
    return problems


def freshness() -> list[str]:
    try:
        live = _get_json("/api/live")
        ts = live.get("updated_at")
        age = (datetime.now(timezone.utc).replace(tzinfo=None) - datetime.fromisoformat(ts)).total_seconds() / 3600
        return [f"live feed stale ({age:.1f}h)"] if age > 2 else []
    except Exception as e:                              # noqa: BLE001
        return [f"live feed check failed: {e}"]


def notify(title: str, msg: str) -> None:
    msg = msg.replace('"', "'").replace("\\", "/")[:240]
    subprocess.run(["osascript", "-e",
                    f'display notification "{msg}" with title "{title}" sound name "Basso"'],
                   check=False)


def main() -> int:
    problems, report = [], []
    try:
        p, report = browser_sweep()
        problems += p
    except Exception as e:                              # noqa: BLE001
        problems.append(f"browser sweep crashed: {type(e).__name__}: {str(e)[:150]}")
    problems += server_checks()
    problems += freshness()

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    LOG.parent.mkdir(exist_ok=True)
    LAST.write_text(json.dumps({"at": stamp, "problems": problems, "pages": report}, indent=1))
    with LOG.open("a") as f:
        f.write(f"{stamp}  {len(report)} pages  "
                f"{'OK' if not problems else 'FAIL: ' + ' || '.join(problems)}\n")
    if problems:
        notify(f"Atlastra: {len(problems)} problem(s) found", "; ".join(problems))
        print("FAIL\n  " + "\n  ".join(problems))
        return 1
    if "--notify-ok" in sys.argv:
        notify("Atlastra: site check OK", f"{len(report)} pages clean, server healthy.")
    print(f"OK ({len(report)} pages)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

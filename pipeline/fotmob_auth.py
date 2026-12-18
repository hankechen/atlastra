"""
FotMob request signing (`x-mas` header).

FotMob's `/api/data/*` endpoints reject unsigned requests. The browser signs
each call with an `x-mas` header that its own JS bundle builds like this
(reverse-engineered from the live `_app-*.js` chunk):

    body      = {"url": <relative path>, "code": <epoch ms>, "foo": <build hash>}
    signature = MD5( json(body) + <secret> ).upper()
    x-mas     = base64( json({"body": body, "signature": signature}) )

where <secret> is a long string literal (currently the "Three Lions" lyrics)
and <build hash> is a per-deploy constant (`production:<sha>`). Both can rotate,
so we extract them live from the JS bundle and fall back to last-known values.

Only relative-path requests to www.fotmob.com are signed; the per-stat lists on
data.fotmob.com are a public CDN and need no header.
"""
import base64
import datetime
import hashlib
import json
import re
import time
from urllib.parse import urljoin

import tls_requests

HOME = "https://www.fotmob.com"

# Last-known values (June 2026) -- used only if live extraction fails.
_FALLBACK_FOO = "production:c99cd39d6f05ac2979915be4c21d80b92fb25d84"
_FALLBACK_SECRET = None  # extraction is reliable; no hardcoded lyrics fallback

# Nov 2026: the chunk moved to a CDN and is now referenced by ABSOLUTE url
# (https://static.fotmob.com/_next/...), not a relative /_next/... path -- accept both.
_APP_RE = re.compile(r'src="((?:https?://[^"]*)?/_next/static/chunks/pages/_app-[^"]+\.js)"')
_FOO_RE = re.compile(r'foo:"(production:[0-9a-f]+)"')
# Nov 2026 shape: the x-mas body literal is {url:e,code:t.getTime(),foo:"...",buildTime:"..."}
# and the secret is inlined straight into the signature template literal:
#   o=u(`${JSON.stringify(n)}<64-hex secret>`)
# Extra string-valued body fields after `code` (foo, buildTime, whatever comes next)
# are captured generically so a newly added field doesn't silently break signing.
_BODY_RE = re.compile(r'\{url:[\w$]+,code:[^,]+,((?:[\w$]+:"[^"]*",?)+)\}')
_BODY_FIELD_RE = re.compile(r'([\w$]+):"([^"]*)"')
_INLINE_SECRET_RE = re.compile(r'\$\{JSON\.stringify\([\w$]+\)\}((?:[^`\\$]|\\.)+)`')
# Also Nov 2026: a second header, fotmob-client = MD5(<UTC yyyyMMdd> + "<suffix>").upper(),
# built as u(`${e}nnarbfotmob`) where e is today's UTC date. Optional -- if the
# pattern disappears we just stop sending it.
_CLIENT_RE = re.compile(r'\["fotmob-client"\]=\([\w$]+=[\w$]+\(\),[\w$]+\(`\$\{[\w$]+\}([^`$]+)`\)\)')
# The secret used to be a quoted string literal immediately before a `.concat()`
# chain building the signature; FotMob's Oct 2026 bundle switched the whole
# signature call to a template literal (`${JSON.stringify(r)}${c}`), with the
# secret itself now ALSO a backtick template literal assigned to a short
# identifier (`c=\`[Spoken Intro...\``). Match that shape generically (a short
# identifier assigned a long backtick string) rather than anchoring to the
# signature call's exact surrounding code, which is what broke -- the call
# shape is free to keep changing release to release, same as the single-letter
# variable names, but "a long run of real text in backticks" is a stable target.
_SECRET_RE = re.compile(r'[A-Za-z_$][\w$]*=`((?:[^`\\]|\\.){100,})`')


class FotmobAuth:
    """Builds `x-mas` headers, extracting the signing material once and caching it."""

    def __init__(self):
        self._foo = None
        self._secret = None
        self._extra = {}          # body fields after foo (e.g. buildTime)
        self._client_suffix = None

    # ---- signing material -------------------------------------------------
    def _ensure(self) -> None:
        if self._foo and self._secret:
            return
        try:
            self._extract_from_bundle()
        except Exception as e:  # pragma: no cover - network/parse failure
            if _FALLBACK_SECRET:
                self._foo, self._secret = _FALLBACK_FOO, _FALLBACK_SECRET
            else:
                raise RuntimeError(
                    "could not extract FotMob signing material from the JS bundle; "
                    "the page layout may have changed"
                ) from e

    def _extract_from_bundle(self) -> None:
        html = tls_requests.get(HOME + "/", timeout=25).text
        m = _APP_RE.search(html)
        if not m:
            raise ValueError("could not locate _app chunk")
        js = tls_requests.get(urljoin(HOME + "/", m.group(1)), timeout=25).text
        foo = _FOO_RE.search(js)
        if not foo:
            raise ValueError("could not parse foo from _app chunk")

        extra = {}
        body = _BODY_RE.search(js, max(0, foo.start() - 200), foo.end() + 400)
        if body:
            extra = {k: v for k, v in _BODY_FIELD_RE.findall(body.group(1)) if k != "foo"}

        secret = None
        inline = _INLINE_SECRET_RE.search(js, foo.end(), foo.end() + 600)
        if inline:
            secret = inline.group(1)
        else:
            # Oct 2026 shape: the secret is a separate backtick literal assigned to a
            # short identifier in the same closure. The file-wide search can hit
            # unrelated long backtick strings elsewhere in a 500KB+ bundle, so scope
            # it to the window before `foo` and take the NEAREST preceding match.
            window_start = max(0, foo.start() - 10000)
            sec_matches = list(_SECRET_RE.finditer(js, window_start, foo.start()))
            if sec_matches:
                secret = sec_matches[-1].group(1)
        if not secret:
            raise ValueError("could not parse secret from _app chunk")

        client = _CLIENT_RE.search(js, max(0, foo.start() - 3000), foo.start())
        self._foo = foo.group(1)
        self._extra = extra
        self._client_suffix = client.group(1) if client else None
        # raw template-literal content -- only backtick/backslash need unescaping.
        self._secret = secret.replace("\\`", "`").replace("\\\\", "\\")

    # ---- public API -------------------------------------------------------
    def xmas(self, path: str) -> str:
        """Return the x-mas token for a relative API path (e.g. '/api/data/leagues?id=47')."""
        self._ensure()
        body = {"url": path, "code": int(time.time() * 1000), "foo": self._foo, **self._extra}
        body_json = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        signature = hashlib.md5((body_json + self._secret).encode("utf-8")).hexdigest().upper()
        token = json.dumps({"body": body, "signature": signature},
                           separators=(",", ":"), ensure_ascii=False)
        return base64.b64encode(token.encode("utf-8")).decode()

    def headers(self, path: str) -> dict:
        """All signing headers the browser sends for a relative API path."""
        h = {"x-mas": self.xmas(path)}
        if self._client_suffix:
            day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
            h["fotmob-client"] = hashlib.md5(
                (day + self._client_suffix).encode("utf-8")).hexdigest().upper()
        return h

    def get(self, path: str, timeout: int = 25):
        """The payload of a www.fotmob.com /api/data path.

        Since 2026-12-15 FotMob's /api/* sits behind a Cloudflare Turnstile bot
        check, which we do not get around. FotMob agreed we may use their publicly
        accessible data within rate limits, so this now answers from the public
        page that carries the same payload (pipeline/fotmob_public.py). The signed
        API path below is kept only for if FotMob grants direct API access."""
        from pipeline import fotmob_public
        return fotmob_public.api_get(path)

    def get_signed_api(self, path: str, timeout: int = 25):
        """OLD direct signed API call (blocked by Turnstile; not used)."""
        r = tls_requests.get(HOME + path, headers=self.headers(path), timeout=timeout)
        r.raise_for_status()
        return r.json()


if __name__ == "__main__":
    # smoke test
    auth = FotmobAuth()
    data = auth.get("/api/data/leagues?id=47&season=2025%2F2026")
    print("OK — PL 2025/26 league payload keys:", list(data.keys())[:8])
    print("player stat categories:", len(data["stats"]["players"]))

#!/usr/bin/env python3
"""
SkyTrace backend — serves the static app AND proxies the OpenSky Network API.

Why a backend at all?
  * The OpenSky API can't be called straight from the browser (CORS), which is
    why the "Live" mode fails in Chrome when the page talks to OpenSky directly.
  * OpenSky's higher rate limits require OAuth2 *client_credentials*. The client
    secret must never live in browser JS, and the token endpoint also blocks
    CORS. So the token exchange has to happen server-side.

This proxy solves both: it keeps the secret here, fetches/refreshes the bearer
token, and exposes same-origin endpoints the browser can call freely:

    GET /sky/status            -> { ok, configured, authed }
    GET /sky/states?lamin=..   -> OpenSky /states/all (authed if creds present)
    GET /sky/meta?icao=abc123  -> OpenSky aircraft metadata (for real type codes)

Credentials (optional — without them you still get anonymous live data, just
with lower rate limits):
  * env vars  OPENSKY_CLIENT_ID / OPENSKY_CLIENT_SECRET, or
  * a file    opensky_credentials.json  in this directory:
        { "clientId": "xxx", "clientSecret": "yyy" }

Run:  python3 server.py [port]      (default port 4178)
"""

import json
import os
import sys
import time
import threading
import urllib.parse
import urllib.request
import urllib.error
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "4178"))

TOKEN_URL = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
STATES_URL = "https://opensky-network.org/api/states/all"
META_URL   = "https://opensky-network.org/api/metadata/aircraft/icao/"
ROUTES_URL = "https://opensky-network.org/api/routes?callsign="
LOGO_URL   = "https://images.kiwi.com/airlines/64/{iata}.png"
LOGO_URL2  = "https://content.airhex.com/content/logos/airlines_{iata}_32_32_s.png"

# ---------------------------------------------------------------- credentials
def load_creds():
    cid = os.environ.get("OPENSKY_CLIENT_ID")
    csec = os.environ.get("OPENSKY_CLIENT_SECRET")
    if cid and csec:
        return cid.strip(), csec.strip()
    path = os.path.join(ROOT, "opensky_credentials.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                d = json.load(f)
            cid = d.get("clientId") or d.get("client_id")
            csec = d.get("clientSecret") or d.get("client_secret")
            if cid and csec and not str(cid).startswith("YOUR_"):
                return str(cid).strip(), str(csec).strip()
        except Exception as e:
            print("[skytrace] could not read opensky_credentials.json:", e)
    return None, None


_token = {"value": None, "exp": 0}
_token_lock = threading.Lock()


def get_token():
    """Return a cached bearer token, refreshing via client_credentials if needed.
    Returns None if no credentials are configured (-> anonymous requests)."""
    cid, csec = load_creds()
    if not cid:
        return None
    with _token_lock:
        if _token["value"] and time.time() < _token["exp"] - 60:
            return _token["value"]
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": cid,
            "client_secret": csec,
        }).encode()
        req = urllib.request.Request(
            TOKEN_URL, data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=12) as r:
            d = json.load(r)
        _token["value"] = d["access_token"]
        _token["exp"] = time.time() + int(d.get("expires_in", 1800))
        print("[skytrace] obtained OpenSky OAuth token (expires in %ss)" % d.get("expires_in"))
        return _token["value"]


def opensky_get(url):
    """GET an OpenSky URL, authenticated if possible, falling back to anonymous.
    Returns (status_code, body_bytes, authed_bool)."""
    authed = False
    headers = {"User-Agent": "SkyTrace/1.1"}
    try:
        tok = get_token()
        if tok:
            headers["Authorization"] = "Bearer " + tok
            authed = True
    except Exception as e:
        print("[skytrace] token error, falling back to anonymous:", e)
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read(), authed
    except urllib.error.HTTPError as e:
        return e.code, e.read(), authed


# -------------------------------------------------------------------- handler
class Handler(BaseHTTPRequestHandler):
    server_version = "SkyTrace/1.1"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")

    def _json(self, code, obj):
        payload = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self._cors()
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/sky/status":
            cid, _ = load_creds()
            return self._json(200, {"ok": True, "configured": bool(cid)})

        if path == "/sky/states":
            return self._proxy(STATES_URL + "?" + parsed.query)

        if path == "/sky/meta":
            icao = (qs.get("icao", [""])[0] or "").lower().strip()
            if not icao:
                return self._json(400, {"error": "missing icao"})
            return self._proxy(META_URL + urllib.parse.quote(icao))

        if path == "/sky/route":
            callsign = (qs.get("callsign", [""])[0] or "").strip()[:12]
            if not callsign:
                return self._json(400, {"error": "missing callsign"})
            return self._proxy(ROUTES_URL + urllib.parse.quote(callsign))

        if path == "/sky/logo":
            iata = (qs.get("iata", [""])[0] or "").upper().strip()[:4]
            if not (2 <= len(iata) <= 4 and iata.isalnum()):
                return self._json(400, {"error": "invalid iata"})
            for tpl in (LOGO_URL, LOGO_URL2):
                url = tpl.format(iata=iata)
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "SkyTrace/1.1"})
                    with urllib.request.urlopen(req, timeout=8) as r:
                        data = r.read()
                        ctype = r.headers.get("Content-Type", "image/png")
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self._cors()
                    self.end_headers()
                    self.wfile.write(data)
                    return
                except Exception:
                    continue
            self.send_error(404, "Logo not found")
            return

        return self._static(path)

    def _proxy(self, url):
        try:
            status, body, authed = opensky_get(url)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Skytrace-Authed", "1" if authed else "0")
            self._cors()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            self._json(502, {"error": "upstream", "detail": str(e)})

    def _static(self, path):
        if path == "/" or path == "":
            path = "/flight-tracker.html"
        # prevent path traversal
        rel = os.path.normpath(path).lstrip("/\\")
        full = os.path.join(ROOT, rel)
        if not os.path.abspath(full).startswith(ROOT) or not os.path.isfile(full):
            self.send_error(404, "Not found")
            return
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        try:
            with open(full, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            self.send_error(500, "Read error")

    def log_message(self, fmt, *args):
        # keep proxy requests visible, silence static noise
        if "/sky/" in self.path:
            sys.stderr.write("[skytrace] %s\n" % (fmt % args))


if __name__ == "__main__":
    cid, _ = load_creds()
    print("[skytrace] serving %s on http://localhost:%d  (OpenSky auth: %s)"
          % (ROOT, PORT, "ON" if cid else "anonymous"))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

#!/usr/bin/env python3
"""stream_resolver.py — Aayush TV stream resolver (Azure VM, aayushbot).

Small stdlib-only service. Endpoints:
  GET /api/health                  -> {"ok": true}
  GET /api/search?q=<team|gameId>  -> feed games with hasVideo flags
  GET /api/score?gameId=<id>       -> one game's score/status (gameInfo)
  GET /api/stream?gameId=<id>      -> {"has_stream": bool, "video_id": ...,
                                       "url": <minted m3u8 or null>,
                                       "mint": "ok" | "pending" | "unavailable"}
                                       Requires X-API-Key header.

Feed = the 1xBet lite mirror service-api (no key, browser-like headers),
mirrors tried in order. The /cinema mint needs an AccessToken from the
hd-api verify flow; until that module lands, /api/stream reports
mint="pending" (the bot/site can still link + show scores). If a token is
placed in the CINEMA_ACCESS_TOKEN env var, the mint is attempted with it.
"""
import json, os, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

MIRRORS = [m.strip() for m in os.getenv(
    "ONEXBET_MIRRORS",
    "https://1xlite-6229051.com,https://1xlite-6428119.com").split(",") if m.strip()]
API_KEY = os.getenv("RESOLVER_API_KEY", "")
CINEMA_TOKEN = os.getenv("CINEMA_ACCESS_TOKEN", "")
PORT = int(os.getenv("PORT", "8798"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
FEED_PARAMS = "country=130&fcountry=130&gr=909&lng=en&ref=1"

_mint_cache = {}  # gameId -> (expires_ts, url)


def fetch_json(url, timeout=12, data=None, headers=None):
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def feed(path_and_qs):
    """Try each mirror's service-api until one answers with JSON."""
    last = None
    for base in MIRRORS:
        try:
            return fetch_json(f"{base}/service-api/{path_and_qs}"), base
        except Exception as e:  # mirror down/rotated — try the next
            last = e
    raise RuntimeError(f"all mirrors failed: {last}")


def game_info(game_id):
    j, _ = feed(f"main-live-feed/v3/gameInfo?fcountry=130&gameId={quote(str(game_id))}&gr=909&lng=en&ref=1")
    return j


def video_state(info):
    v = (info or {}).get("video") or {}
    raw = str(v.get("id") or "")
    numeric = raw.rsplit("_", 1)[-1] if raw else ""
    return bool(v.get("enabled")) and numeric.isdigit(), (numeric if numeric.isdigit() else None)


def names(g):
    def nm(o):
        o = o or {}
        return o.get("fullName") or o.get("name") or ""
    return nm(g.get("opponent1")), nm(g.get("opponent2"))


def norm_game(g):
    home, away = names(g)
    sc = g.get("scores") or {}
    has, _ = video_state(g)
    return {
        "id": g.get("id"), "home": home, "away": away,
        "league": (g.get("liga") or {}).get("name") if isinstance(g.get("liga"), dict) else g.get("liga"),
        "score": sc.get("fullScore") if isinstance(sc, dict) else None,
        "startTs": g.get("startTs"), "hasVideo": has,
    }


def cinema_mint(video_id):
    """POST /cinema on the first mirror. Needs CINEMA_TOKEN (hd-verify)."""
    if not CINEMA_TOKEN:
        return None, "pending"
    body = json.dumps({
        "AppId": 101, "AppVer": "1025", "VpcVer": "v3.0.2", "CoreVer": "v3.0.2",
        "Language": "en", "AccessToken": CINEMA_TOKEN, "VideoId": str(video_id),
        "Record": False, "ApiVer": "v1.1.0",
    }).encode()
    for base in MIRRORS:
        try:
            j = fetch_json(f"{base}/cinema", data=body,
                           headers={"Content-Type": "application/json",
                                    "Referer": f"{base}/zone-static/getZone/liveplayer/v2/vpc/index.html"})
            if j and j.get("URL"):
                return j["URL"], "ok"
        except Exception:
            continue
    return None, "unavailable"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/api/health":
                return self.send_json({"ok": True, "mirrors": MIRRORS})
            if u.path == "/api/search":
                return self.handle_search(q)
            if u.path == "/api/score":
                return self.handle_score(q)
            if u.path == "/api/stream":
                return self.handle_stream(q)
            return self.send_json({"error": "not found"}, 404)
        except Exception as e:
            return self.send_json({"error": str(e)}, 502)

    def handle_search(self, q):
        query = (q.get("q") or [""])[0].strip()
        if not query:
            return self.send_json({"error": "q required"}, 400)
        if query.isdigit():
            info = game_info(query)
            return self.send_json({"games": [norm_game(info)] if info else []})
        # text search: scan the featured/top live list for team/league matches
        top, _ = feed(f"main-live-feed/v3/topGamesByStat?cfView=3&{FEED_PARAMS}")
        games = top if isinstance(top, list) else top.get("games", [])
        needle = query.lower()
        hits = [norm_game(g) for g in games
                if needle in " ".join(names(g)).lower()
                or needle in str((g.get("liga") or {}).get("name", "")).lower()]
        return self.send_json({"games": hits})

    def handle_score(self, q):
        gid = (q.get("gameId") or [""])[0]
        if not gid.isdigit():
            return self.send_json({"error": "gameId required"}, 400)
        info = game_info(gid)
        return self.send_json({"game": norm_game(info) if info else None})

    def handle_stream(self, q):
        if API_KEY and self.headers.get("X-API-Key") != API_KEY:
            return self.send_json({"error": "unauthorized"}, 401)
        gid = (q.get("gameId") or [""])[0]
        if not gid.isdigit():
            return self.send_json({"error": "gameId required"}, 400)
        now = time.time()
        hit = _mint_cache.get(gid)
        if hit and hit[0] > now:
            return self.send_json({"has_stream": True, "url": hit[1], "mint": "ok", "cached": True})
        info = game_info(gid)
        has, vid = video_state(info)
        if not has:
            return self.send_json({"has_stream": False, "mint": "unavailable"})
        url, mint = cinema_mint(vid)
        if url:
            _mint_cache[gid] = (now + 600, url)  # signatures are short-lived; 10 min cache
        return self.send_json({"has_stream": True, "video_id": vid, "url": url, "mint": mint})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()

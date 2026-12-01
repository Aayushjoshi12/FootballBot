"""Resolve a match to an Aayush TV stream link (TVApp then Footybite).

The site plays a match at stream.html?tvapp=<id> (1080p, preferred)
or stream.html?footybite=<id> (720p, fallback). The minters' /find
endpoints match team names against their catalog titles as
substrings, so the full provider names ("Deportivo La Coruna",
"Deportivo de A Coruña") do NOT match — only the short first-word
forms do ("Deportivo" + "Barcelona" -> TVApp id 32761). This helper
tries the full names first, then the first word of each side.

Never raises: a failed lookup (404, timeout, network error) just
means "no link", and the caller sends its notification without one.
Results are cached 30 minutes per (home, away) so a kickoff alert
and the reminder for the same match cost one lookup each at most.
"""
import logging
import time

import aiohttp

log = logging.getLogger("streamlink")

TVAPP_FIND = "https://mret.balenshah.tech/tvapp-api/find"
FOOTYBITE_FIND = "https://mret.balenshah.tech/footybite-api/find"
SITE = "https://balenshah.tech/stream.html"

_TIMEOUT = aiohttp.ClientTimeout(total=8)
_CACHE_TTL_S = 1800  # 30 minutes
_cache: dict[tuple[str, str], tuple[float, str | None]] = {}


def _first_word(name: str) -> str:
    return (str(name or "").strip().split() or [""])[0]


def _candidates(home: str, away: str) -> list[tuple[str, str]]:
    full = (str(home or "").strip(), str(away or "").strip())
    short = (_first_word(home), _first_word(away))
    pairs = [full]
    if short != full and short[0] and short[1]:
        pairs.append(short)
    return pairs


async def _find(base_url: str, home: str, away: str) -> str | None:
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            async with session.get(base_url,
                                   params={"home": home, "away": away}) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                match_id = data.get("id")
                return str(match_id) if match_id is not None else None
    except Exception as exc:
        log.warning("[streamlink] %s lookup failed (%s)", base_url,
                    type(exc).__name__)
        return None


async def stream_link_for(home: str, away: str) -> str | None:
    """Aayush TV link that plays this match, or None when no
    TVApp/Footybite stream is known for it. Never raises."""
    key = (str(home or "").strip().lower(),
           str(away or "").strip().lower())
    if not key[0] or not key[1]:
        return None
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    url = None
    try:
        for home_q, away_q in _candidates(home, away):
            tvapp_id = await _find(TVAPP_FIND, home_q, away_q)
            if tvapp_id:
                url = f"{SITE}?tvapp={tvapp_id}"
                break
            fb_id = await _find(FOOTYBITE_FIND, home_q, away_q)
            if fb_id:
                url = f"{SITE}?footybite={fb_id}"
                break
    except Exception as exc:
        log.warning("[streamlink] lookup failed (%s)", type(exc).__name__)
        url = None
    _cache[key] = (now + _CACHE_TTL_S, url)
    if url:
        log.info("[streamlink] %s vs %s -> %s", home, away, url)
    return url

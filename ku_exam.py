"""KU exam result watcher — posts NEW results to the Discord test channel.

Source: exam.ku.edu.np is a public WordPress notice board. Its REST API
works in query form (/?rest_route=/wp/v2/posts); category filters are
stale, so we poll the unfiltered latest posts and keep only titles that
mention a result. A single post's content carries the result PDF links.

Behaviour:
  - Poll every POLL_SECONDS (15 min), stdlib HTTP in a worker thread,
    timeout + retry/backoff, never blocks the bot loop.
  - First run baselines the current result posts silently — old results
    are never spammed. State (seen post ids) is durable in
    ku_exam_state.json next to this file, written atomically, so a
    restart does not repost.
  - A new result post id is posted once: title, date, notice link and
    PDF link(s) when present. It is marked seen only after Discord
    accepts the message, so a failed send retries next poll.
  - Test channel ONLY (same allowlist id as scoreboard.TEST_CHANNEL_ID).
    KU_EXAM_CHANNEL_ID / SCOREBOARD_CHANNEL_ID may confirm it, but any
    other configured channel is refused — this never posts to #general.
"""
import asyncio
import html
import json
import logging
import os
import re
import tempfile
import urllib.request
from pathlib import Path

log = logging.getLogger("ku_exam")

TEST_CHANNEL_ID = 1572145824530563185  # scoreboard.TEST_CHANNEL_ID
POLL_SECONDS = 15 * 60
FETCH_TIMEOUT = 20
STATE_PATH = Path(__file__).resolve().with_name("ku_exam_state.json")
LIST_URL = ("https://exam.ku.edu.np/?rest_route=/wp/v2/posts"
            "&per_page=20&_fields=id,date,modified,slug,link,title,categories")
POST_URL = ("https://exam.ku.edu.np/?rest_route=/wp/v2/posts/{id}"
            "&_fields=id,date,title,link,content")
_RESULT_RE = re.compile(r"\bresults?\b", re.I)
_PDF_RE = re.compile(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_MAX_SEEN = 500


def channel_id() -> int:
    """Configured channel, enforced to the test channel (0 = refuse)."""
    for var in ("KU_EXAM_CHANNEL_ID", "SCOREBOARD_CHANNEL_ID"):
        raw = os.getenv(var, "").strip()
        if raw:
            try:
                cid = int(raw)
            except ValueError:
                log.error("[ku] %s is not a channel id; refusing to post", var)
                return 0
            if cid != TEST_CHANNEL_ID:
                log.error("[ku] %s is not the test channel; refusing to post", var)
                return 0
            return cid
    return TEST_CHANNEL_ID


def _fetch_json(url: str):
    req = urllib.request.Request(
        url, headers={"User-Agent": "FootballBot-KU-exam-watcher/1.0"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


async def _fetch_json_retry(url: str, fetch=None, attempts: int = 3):
    fetch = fetch or (lambda u: asyncio.to_thread(_fetch_json, u))
    delay = 2.0
    for attempt in range(attempts):
        try:
            return await fetch(url)
        except Exception as exc:
            if attempt == attempts - 1:
                raise
            log.warning("[ku] fetch failed (%s); retry in %.0fs",
                        type(exc).__name__, delay)
            await asyncio.sleep(delay)
            delay *= 3


def clean_title(post: dict) -> str:
    rendered = (post.get("title") or {}).get("rendered", "")
    return " ".join(html.unescape(_TAG_RE.sub("", rendered)).split())


def is_result(post: dict) -> bool:
    return bool(_RESULT_RE.search(clean_title(post))
                or "result" in str(post.get("slug", "")).lower())


def pdf_links(post: dict) -> list[str]:
    content = (post.get("content") or {}).get("rendered", "")
    links: list[str] = []
    for href in _PDF_RE.findall(content):
        href = html.unescape(href)
        if href.startswith("/"):
            href = "https://exam.ku.edu.np" + href
        if href.startswith("https://") and href not in links:
            links.append(href)
    return links[:5]


def format_message(post: dict, pdfs: list[str], latest: bool = False) -> str:
    date = str(post.get("date", ""))[:10]
    label = "Latest KU exam result" if latest else "New KU exam result"
    lines = [f"🎓 **{label}** — {clean_title(post)}"]
    if date:
        lines.append(f"📅 {date}")
    if post.get("link"):
        lines.append(f"🔗 Notice: {post['link']}")
    for pdf in pdfs:
        lines.append(f"📄 PDF: {pdf}")
    return "\n".join(lines)[:2000]


def _load_state(path: Path = STATE_PATH) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("seen"), list):
        raise ValueError("Invalid KU exam state; refusing to discard it")
    return data


def _save_state(state: dict, path: Path = STATE_PATH) -> None:
    state = {"seen": sorted(set(state["seen"]))[-_MAX_SEEN:]}
    fd, name = tempfile.mkstemp(prefix=".ku-exam-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


async def _post(bot, post: dict, fetch, latest: bool = False) -> None:
    cid = channel_id()
    if not cid:
        raise RuntimeError("KU channel is not the test channel")
    channel = bot.get_channel(cid)
    if channel is None:
        channel = await bot.fetch_channel(cid)
    pdfs: list[str] = []
    try:
        full = await _fetch_json_retry(POST_URL.format(id=int(post["id"])), fetch)
        pdfs = pdf_links(full)
        post = {**post, **{k: full[k] for k in ("link", "date") if full.get(k)}}
    except Exception as exc:  # notice link alone still beats silence
        log.warning("[ku] PDF lookup failed for %s (%s)",
                    post["id"], type(exc).__name__)
    await channel.send(format_message(post, pdfs, latest=latest))


async def poll_once(bot, fetch=None, state_path: Path = STATE_PATH,
                    manual: bool = False) -> dict:
    """One check. Automatic: post only new. Manual (/ku-result): post
    new ones, or the latest result labelled latest if none are new."""
    posts = await _fetch_json_retry(LIST_URL, fetch)
    results = [p for p in posts if isinstance(p, dict) and p.get("id")
               and is_result(p)]
    state = _load_state(state_path)
    if state is None:  # first run: baseline silently, never spam old
        _save_state({"seen": [int(p["id"]) for p in results]}, state_path)
        log.info("[ku] baselined %d existing result(s); watching for new",
                 len(results))
        if manual and results:
            if not channel_id():
                return {"baselined": len(results), "posted": 0,
                        "refused_channel": True}
            await _post(bot, results[0], fetch, latest=True)
            return {"baselined": len(results), "posted": 1, "latest": True}
        return {"baselined": len(results), "posted": 0}
    seen = {int(i) for i in state["seen"]}
    new = sorted((p for p in results if int(p["id"]) not in seen),
                 key=lambda p: int(p["id"]))
    if not new:
        if manual and results:
            if not channel_id():
                return {"baselined": 0, "posted": 0, "refused_channel": True}
            await _post(bot, results[0], fetch, latest=True)
            return {"baselined": 0, "posted": 1, "latest": True}
        return {"baselined": 0, "posted": 0}
    if not channel_id():
        return {"baselined": 0, "posted": 0, "refused_channel": True}
    posted = 0
    for post in new:
        await _post(bot, post, fetch)
        seen.add(int(post["id"]))
        _save_state({"seen": sorted(seen)}, state_path)  # durable per post
        posted += 1
        log.info("[ku] posted new result %s to test channel", post["id"])
    return {"baselined": 0, "posted": posted}


async def poll_loop(bot) -> None:
    log.info("[ku] exam result watcher started (every %ds)", POLL_SECONDS)
    failures = 0
    while not bot.is_closed():
        try:
            await bot.wait_until_ready()
            result = await poll_once(bot)
            failures = 0
            if result.get("posted"):
                log.info("[ku] poll complete %s", result)
            await asyncio.sleep(POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failures += 1
            delay = min(POLL_SECONDS, 60 * (2 ** min(failures, 4)))
            log.error("[ku] poll failed (%s); retry in %ds",
                      type(exc).__name__, delay)
            await asyncio.sleep(delay)


def ensure_running(bot) -> None:
    task = getattr(bot, "ku_exam_task", None)
    if task is None or task.done():
        bot.ku_exam_task = asyncio.create_task(
            poll_loop(bot), name="ku-exam-results")

"""KU exam result watcher — posts NEW results to the Discord test channel.

Source: exam.ku.edu.np is a public WordPress notice board. Its REST API
works in query form (/?rest_route=/wp/v2/posts); category filters are
stale, so we poll the unfiltered latest posts and keep only titles that
mention a result. A single post's content carries the result PDF links.

Behaviour:
  - Poll every POLL_SECONDS (30s) with a lightweight latest-5 request
    (exam.ku.edu.np has no webhook/push — public WP REST polling is
    the fastest available signal), stdlib HTTP in a worker thread,
    timeout + exponential failure backoff (30s doubling to max 5 min),
    never blocks the bot loop. Manual /ku-result scans latest 20.
  - First run baselines the current result posts silently — old results
    are never spammed. State (seen post ids) is durable in
    ku_exam_state.json next to this file, written atomically, so a
    restart does not repost.
  - A new result post id is posted once: title, date, notice link,
    the actual result PDF file(s) attached, and PDF link(s) as
    fallback. It is marked seen only after Discord
    accepts the message, so a failed send retries next poll.
  - Test channel ONLY (same allowlist id as scoreboard.TEST_CHANNEL_ID).
    KU_EXAM_CHANNEL_ID / SCOREBOARD_CHANNEL_ID may confirm it, but any
    other configured channel is refused — this never posts to #general.
  - Automatic and manual /ku-result posts (new and latest) mention
    Aayush (guild owner, or KU_EXAM_NOTIFY_USER_ID /
    MAINTENANCE_OWNER_ID when set) with allowed_mentions restricted
    to that user, so Discord sends a phone notification (subject to
    his Discord notification settings), with PDF(s) attached.
"""
import asyncio
import html
import io
import json
import logging
import os
import re
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path


log = logging.getLogger("ku_exam")

TEST_CHANNEL_ID = 1572145824530563185  # scoreboard.TEST_CHANNEL_ID
POLL_SECONDS = 30
MAX_BACKOFF_SECONDS = 5 * 60
FETCH_TIMEOUT = 20
STATE_PATH = Path(__file__).resolve().with_name("ku_exam_state.json")
LIST_URL = ("https://exam.ku.edu.np/?rest_route=/wp/v2/posts"
            "&per_page=5&_fields=id,date,slug,link,title")
MANUAL_LIST_URL = ("https://exam.ku.edu.np/?rest_route=/wp/v2/posts"
                   "&per_page=20&_fields=id,date,slug,link,title")
POST_URL = ("https://exam.ku.edu.np/?rest_route=/wp/v2/posts/{id}"
            "&_fields=id,date,title,link,content")
_RESULT_RE = re.compile(r"\bresults?\b", re.I)
_PDF_RE = re.compile(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_MAX_SEEN = 500
MAX_PDF_BYTES = 10 * 1024 * 1024      # conservative per-file cap
MAX_TOTAL_BYTES = 25 * 1024 * 1024    # total attachments per message
MAX_PDFS = 5
_PDF_HOST = "exam.ku.edu.np"
_PDF_PATH_PREFIX = "/wp-content/uploads/"


class PdfDownloadError(Exception):
    """PDF could not be attached; reason is safe to show in Discord."""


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


def notify_user_id(channel=None) -> int:
    """User to mention on result posts (0 = no mention).

    KU_EXAM_NOTIFY_USER_ID wins, then existing MAINTENANCE_OWNER_ID,
    then the guild owner of the test channel — so no VM env is
    required when Aayush owns the server.
    """
    for var in ("KU_EXAM_NOTIFY_USER_ID", "MAINTENANCE_OWNER_ID"):
        raw = os.getenv(var, "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                log.error("[ku] %s is not a user id; ignoring", var)
                return 0
    guild = getattr(channel, "guild", None)
    owner_id = getattr(guild, "owner_id", None)
    return int(owner_id) if owner_id else 0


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


def _is_safe_pdf_url(url: str) -> bool:
    """Only KU exam uploads over https — never arbitrary URLs."""
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname == _PDF_HOST
            and parts.path.startswith(_PDF_PATH_PREFIX)
            and parts.path.lower().endswith(".pdf"))


def pdf_links(post: dict) -> list[str]:
    content = (post.get("content") or {}).get("rendered", "")
    links: list[str] = []
    for href in _PDF_RE.findall(content):
        href = html.unescape(href)
        if href.startswith("/"):
            href = "https://exam.ku.edu.np" + href
        if _is_safe_pdf_url(href) and href not in links:
            links.append(href)
    return links[:MAX_PDFS]


def _safe_filename(url: str) -> str:
    name = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])
    name = re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9._-]+", "_", name))
    name = name.replace("_.", ".").strip("._") or "result"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return name[:100]


def _download_pdf(url: str) -> tuple[str, bytes]:
    """Download one validated KU result PDF (sync; run in a thread)."""
    if not _is_safe_pdf_url(url):
        raise PdfDownloadError("PDF link not allowed")
    req = urllib.request.Request(
        url, headers={"User-Agent": "FootballBot-KU-exam-watcher/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            if not _is_safe_pdf_url(resp.geturl()):  # redirect escape
                raise PdfDownloadError("PDF download failed")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and "pdf" not in ctype and "octet-stream" not in ctype:
                raise PdfDownloadError("not a PDF file")
            declared = resp.headers.get("Content-Length")
            if declared and int(declared) > MAX_PDF_BYTES:
                raise PdfDownloadError("PDF too large to attach")
            chunks, total = [], 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_PDF_BYTES:
                    raise PdfDownloadError("PDF too large to attach")
                chunks.append(chunk)
    except PdfDownloadError:
        raise
    except Exception as exc:
        raise PdfDownloadError("PDF download failed") from exc
    data = b"".join(chunks)
    if not data.startswith(b"%PDF-"):
        raise PdfDownloadError("not a PDF file")
    return _safe_filename(url), data


def format_message(post: dict, pdfs: list[str], latest: bool = False,
                   notes: list[str] | None = None) -> str:
    date = str(post.get("date", ""))[:10]
    label = "Latest KU exam result" if latest else "New KU exam result"
    lines = [f"🎓 **{label}** — {clean_title(post)}"]
    if date:
        lines.append(f"📅 {date}")
    if post.get("link"):
        lines.append(f"🔗 Notice: {post['link']}")
    for pdf in pdfs:
        lines.append(f"📄 PDF: {pdf}")
    for note in notes or []:
        lines.append(f"⚠️ {note} — use the PDF link above")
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


async def _post(bot, post: dict, fetch, latest: bool = False,
                download=None, notify: bool = False) -> None:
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
    import discord  # lazy: keeps module importable in tests w/o discord.py
    download = download or (lambda u: asyncio.to_thread(_download_pdf, u))
    files, notes, total, used_names = [], [], 0, set()
    for pdf in pdfs:
        try:
            filename, data = await download(pdf)
        except PdfDownloadError as exc:
            notes.append(str(exc))
            continue
        except Exception:
            notes.append("PDF download failed")
            continue
        if len(data) > MAX_PDF_BYTES or total + len(data) > MAX_TOTAL_BYTES:
            notes.append("PDF too large to attach")
            continue
        if filename in used_names:
            stem, _, ext = filename.rpartition(".")
            filename = f"{stem}-{len(files) + 1}.{ext}"
        used_names.add(filename)
        total += len(data)
        files.append(discord.File(io.BytesIO(data), filename=filename))
    text = format_message(post, pdfs, latest=latest, notes=notes)
    kwargs = {}
    uid = notify_user_id(channel) if notify else 0
    if uid:
        # Mention Aayush so Discord pushes a phone notification;
        # allowed_mentions restricted to him only (never @everyone).
        kind = "latest" if latest else "new"
        text = f"<@{uid}> 🔔 {kind} KU result!\n" + text
        kwargs["allowed_mentions"] = discord.AllowedMentions(
            everyone=False, roles=False,
            users=[discord.Object(id=uid)])
    if files:
        await channel.send(text[:2000], files=files, **kwargs)
    else:
        await channel.send(text[:2000], **kwargs)


async def poll_once(bot, fetch=None, state_path: Path = STATE_PATH,
                    manual: bool = False, download=None) -> dict:
    """Serialized check/post/state. Concurrent auto+manual (or two
    manual) calls coalesce: the waiter never re-posts a result the
    in-flight call just posted. A later, separate manual call still
    posts the latest again on purpose."""
    lock = getattr(bot, "_ku_exam_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        bot._ku_exam_lock = lock
    coalesce = lock.locked()
    async with lock:
        return await _poll_once_locked(
            bot, fetch, state_path, manual=manual, download=download,
            coalesce=coalesce)


async def _poll_once_locked(bot, fetch=None, state_path: Path = STATE_PATH,
                            manual: bool = False, download=None,
                            coalesce: bool = False) -> dict:
    """One check. Automatic: post only new. Manual (/ku-result): post
    new ones, or the latest result labelled latest if none are new."""
    posts = await _fetch_json_retry(
        MANUAL_LIST_URL if manual else LIST_URL, fetch,
        attempts=3 if manual else 1)
    results = [p for p in posts if isinstance(p, dict) and p.get("id")
               and is_result(p)]
    state = _load_state(state_path)
    if state is None:  # first run: baseline silently, never spam old
        _save_state({"seen": [int(p["id"]) for p in results]}, state_path)
        log.info("[ku] baselined %d existing result(s); watching for new",
                 len(results))
        if manual and results and not coalesce:
            if not channel_id():
                return {"baselined": len(results), "posted": 0,
                        "refused_channel": True}
            await _post(bot, results[0], fetch, latest=True, download=download,
                        notify=True)
            return {"baselined": len(results), "posted": 1, "latest": True}
        return {"baselined": len(results), "posted": 0}
    seen = {int(i) for i in state["seen"]}
    new = sorted((p for p in results if int(p["id"]) not in seen),
                 key=lambda p: int(p["id"]))
    if not new:
        if manual and results and coalesce:
            return {"baselined": 0, "posted": 0, "coalesced": True}
        if manual and results:
            if not channel_id():
                return {"baselined": 0, "posted": 0, "refused_channel": True}
            await _post(bot, results[0], fetch, latest=True, download=download,
                        notify=True)
            return {"baselined": 0, "posted": 1, "latest": True}
        return {"baselined": 0, "posted": 0}
    if not channel_id():
        return {"baselined": 0, "posted": 0, "refused_channel": True}
    posted = 0
    for post in new:
        await _post(bot, post, fetch, download=download,
                    notify=True)
        seen.add(int(post["id"]))
        _save_state({"seen": sorted(seen)}, state_path)  # durable per post
        posted += 1
        log.info("[ku] posted new result %s to test channel", post["id"])
    return {"baselined": 0, "posted": posted}


def _backoff_delay(failures: int) -> int:
    """30s, 60s, 120s, 240s, then capped at 5 min — a KU outage or
    rate-limit is never hammered at the normal 30s cadence."""
    return min(MAX_BACKOFF_SECONDS,
               POLL_SECONDS * (2 ** max(0, failures - 1)))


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
            delay = _backoff_delay(failures)
            log.error("[ku] poll failed (%s); retry in %ds",
                      type(exc).__name__, delay)
            await asyncio.sleep(delay)


def ensure_running(bot) -> None:
    """Exactly one watcher task ever: setup/on_ready/on_resumed may
    all call this; a live task is never duplicated."""
    task = getattr(bot, "ku_exam_task", None)
    if task is None or task.done():
        bot.ku_exam_task = asyncio.create_task(
            poll_loop(bot), name="ku-exam-results")

"""KU exam result watcher — posts NEW results to enabled Discord channels.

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
  - A new result is posted once per enabled channel, with title,
    date, notice link, actual PDF file(s) attached, and PDF
    link(s) as fallback. Delivery is tracked per channel (with
    the pending post stored), so if one channel fails the others
    still post and only the failed channel retries next poll —
    never a duplicate in a channel already sent.
  - Which channels get automatic posts is toggleable per channel
    with /ku-alerts on|off|status (guild owner / administrator
    only; see bot.py) and persisted in the same state file, so it
    survives restart/redeploy. State written before the toggle
    existed migrates to exactly the old behaviour — test channel
    + same guild's exact-name "project" channel enabled — and no
    old result is resent. Enabling a channel baselines every
    result that already exists for that channel (only future new
    results post there); disabling stops future posts there;
    re-enabling baselines again, so results missed while off are
    never sent late.
  - Manual /ku-result remains test channel ONLY (never project):
    it posts new-to-test results or the latest, mentioning Aayush.
    A result first found manually is delivered to project by the
    next automatic poll, without re-posting to test.
  - Existing/baselined results never post to project on deploy:
    pre-existing state ("seen") migrates as delivered to both.
  - Test channel is the scoreboard.TEST_CHANNEL_ID allowlist id;
    KU_EXAM_CHANNEL_ID / SCOREBOARD_CHANNEL_ID may confirm it, any
    other configured channel is refused. Project is resolved in the
    test channel's guild by exact name "project" (voice-channel text
    chat included); KU_EXAM_PROJECT_CHANNEL_ID may override the id
    but is validated to that guild + exact name. Never #general.
  - Mentions: test channel (auto + manual) mentions Aayush only
    (guild owner, or KU_EXAM_NOTIFY_USER_ID / MAINTENANCE_OWNER_ID),
    restricted allowed_mentions, for his phone notification.
    Project automatic post tags @everyone (allowed_mentions
    everyone=True, roles/users off) with the PDF(s) attached.
    Any other enabled channel also tags @everyone, but only when
    the bot actually has the Mention Everyone permission in that
    channel; without it the post carries no mention at all
    (allowed_mentions all off) rather than a dead @everyone.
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
PROJECT_CHANNEL_NAME = "project"
# Enabled-channel keys in state: "test" / "project" for the two
# original channels (project is resolved by exact name, so it has
# no fixed id to store), str(channel_id) for any other channel.
DEFAULT_ENABLED = ("test", "project")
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


def _normalise_enabled(raw) -> list[str]:
    """Enabled-channel keys. Absent (pre-toggle state) = exactly
    the old test + project; an explicit empty list = all off."""
    if raw is None:
        return list(DEFAULT_ENABLED)
    if not isinstance(raw, list):
        raise ValueError("Invalid KU exam state; refusing to discard it")
    enabled: list[str] = []
    for item in raw:
        if item in DEFAULT_ENABLED:
            key = str(item)
        else:
            try:
                cid = int(item)
            except (TypeError, ValueError):
                raise ValueError(
                    "Invalid KU exam state; refusing to discard it")
            # The test channel under its numeric id is still "test".
            key = "test" if cid == TEST_CHANNEL_ID else str(cid)
        if key not in enabled:
            enabled.append(key)
    return enabled


def _normalise_state(data: dict) -> dict:
    """State v3: enabled channels + per-channel delivered + pending.

    Legacy state {"seen": [...]} and v2 state (delivered test /
    project, no enabled list) migrate as test + project enabled
    and delivered, so existing/baselined results never repost
    when this version deploys. "seen" is every result id known
    so far (delivered anywhere, pending, or spotted while a
    channel was off) — that is what a newly enabled channel
    baselines against, so missed results are never sent late.
    """
    seen = [int(i) for i in data.get("seen", [])]
    delivered_raw = data.get("delivered") or {}
    if not isinstance(delivered_raw, dict):
        raise ValueError("Invalid KU exam state; refusing to discard it")
    delivered = {}
    for name in DEFAULT_ENABLED:
        ids = delivered_raw.get(name, seen)  # legacy: both delivered
        if not isinstance(ids, list):
            raise ValueError("Invalid KU exam state; refusing to discard it")
        delivered[name] = sorted({int(i) for i in ids})[-_MAX_SEEN:]
    for name, ids in delivered_raw.items():
        if name in DEFAULT_ENABLED:
            continue
        if not isinstance(ids, list):
            raise ValueError("Invalid KU exam state; refusing to discard it")
        try:
            cid = int(name)
        except (TypeError, ValueError):
            raise ValueError("Invalid KU exam state; refusing to discard it")
        key = "test" if cid == TEST_CHANNEL_ID else str(cid)
        delivered[key] = sorted(
            set(delivered.get(key, [])) | {int(i) for i in ids})[-_MAX_SEEN:]
    pending_raw = data.get("pending") or {}
    if not isinstance(pending_raw, dict):
        raise ValueError("Invalid KU exam state; refusing to discard it")
    pending = {}
    for key, post in pending_raw.items():
        if isinstance(post, dict) and post.get("id"):
            pending[str(int(post["id"]))] = _pending_post(post)
    enabled = _normalise_enabled(data.get("enabled_channels"))
    for key in enabled:
        delivered.setdefault(key, [])
    # Fully delivered (to every enabled channel) posts are no
    # longer pending. With everything off, keep pending: turning
    # a channel back on baselines it instead of sending it late.
    if enabled:
        pending = {k: v for k, v in pending.items()
                   if any(int(k) not in delivered[key] for key in enabled)}
    known = set(seen)
    for ids in delivered.values():
        known.update(ids)
    known.update(int(k) for k in pending)
    return {"seen": sorted(known)[-_MAX_SEEN:], "delivered": delivered,
            "pending": pending, "enabled_channels": enabled}


def _pending_post(post: dict) -> dict:
    return {k: post[k] for k in ("id", "date", "slug", "link", "title")
            if k in post}


def _baseline_state(ids, enabled=None) -> dict:
    ids = sorted({int(i) for i in ids})[-_MAX_SEEN:]
    enabled = _normalise_enabled(enabled)
    delivered = {name: list(ids) for name in DEFAULT_ENABLED}
    for key in enabled:
        delivered[key] = list(ids)
    return {"seen": ids, "delivered": delivered, "pending": {},
            "enabled_channels": enabled}


def _load_state(path: Path = STATE_PATH) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("seen"), list):
        raise ValueError("Invalid KU exam state; refusing to discard it")
    return _normalise_state(data)


def _save_state(state: dict, path: Path = STATE_PATH) -> None:
    state = _normalise_state(state)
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


async def _resolve_test_channel(bot):
    cid = channel_id()
    if not cid:
        raise RuntimeError("KU channel is not the test channel")
    channel = bot.get_channel(cid)
    if channel is None:
        channel = await bot.fetch_channel(cid)
    return channel


def _same_guild(a, b) -> bool:
    ga, gb = getattr(a, "guild", None), getattr(b, "guild", None)
    if ga is None or gb is None:
        return False
    ida, idb = getattr(ga, "id", None), getattr(gb, "id", None)
    return ida == idb if ida and idb else ga is gb


def _valid_project_channel(channel, test_channel) -> bool:
    return (channel is not None
            and getattr(channel, "name", None) == PROJECT_CHANNEL_NAME
            and callable(getattr(channel, "send", None))
            and _same_guild(channel, test_channel))


async def _resolve_project_channel(bot, test_channel):
    """Exact-name "project" channel in the test channel's guild.

    Voice channels carry a text chat with .send in discord.py, so
    any send-capable channel type qualifies. Optional env id is
    validated to the same guild + exact name; anything else is
    refused (returns None, automatic test post still happens and
    project delivery retries next poll).
    """
    raw = os.getenv("KU_EXAM_PROJECT_CHANNEL_ID", "").strip()
    if raw:
        try:
            cid = int(raw)
        except ValueError:
            log.error("[ku] KU_EXAM_PROJECT_CHANNEL_ID is not a channel id")
            return None
        channel = bot.get_channel(cid)
        if channel is None:
            try:
                channel = await bot.fetch_channel(cid)
            except Exception as exc:
                log.error("[ku] project channel fetch failed (%s)",
                          type(exc).__name__)
                return None
        if not _valid_project_channel(channel, test_channel):
            log.error("[ku] configured project channel is not the "
                      "same-guild exact-name 'project' channel; refusing")
            return None
        return channel
    guild = getattr(test_channel, "guild", None)
    matches = [c for c in (getattr(guild, "channels", None) or [])
               if _valid_project_channel(c, test_channel)]
    if len(matches) != 1:
        log.error("[ku] expected exactly one 'project' channel in test "
                  "guild, found %d; project delivery will retry",
                  len(matches))
        return None
    return matches[0]


def _get_lock(bot) -> asyncio.Lock:
    """One lock for poll + toggle, so enabling a channel can never
    race a poll that is mid-delivery of a new result."""
    lock = getattr(bot, "_ku_exam_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        bot._ku_exam_lock = lock
    return lock


def can_manage_alerts(interaction) -> bool:
    """Guild owner or administrator only (DMs: nobody)."""
    guild = getattr(interaction, "guild", None)
    user = getattr(interaction, "user", None)
    if guild is None or user is None:
        return False
    if getattr(user, "id", None) is not None \
            and user.id == getattr(guild, "owner_id", None):
        return True
    perms = getattr(user, "guild_permissions", None)
    return bool(getattr(perms, "administrator", False))


async def _channel_key(bot, channel) -> str:
    """State key for a channel object: test / project / its id.

    The project channel is recognised by configured id, or by
    exact name "project" in the test channel's guild — the same
    rule automatic delivery uses — so toggling it off/on never
    creates a second numeric entry that would double-post.
    """
    cid = int(channel.id)
    if cid == TEST_CHANNEL_ID:
        return "test"
    raw = os.getenv("KU_EXAM_PROJECT_CHANNEL_ID", "").strip()
    if raw:
        try:
            if cid == int(raw):
                return "project"
        except ValueError:
            pass
    if getattr(channel, "name", None) == PROJECT_CHANNEL_NAME:
        try:
            test_channel = await _resolve_test_channel(bot)
        except Exception:
            test_channel = None
        if test_channel is not None and _valid_project_channel(
                channel, test_channel):
            return "project"
    return str(cid)


def _mention_kind(key: str) -> str:
    if key == "test":
        return "owner"
    if key == "project":
        return "everyone"
    return "everyone_if_allowed"


def _can_mention_everyone(channel) -> bool:
    guild = getattr(channel, "guild", None)
    me = getattr(guild, "me", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if me is None or not callable(permissions_for):
        return False
    try:
        return bool(permissions_for(me).mention_everyone)
    except Exception:
        return False


async def _resolve_enabled_channel(bot, key: str, test_channel):
    """Channel object for an enabled key (None = retry next poll)."""
    if key == "test":
        return test_channel
    if key == "project":
        return await _resolve_project_channel(bot, test_channel)
    cid = int(key)
    channel = bot.get_channel(cid)
    if channel is None:
        try:
            channel = await bot.fetch_channel(cid)
        except Exception as exc:
            log.error("[ku] enabled channel %s fetch failed (%s); "
                      "delivery will retry", cid, type(exc).__name__)
            return None
    if not callable(getattr(channel, "send", None)):
        log.error("[ku] enabled channel %s cannot receive messages; "
                  "delivery will retry", cid)
        return None
    return channel


async def set_alerts_enabled(bot, channel, enabled: bool, fetch=None,
                             state_path: Path = STATE_PATH) -> dict:
    """Turn automatic KU result posts on/off for one channel.

    Persisted in the state file under the poll lock. Turning a
    channel on baselines every result that already exists for
    that channel — known ids plus a fresh latest-results fetch,
    so even a result that appeared while the bot was down is
    not sent there; only future new results post. If that fetch
    fails, nothing is changed (raise) rather than risk posting
    an old result to the newly enabled channel. Turning off
    needs no fetch and stops future posts; turning back on
    baselines again, so missed results are never sent late.
    """
    if not callable(getattr(channel, "send", None)):
        raise ValueError("That channel cannot receive messages.")
    async with _get_lock(bot):
        key = await _channel_key(bot, channel)
        state = _load_state(state_path)
        if state is None:
            # No state yet: baseline first (like first poll), so
            # toggling before the first poll cannot spam old
            # results to the default channels either.
            posts = await _fetch_json_retry(MANUAL_LIST_URL, fetch)
            ids = [p["id"] for p in posts if isinstance(p, dict)
                   and p.get("id") and is_result(p)]
            keys = list(DEFAULT_ENABLED)
            if enabled and key not in keys:
                keys.append(key)
            if not enabled and key in keys:
                keys.remove(key)
            state = _baseline_state(ids, enabled=keys)
            _save_state(state, state_path)
            return {"key": key, "channel_id": int(channel.id),
                    "enabled": enabled, "changed": True,
                    "enabled_channels": list(state["enabled_channels"])}
        keys = list(state["enabled_channels"])
        if enabled == (key in keys):
            return {"key": key, "channel_id": int(channel.id),
                    "enabled": enabled, "changed": False,
                    "enabled_channels": keys}
        if enabled:
            posts = await _fetch_json_retry(MANUAL_LIST_URL, fetch)
            existing = {int(i) for i in state["seen"]}
            existing.update(int(k) for k in state["pending"])
            for post in posts:
                if isinstance(post, dict) and post.get("id") \
                        and is_result(post):
                    existing.add(int(post["id"]))
            state["seen"] = sorted(existing)[-_MAX_SEEN:]
            state["delivered"][key] = sorted(existing)[-_MAX_SEEN:]
            keys.append(key)
        else:
            keys.remove(key)
        state["enabled_channels"] = keys
        _save_state(state, state_path)
        log.info("[ku] alerts %s for channel %s (%s); enabled: %s",
                 "on" if enabled else "off", channel.id, key, keys)
        return {"key": key, "channel_id": int(channel.id),
                "enabled": enabled, "changed": True,
                "enabled_channels": list(keys)}


async def alert_status(bot, channel=None,
                       state_path: Path = STATE_PATH) -> dict:
    """Enabled channels (pre-toggle / no state = test + project),
    plus whether `channel` (if given) is one of them."""
    async with _get_lock(bot):
        state = _load_state(state_path)
        keys = (list(DEFAULT_ENABLED) if state is None
                else list(state["enabled_channels"]))
        channel_enabled = None
        if channel is not None:
            channel_enabled = await _channel_key(bot, channel) in keys
    return {"enabled_channels": keys,
            "channel_enabled": channel_enabled}


async def project_channel_id(bot):
    """Resolved project channel id for status display (or None)."""
    try:
        test_channel = await _resolve_test_channel(bot)
        project = await _resolve_project_channel(bot, test_channel)
    except Exception:
        return None
    return int(project.id) if project is not None else None


def describe_enabled(keys, project_channel_id=None) -> list[str]:
    """Human labels for /ku-alerts status."""
    labels = []
    for key in keys:
        if key == "test":
            labels.append(f"<#{TEST_CHANNEL_ID}> (test)")
        elif key == "project":
            labels.append(f"<#{project_channel_id}> (project)"
                          if project_channel_id else "#project (project)")
        else:
            labels.append(f"<#{key}>")
    return labels



async def _prepare_post(post: dict, fetch, download=None) -> dict:
    """Fetch PDF links + download files once, sendable to 2 channels."""
    pdfs: list[str] = []
    try:
        full = await _fetch_json_retry(POST_URL.format(id=int(post["id"])), fetch)
        pdfs = pdf_links(full)
        post = {**post, **{k: full[k] for k in ("link", "date") if full.get(k)}}
    except Exception as exc:  # notice link alone still beats silence
        log.warning("[ku] PDF lookup failed for %s (%s)",
                    post["id"], type(exc).__name__)
    download = download or (lambda u: asyncio.to_thread(_download_pdf, u))
    files_data, notes, total, used_names = [], [], 0, set()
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
            filename = f"{stem}-{len(files_data) + 1}.{ext}"
        used_names.add(filename)
        total += len(data)
        files_data.append((filename, data))
    return {"post": post, "pdfs": pdfs, "files_data": files_data,
            "notes": notes}


async def _send_prepared(channel, prepared: dict, latest: bool = False,
                         mention: str | None = None) -> None:
    """mention: "owner" (test, Aayush only) | "everyone" (project)
    | "everyone_if_allowed" (other channels: @everyone only when
    the bot has Mention Everyone there, else no mention)."""
    import discord  # lazy: keeps module importable in tests w/o discord.py
    text = format_message(prepared["post"], prepared["pdfs"],
                          latest=latest, notes=prepared["notes"])
    kwargs = {}
    kind = "latest" if latest else "new"
    if mention == "everyone" or (
            mention == "everyone_if_allowed"
            and _can_mention_everyone(channel)):
        text = f"@everyone 🔔 {kind} KU result!\n" + text
        kwargs["allowed_mentions"] = discord.AllowedMentions(
            everyone=True, roles=False, users=False)
    elif mention == "everyone_if_allowed":
        kwargs["allowed_mentions"] = discord.AllowedMentions(
            everyone=False, roles=False, users=False)
    elif mention == "owner":
        uid = notify_user_id(channel)
        if uid:
            text = f"<@{uid}> 🔔 {kind} KU result!\n" + text
            kwargs["allowed_mentions"] = discord.AllowedMentions(
                everyone=False, roles=False,
                users=[discord.Object(id=uid)])
    files = [discord.File(io.BytesIO(data), filename=filename)
             for filename, data in prepared["files_data"]]
    if files:
        await channel.send(text[:2000], files=files, **kwargs)
    else:
        await channel.send(text[:2000], **kwargs)


async def _post(bot, post: dict, fetch, latest: bool = False,
                download=None, notify: bool = False) -> None:
    """Manual post: test channel only, mentions Aayush."""
    channel = await _resolve_test_channel(bot)
    prepared = await _prepare_post(post, fetch, download=download)
    await _send_prepared(channel, prepared, latest=latest,
                         mention="owner" if notify else None)


async def poll_once(bot, fetch=None, state_path: Path = STATE_PATH,
                    manual: bool = False, download=None) -> dict:
    """Serialized check/post/state. Concurrent auto+manual (or two
    manual) calls coalesce: the waiter never re-posts a result the
    in-flight call just posted. A later, separate manual call still
    posts the latest to test again on purpose."""
    lock = _get_lock(bot)
    coalesce = lock.locked()
    async with lock:
        return await _poll_once_locked(
            bot, fetch, state_path, manual=manual, download=download,
            coalesce=coalesce)


async def _poll_once_locked(bot, fetch=None, state_path: Path = STATE_PATH,
                            manual: bool = False, download=None,
                            coalesce: bool = False) -> dict:
    """Automatic: new results to every enabled channel (per-channel
    dedupe). Manual (/ku-result): test only, even if test alerts
    are off — new-to-test, or latest labelled."""
    posts = await _fetch_json_retry(
        MANUAL_LIST_URL if manual else LIST_URL, fetch,
        attempts=3 if manual else 1)
    results = [p for p in posts if isinstance(p, dict) and p.get("id")
               and is_result(p)]
    state = _load_state(state_path)
    if state is None:  # first run: baseline silently, never spam old
        _save_state(_baseline_state(p["id"] for p in results), state_path)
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

    delivered = {name: set(ids) for name, ids in state["delivered"].items()}
    pending = dict(state["pending"])
    enabled = list(state["enabled_channels"])
    for key in enabled:
        delivered.setdefault(key, set())
    delivered.setdefault("test", set())
    # Every result spotted is "known", even while a channel is
    # off — re-enabling baselines against known, so a result
    # missed while off is never sent late.
    known = set(state["seen"])
    known.update(int(p["id"]) for p in results)

    def persist():
        _save_state({"seen": sorted(known),
                     "delivered": {k: sorted(v) for k, v in delivered.items()},
                     "pending": pending,
                     "enabled_channels": enabled}, state_path)

    # Candidates: pending retries (even if aged out of latest list)
    # plus listed results not yet delivered where they need to go.
    candidates: dict[int, dict] = {}
    for post in pending.values():
        candidates[int(post["id"])] = post
    for post in results:
        candidates.setdefault(int(post["id"]), post)
    if manual:
        todo = [p for p in candidates.values()
                if int(p["id"]) not in delivered["test"]]
    else:
        todo = [p for p in candidates.values()
                if any(int(p["id"]) not in delivered[key]
                       for key in enabled)]
    todo.sort(key=lambda p: int(p["id"]))

    if not todo:
        persist()  # record known ids spotted while channels were off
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

    # Resolve each needed channel once. Test is only resolved
    # when manual, test delivery, or project validation needs it.
    needed = ({"test"} if manual else
              {key for key in enabled
               if any(int(p["id"]) not in delivered[key] for p in todo)})
    test_channel = None
    if needed & {"test", "project"}:
        test_channel = await _resolve_test_channel(bot)
    channels = {}
    for key in needed:
        channels[key] = await _resolve_enabled_channel(
            bot, key, test_channel)

    posted = delivered_count = failed = 0
    for post in todo:
        pid = int(post["id"])
        keys = (["test"] if manual else
                [key for key in enabled if pid not in delivered[key]])
        if not keys:
            continue
        prepared = await _prepare_post(post, fetch, download=download)
        successes = 0
        sent_channel_ids = set()
        for name in keys:
            channel = channels.get(name)
            # Same physical channel under two keys (e.g. project
            # also enabled by id): one post, both marked delivered.
            if channel is not None and channel.id in sent_channel_ids:
                delivered[name].add(pid)
                successes += 1
                delivered_count += 1
                if enabled and all(pid in delivered[k] for k in enabled):
                    pending.pop(str(pid), None)
                persist()
                continue
            try:
                if channel is None:
                    raise RuntimeError(f"{name} channel unavailable")
                await _send_prepared(channel, prepared,
                                     mention=_mention_kind(name))
            except Exception as exc:
                failed += 1
                pending[str(pid)] = _pending_post(post)
                persist()  # retry only this channel next poll
                log.error("[ku] posting result %s to %s failed (%s); "
                          "will retry that channel only",
                          pid, name, type(exc).__name__)
                if manual:
                    raise
                continue
            sent_channel_ids.add(channel.id)
            delivered[name].add(pid)
            successes += 1
            delivered_count += 1
            if enabled and all(pid in delivered[k] for k in enabled):
                pending.pop(str(pid), None)
            else:
                pending[str(pid)] = _pending_post(post)
            persist()  # durable per channel, before next send
            log.info("[ku] posted new result %s to %s channel", pid, name)
        if successes:
            posted += 1
    out = {"baselined": 0, "posted": posted,
           "delivered": delivered_count, "failed": failed}
    return out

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

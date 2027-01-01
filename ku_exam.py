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
  - Private KU channel (/ku-setup, owner/admin): creates/reuses a
    "KU Result" role (no permissions) and a private text channel
    "ku" (or "ku-results" if a non-text "Ku" channel already
    exists), denies that role view on every other channel, and
    creates/reuses a permanent invite to the KU channel. Discord
    cannot join someone to a channel only — the invite joins the
    server, then on_member_join detects that invite's use count
    rising, assigns the role (so only the KU channel is visible),
    and posts one welcome. Existing members without the role are
    unaffected; owner/admins always bypass channel overwrites.
    Alerts are turned ON for the KU channel (baselined, future
    results only) and mention the KU role there. Setup ids/invite
    persist in this same state file ("ku_private") and survive
    every poll/toggle save. Needs the privileged Server Members
    intent plus Manage Roles/Channels/Guild, Create Instant
    Invite and Manage Messages (pin) — see README.
  - /ku-check (KU + test channels, ephemeral) looks a symbol/
    registration/name up via the minter KU result API; queries
    are never logged or stored, and are rate-limited per user.
    An optional `result` choice (autocomplete from the API's
    ?list=1 recent notices, cached 5 min) scopes the check to
    that one published notice: the bot sends post=<notice id>
    and also filters the reply to that notice client-side, so
    it stays correct whether or not the API honours post= yet.
  - Personal symbol watch (/ku-watch or /ask plain words, e.g.
    "my result code is 12730, notify me pass or fail when it
    publishes"): stored per user in this state file (the code
    must be stored to search future results; never logged).
    Existing results are searched immediately; future new
    results are searched automatically on the 30s poll and the
    user is mentioned once in the KU/test channel where they
    asked, with pass/fail + failed courses + official PDF.
    A new result that does not contain the code does not ping
    (it may be another program) and the watch stays on.
  - Buttons first (ku_panel.py): the pinned instructions in the
    KU channel and a panel in the test channel carry persistent
    buttons — Check Result, Watch My Code, My Watch, Turn
    Alerts On/Off, Choose Channel, Help — so nobody has to
    remember slash commands. Clicks open a modal (symbol /
    program), a result-notice dropdown, or a channel picker
    (owner/admin only for turning channel alerts on/off), and
    every reply is ephemeral. Slash commands stay as backup.
    Panels are only ever ensured in the KU channel and the
    test channel — never #general.
"""
import asyncio
import html
import io
import json
import logging
import os
import re
import tempfile
import time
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

# ── Private KU channel ────────────────────────────────────────────────────
KU_ROLE_NAME = "KU Result"
KU_CHANNEL_NAME = "ku"
KU_CHANNEL_FALLBACK_NAME = "ku-results"
KU_CHANNEL_TOPIC = ("KU exam result alerts — new results post here "
                    "automatically. Use /ku-check with your symbol "
                    "number or registration number.")
INSTRUCTIONS_MARKER = "🎓 **KU result alerts — how this channel works**"
PANEL_MARKER = "🎓 **KU results — tap a button**"
# Persistent button specs (ku_panel.py builds the real view;
# kept here so the panel shape is testable without discord.py).
PANEL_BUTTONS = (
    ("ku:check", "Check Result"),
    ("ku:watch", "Watch My Code"),
    ("ku:mywatch", "My Watch"),
    ("ku:alerts", "Turn Alerts On/Off"),
    ("ku:choose", "Choose Channel"),
    ("ku:help", "Help"),
)
# Bot permissions the private-channel system needs (guild-level).
KU_REQUIRED_PERMISSIONS = (
    "manage_roles", "manage_channels", "manage_guild",
    "create_instant_invite", "manage_messages",
    "view_channel", "send_messages", "read_message_history",
)
KU_CHECK_API_URL = "https://minter.balenshah.tech/api/ku-result"
KU_CHECK_TIMEOUT = 60
KU_CHECK_RATE_LIMIT = 5        # checks …
KU_CHECK_RATE_WINDOW = 60      # … per this many seconds, per user
KU_NOTICE_LIST_POSTS = 20      # recent notices offered as choices
KU_NOTICE_CACHE_SECONDS = 300  # autocomplete list cache (5 min)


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


def _normalise_ku_private(raw) -> dict:
    """Private-KU setup ids/invite, kept verbatim through every
    state save (poll, toggle, setup) so a restart/redeploy never
    loses the role/channel/invite. Unknown keys are dropped;
    ids must be ints, the rest short strings."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Invalid KU exam state; refusing to discard it")
    out = {}
    for key in ("guild_id", "role_id", "channel_id",
                "instructions_message_id", "panel_message_id",
                "test_panel_message_id"):
        if raw.get(key) is not None:
            try:
                out[key] = int(raw[key])
            except (TypeError, ValueError):
                raise ValueError(
                    "Invalid KU exam state; refusing to discard it")
    for key in ("channel_name", "invite_code", "invite_url"):
        if raw.get(key):
            out[key] = str(raw[key])[:300]
    return out


def _normalise_symbol_watches(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("Invalid KU exam state; refusing to discard it")
    out=[]
    for w in raw[:500]:
        if not isinstance(w, dict):
            continue
        try:
            uid=int(w["user_id"]); cid=int(w["channel_id"])
            q=validate_symbol_query(str(w.get("query") or ""))
        except Exception:
            continue
        def ids(key):
            v=w.get(key) or []
            return sorted({int(i) for i in v if str(i).isdigit()})[-100:] if isinstance(v,list) else []
        pending={}
        if isinstance(w.get("pending_posts"), dict):
            for k,v in list(w["pending_posts"].items())[:20]:
                if str(k).isdigit() and isinstance(v,dict):
                    pending[str(int(k))]={"post":_pending_post(v.get("post") or {"id":int(k)}),
                                          "attempts":int(v.get("attempts") or 0)}
        item={"user_id":uid,"channel_id":cid,"query":q,
              "program":str(w.get("program") or "")[:80],
              "baseline_ids":ids("baseline_ids"),"notified_ids":ids("notified_ids"),
              "pending_posts":pending,"created_at":int(w.get("created_at") or 0)}
        if item not in out:
            out.append(item)
    return out


def _normalise_state(data: dict) -> dict:
    """State v4: enabled channels + per-channel delivered + pending
    + ku_private setup + baselined flag.

    "baselined" is False only for a state file created by
    /ku-setup before the first poll/toggle baseline: the next
    poll baselines silently (preserving ku_private and the
    enabled list) instead of posting old results. Any state
    that already has a "seen" list is baselined.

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
    baselined = data.get("baselined")
    if baselined is None:  # legacy/v2/v3 state always had seen
        baselined = isinstance(data.get("seen"), list)
    return {"seen": sorted(known)[-_MAX_SEEN:], "delivered": delivered,
            "pending": pending, "enabled_channels": enabled,
            "ku_private": _normalise_ku_private(data.get("ku_private")),
            "symbol_watches": _normalise_symbol_watches(
                data.get("symbol_watches")),
            "baselined": bool(baselined)}


def _pending_post(post: dict) -> dict:
    return {k: post[k] for k in ("id", "date", "slug", "link", "title")
            if k in post}


def _baseline_state(ids, enabled=None, ku_private=None,
                    symbol_watches=None) -> dict:
    ids = sorted({int(i) for i in ids})[-_MAX_SEEN:]
    enabled = _normalise_enabled(enabled)
    delivered = {name: list(ids) for name in DEFAULT_ENABLED}
    for key in enabled:
        delivered[key] = list(ids)
    return {"seen": ids, "delivered": delivered, "pending": {},
            "enabled_channels": enabled,
            "ku_private": _normalise_ku_private(ku_private),
            "symbol_watches": _normalise_symbol_watches(symbol_watches),
            "baselined": True}


def _load_state(path: Path = STATE_PATH) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not (
            isinstance(data.get("seen"), list)
            or isinstance(data.get("ku_private"), dict)):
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
        if state is None or not state.get("baselined"):
            # No state yet (or /ku-setup ran before the first
            # poll): baseline first, so toggling before the
            # first poll cannot spam old results to the default
            # channels either. ku_private setup is preserved.
            posts = await _fetch_json_retry(MANUAL_LIST_URL, fetch)
            ids = [p["id"] for p in posts if isinstance(p, dict)
                   and p.get("id") and is_result(p)]
            keys = list(state["enabled_channels"]) if state \
                else list(DEFAULT_ENABLED)
            if enabled and key not in keys:
                keys.append(key)
            if not enabled and key in keys:
                keys.remove(key)
            state = _baseline_state(
                ids, enabled=keys,
                ku_private=state.get("ku_private") if state else None,
                symbol_watches=state.get("symbol_watches") if state else None)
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
                         mention: str | None = None,
                         mention_role_id: int | None = None) -> None:
    """mention: "owner" (test, Aayush only) | "everyone" (project)
    | "everyone_if_allowed" (other channels: @everyone only when
    the bot has Mention Everyone there, else no mention)
    | "role" (private KU channel: mention only the KU Result
    role, so students get notified and nobody else does)."""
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
    elif mention == "role":
        if mention_role_id:
            text = f"<@&{mention_role_id}> 🔔 {kind} KU result!\n" + text
            kwargs["allowed_mentions"] = discord.AllowedMentions(
                everyone=False, users=False,
                roles=[discord.Object(id=int(mention_role_id))])
        else:  # role id lost: post with no mention, never @everyone
            kwargs["allowed_mentions"] = discord.AllowedMentions(
                everyone=False, roles=False, users=False)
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
    if state is None or not state.get("baselined"):
        # First run (or /ku-setup before the first poll): baseline
        # silently, never spam old; keep setup + enabled channels.
        _save_state(_baseline_state(
            (p["id"] for p in results),
            enabled=state["enabled_channels"] if state else None,
            ku_private=state.get("ku_private") if state else None,
            symbol_watches=state.get("symbol_watches") if state else None),
            state_path)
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

    ku_private = state.get("ku_private") or {}
    symbol_watches = state.get("symbol_watches") or []

    def persist():
        _save_state({"seen": sorted(known),
                     "delivered": {k: sorted(v) for k, v in delivered.items()},
                     "pending": pending,
                     "enabled_channels": enabled,
                     "ku_private": ku_private,
                     "symbol_watches": symbol_watches,
                     "baselined": True}, state_path)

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
        if not manual:
            await _process_symbol_watches(bot, symbol_watches, [], persist)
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
                if ku_private.get("channel_id") \
                        and name == str(ku_private["channel_id"]):
                    # Private KU channel: ping the KU role only.
                    await _send_prepared(
                        channel, prepared, mention="role",
                        mention_role_id=ku_private.get("role_id"))
                else:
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
    if not manual:
        # Search the user's code in every genuinely new result
        # (not baselined/old ones) and ping pass/fail once.
        new_posts = [p for p in todo
                     if any(int(p["id"]) not in w["baseline_ids"]
                            for w in symbol_watches)]
        await _process_symbol_watches(bot, symbol_watches, new_posts, persist)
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


# ── Private KU channel: setup, invite, instructions ───────────────────────
# Discord reality: an invite joins the *server*, never a channel
# alone. So the KU invite is tracked, and a member who joins
# through it gets the "KU Result" role, which is denied view on
# every channel except the private KU channel. Members without
# the role (everyone already in the server) are untouched, and
# the guild owner / administrators bypass overwrites as usual.

class KuSetupError(Exception):
    """Setup failed; message is safe to show the owner/admin."""


def panel_text() -> str:
    """Short button-panel message (test channel)."""
    return (
        f"{PANEL_MARKER}\n"
        "No commands needed — tap a button below. Replies are "
        "private, only you see them.\n"
        "• **Check Result** — pick a published result, enter "
        "your symbol number, see pass/fail.\n"
        "• **Watch My Code** — bot searches every new result "
        "itself and pings you pass/fail once it publishes.\n"
        "• **My Watch** — see or stop your watch.\n"
        "• **Turn Alerts On/Off** / **Choose Channel** — pick "
        "which channel new KU results post in (server "
        "owner/admin only).\n"
        "• **Help** — how it all works."
    )


def help_text() -> str:
    """Ephemeral Help-button / /ask KU help reply."""
    return (
        "🎓 **KU results — easy way (buttons)**\n"
        "Use the buttons on the pinned panel in this channel — "
        "no commands to remember. Every reply is private.\n"
        "• **Check Result**: pick a published result from the "
        "dropdown (or All recent), then type your **symbol "
        "number** (e.g. `12649`) or registration number "
        "(e.g. `041103-25`). You get pass/fail + failed "
        "subjects + the official PDF.\n"
        "• **Watch My Code**: type your code once. The bot "
        "checks **every 30 seconds**, searches each new result "
        "itself, and mentions you **once** with pass/fail when "
        "your result publishes.\n"
        "• **My Watch**: see your watch, or turn it off.\n"
        "• **Turn Alerts On/Off** and **Choose Channel**: "
        "choose which channel new results post in and turn "
        "them on/off yourself (server owner/admin only). "
        "Turning a channel on never sends old results there — "
        "only new ones from then on.\n"
        "• \"Not found\" does **not** mean failed — your result "
        "may not be published yet, or be in another notice. "
        "Always verify in the official PDF.\n"
        "Plain words also work: `/ask check my result 12649`, "
        "`/ask my code is 12730 notify me pass or fail`, "
        "`/ask stop my ku watch`. Slash commands (`/ku-check`, "
        "`/ku-watch`, `/ku-alerts`) still work as backup."
    )


def instructions_text() -> str:
    return (
        f"{INSTRUCTIONS_MARKER}\n"
        "Welcome! This is the private KU exam-result channel — "
        "alerts are **already ON** for you.\n"
        "👇 **Just tap the buttons below this message** — no "
        "commands needed, and every reply is private (only you "
        "see it):\n"
        "• **Check Result** — pick a published result from the "
        "dropdown, enter your **symbol number** (examination "
        "roll no., e.g. `12649`) or **registration number** "
        "(e.g. `041103-25`), see pass/fail + failed subjects. "
        "Name search only works where KU prints names (some "
        "master-level lists); undergraduate PDFs list roll "
        "numbers, not names.\n"
        "• **Watch My Code** — enter your code once; the bot "
        "searches every new result itself and mentions you "
        "here once with pass/fail when it publishes.\n"
        "• **My Watch** — see or stop your watch. "
        "**Help** — how it all works.\n"
        "• **Turn Alerts On/Off** / **Choose Channel** — pick "
        "which channel new results post in (server owner/admin "
        "only).\n"
        "The bot checks exam.ku.edu.np **every 30 seconds**. "
        "When a new result is published it posts here **once**, "
        "with the official PDF attached, and mentions the "
        "KU Result role so you get a notification.\n"
        "• \"Not found\" does **not** mean failed — verify in the "
        "official PDF page the reply links to.\n"
        "• Too many notifications? Long-press / right-click this "
        "channel → **Mute Channel**. That only affects you. "
        "You can leave the server any time.\n"
        "• You joined through the KU link, so this is the only "
        "channel you can see. That is on purpose.\n"
        "Backup commands still work: `/ku-check`, `/ku-watch`, "
        "`/ku-alerts`, or plain words with `/ask`."
    )


def welcome_text(member) -> str:
    return (
        f"🎓 Welcome <@{member.id}>! KU result alerts are **ON** "
        "for you in this channel — new results post here "
        "automatically (checked every 30 seconds, PDF attached).\n"
        "👇 **Tap a button below** — **Check Result** to see "
        "your pass/fail privately (backup: `/ku-check`), or "
        "**Watch My Code** and "
        "the bot will search new results itself and ping you "
        "pass/fail when yours publishes. No commands needed. "
        "Full instructions are in the pinned message above. "
        "To stop notifications for yourself, mute this channel "
        "(long-press / right-click → Mute Channel)."
    )


def _channel_type_name(channel) -> str:
    ctype = getattr(channel, "type", "")
    return str(getattr(ctype, "name", ctype)).lower()


def _is_text_channel(channel) -> bool:
    return channel is not None and _channel_type_name(channel) in (
        "text", "news") and callable(getattr(channel, "send", None))


def missing_permissions(guild) -> list[str]:
    """Guild-level bot permissions still needed for KU setup."""
    me = getattr(guild, "me", None)
    perms = getattr(me, "guild_permissions", None)
    if perms is None:
        return list(KU_REQUIRED_PERMISSIONS)
    if getattr(perms, "administrator", False):
        return []
    return [name for name in KU_REQUIRED_PERMISSIONS
            if not getattr(perms, name, False)]


def _overwrite(**kwargs):
    import discord  # lazy, like _send_prepared
    return discord.PermissionOverwrite(**kwargs)


def _existing_overwrite(channel, target):
    for obj, overwrite in (getattr(channel, "overwrites", None)
                           or {}).items():
        if getattr(obj, "id", None) == getattr(target, "id", None) \
                and type(obj).__name__ == type(target).__name__:
            return overwrite
    return None


async def _ensure_overwrite(channel, target, reason, **desired) -> bool:
    """Set a channel overwrite only if it does not already match
    (keeps setup/join re-runs from burning Discord API calls)."""
    existing = _existing_overwrite(channel, target)
    if existing is not None and all(
            getattr(existing, name, None) is value
            for name, value in desired.items()):
        return False
    await channel.set_permissions(
        target, overwrite=_overwrite(**desired), reason=reason)
    return True


async def _ensure_ku_channel_overwrites(guild, role, channel) -> None:
    reason = "KU private channel setup"
    await _ensure_overwrite(channel, guild.default_role, reason,
                            view_channel=False)
    await _ensure_overwrite(
        channel, role, reason, view_channel=True, send_messages=True,
        read_message_history=True, use_application_commands=True)
    me = getattr(guild, "me", None)
    if me is not None:
        await _ensure_overwrite(
            channel, me, reason, view_channel=True, send_messages=True,
            read_message_history=True, manage_messages=True,
            create_instant_invite=True)


async def apply_channel_restrictions(guild, role, ku_channel) -> dict:
    """Deny the KU role view on every channel except the KU one.

    This is what makes invite joiners see only the KU channel.
    Existing members without the role keep seeing everything.
    Already-denied channels are skipped; failures are reported,
    not hidden."""
    changed, failed = 0, []
    for channel in list(getattr(guild, "channels", None) or []):
        if getattr(channel, "id", None) == getattr(ku_channel, "id", None):
            continue
        try:
            if await _ensure_overwrite(
                    channel, role, "KU private channel setup",
                    view_channel=False):
                changed += 1
        except Exception as exc:
            failed.append(str(getattr(channel, "name", channel.id)))
            log.error("[ku] could not restrict channel %s (%s)",
                      getattr(channel, "id", "?"), type(exc).__name__)
    return {"changed": changed, "failed": failed}


def parse_invite_code(value: str) -> str | None:
    value = (value or "").strip()
    match = re.search(r"(?:discord\.gg/|discord(?:app)?\.com/invite/)"
                      r"([A-Za-z0-9-]+)", value)
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9-]{2,32}", value):
        return value
    return None


def invite_url_for(code: str) -> str:
    return f"https://discord.gg/{code}"


def load_ku_private(state_path: Path = STATE_PATH) -> dict:
    try:
        state = _load_state(state_path)
    except Exception:
        log.error("[ku] could not read state for KU setup")
        return {}
    return dict(state.get("ku_private") or {}) if state else {}


async def _store_ku_private(bot, updates: dict,
                            state_path: Path = STATE_PATH) -> dict:
    """Merge setup ids into ku_exam_state.json under the poll
    lock, preserving seen/delivered/enabled exactly. A state
    file created here (setup before first poll) is marked
    un-baselined so the first poll baselines instead of
    posting old results. If the KU channel was recreated, the
    dead old channel id leaves the enabled list."""
    async with _get_lock(bot):
        state = _load_state(state_path)
        if state is None:
            state = {"seen": [], "delivered": {}, "pending": {},
                     "enabled_channels": list(DEFAULT_ENABLED),
                     "ku_private": {}, "baselined": False}
        merged = {**(state.get("ku_private") or {}), **updates}
        old_channel = (state.get("ku_private") or {}).get("channel_id")
        if old_channel and merged.get("channel_id") \
                and int(old_channel) != int(merged["channel_id"]):
            state["enabled_channels"] = [
                key for key in state["enabled_channels"]
                if key != str(old_channel)]
        state["ku_private"] = _normalise_ku_private(merged)
        _save_state(state, state_path)
        return dict(state["ku_private"])


async def _ensure_invite(guild, channel, stored: dict):
    """Permanent invite to the KU channel: reuse the stored one
    while it is still valid, create exactly one otherwise.
    KU_DISCORD_INVITE_URL overrides the reported/tracked invite
    (e.g. a vanity/custom link the owner made by hand)."""
    env_url = os.getenv("KU_DISCORD_INVITE_URL", "").strip()
    if env_url:
        code = parse_invite_code(env_url)
        warning = None if code else (
            "KU_DISCORD_INVITE_URL is set but no invite code could "
            "be read from it, so joins through it cannot be "
            "detected automatically.")
        return env_url, code, False, warning
    stored_code = stored.get("invite_code")
    if stored_code:
        try:
            invites = await guild.invites()
        except Exception as exc:
            log.warning("[ku] could not list invites (%s); reusing "
                        "stored invite", type(exc).__name__)
            return (stored.get("invite_url") or invite_url_for(stored_code),
                    stored_code, False,
                    "Could not verify the stored invite (bot may "
                    "need Manage Server); reusing it as-is.")
        for invite in invites or []:
            if getattr(invite, "code", None) != stored_code:
                continue
            invite_channel = getattr(invite, "channel", None)
            invite_channel_id = getattr(
                invite, "channel_id", getattr(invite_channel, "id", None))
            if invite_channel_id == channel.id \
                    and getattr(invite, "max_age", 0) in (0, None) \
                    and not getattr(invite, "revoked", False):
                return (getattr(invite, "url", None)
                        or invite_url_for(stored_code),
                        stored_code, False, None)
            break  # stored invite exists but is wrong/expired
    invite = await channel.create_invite(
        max_age=0, max_uses=0, unique=True,
        reason="KU result alerts invite (permanent)")
    code = getattr(invite, "code", None) or parse_invite_code(
        getattr(invite, "url", ""))
    return (getattr(invite, "url", None) or invite_url_for(code),
            code, True, None)


def _panel_view():
    """Persistent button view, or None when discord.py / the
    panel module is unavailable (unit-test stubs) — the text
    still posts, buttons attach on the real bot."""
    try:
        import ku_panel
        return ku_panel.KuPanelView()
    except Exception:
        return None


async def _edit_with_panel(message, text):
    view = _panel_view()
    if view is not None:
        try:
            await message.edit(content=text, view=view)
            return
        except TypeError:
            pass  # test fakes without a view kwarg
    if getattr(message, "content", "") != text:
        await message.edit(content=text)


async def ensure_instructions(bot, channel, stored_message_id=None):
    """One pinned instructions message WITH the button panel,
    never duplicates: reuse the stored message, else a pinned
    marker message, else send + pin a new one. Re-running (or
    startup) edits the existing pinned message in place, so
    deploying buttons never spams a second panel."""
    import discord
    text = instructions_text()
    bot_id = getattr(getattr(bot, "user", None), "id", None)

    async def adopt(message, pinned):
        await _edit_with_panel(message, text)
        warning = None
        if not pinned:
            try:
                await message.pin(reason="KU result instructions")
            except Exception as exc:
                warning = ("Instructions message exists but could "
                           "not be pinned (bot needs Manage "
                           f"Messages): {type(exc).__name__}")
        return int(message.id), False, warning

    if stored_message_id:
        try:
            message = await channel.fetch_message(int(stored_message_id))
        except Exception:
            message = None
        if message is not None and INSTRUCTIONS_MARKER in (
                getattr(message, "content", "") or ""):
            return await adopt(message, bool(
                getattr(message, "pinned", False)))
    try:
        pins = await channel.pins()
    except Exception:
        pins = []
    for message in pins or []:
        if INSTRUCTIONS_MARKER not in (getattr(message, "content", "")
                                       or ""):
            continue
        author_id = getattr(getattr(message, "author", None), "id", None)
        if bot_id is not None and author_id != bot_id:
            continue
        return await adopt(message, True)
    send_kwargs = {"allowed_mentions": discord.AllowedMentions(
        everyone=False, roles=False, users=False)}
    view = _panel_view()
    if view is not None:
        send_kwargs["view"] = view
    try:
        message = await channel.send(text, **send_kwargs)
    except TypeError:
        send_kwargs.pop("view", None)
        message = await channel.send(text, **send_kwargs)
    warning = None
    try:
        await message.pin(reason="KU result instructions")
    except Exception as exc:
        warning = ("Instructions posted but could not be pinned "
                   "(bot needs Manage Messages): "
                   f"{type(exc).__name__}")
    return int(message.id), True, warning


async def ensure_ku_panel(bot, channel, stored_message_id=None):
    """One button-panel message in `channel`, never duplicates.

    Only ever called for the private KU channel and the test
    channel (callers enforce that; never #general). Reuses the
    stored message, else a pinned panel/instructions message,
    else sends one. Returns (message_id, created)."""
    import discord
    text = panel_text()
    bot_id = getattr(getattr(bot, "user", None), "id", None)
    message = None
    if stored_message_id:
        try:
            message = await channel.fetch_message(
                int(stored_message_id))
        except Exception:
            message = None
        if message is not None and PANEL_MARKER not in (
                getattr(message, "content", "") or ""):
            message = None
    if message is None:
        try:
            pins = await channel.pins()
        except Exception:
            pins = []
        for pinned in pins or []:
            content = getattr(pinned, "content", "") or ""
            if PANEL_MARKER not in content:
                continue
            author_id = getattr(
                getattr(pinned, "author", None), "id", None)
            if bot_id is not None and author_id != bot_id:
                continue
            message = pinned
            break
    if message is not None:
        await _edit_with_panel(message, text)
        return int(message.id), False
    send_kwargs = {"allowed_mentions": discord.AllowedMentions(
        everyone=False, roles=False, users=False)}
    view = _panel_view()
    if view is not None:
        send_kwargs["view"] = view
    try:
        message = await channel.send(text, **send_kwargs)
    except TypeError:
        send_kwargs.pop("view", None)
        message = await channel.send(text, **send_kwargs)
    return int(message.id), True


async def setup_ku_private(bot, guild, fetch=None,
                           state_path: Path = STATE_PATH) -> dict:
    """Create/reuse role + private channel + permanent invite,
    restrict the role everywhere else, turn alerts ON for the
    KU channel (baselined), pin instructions, cache invites.
    Safe to re-run: everything existing is reused."""
    if guild is None:
        raise KuSetupError("Run /ku-setup inside the server.")
    warnings: list[str] = []
    missing = missing_permissions(guild)
    if missing:
        warnings.append("Bot is missing permission(s): "
                        + ", ".join(missing)
                        + ". Setup was still attempted.")
    stored = load_ku_private(state_path)
    if stored.get("guild_id") and int(stored["guild_id"]) != int(guild.id):
        warnings.append("Previous KU setup was for a different "
                        "server; it has been replaced.")
        stored = {}

    # Role (no permissions of its own; mentionable so result
    # posts can ping exactly the KU students).
    role = None
    if stored.get("role_id") and callable(getattr(guild, "get_role", None)):
        role = guild.get_role(int(stored["role_id"]))
    if role is None:
        role = next((r for r in (getattr(guild, "roles", None) or [])
                     if getattr(r, "name", None) == KU_ROLE_NAME), None)
    role_created = False
    if role is None:
        import discord
        try:
            role = await guild.create_role(
                name=KU_ROLE_NAME, permissions=discord.Permissions.none(),
                mentionable=True, hoist=False,
                reason="KU result alerts (private channel access)")
        except Exception as exc:
            raise KuSetupError(
                "Could not create the 'KU Result' role — the bot "
                "needs Manage Roles, with its own role above the "
                f"new role. ({type(exc).__name__})") from exc
        role_created = True
    elif getattr(getattr(role, "permissions", None), "value", 0):
        warnings.append("Existing 'KU Result' role has permissions "
                        "of its own; they were left unchanged — "
                        "check them in Server Settings → Roles.")
    me = getattr(guild, "me", None)
    top = getattr(getattr(me, "top_role", None), "position", None)
    if top is not None and getattr(role, "position", 0) >= top:
        warnings.append("The bot's highest role is not above "
                        "'KU Result', so it cannot assign that role "
                        "to new members. Move the bot's role up in "
                        "Server Settings → Roles.")

    # Channel: text "ku", unless a non-text "Ku" (voice) already
    # exists — then "ku-results" so the two are not confused.
    channel = None
    if stored.get("channel_id") \
            and callable(getattr(guild, "get_channel", None)):
        candidate = guild.get_channel(int(stored["channel_id"]))
        if _is_text_channel(candidate):
            channel = candidate
    channels = list(getattr(guild, "channels", None) or [])
    if channel is None:
        channel = next((c for c in channels
                        if _is_text_channel(c)
                        and getattr(c, "name", None) == KU_CHANNEL_NAME),
                       None)
    channel_created = False
    if channel is not None and not stored.get("channel_id"):
        warnings.append(f"Existing #{channel.name} channel was "
                        "adopted and made private to the KU "
                        "Result role.")
    if channel is None:
        name = KU_CHANNEL_NAME
        if any(getattr(c, "name", "").lower() == KU_CHANNEL_NAME
               and not _is_text_channel(c) for c in channels):
            name = KU_CHANNEL_FALLBACK_NAME
            channel = next((c for c in channels
                            if _is_text_channel(c)
                            and getattr(c, "name", None) == name), None)
        if channel is None:
            overwrites = {
                guild.default_role: _overwrite(view_channel=False),
                role: _overwrite(view_channel=True, send_messages=True,
                                 read_message_history=True,
                                 use_application_commands=True),
            }
            if me is not None:
                overwrites[me] = _overwrite(
                    view_channel=True, send_messages=True,
                    read_message_history=True, manage_messages=True,
                    create_instant_invite=True)
            try:
                channel = await guild.create_text_channel(
                    name, overwrites=overwrites, topic=KU_CHANNEL_TOPIC,
                    reason="KU result alerts (private channel)")
            except Exception as exc:
                raise KuSetupError(
                    f"Could not create the #{name} channel — the "
                    "bot needs Manage Channels. "
                    f"({type(exc).__name__})") from exc
            channel_created = True
    try:
        await _ensure_ku_channel_overwrites(guild, role, channel)
    except Exception as exc:
        warnings.append("Could not set all KU channel permissions "
                        f"({type(exc).__name__}); check the channel "
                        "is private to the KU Result role.")
    restricted = await apply_channel_restrictions(guild, role, channel)
    if restricted["failed"]:
        warnings.append("Could not hide these channels from the "
                        "KU Result role: "
                        + ", ".join(restricted["failed"]))

    try:
        invite_url, invite_code, invite_created, warning = \
            await _ensure_invite(guild, channel, stored)
    except Exception as exc:
        raise KuSetupError(
            "Role/channel are ready but the permanent invite "
            "could not be created — the bot needs Create Instant "
            f"Invite. ({type(exc).__name__})") from exc
    if warning:
        warnings.append(warning)

    await _store_ku_private(bot, {
        "guild_id": int(guild.id), "role_id": int(role.id),
        "channel_id": int(channel.id),
        "channel_name": str(channel.name),
        "invite_code": invite_code, "invite_url": invite_url,
    }, state_path)

    # Alerts ON for the KU channel, baselined (future only).
    alerts_on = True
    try:
        await set_alerts_enabled(bot, channel, True, fetch=fetch,
                                 state_path=state_path)
    except Exception as exc:
        # KU site unreachable: still enable, baselined against
        # everything already known, rather than leaving the new
        # channel with alerts off.
        log.warning("[ku] setup baseline fetch failed (%s); "
                    "enabling against known results",
                    type(exc).__name__)
        async with _get_lock(bot):
            state = _load_state(state_path)
            key = str(channel.id)
            if key not in state["enabled_channels"]:
                state["enabled_channels"].append(key)
            known = set(state["seen"])
            known.update(int(k) for k in state["pending"])
            state["delivered"][key] = sorted(known)[-_MAX_SEEN:]
            _save_state(state, state_path)
        warnings.append("KU site was unreachable while turning "
                        "alerts on; alerts are ON and baselined "
                        "against already-known results.")

    instructions_id, instructions_created = None, False
    try:
        instructions_id, instructions_created, warning = \
            await ensure_instructions(
                bot, channel, stored.get("instructions_message_id"))
        if warning:
            warnings.append(warning)
        await _store_ku_private(
            bot, {"instructions_message_id": instructions_id},
            state_path)
    except Exception as exc:
        warnings.append("Could not post the pinned instructions "
                        f"({type(exc).__name__}).")

    await refresh_invite_cache(bot, guild)
    log.info("[ku] private KU channel ready: #%s role=%s invite=%s",
             channel.name, role.id, invite_code)
    return {
        "guild_id": int(guild.id), "role_id": int(role.id),
        "role_created": role_created,
        "channel_id": int(channel.id),
        "channel_name": str(channel.name),
        "channel_created": channel_created,
        "invite_url": invite_url, "invite_code": invite_code,
        "invite_created": invite_created,
        "alerts_on": alerts_on,
        "instructions_message_id": instructions_id,
        "instructions_created": instructions_created,
        "restricted_changed": restricted["changed"],
        "missing_permissions": missing, "warnings": warnings,
    }


def ku_private_status(state_path: Path = STATE_PATH) -> dict:
    """Setup state for /ku-invite and /ku-alerts status."""
    try:
        state = _load_state(state_path)
    except Exception:
        state = None
    stored = dict(state.get("ku_private") or {}) if state else {}
    enabled = list(state["enabled_channels"]) if state else []
    env_url = os.getenv("KU_DISCORD_INVITE_URL", "").strip()
    if env_url:
        stored["invite_url"] = env_url
        stored["invite_code"] = parse_invite_code(env_url) \
            or stored.get("invite_code")
    return {
        **stored,
        "configured": bool(stored.get("channel_id")
                           and stored.get("role_id")),
        "alerts_on": bool(stored.get("channel_id"))
        and str(stored["channel_id"]) in enabled,
        "enabled_channels": enabled,
    }


def is_ku_channel(channel_id, state_path: Path = STATE_PATH) -> bool:
    stored = load_ku_private(state_path)
    return bool(stored.get("channel_id")) \
        and int(channel_id) == int(stored["channel_id"])


def ku_check_allowed(channel_id, state_path: Path = STATE_PATH) -> bool:
    """ /ku-check works in the private KU channel and test only."""
    return int(channel_id) == TEST_CHANNEL_ID \
        or is_ku_channel(channel_id, state_path)


# ── Private KU channel: invite tracking + member join ─────────────────────

def _invite_uses_map(bot) -> dict:
    uses = getattr(bot, "_ku_invite_uses", None)
    if uses is None:
        uses = {}
        bot._ku_invite_uses = uses
    return uses


async def refresh_invite_cache(bot, guild=None) -> dict:
    """Snapshot invite use counts (the baseline join detection
    compares against). Needs Manage Server; failure is logged
    and reported in the return value, never raised into
    on_ready."""
    guilds = [guild] if guild is not None \
        else list(getattr(bot, "guilds", None) or [])
    result = {}
    for item in guilds:
        try:
            invites = await item.invites()
        except Exception as exc:
            log.error("[ku] could not list invites in guild %s (%s) "
                      "— KU join detection needs Manage Server",
                      getattr(item, "id", "?"), type(exc).__name__)
            result[getattr(item, "id", None)] = None
            continue
        _invite_uses_map(bot)[item.id] = {
            invite.code: int(getattr(invite, "uses", 0) or 0)
            for invite in invites or [] if getattr(invite, "code", None)}
        result[item.id] = len(_invite_uses_map(bot)[item.id])
    return result


def on_invite_create(bot, invite) -> None:
    guild = getattr(invite, "guild", None)
    if guild is not None and getattr(invite, "code", None):
        _invite_uses_map(bot).setdefault(guild.id, {})[invite.code] = \
            int(getattr(invite, "uses", 0) or 0)


def on_invite_delete(bot, invite) -> None:
    guild = getattr(invite, "guild", None)
    if guild is not None and getattr(invite, "code", None):
        _invite_uses_map(bot).get(guild.id, {}).pop(invite.code, None)


async def handle_member_join(bot, member,
                             state_path: Path = STATE_PATH) -> dict:
    """If the member joined through the tracked KU invite,
    assign the KU Result role (only the KU channel stays
    visible) and post one welcome mentioning them. Any other
    join is left completely alone.

    Detection: the tracked invite's use count rose since the
    cached snapshot. One increment is consumed per join event,
    so two students joining at once each get the role. A join
    while the bot was offline, via a vanity URL, or when invite
    listing is not permitted cannot be detected — the owner can
    assign the role by hand for those."""
    import discord
    if getattr(member, "bot", False):
        return {"joined_via_ku": False, "reason": "bot"}
    guild = getattr(member, "guild", None)
    stored = load_ku_private(state_path)
    env_code = parse_invite_code(
        os.getenv("KU_DISCORD_INVITE_URL", ""))
    tracked = env_code or stored.get("invite_code")
    if guild is None or not stored.get("channel_id") or not tracked \
            or (stored.get("guild_id")
                and int(stored["guild_id"]) != int(guild.id)):
        if guild is not None:
            await refresh_invite_cache(bot, guild)
        return {"joined_via_ku": False, "reason": "not_setup"}
    try:
        invites = await guild.invites()
    except Exception as exc:
        log.error("[ku] member joined but invites cannot be listed "
                  "(%s) — KU join detection needs Manage Server",
                  type(exc).__name__)
        return {"joined_via_ku": False, "reason": "invites_unavailable"}
    current = {invite.code: int(getattr(invite, "uses", 0) or 0)
               for invite in invites or []
               if getattr(invite, "code", None)}
    cache = _invite_uses_map(bot).setdefault(guild.id, {})
    if tracked not in current:
        _invite_uses_map(bot)[guild.id] = current
        log.error("[ku] tracked KU invite no longer exists; "
                  "re-run /ku-setup")
        return {"joined_via_ku": False, "reason": "invite_missing"}
    # No cached baseline (cache refresh failed at startup): the
    # first join cannot be attributed — baseline now instead of
    # guessing and restricting the wrong member.
    delta = current[tracked] - cache.get(tracked, current[tracked])
    new_cache = dict(current)
    if delta > 0:
        # Consume one increment for this join; keep any extra
        # increments for the join events still to come.
        new_cache[tracked] = current[tracked] - delta + 1
    else:
        for code, uses in current.items():
            if uses > cache.get(code, uses):
                new_cache[code] = cache.get(code, uses) + 1
                break
    _invite_uses_map(bot)[guild.id] = new_cache
    if delta <= 0:
        return {"joined_via_ku": False, "reason": "other_invite"}

    role = guild.get_role(int(stored["role_id"])) \
        if stored.get("role_id") \
        and callable(getattr(guild, "get_role", None)) else None
    channel = guild.get_channel(int(stored["channel_id"])) \
        if callable(getattr(guild, "get_channel", None)) else None
    if role is None or channel is None:
        log.error("[ku] KU role/channel missing on join; "
                  "re-run /ku-setup")
        return {"joined_via_ku": True, "reason": "setup_incomplete",
                "role_assigned": False, "welcomed": False}
    role_assigned = False
    if int(role.id) not in {int(r.id) for r in
                            (getattr(member, "roles", None) or [])}:
        try:
            await member.add_roles(
                role, reason="Joined through the KU result invite")
            role_assigned = True
        except Exception as exc:
            log.error("[ku] could not assign KU role (%s) — bot "
                      "role must be above 'KU Result'",
                      type(exc).__name__)
            return {"joined_via_ku": True,
                    "reason": "role_assign_failed",
                    "role_assigned": False, "welcomed": False}
    # A channel created since setup must not leak to KU members.
    try:
        await apply_channel_restrictions(guild, role, channel)
    except Exception as exc:
        log.error("[ku] restriction re-apply failed (%s)",
                  type(exc).__name__)
    welcomed = False
    recent = getattr(bot, "_ku_welcomed_at", None)
    if recent is None:
        recent = {}
        bot._ku_welcomed_at = recent
    key = (int(guild.id), int(member.id))
    if time.monotonic() - recent.get(key, -1e9) > 60:
        try:
            send_kwargs = {"allowed_mentions":
                           discord.AllowedMentions(
                               everyone=False, roles=False,
                               users=[discord.Object(
                                   id=int(member.id))])}
            view = _panel_view()
            if view is not None:
                send_kwargs["view"] = view
            try:
                await channel.send(welcome_text(member),
                                   **send_kwargs)
            except TypeError:
                send_kwargs.pop("view", None)
                await channel.send(welcome_text(member),
                                   **send_kwargs)
            recent[key] = time.monotonic()
            welcomed = True
        except Exception as exc:
            log.error("[ku] welcome message failed (%s)",
                      type(exc).__name__)
    log.info("[ku] member joined via KU invite; role assigned=%s "
             "welcomed=%s", role_assigned, welcomed)
    return {"joined_via_ku": True, "reason": "ku_invite",
            "role_assigned": role_assigned, "welcomed": welcomed}


async def on_channel_create(bot, channel,
                            state_path: Path = STATE_PATH) -> bool:
    """New channels must not become visible to KU-only members."""
    guild = getattr(channel, "guild", None)
    stored = load_ku_private(state_path)
    if guild is None or not stored.get("role_id") \
            or int(channel.id) == int(stored.get("channel_id") or 0) \
            or (stored.get("guild_id")
                and int(stored["guild_id"]) != int(guild.id)):
        return False
    role = guild.get_role(int(stored["role_id"])) \
        if callable(getattr(guild, "get_role", None)) else None
    if role is None:
        return False
    try:
        await _ensure_overwrite(channel, role,
                                "KU private channel setup",
                                view_channel=False)
        return True
    except Exception as exc:
        log.error("[ku] could not hide new channel %s from KU "
                  "role (%s)", getattr(channel, "id", "?"),
                  type(exc).__name__)
        return False


async def ensure_panels(bot, state_path: Path = STATE_PATH) -> dict:
    """Button panels on startup / /ku-panel: pinned instructions
    in the private KU channel (edited in place) + one panel in
    the test channel. Those two channels ONLY — never #general
    or anywhere else. Idempotent: stored message ids are
    reused, a deleted panel is recreated exactly once."""
    stored = load_ku_private(state_path)
    out = {"ku_panel": None, "test_panel": None}
    # Private KU channel: buttons ride the pinned instructions.
    if stored.get("channel_id"):
        channel = None
        getter = getattr(bot, "get_channel", None)
        if callable(getter):
            channel = getter(int(stored["channel_id"]))
        if channel is None and callable(
                getattr(bot, "fetch_channel", None)):
            try:
                channel = await bot.fetch_channel(
                    int(stored["channel_id"]))
            except Exception:
                channel = None
        if channel is not None and callable(
                getattr(channel, "send", None)):
            try:
                mid, created, _warning = await ensure_instructions(
                    bot, channel,
                    stored.get("instructions_message_id"))
                if mid != stored.get("instructions_message_id"):
                    await _store_ku_private(
                        bot, {"instructions_message_id": mid},
                        state_path)
                out["ku_panel"] = {"message_id": mid,
                                   "created": created}
            except Exception as exc:
                log.warning("[ku] KU panel ensure failed (%s)",
                            type(exc).__name__)
    # Test channel panel (owner's testing ground).
    try:
        test_channel = await _resolve_test_channel(bot)
    except Exception:
        test_channel = None
    if test_channel is not None and int(test_channel.id) == \
            TEST_CHANNEL_ID and callable(
                getattr(test_channel, "send", None)):
        try:
            mid, created = await ensure_ku_panel(
                bot, test_channel,
                stored.get("test_panel_message_id"))
            if mid != stored.get("test_panel_message_id"):
                await _store_ku_private(
                    bot, {"test_panel_message_id": mid}, state_path)
            out["test_panel"] = {"message_id": mid,
                                 "created": created}
        except Exception as exc:
            log.warning("[ku] test panel ensure failed (%s)",
                        type(exc).__name__)
    return out


async def on_ready_ku(bot, state_path: Path = STATE_PATH) -> dict:
    """Startup/reconnect: baseline invite uses, re-hide any
    channel created while the bot was down, and make sure the
    button panels exist (KU pinned message + test channel).
    Never creates the role/channel by itself — that is
    /ku-setup's job."""
    cached = await refresh_invite_cache(bot)
    stored = load_ku_private(state_path)
    restricted = None
    if stored.get("guild_id") and stored.get("role_id") \
            and stored.get("channel_id"):
        guild = next((g for g in (getattr(bot, "guilds", None) or [])
                      if int(g.id) == int(stored["guild_id"])), None)
        if guild is not None and callable(getattr(guild, "get_role", None)):
            role = guild.get_role(int(stored["role_id"]))
            channel = guild.get_channel(int(stored["channel_id"]))
            if role is not None and channel is not None:
                try:
                    await _ensure_ku_channel_overwrites(
                        guild, role, channel)
                    restricted = await apply_channel_restrictions(
                        guild, role, channel)
                except Exception as exc:
                    log.error("[ku] startup restriction check "
                              "failed (%s)", type(exc).__name__)
    panels = await ensure_panels(bot, state_path)
    return {"invite_cache": cached, "restricted": restricted,
            "panels": panels}


# ── /ku-check: symbol / registration / name lookup ────────────────────────
# Backend: GET {KU_RESULT_API_URL}?q=… (minter). Response shape:
# {ok, q, type: roll|registration|name, scannedNotices,
#  scannedPdfs, matches: [{notice, date, link, pdf, page,
#  heading, status: pass|subject-pass|fail|compartment|
#  name-found|notice, roll?, reg?, courses?, conflict?, line?}],
#  note}. Queries are never logged or stored anywhere here.

def validate_ku_query(query: str) -> str:
    query = " ".join(str(query or "").split())
    if len(query) < 2 or len(query) > 60:
        raise ValueError("Enter your symbol number, registration "
                         "number, or name (2–60 characters).")
    if any(ord(ch) < 32 for ch in query) or "@" in query \
            or "<" in query or ">" in query:
        raise ValueError("That does not look like a symbol number, "
                         "registration number, or name.")
    return query


def ku_check_rate_limited(bot, user_id, now: float | None = None) -> bool:
    """5 checks/minute/user; the query itself is never stored."""
    now = time.monotonic() if now is None else now
    times = getattr(bot, "_ku_check_times", None)
    if times is None:
        times = {}
        bot._ku_check_times = times
    recent = [t for t in times.get(int(user_id), [])
              if now - t < KU_CHECK_RATE_WINDOW]
    if len(recent) >= KU_CHECK_RATE_LIMIT:
        times[int(user_id)] = recent
        return True
    recent.append(now)
    times[int(user_id)] = recent
    return False


def _fetch_ku_check_json(url: str):
    req = urllib.request.Request(
        url, headers={"User-Agent": "FootballBot-KU-check/1.0"})
    with urllib.request.urlopen(req, timeout=KU_CHECK_TIMEOUT) as resp:
        return json.loads(resp.read(2 * 1024 * 1024).decode(
            "utf-8", "replace"))


def _ku_api_base() -> str:
    return os.getenv("KU_RESULT_API_URL", "").strip() \
        or KU_CHECK_API_URL


def validate_ku_post_id(value) -> int | None:
    """Chosen-notice id from autocomplete (None = all recent)."""
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if not text.isdigit() or not (0 < int(text) < 2**31):
        raise ValueError("Pick a result from the list shown in "
                         "the `result` option, or leave it empty "
                         "to search all recent results.")
    return int(text)


async def fetch_ku_check(query: str, fetch=None,
                         post_id=None) -> dict:
    query = validate_ku_query(query)
    post_id = validate_ku_post_id(post_id)
    base = _ku_api_base()
    url = base + ("&" if "?" in base else "?") \
        + "q=" + urllib.parse.quote(query)
    if post_id is not None:
        # Scoped to the chosen notice. post=<id> is the param the
        # minter is expected to honour; posts= widens the scan so
        # an older chosen notice is still reached if it does not.
        # Either way format_ku_check filters to the chosen notice.
        url += f"&post={post_id}&posts=30"
    fetch = fetch or (lambda u: asyncio.to_thread(_fetch_ku_check_json, u))
    data = await fetch(url)
    if not isinstance(data, dict):
        raise ValueError("KU result lookup returned no data")
    return data


_ku_notice_cache = {"at": 0.0, "notices": []}


def _normalise_ku_notices(data) -> list[dict]:
    notices = []
    for item in (data.get("notices") or []) if isinstance(
            data, dict) else []:
        if not isinstance(item, dict):
            continue
        try:
            nid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        notices.append({
            "id": nid,
            "title": " ".join(str(item.get("title") or "").split()),
            "date": str(item.get("date") or "")[:10],
            "link": item.get("link"),
            "pdfs": [u for u in (item.get("pdfs") or [])
                     if isinstance(u, str)],
        })
    return notices


async def fetch_ku_notices(fetch=None, now=None) -> list[dict]:
    """Recent published result notices for autocomplete.

    Cached ~5 min; on API failure returns the stale cache (or
    []) — autocomplete must never crash the command."""
    now = time.monotonic() if now is None else now
    if _ku_notice_cache["notices"] and \
            now - _ku_notice_cache["at"] < KU_NOTICE_CACHE_SECONDS:
        return list(_ku_notice_cache["notices"])
    base = _ku_api_base()
    url = base + ("&" if "?" in base else "?") \
        + f"list=1&posts={KU_NOTICE_LIST_POSTS}"
    fetch = fetch or (lambda u: asyncio.to_thread(_fetch_ku_check_json, u))
    try:
        notices = _normalise_ku_notices(await fetch(url))
    except Exception:
        return list(_ku_notice_cache["notices"])
    if notices:
        _ku_notice_cache.update(at=now, notices=notices)
    return list(notices or _ku_notice_cache["notices"])


def ku_notice_choices(notices, current: str = "") -> list[tuple]:
    """Autocomplete (name, value) pairs: 'date — title', value=id.

    Discord caps choice names at 100 chars and lists at 25."""
    needle = " ".join(str(current or "").split()).lower()
    out = []
    for notice in notices or []:
        title = notice.get("title") or "KU result"
        date = notice.get("date") or ""
        name = (f"{date} — {title}" if date else title)[:100]
        if needle and needle not in name.lower() \
                and needle != str(notice.get("id")):
            continue
        out.append((name, str(notice["id"])))
        if len(out) >= 25:
            break
    return out


def ku_notice_select_options(notices) -> list[tuple]:
    """Dropdown options for the Check Result button:
    (label, value, description) — 'All recent results' first,
    then up to 24 published notices (Discord select cap: 25).
    Labels/descriptions are capped at Discord's 100 chars."""
    options = [("All recent results", "all",
                "Search every recent published result")]
    for notice in notices or []:
        title = notice.get("title") or "KU result"
        date = notice.get("date") or ""
        label = (f"{date} — {title}" if date else title)[:100]
        options.append((label, str(notice["id"]),
                        (title if date else "Published result")[:100]))
        if len(options) >= 25:
            break
    return options


def find_ku_notice(notices, post_id) -> dict | None:
    post_id = validate_ku_post_id(post_id)
    if post_id is None:
        return None
    return next((n for n in notices or []
                 if n.get("id") == post_id), None)


def _match_in_notice(match: dict, notice: dict) -> bool:
    for key in ("noticeId", "postId", "post_id", "notice_id"):
        if match.get(key) is not None:
            try:
                return int(match[key]) == int(notice["id"])
            except (TypeError, ValueError):
                return False
    if notice.get("link") and match.get("link"):
        return str(match["link"]) == str(notice["link"])
    return bool(notice.get("title")) and \
        str(match.get("notice") or "") == notice["title"] and \
        str(match.get("date") or "")[:10] == (notice.get("date") or "")


def _md_escape(text) -> str:
    return re.sub(r"([\\`*_~|])", r"\\\1", str(text or ""))[:300]


def _clean_heading(text) -> str:
    """Never show garbled OCR sentences to students."""
    text = str(text or "").strip()
    if re.search(r"\b\w*[bcdfghjklmnpqrstvwxz]{4,}\w*\b",
                 re.sub(r"B\.?(E|Sc|Tech)\.?", "", text, flags=re.I)):
        school = re.search(r"School of (Science|Engineering|Management|"
                           r"Arts|Education|Law|Medical Sciences)",
                           text, re.I)
        degree = re.search(r"(Bachelor|Master) of (Science|Engineering|"
                           r"Business Administration|Arts|Education|Law|"
                           r"Technology|Pharmacy|Architecture)"
                           r"(\s*\([^)]*\))?", text, re.I)
        parts = [p.group(0) for p in (school, degree) if p]
        return " — ".join(parts)
    return text


def _safe_ku_link(url) -> str | None:
    url = str(url or "")
    return url if url.startswith("https://exam.ku.edu.np/") else None


_KU_STATUS_LABELS = {
    "pass": "✅ **Passed** — symbol number found in the pass list",
    "subject-pass": "✅ **Passed subject(s)** — found in a "
                    "subject-pass list",
    "fail": "❌ **Failed** — found in the fail list",
    "compartment": "⚠️ **Compartment / makeup** — found in the "
                   "compartment list",
    "name-found": "🔎 **Name found** in a result notice "
                  "(this alone is not pass/fail)",
    "notice": "🔎 Found in a result notice",
    "retotal-pass": "✅ **Re-totaling: PASS** — grade stands",
    "retotal-fail": "❌ **Re-totaling: FAIL remains** — grade stands",
}


def format_ku_check(data: dict, notice: dict | None = None) -> str:
    """Student-facing /ku-check reply (ephemeral in bot.py).

    With `notice` (the result the student chose), only matches
    from that notice count — the API may ignore post= and scan
    all recent notices, so filtering happens here too."""
    if not isinstance(data, dict) or not data.get("ok"):
        return ("⚠️ KU result lookup is unavailable right now. "
                "Try again shortly, check the KU section on "
                "aayushlife.live, or see the official notices at "
                "https://exam.ku.edu.np/")
    matches = [m for m in (data.get("matches") or [])
               if isinstance(m, dict)]
    if notice:
        matches = [m for m in matches
                   if _match_in_notice(m, notice)]
    scanned = data.get("scannedNotices")
    chosen = ""
    if notice:
        chosen = "🎓 Chosen result: " + _md_escape(
            notice.get("title") or "KU result") + (
            f" — {notice['date']}" if notice.get("date") else "")
    if not matches and notice:
        lines = [chosen, "",
                 "🔎 **Not found in this chosen result.**"]
        lines.append("That does **not** mean failed — your symbol/"
                     "registration number is not in this notice. "
                     "It may be in another result (leave `result` "
                     "empty to search all recent), not published "
                     "yet, or the number may differ.")
        if data.get("type") == "name":
            lines.append("Undergraduate result PDFs list symbol "
                         "numbers, not names — search by symbol "
                         "number or registration number instead.")
        for pdf in (notice.get("pdfs") or [])[:3]:
            if _safe_ku_link(pdf):
                lines.append(f"📄 Official PDF: {pdf}")
        link = _safe_ku_link(notice.get("link"))
        if link:
            lines.append(f"🔗 Notice: {link}")
        return "\n".join(lines)[:1900]
    if not matches:
        lines = ["🔎 **Not found** in the latest KU result "
                 "notices scanned"
                 + (f" ({scanned} notices)" if scanned else "")
                 + "."]
        lines.append("Not found does **not** mean failed — the "
                     "result may not be published yet, or the "
                     "symbol/registration number may differ. "
                     "Check the number and try again.")
        if data.get("type") == "name":
            lines.append("Undergraduate result PDFs list symbol "
                         "numbers, not names — search by symbol "
                         "number or registration number instead.")
        lines.append("Official notices: https://exam.ku.edu.np/")
        return "\n".join(lines)[:1900]
    lines = [chosen, ""] if chosen else []
    for match in matches[:5]:
        lines.append(_KU_STATUS_LABELS.get(
            str(match.get("status")), "🔎 Found in a result notice"))
        notice = _md_escape(match.get("notice"))
        date = str(match.get("date") or "")[:10]
        if notice:
            lines.append(f"🎓 {notice}" + (f" — {date}" if date else ""))
        if match.get("heading") and _clean_heading(match["heading"]):
            lines.append(_md_escape(_clean_heading(match["heading"])))
        details = []
        if match.get("roll"):
            details.append(f"Symbol: {match['roll']}")
        if match.get("reg"):
            details.append(f"Registration: {match['reg']}")
        if match.get("page"):
            details.append(f"PDF page: {match['page']}")
        if details:
            lines.append(" • ".join(details))
        courses = [str(c) for c in (match.get("courses") or [])][:12]
        if courses:
            label = ("Failed subjects" if str(match.get("status"))
                     in ("fail", "compartment") else "Courses")
            lines.append(f"{label}: " + ", ".join(courses))
        if match.get("verdict"):
            lines.append(_md_escape(match["verdict"]))
        if match.get("courseTitle"):
            lines.append("Course: " + _md_escape(match["courseTitle"]))
        if match.get("line"):
            lines.append(_md_escape(match["line"]))
        if match.get("conflict"):
            lines.append("⚠️ This symbol appears in **both** pass "
                         "and fail lists of the same PDF (scan "
                         "reading can misread digits) — verify "
                         "yourself in the official PDF page below.")
        pdf = _safe_ku_link(match.get("pdf"))
        if pdf:
            lines.append(f"📄 Official PDF: {pdf}")
        link = _safe_ku_link(match.get("link"))
        if link:
            lines.append(f"🔗 Notice: {link}")
        lines.append("")
    if len(matches) > 5:
        lines.append(f"…and {len(matches) - 5} more match(es).")
    lines.append("Always verify in the official PDF — scanned "
                 "results can be misread.")
    return "\n".join(lines).strip()[:1900]


# ── Personal symbol watch ────────────────────────────────────────────────
# /ku-watch + /ask plain words. The code is stored (needed to
# search future PDFs) in ku_exam_state.json, never logged.

def validate_symbol_query(query: str) -> str:
    """Symbol (digits) or registration (digits-digits) only —
    names cannot be watched honestly (UG PDFs print no names)."""
    q = "".join(str(query or "").split()).upper()
    if re.fullmatch(r"\d{3,10}", q) or re.fullmatch(r"\d{3,8}-\d{1,4}", q):
        return q
    raise ValueError("Give your symbol number (e.g. 12730) or "
                     "registration number (e.g. 041103-25). "
                     "Names cannot be watched — KU result PDFs "
                     "list symbol numbers, not names.")


_KU_WATCH_CODE_RE = re.compile(r"\b(\d{3,8}-\d{1,4}|\d{3,10})\b")
_KU_WATCH_WORDS = ("notify", "tell me", "alert me", "watch", "remind",
                   "when it publishes", "when published", "pass or fail", "pass/fail", "when it comes",
                   "when my result", "search it", "check it yourself",
                   "ping me", "message me", "inform me", "let me know")
# Known KU programs, longest first so "computer engineering"
# wins over a shorter overlapping name.
_KU_PROGRAMS = (
    "electronics and communication engineering",
    "electrical and electronics engineering",
    "computer engineering", "civil engineering",
    "electrical engineering", "electronics engineering",
    "mechanical engineering", "chemical engineering",
    "geomatics engineering", "environmental engineering",
    "architecture", "computer science", "biotechnology",
    "environmental science", "pharmacy", "nursing", "mbbs",
    "bds", "physiotherapy", "public health", "bba", "bbs",
    "law", "education", "fine arts", "music",
)
# Words that make a sentence about KU results at all. A bare
# "result" in a football sentence must not steal it from /ask's
# sports handling, so sports words veto unless KU is explicit.
_KU_CONTEXT_WORDS = ("ku", "kathmandu university", "symbol",
                     "registration number", "exam result",
                     "my result", "result code", "my code", "pass or fail",
                     "pass/fail", "did i pass", "am i pass")
_SPORTS_VETO_WORDS = ("barcelona", "barca", "football", "cricket",
                      "match", "game", "goal", "live score")


def _extract_ku_code(raw: str) -> str | None:
    """Symbol/registration code from plain words, or None.

    Registration numbers win; a code named after code/symbol/
    roll/registration wins next; otherwise the first plausible
    number — but a bare year (1900-2099, e.g. "result 2026")
    is never taken as a symbol unless the user called it one.
    """
    reg = re.search(r"\b(\d{3,8}-\d{1,4})\b", raw)
    if reg:
        try:
            return validate_symbol_query(reg.group(1))
        except ValueError:
            pass
    named = re.search(
        r"(?:code|symbol|roll(?:\s*(?:no\.?|number))?|"
        r"registration(?:\s*(?:no\.?|number))?)\s*"
        r"(?:is|:|=)?\s*(\d{3,10})\b", raw, re.I)
    if named:
        try:
            return validate_symbol_query(named.group(1))
        except ValueError:
            pass
    for m in _KU_WATCH_CODE_RE.finditer(raw):
        value = m.group(1)
        if "-" in value:
            continue
        if len(value) == 4 and 1900 <= int(value) <= 2099:
            continue  # a year, not a symbol
        try:
            return validate_symbol_query(value)
        except ValueError:
            continue
    return None


def _extract_ku_program(raw: str, n: str) -> str:
    """Program from 'program is X', 'I am in X', or a known
    KU program name mentioned anywhere. '' when none."""
    pm = re.search(r"(?:program(?:me)?|course|faculty|stream)\s*"
                   r"(?:is|:)?\s*([A-Za-z][A-Za-z .&/-]{1,60})",
                   raw, re.I)
    if pm:
        prog = re.split(
            r"\b(?:notify|tell|alert|when|publish|please|and)\b",
            pm.group(1), flags=re.I)[0].strip(" ,.")
        # Only trust it when it looks like a program, not the
        # rest of the sentence ("course is hard").
        if prog and any(p in prog.lower() for p in _KU_PROGRAMS):
            return prog[:80]
        if prog and len(prog.split()) <= 4 and prog.lower() not in (
                "hard", "easy", "good", "bad"):
            return prog[:80]
    for program in _KU_PROGRAMS:
        if program in n:
            return program.title() if program not in (
                "mbbs", "bds", "bba", "bbs") else program.upper()
    return ""


def _extract_channel_name(raw: str, n: str) -> str | None:
    """'#project' / 'in project channel' -> 'project';
    'this channel' / 'here' -> None (current channel)."""
    m = re.search(r"#([a-z0-9][a-z0-9_-]{0,60})", n)
    if m:
        return m.group(1)
    m = re.search(r"\bin\s+(?:the\s+)?([a-z0-9][a-z0-9_-]{0,60})"
                  r"\s+channel\b", n)
    if m and m.group(1) not in ("this", "that", "which", "a"):
        return m.group(1)
    return None


_MONTHS={m:i+1 for i,m in enumerate(["january","february","march","april","may","june","july","august","september","october","november","december"])}
_MONTHS.update({m[:3]:v for m,v in list(_MONTHS.items())}); _MONTHS["sept"]=9
_NOTICE_KEYWORDS=("undergraduate","graduate","b.e.","be","b.sc.","bsc","b.tech","bit","sos","soe","school of science","school of engineering","school of management","som","re-totaling","retotaling","re-evaluation","reevaluation","bam","bba","mbbs","nursing","pharmacy","end semester","first year","second year","third year","fourth year","first semester","second semester")
def extract_ku_scope(raw):
    """Date + notice keywords from plain words. {'date':'2026-12-23'|None,'keywords':[...]}"""
    n=" "+" ".join(str(raw or "").lower().split())+" "
    date=None
    m=re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b",n)
    if m: date=f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    if not date:
        m=re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(january|february|march|april|may|june|july|august|september|sept|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\b(?:\s+(20\d{2}))?",n)
        if m: date=f"{m.group(3) or ''}-{_MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}".lstrip("-")
    if not date:
        m=re.search(r"\b(january|february|march|april|may|june|july|august|september|sept|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(20\d{2}))?",n)
        if m: date=f"{m.group(3) or ''}-{_MONTHS[m.group(1)]:02d}-{int(m.group(2)):02d}".lstrip("-")
    # normalise BE/BSc forms for keyword match
    nn=n.replace("b.e","be").replace("b.sc","bsc").replace("b.tech","btech")
    kws=[]
    for k in _NOTICE_KEYWORDS:
        kk=k.replace(".","")
        if f" {kk} " in nn or f" {kk}," in nn: kws.append(k)
    if "undergraduate" in kws and "graduate" in kws: kws.remove("graduate")
    return {"date":date,"keywords":kws}
def resolve_ku_notice(notices, scope):
    """Best notice matching date (exact/month-day) + title keywords, or None."""
    if not scope or not notices: return None
    date=scope.get("date"); kws=scope.get("keywords") or []
    if not date and not kws: return None
    best=None; best_score=0
    for notice in notices:
        title=" "+str(notice.get("title") or "").lower().replace(".","")+" "
        score=0
        nd=str(notice.get("date") or "")[:10]
        if date:
            if nd==date: score+=10
            elif len(date)==5 and nd[5:]==date: score+=10
            else: continue
        for k in kws:
            kk=k.replace(".","")
            if kk in title: score+=3
            elif kk=="be" and "b e" in title: score+=3
            elif kk in ("sos","soe") and kk in title.replace("&"," "): score+=3
        if kws and score<=(10 if date else 0): continue
        if score>best_score: best,best_score=notice,score
    return best


def parse_ku_request(text: str) -> dict | None:
    """Plain-words KU request for /ask, or None if not KU.

    Deterministic (works even if the AI model is down) and
    deliberately wide, because students phrase it many ways:
      check        "check my result 12649", "did I pass 12649",
                   "my symbol is 12649, result?"
      watch_on     "my code is 12730 notify me pass or fail",
                   "watch my KU result 041103-25 computer eng."
      watch_off    "stop my ku watch", "don't ping me anymore"
      watch_status "is my watch on", "what code am I watching"
      alerts_on/off/status (owner/admin, enforced by caller)
                   "turn on ku alerts in #project",
                   "show ku results in this channel",
                   "stop posting ku results here",
                   "which channels get ku alerts"
      help         "ku help", "how do I check my result"
      need_code    KU intent but no code given (mode says why)

    Football sentences are never stolen: without explicit KU
    context, sports words veto the parse.
    """
    raw = str(text or "")
    n = " " + " ".join(raw.lower().split()) + " "
    explicit_ku = any(w in n for w in (
        " ku ", "kathmandu university", "symbol",
        "registration number"))
    has_context = explicit_ku or any(
        w in n for w in _KU_CONTEXT_WORDS)
    # "check result 12649" / "result published?" style: result
    # + a code or pass/fail is KU context on its own.
    scope = extract_ku_scope(raw)
    _raw_nodate = re.sub(r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:january|february|march|april|may|june|july|august|september|sept|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)(?:\s+20\d{2})?\b"," ",raw,flags=re.I)
    _raw_nodate = re.sub(r"\b(?:january|february|march|april|may|june|july|august|september|sept|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+20\d{2})?\b"," ",_raw_nodate,flags=re.I)
    code = _extract_ku_code(_raw_nodate)
    if scope.get("date") or scope.get("keywords"):
        if "result" in n or "published" in n or code: has_context=True
    if not has_context and "result" in n and (
            code or "pass" in n or "fail" in n):
        has_context = True
    if not has_context and code and any(
            w in n for w in ("notify me", "ping me", "tell me",
                             "remind me")):
        has_context = True
    if not has_context:
        return None
    if not explicit_ku and any(w in n for w in _SPORTS_VETO_WORDS):
        return None
    program = _extract_ku_program(raw, n)

    def with_program(out):
        if program:
            out["program"] = program
        if scope.get("date") or scope.get("keywords"):
            out["scope"] = scope
        return out

    # ── Channel alerts on/off/status (owner/admin) ──
    alerts_words = ("alerts", "alert", "post", "posting", "show",
                    "send", "channel")
    channel_name = _extract_channel_name(raw, n)
    if ("which channel" in n or "where" in n and "result" in n
            and ("post" in n or "show" in n or "alert" in n)) \
            and not code:
        return {"action": "alerts_status",
                "channel_name": channel_name}
    if any(w in n for w in ("turn on", "switch on", "enable",
                            "start posting", "show ku",
                            "show result", "post ku",
                            "post result", "send ku",
                            "send result", "alerts on")) \
            and any(w in n for w in alerts_words) \
            and "watch" not in n and "notify me" not in n \
            and "ping me" not in n:
        return {"action": "alerts_on",
                "channel_name": channel_name}
    if any(w in n for w in ("turn off", "switch off", "disable",
                            "stop posting", "stop sending",
                            "alerts off", "no more result")) \
            and any(w in n for w in alerts_words) \
            and "watch" not in n and "ping" not in n \
            and "notify" not in n:
        return {"action": "alerts_off",
                "channel_name": channel_name}
    if "alert" in n and "status" in n and not code:
        return {"action": "alerts_status",
                "channel_name": channel_name}

    # ── Personal watch off / status ──
    if any(w in n for w in ("stop", "cancel", "turn off",
                            "remove", "delete", "don't ping",
                            "dont ping", "no more ping",
                            "stop watching")) \
            and any(w in n for w in ("watch", "notify", "alert",
                                     "remind", "ping")):
        return {"action": "watch_off"}
    if any(w in n for w in ("my watch", "watching my",
                            "watch status", "is my watch",
                            "is my ku watch", "my watch on",
                            "am i watching", "code am i watching",
                            "what am i watching")) and not code:
        return {"action": "watch_status"}

    # ── Help ──
    if any(w in n for w in ("help", "how do i", "how to",
                            "how does", "what can you do")) \
            and not code:
        return {"action": "help"}

    # ── Watch on (future ping) vs check now ──
    wants_watch = any(w in n for w in _KU_WATCH_WORDS) or (
        "when" in n and ("publish" in n or "come" in n
                         or "out" in n))
    if wants_watch:
        if not code:
            return with_program({"action": "need_code",
                                 "mode": "watch"})
        return with_program({"action": "watch_on", "query": code})
    wants_check = any(w in n for w in (
        "check", "did i pass", "am i pass", "passed", "failed",
        "my result", "result?", "see my", "show my", "find my",
        "search my", "look up", "lookup", "see result",
        "show result", "published", "result of"))
    if wants_check or code:
        if not code:
            return with_program({"action": "need_code",
                                 "mode": "check"})
        return with_program({"action": "check", "query": code})
    # KU mentioned, intent unclear: friendly help + buttons
    # beats a dead-end "I couldn't understand".
    return {"action": "help"}


def parse_ku_watch_request(text: str) -> dict | None:
    """Back-compat wrapper: only the watch actions, in the
    original {action: on|off|status|need_code} shape."""
    req = parse_ku_request(text)
    if req is None:
        return None
    action = req.get("action")
    if action == "watch_on":
        out = {"action": "on", "query": req["query"]}
        if req.get("program"):
            out["program"] = req["program"]
        return out
    if action == "watch_off":
        return {"action": "off"}
    if action == "watch_status":
        return {"action": "status"}
    if action == "need_code" and req.get("mode") == "watch":
        return {"action": "need_code"}
    return None


def _watch_matches_for_post(data: dict, post: dict,
                            program: str = "") -> list[dict]:
    """Matches in THIS notice only (link match), pass/fail kinds."""
    if not isinstance(data, dict) or not data.get("ok"):
        return []
    link = str(post.get("link") or "")
    out = []
    for m in data.get("matches") or []:
        if not isinstance(m, dict):
            continue
        if m.get("status") not in ("pass", "subject-pass", "fail",
                                   "compartment", "retotal-pass",
                                   "retotal-fail"):
            continue
        if link and str(m.get("link") or "") != link:
            continue
        if program:
            hay = " ".join(str(m.get(k) or "") for k in
                           ("heading", "notice")).lower()
            tokens = [t for t in re.findall(r"[a-z]+", program.lower())
                      if len(t) > 2 and t not in ("engineering",)]
            if tokens and not any(t in hay for t in tokens):
                continue
        out.append(m)
    return out


async def _send_watch_result(bot, watch: dict, post: dict,
                             matches: list[dict]) -> bool:
    channel = None
    getter = getattr(bot, "get_channel", None)
    if callable(getter):
        channel = getter(int(watch["channel_id"]))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(watch["channel_id"]))
        except Exception:
            return False
    if not callable(getattr(channel, "send", None)):
        return False
    import discord  # local: ku_exam stays importable in tests
    body = format_ku_check({"ok": True, "matches": matches})
    await channel.send(
        f"<@{int(watch['user_id'])}> 🎓 **Your KU result is "
        f"published** — symbol/registration `{watch['query']}`:\n"
        + body,
        allowed_mentions=discord.AllowedMentions(
            users=[discord.Object(id=int(watch["user_id"]))],
            everyone=False, roles=False))
    return True


async def _process_symbol_watches(bot, watches: list[dict],
                                  new_posts: list[dict], persist,
                                  fetch_check=None) -> int:
    """Search each watch in new/pending posts; ping once per post.

    Not-found in a new notice = keep watching silently (other
    program). Lookup failure = retry that post next polls
    (max 60 attempts ≈ 30 min), then give up on that post.
    """
    if not watches:
        return 0
    sent = 0
    for watch in watches:
        pending = watch.setdefault("pending_posts", {})
        for post in new_posts:
            pid = int(post["id"])
            if pid in watch["baseline_ids"] or pid in watch["notified_ids"]:
                continue
            pending.setdefault(str(pid), {"post": _pending_post(post),
                                          "attempts": 0})
        for pid_s in list(pending):
            pid = int(pid_s)
            if pid in watch["notified_ids"]:
                pending.pop(pid_s, None)
                continue
            entry = pending[pid_s]
            post = entry.get("post") or {"id": pid}
            try:
                data = await fetch_ku_check(watch["query"],
                                            fetch=fetch_check)
            except Exception as exc:
                entry["attempts"] = int(entry.get("attempts") or 0) + 1
                log.warning("[ku] symbol-watch lookup failed (%s), "
                            "attempt %s", type(exc).__name__,
                            entry["attempts"])
                if entry["attempts"] >= 60:
                    pending.pop(pid_s, None)
                persist()
                continue
            matches = _watch_matches_for_post(data, post, watch.get("program") or "")
            if not matches:
                # Searched successfully, code not in this notice.
                pending.pop(pid_s, None)
                persist()
                continue
            try:
                ok = await _send_watch_result(bot, watch, post, matches)
            except Exception as exc:
                ok = False
                log.warning("[ku] symbol-watch send failed (%s)",
                            type(exc).__name__)
            if ok:
                watch["notified_ids"] = sorted(
                    set(watch["notified_ids"]) | {pid})[-100:]
                pending.pop(pid_s, None)
                sent += 1
            else:
                entry["attempts"] = int(entry.get("attempts") or 0) + 1
                if entry["attempts"] >= 60:
                    pending.pop(pid_s, None)
            persist()
    return sent


async def set_symbol_watch(bot, user_id: int, channel_id: int,
                           query: str | None, action: str = "on",
                           program: str = "",
                           fetch=None, fetch_check=None,
                           state_path: Path = STATE_PATH) -> dict:
    """On/off/status for one user's personal symbol watch.

    On: baseline existing result ids, search latest results
    immediately (already published → answer now), otherwise
    watch future new results. One watch per user+channel;
    asking again with a new code replaces it.
    """
    async with _get_lock(bot):
        state = _load_state(state_path)
        if state is None:
            state = _baseline_state([], symbol_watches=[])
            state["baselined"] = False
        watches = state.get("symbol_watches") or []
        mine = [w for w in watches
                if w["user_id"] == int(user_id)
                and w["channel_id"] == int(channel_id)]
        if action == "status":
            return {"action": "status", "watches": mine}
        if action == "off":
            state["symbol_watches"] = [w for w in watches if w not in mine]
            _save_state(state, state_path)
            return {"action": "off", "removed": len(mine)}
        q = validate_symbol_query(query or "")
        posts = await _fetch_json_retry(MANUAL_LIST_URL, fetch)
        baseline = sorted({int(p["id"]) for p in posts
                           if isinstance(p, dict) and p.get("id")
                           and is_result(p)})
        # Immediate search: result may already be published.
        found = None
        try:
            data = await fetch_ku_check(q, fetch=fetch_check)
            if isinstance(data, dict) and data.get("ok") and data.get("matches"):
                if program:
                    keep = [m for m in data["matches"]
                            if _watch_matches_for_post(
                                {"ok": True, "matches": [m]},
                                {"link": m.get("link")}, program)]
                    data = {**data, "matches": keep}
                if data.get("matches"):
                    found = data
        except Exception as exc:
            log.warning("[ku] symbol-watch immediate lookup failed (%s)",
                        type(exc).__name__)
        watch = {"user_id": int(user_id), "channel_id": int(channel_id),
                 "query": q, "program": str(program or "")[:80],
                 "baseline_ids": baseline,
                 "notified_ids": [], "pending_posts": {},
                 "created_at": int(time.time())}
        state["symbol_watches"] = [w for w in watches if w not in mine] + [watch]
        _save_state(state, state_path)
        return {"action": "on", "query": q,
                "program": watch["program"], "found": found,
                "baseline_ids": baseline}

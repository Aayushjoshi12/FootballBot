"""KU exam watcher tests — mocked fetch + mocked Discord, no network."""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import discord  # noqa: F401
except ModuleNotFoundError:  # sandbox without discord.py: minimal stub
    import types
    stub = types.ModuleType("discord")

    class _File:
        def __init__(self, fp, filename=None):
            self.fp, self.filename = fp, filename

    stub.File = _File

    class _Object:
        def __init__(self, id):
            self.id = id

    class _AllowedMentions:
        def __init__(self, everyone=True, roles=True, users=True):
            self.everyone, self.roles, self.users = everyone, roles, users

    stub.Object = _Object
    stub.AllowedMentions = _AllowedMentions
    sys.modules["discord"] = stub
import ku_exam  # noqa: E402

OLD = {"id": 11836, "date": "2026-12-23T18:46:23",
       "slug": "result-of-undergraduate", "link": "https://exam.ku.edu.np/?p=11836",
       "title": {"rendered": "Result of Undergraduate &amp; BIT"}}
NOTICE = {"id": 11840, "date": "2026-12-28T10:00:00",
          "slug": "exam-schedule", "link": "https://exam.ku.edu.np/?p=11840",
          "title": {"rendered": "Examination Schedule Notice"}}
NEW = {"id": 11841, "date": "2026-12-28T11:00:00",
       "slug": "result-of-b-e", "link": "https://exam.ku.edu.np/?p=11841",
       "title": {"rendered": "Result of B.E. End Semester"}}
NEW2 = {"id": 11850, "date": "2026-12-29T11:00:00",
        "slug": "result-of-bba", "link": "https://exam.ku.edu.np/?p=11850",
        "title": {"rendered": "Result of BBA"}}
NEW3 = {"id": 11860, "date": "2026-12-30T11:00:00",
        "slug": "result-of-bsc", "link": "https://exam.ku.edu.np/?p=11860",
        "title": {"rendered": "Result of B.Sc."}}
FULL = {**NEW, "content": {"rendered":
        '<a href="https://exam.ku.edu.np/wp-content/uploads/2026/12/Result.pdf">x</a>'
        '<a href="/wp-content/uploads/2026/12/Result.pdf">dup</a>'}}


class FakeGuild:
    def __init__(self, owner_id=424242):
        self.owner_id = owner_id
        self.id = 999
        self.channels = []
        self.me = object()  # bot member, for permissions_for


class FakeChannel:
    def __init__(self, guild, name="test", cid=None, fail_times=0,
                 mention_everyone=False):
        self.sent = []
        self.files = []
        self.kwargs = []
        self.guild = guild
        self.name = name
        self.id = cid
        self.fail_times = fail_times
        self.mention_everyone = mention_everyone
        guild.channels.append(self)

    def permissions_for(self, member):
        import types
        return types.SimpleNamespace(
            mention_everyone=self.mention_everyone)

    async def send(self, text, files=None, **kwargs):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("discord send failed")
        self.sent.append(text)
        self.files.append(files or [])
        self.kwargs.append(kwargs)


class FakeBot:
    def __init__(self, project_fail_times=0, with_project=True):
        self.guild = FakeGuild()
        self.channel = FakeChannel(self.guild, "test",
                                   ku_exam.TEST_CHANNEL_ID)
        self.project = (FakeChannel(self.guild, "project", 555,
                                    fail_times=project_fail_times)
                        if with_project else None)
        self.asked = []

    def get_channel(self, cid):
        self.asked.append(cid)
        for channel in self.guild.channels:
            if channel.id == cid:
                return channel
        return None

    async def fetch_channel(self, cid):
        return self.get_channel(cid)


def fetch_for(posts):
    async def fetch(url):
        if "posts/11841" in url:
            return FULL
        if "posts/" in url:
            pid = int(url.rsplit("posts/", 1)[1].split("&")[0])
            post = next((p for p in posts if p["id"] == pid), OLD)
            return {**post, "content": {"rendered": ""}}
        return posts
    return fetch


def test_baseline_then_new_result_once(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD, NOTICE]), state))
    assert out == {"baselined": 1, "posted": 0}
    assert bot.channel.sent == []  # old results never spammed

    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, NOTICE, OLD]), state))
    assert out["posted"] == 1 and out["delivered"] == 2
    assert set(bot.asked) == {ku_exam.TEST_CHANNEL_ID}
    assert len(bot.project.sent) == 1  # automatic: project too
    msg = bot.channel.sent[0]
    assert "Result of B.E." in msg and "2026-12-28" in msg
    assert "https://exam.ku.edu.np/?p=11841" in msg
    assert msg.count("Result.pdf") == 1  # deduped PDF link

    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, NOTICE, OLD]), state))  # restart-safe dedupe
    assert out["posted"] == 0
    assert len(bot.channel.sent) == 1 and len(bot.project.sent) == 1


def test_non_test_channel_refused(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    monkeypatch.setenv("KU_EXAM_CHANNEL_ID", "123456789")
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out.get("refused_channel") is True
    assert bot.channel.sent == []


def test_filter_and_format():
    assert ku_exam.POLL_SECONDS == 30  # automatic check every 30 seconds
    assert "per_page=5" in ku_exam.LIST_URL  # lightweight auto request
    assert "per_page=20" in ku_exam.MANUAL_LIST_URL  # manual scans wider
    # failure backoff doubles from 30s, capped at 5 min (no hammering)
    assert [ku_exam._backoff_delay(n) for n in range(1, 8)] == \
        [30, 60, 120, 240, 300, 300, 300]
    assert ku_exam.is_result(OLD)
    assert not ku_exam.is_result(NOTICE)
    assert ku_exam.clean_title(OLD) == "Result of Undergraduate & BIT"
    assert ku_exam.pdf_links(FULL) == [
        "https://exam.ku.edu.np/wp-content/uploads/2026/12/Result.pdf"]
    assert os.environ.get("KU_EXAM_CHANNEL_ID") is None or True


def test_manual_posts_latest_labelled(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))  # baseline
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state,
                                        manual=True))
    assert out == {"baselined": 0, "posted": 1, "latest": True}
    assert "Latest KU exam result" in bot.channel.sent[0]
    assert bot.project.sent == []  # manual never posts project
    # automatic right after still posts nothing (no duplicate spam)
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    assert out["posted"] == 0 and len(bot.channel.sent) == 1
    assert bot.project.sent == []
    # manual with a genuinely new result: test only, as New, once
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state,
                                        manual=True))
    assert out["posted"] == 1 and "New KU exam result" in bot.channel.sent[1]
    assert bot.project.sent == []
    # next automatic poll delivers project only, no test duplicate
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["posted"] == 1 and out["delivered"] == 1
    assert len(bot.channel.sent) == 2 and len(bot.project.sent) == 1


PDF_BYTES = b"%PDF-1.4 fake result"


def _download_ok(url):
    async def download(u):
        assert u.startswith("https://exam.ku.edu.np/wp-content/uploads/")
        return ku_exam._safe_filename(u), PDF_BYTES
    return download


def test_pdf_attached_auto_and_manual(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, OLD]), state, download=_download_ok(None)))
    assert out["posted"] == 1
    assert len(bot.channel.files[0]) == 1
    assert bot.channel.files[0][0].filename == "Result.pdf"
    assert bot.channel.files[0][0].fp.read() == PDF_BYTES
    assert "Result.pdf" in bot.channel.sent[0]  # link fallback kept
    # project automatic post carries its own PDF attachment copy
    assert len(bot.project.files[0]) == 1
    assert bot.project.files[0][0].filename == "Result.pdf"
    assert bot.project.files[0][0].fp.read() == PDF_BYTES
    # manual latest also attaches, test only (NEW full content has PDF)
    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, OLD]), state, manual=True,
        download=_download_ok(None)))
    assert out["latest"] is True and len(bot.channel.files[1]) == 1
    assert len(bot.project.sent) == 1


def test_pdf_too_large_and_bad_content_fallback(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))

    async def too_large(url):
        raise ku_exam.PdfDownloadError("PDF too large to attach")

    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, OLD]), state, download=too_large))
    assert out["posted"] == 1 and bot.channel.files[0] == []
    assert "too large" in bot.channel.sent[0]
    assert "Result.pdf" in bot.channel.sent[0]  # direct link fallback

    async def bad(url):
        raise ku_exam.PdfDownloadError("not a PDF file")

    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, OLD]), state, manual=True, download=bad))
    assert out["posted"] == 1 and "not a PDF" in bot.channel.sent[1]


def test_pdf_url_safety_and_download_validation(monkeypatch):
    evil = {"content": {"rendered":
            '<a href="https://evil.example/x.pdf">a</a>'
            '<a href="https://exam.ku.edu.np/other/x.pdf">b</a>'
            '<a href="http://exam.ku.edu.np/wp-content/uploads/x.pdf">c</a>'}}
    assert ku_exam.pdf_links(evil) == []
    assert ku_exam._safe_filename(
        "https://exam.ku.edu.np/wp-content/uploads/2026/12/My Result!.pdf"
    ) == "My_Result.pdf"

    class Resp:
        def __init__(self, body, ctype="application/pdf", length=None):
            self.body, self.headers = body, {"Content-Type": ctype}
            if length is not None:
                self.headers["Content-Length"] = str(length)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def geturl(self):
            return "https://exam.ku.edu.np/wp-content/uploads/2026/12/R.pdf"
        def read(self, n=-1):
            chunk, self.body = self.body[:n], self.body[n:]
            return chunk

    url = "https://exam.ku.edu.np/wp-content/uploads/2026/12/R.pdf"
    monkeypatch.setattr(ku_exam.urllib.request, "urlopen",
                        lambda req, timeout=0: Resp(PDF_BYTES))
    assert ku_exam._download_pdf(url) == ("R.pdf", PDF_BYTES)
    monkeypatch.setattr(ku_exam.urllib.request, "urlopen",
                        lambda req, timeout=0: Resp(b"<html>no</html>"))
    try:
        ku_exam._download_pdf(url)
        raise AssertionError("bad magic accepted")
    except ku_exam.PdfDownloadError as exc:
        assert "not a PDF" in str(exc)
    monkeypatch.setattr(
        ku_exam.urllib.request, "urlopen",
        lambda req, timeout=0: Resp(PDF_BYTES, length=ku_exam.MAX_PDF_BYTES + 1))
    try:
        ku_exam._download_pdf(url)
        raise AssertionError("oversize accepted")
    except ku_exam.PdfDownloadError as exc:
        assert "too large" in str(exc)


def test_concurrent_auto_manual_new_posts_once(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))  # baseline
    base_fetch = fetch_for([NEW, OLD])

    async def slow_fetch(url):
        await asyncio.sleep(0.05)  # force overlap
        return await base_fetch(url)

    async def run_both():
        return await asyncio.gather(
            ku_exam.poll_once(bot, slow_fetch, state),                 # auto
            ku_exam.poll_once(bot, slow_fetch, state, manual=True))    # manual

    outs = asyncio.run(run_both())
    assert sum(o["posted"] for o in outs) == 1
    assert len(bot.channel.sent) == 1  # same new result, exactly once
    assert len(bot.project.sent) == 1
    # a later separate manual call still posts latest on purpose, test only
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state,
                                        manual=True))
    assert out["latest"] is True and len(bot.channel.sent) == 2
    assert len(bot.project.sent) == 1


def test_concurrent_manual_manual_posts_once(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    base_fetch = fetch_for([OLD])

    async def slow_fetch(url):
        await asyncio.sleep(0.05)
        return await base_fetch(url)

    async def run_both():
        return await asyncio.gather(
            ku_exam.poll_once(bot, slow_fetch, state, manual=True),
            ku_exam.poll_once(bot, slow_fetch, state, manual=True))

    outs = asyncio.run(run_both())
    assert sum(o["posted"] for o in outs) == 1
    assert len(bot.channel.sent) == 1


def test_ensure_running_single_task():
    class LoopBot(FakeBot):
        def is_closed(self):
            return False

        async def wait_until_ready(self):
            await asyncio.sleep(3600)

    async def run():
        bot = LoopBot()
        ku_exam.ensure_running(bot)   # setup_hook
        first = bot.ku_exam_task
        ku_exam.ensure_running(bot)   # on_ready
        ku_exam.ensure_running(bot)   # on_resumed / reconnect
        assert bot.ku_exam_task is first
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass

    asyncio.run(run())


def test_single_command_registration_scope():
    # bot.py must not sync global + guild (duplicate autocomplete):
    # only _sync_commands_once may sync, guild first, then a global
    # sync with cleared commands to delete old global registrations.
    src = (Path(__file__).resolve().parents[1] / "bot.py").read_text()
    assert src.count("self.tree.copy_global_to") == 1
    assert src.count("await self.tree.sync()") == 1
    assert "clear_commands(guild=None)" in src
    assert src.count("await self._sync_commands_once()") == 2  # setup + ready
    assert src.count('name="ku-result"') == 1


def test_auto_and_manual_mention_owner(tmp_path, monkeypatch):
    monkeypatch.delenv("KU_EXAM_NOTIFY_USER_ID", raising=False)
    monkeypatch.delenv("MAINTENANCE_OWNER_ID", raising=False)
    state = tmp_path / "state.json"
    bot = FakeBot()  # guild owner 424242
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["posted"] == 1
    assert bot.channel.sent[0].startswith("<@424242>")
    am = bot.channel.kwargs[0]["allowed_mentions"]
    assert am.everyone is False and am.roles is False
    assert [u.id for u in am.users] == [424242]
    # project automatic tags @all/@everyone, nobody else
    assert bot.project.sent[0].startswith("@everyone")
    am = bot.project.kwargs[0]["allowed_mentions"]
    assert am.everyone is True and am.roles is False and am.users is False
    # manual latest: also mentions him, with PDF-capable post
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state,
                                        manual=True))
    assert out["latest"] is True
    assert bot.channel.sent[1].startswith("<@424242>")
    am = bot.channel.kwargs[1]["allowed_mentions"]
    assert am.everyone is False and am.roles is False
    assert [u.id for u in am.users] == [424242]
    # manual new result: mentions him too
    state2 = tmp_path / "state2.json"
    bot2 = FakeBot()
    asyncio.run(ku_exam.poll_once(bot2, fetch_for([OLD]), state2))
    out = asyncio.run(ku_exam.poll_once(bot2, fetch_for([NEW, OLD]), state2,
                                        manual=True))
    assert out["posted"] == 1
    assert bot2.channel.sent[0].startswith("<@424242>")
    assert bot2.project.sent == []  # manual: no project, no @everyone
    am = bot2.channel.kwargs[0]["allowed_mentions"]
    assert [u.id for u in am.users] == [424242]
    # env override wins over guild owner
    monkeypatch.setenv("KU_EXAM_NOTIFY_USER_ID", "777")
    assert ku_exam.notify_user_id(bot.channel) == 777


def test_project_partial_failure_retries_only_project(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot(project_fail_times=1)
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["posted"] == 1 and out["failed"] == 1
    assert len(bot.channel.sent) == 1 and bot.project.sent == []
    # retry (even if result aged out of the list): project only
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    assert out["posted"] == 1 and out["delivered"] == 1
    assert len(bot.channel.sent) == 1  # no test duplicate
    assert len(bot.project.sent) == 1
    assert bot.project.sent[0].startswith("@everyone")
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["posted"] == 0
    assert len(bot.channel.sent) == 1 and len(bot.project.sent) == 1


def test_legacy_state_migration_no_old_project_post(tmp_path):
    import json
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"seen": [OLD["id"]]}))  # pre-project state
    bot = FakeBot()
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    assert out["posted"] == 0
    assert bot.channel.sent == [] and bot.project.sent == []  # dont send now
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["posted"] == 1
    assert len(bot.channel.sent) == 1 and len(bot.project.sent) == 1
    saved = json.loads(state.read_text())
    assert saved["delivered"]["test"] == [OLD["id"], NEW["id"]]
    assert saved["delivered"]["project"] == [OLD["id"], NEW["id"]]
    assert saved["pending"] == {}


def test_project_env_override_validated(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    monkeypatch.setenv("KU_EXAM_PROJECT_CHANNEL_ID", str(bot.project.id))
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["posted"] == 1 and len(bot.project.sent) == 1
    # wrong-name configured channel is refused; test still posts,
    # project delivery stays pending for retry
    state2 = tmp_path / "state2.json"
    bot2 = FakeBot()
    asyncio.run(ku_exam.poll_once(bot2, fetch_for([OLD]), state2))
    monkeypatch.setenv("KU_EXAM_PROJECT_CHANNEL_ID",
                       str(ku_exam.TEST_CHANNEL_ID))
    out = asyncio.run(ku_exam.poll_once(bot2, fetch_for([NEW, OLD]), state2))
    assert len(bot2.channel.sent) == 1 and bot2.project.sent == []
    assert out["failed"] == 1


# ── /ku-alerts per-channel toggle ─────────────────────────────────────

def _extra(bot, cid=777, **kwargs):
    return FakeChannel(bot.guild, "results", cid, **kwargs)


def test_toggle_default_migration_preserves_test_project(tmp_path):
    import json
    # Legacy pre-project state and v2 pre-toggle state both
    # migrate to exactly test + project enabled, no old resend.
    for i, saved in enumerate((
            {"seen": [OLD["id"]]},
            {"seen": [OLD["id"]],
             "delivered": {"test": [OLD["id"]],
                           "project": [OLD["id"]]},
             "pending": {}})):
        state = tmp_path / f"state{i}.json"
        state.write_text(json.dumps(saved))
        bot = FakeBot()
        status = asyncio.run(ku_exam.alert_status(bot, state_path=state))
        assert status["enabled_channels"] == ["test", "project"]
        out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
        assert out["posted"] == 0
        assert bot.channel.sent == [] and bot.project.sent == []
        assert json.loads(state.read_text())["enabled_channels"] == \
            ["test", "project"]
    # No state file at all also defaults to test + project.
    bot = FakeBot()
    status = asyncio.run(ku_exam.alert_status(
        bot, channel=bot.project, state_path=tmp_path / "none.json"))
    assert status["enabled_channels"] == ["test", "project"]
    assert status["channel_enabled"] is True


def test_enable_new_channel_baselines_then_future_only(tmp_path):
    import json
    state = tmp_path / "state.json"
    bot = FakeBot()
    extra = _extra(bot, mention_everyone=True)
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    result = asyncio.run(ku_exam.set_alerts_enabled(
        bot, extra, True, fetch=fetch_for([OLD]), state_path=state))
    assert result["changed"] is True
    assert result["enabled_channels"] == ["test", "project", "777"]
    # Persisted in the existing state file (survives restart).
    assert json.loads(state.read_text())["enabled_channels"] == \
        ["test", "project", "777"]
    # Existing result never posts to the newly enabled channel.
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    assert out["posted"] == 0 and extra.sent == []
    # Future new result posts once to all three; extra tags
    # @everyone because the bot has that permission there.
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["posted"] == 1 and out["delivered"] == 3
    assert len(extra.sent) == 1 and extra.sent[0].startswith("@everyone")
    am = extra.kwargs[0]["allowed_mentions"]
    assert am.everyone is True and am.roles is False and am.users is False
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["posted"] == 0 and len(extra.sent) == 1  # no duplicate
    # Off: future results skip it, others still post.
    asyncio.run(ku_exam.set_alerts_enabled(
        bot, extra, False, state_path=state))
    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW2, NEW, OLD]), state))
    assert out["delivered"] == 2 and len(extra.sent) == 1
    # Back on: the missed NEW2 is baselined, never sent late.
    asyncio.run(ku_exam.set_alerts_enabled(
        bot, extra, True, fetch=fetch_for([NEW2, NEW, OLD]),
        state_path=state))
    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW2, NEW, OLD]), state))
    assert out["posted"] == 0 and len(extra.sent) == 1
    # Next genuinely new result posts there again.
    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW3, NEW2, NEW, OLD]), state))
    assert out["delivered"] == 3 and len(extra.sent) == 2


def test_enable_baselines_result_bot_has_not_polled_yet(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    extra = _extra(bot)
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    # NEW already exists on the site but no poll has seen it;
    # enabling fetches + baselines it for the new channel only.
    asyncio.run(ku_exam.set_alerts_enabled(
        bot, extra, True, fetch=fetch_for([NEW, OLD]), state_path=state))
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["delivered"] == 2  # test + project only
    assert len(bot.channel.sent) == 1 and len(bot.project.sent) == 1
    assert extra.sent == []


def test_other_channel_no_mention_without_permission(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    extra = _extra(bot, mention_everyone=False)
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    asyncio.run(ku_exam.set_alerts_enabled(
        bot, extra, True, fetch=fetch_for([OLD]), state_path=state))
    asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert len(extra.sent) == 1
    assert not extra.sent[0].startswith("@everyone")
    am = extra.kwargs[0]["allowed_mentions"]
    assert am.everyone is False and am.roles is False and am.users is False


def test_disable_defaults_manual_unchanged_and_all_off(tmp_path):
    import json
    state = tmp_path / "state.json"
    bot = FakeBot()
    extra = _extra(bot)
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    for channel in (bot.channel, bot.project):
        asyncio.run(ku_exam.set_alerts_enabled(
            bot, channel, False, state_path=state))
    asyncio.run(ku_exam.set_alerts_enabled(
        bot, extra, True, fetch=fetch_for([OLD]), state_path=state))
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["delivered"] == 1 and len(extra.sent) == 1
    assert bot.channel.sent == [] and bot.project.sent == []
    # /ku-result manual is unchanged: test only, even with test off.
    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW, OLD]), state, manual=True))
    assert out["posted"] == 1 and len(bot.channel.sent) == 1
    assert bot.project.sent == [] and len(extra.sent) == 1
    # All off: nothing posts, but the result is recorded known.
    asyncio.run(ku_exam.set_alerts_enabled(
        bot, extra, False, state_path=state))
    status = asyncio.run(ku_exam.alert_status(bot, state_path=state))
    assert status["enabled_channels"] == []
    out = asyncio.run(ku_exam.poll_once(
        bot, fetch_for([NEW2, NEW, OLD]), state))
    assert out["posted"] == 0 and extra.sent == extra.sent[:1]
    assert NEW2["id"] in json.loads(state.read_text())["seen"]


def test_project_toggle_canonical_no_numeric_duplicate(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    result = asyncio.run(ku_exam.set_alerts_enabled(
        bot, bot.project, False, state_path=state))
    assert result["key"] == "project"
    assert result["enabled_channels"] == ["test"]
    result = asyncio.run(ku_exam.set_alerts_enabled(
        bot, bot.project, True, fetch=fetch_for([OLD]), state_path=state))
    assert result["enabled_channels"] == ["test", "project"]
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["delivered"] == 2 and len(bot.project.sent) == 1
    # Status labels resolve test/project/other to channel mentions.
    assert ku_exam.describe_enabled(
        ["test", "project", "777"], project_channel_id=555) == [
        f"<#{ku_exam.TEST_CHANNEL_ID}> (test)", "<#555> (project)",
        "<#777>"]


def test_enable_fetch_failure_changes_nothing(tmp_path):
    import json
    state = tmp_path / "state.json"
    bot = FakeBot()
    extra = _extra(bot)
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))

    async def broken(url):
        raise RuntimeError("ku down")

    try:
        asyncio.run(ku_exam.set_alerts_enabled(
            bot, extra, True, fetch=broken, state_path=state))
        raise AssertionError("enable succeeded without baseline fetch")
    except RuntimeError:
        pass
    assert json.loads(state.read_text())["enabled_channels"] == \
        ["test", "project"]


def test_extra_channel_partial_failure_retries_only_it(tmp_path):
    state = tmp_path / "state.json"
    bot = FakeBot()
    extra = _extra(bot, fail_times=1)
    asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    asyncio.run(ku_exam.set_alerts_enabled(
        bot, extra, True, fetch=fetch_for([OLD]), state_path=state))
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([NEW, OLD]), state))
    assert out["delivered"] == 2 and out["failed"] == 1
    assert extra.sent == []
    # Retry from pending even after it ages out of the list.
    out = asyncio.run(ku_exam.poll_once(bot, fetch_for([OLD]), state))
    assert out["delivered"] == 1 and len(extra.sent) == 1
    assert len(bot.channel.sent) == 1 and len(bot.project.sent) == 1


def test_can_manage_alerts_owner_admin_only():
    import types
    guild = types.SimpleNamespace(owner_id=111)
    def interaction(uid, admin=False, guild=guild):
        return types.SimpleNamespace(
            guild=guild,
            user=types.SimpleNamespace(
                id=uid,
                guild_permissions=types.SimpleNamespace(
                    administrator=admin)))
    assert ku_exam.can_manage_alerts(interaction(111)) is True   # owner
    assert ku_exam.can_manage_alerts(interaction(222, True)) is True
    assert ku_exam.can_manage_alerts(interaction(222)) is False
    assert ku_exam.can_manage_alerts(
        interaction(111, guild=None)) is False  # DM


def test_ku_alerts_command_registered_once_owner_admin():
    src = (Path(__file__).resolve().parents[1] / "bot.py").read_text()
    assert src.count('name="ku-alerts"') == 1
    assert src.count('name="ku-result"') == 1
    assert "ku_exam.can_manage_alerts(interaction)" in src
    assert "Only the server owner or an administrator" in src

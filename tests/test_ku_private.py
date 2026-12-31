"""Private KU channel tests — mocked guild/role/channel/invite/
member, no network, no Discord posting."""
import asyncio
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import discord
except ModuleNotFoundError:  # sandbox without discord.py: minimal stub
    discord = types.ModuleType("discord")
    sys.modules["discord"] = discord
# Augment a stub (ours or test_ku_exam's) with what ku_exam uses.
if not hasattr(discord, "PermissionOverwrite"):
    class _PermissionOverwrite:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)
    discord.PermissionOverwrite = _PermissionOverwrite
if not hasattr(discord, "Permissions"):
    class _Permissions:
        def __init__(self, value=0):
            self.value = value

        @classmethod
        def none(cls):
            return cls(0)
    discord.Permissions = _Permissions
if not hasattr(discord, "AllowedMentions"):
    class _AllowedMentions:
        def __init__(self, everyone=True, roles=True, users=True):
            self.everyone, self.roles, self.users = everyone, roles, users

        @classmethod
        def none(cls):
            return cls(False, False, False)
    discord.AllowedMentions = _AllowedMentions
if not hasattr(discord, "Object"):
    discord.Object = lambda id: types.SimpleNamespace(id=id)
if not hasattr(discord, "File"):
    discord.File = lambda fp, filename=None: types.SimpleNamespace(
        fp=fp, filename=filename)
import ku_exam  # noqa: E402

OLD = {"id": 11836, "date": "2026-12-23T18:46:23",
       "slug": "result-of-undergraduate",
       "link": "https://exam.ku.edu.np/?p=11836",
       "title": {"rendered": "Result of Undergraduate"}}
NEW = {"id": 11841, "date": "2026-12-28T11:00:00",
       "slug": "result-of-b-e", "link": "https://exam.ku.edu.np/?p=11841",
       "title": {"rendered": "Result of B.E. End Semester"}}


def exam_fetch(posts):
    async def fetch(url):
        if "posts/" in url:
            pid = int(url.rsplit("posts/", 1)[1].split("&")[0])
            post = next((p for p in posts if p["id"] == pid), OLD)
            return {**post, "content": {"rendered":
                    '<a href="https://exam.ku.edu.np/wp-content/'
                    'uploads/2026/12/Result.pdf">x</a>'}}
        return posts
    return fetch


class FakeRole:
    def __init__(self, rid, name, position=1, permissions=None,
                 mentionable=False):
        self.id, self.name, self.position = rid, name, position
        self.permissions = permissions or types.SimpleNamespace(value=0)
        self.mentionable = mentionable


class FakeMessage:
    _next = 9000

    def __init__(self, channel, content, author_id=111):
        FakeMessage._next += 1
        self.id, self.channel, self.content = \
            FakeMessage._next, channel, content
        self.author = types.SimpleNamespace(id=author_id)
        self.pinned = False

    async def pin(self, reason=None):
        self.pinned = True
        if self not in self.channel.pins_list:
            self.channel.pins_list.append(self)

    async def edit(self, content=None):
        self.content = content


class FakeInvite:
    def __init__(self, code, channel, uses=0, max_age=0):
        self.code, self.channel, self.uses = code, channel, uses
        self.channel_id, self.max_age = channel.id, max_age
        self.url = f"https://discord.gg/{code}"
        self.revoked = False


class FakeChannel:
    def __init__(self, guild, name, cid, ctype="text"):
        self.guild, self.name, self.id, self.type = guild, name, cid, ctype
        self.overwrites, self.sent, self.kwargs = {}, [], []
        self.messages, self.pins_list = [], []
        guild.channels.append(self)

    def permissions_for(self, member):
        return types.SimpleNamespace(mention_everyone=False)

    async def send(self, text, files=None, **kwargs):
        self.sent.append(text)
        self.kwargs.append(kwargs)
        message = FakeMessage(self, text)
        self.messages.append(message)
        return message

    async def set_permissions(self, target, overwrite=None, reason=None):
        self.overwrites[target] = overwrite

    async def create_invite(self, max_age=0, max_uses=0, unique=False,
                            reason=None):
        self.guild._invite_seq = getattr(self.guild, "_invite_seq", 0) + 1
        invite = FakeInvite(f"ku{self.guild._invite_seq}code",
                            self, max_age=max_age)
        invite.max_uses, invite.unique = max_uses, unique
        self.guild.invites_list.append(invite)
        return invite

    async def pins(self):
        return list(self.pins_list)

    async def fetch_message(self, mid):
        for message in self.messages + self.pins_list:
            if message.id == mid:
                return message
        raise RuntimeError("unknown message")


class FakeGuild:
    def __init__(self, with_voice_ku=True, permissions=None):
        self.id, self.owner_id = 999, 424242
        self.channels, self.roles, self.invites_list = [], [], []
        self.default_role = FakeRole(999, "@everyone", position=0)
        self.roles.append(self.default_role)
        perms = {name: True for name in ku_exam.KU_REQUIRED_PERMISSIONS}
        perms["administrator"] = False
        perms.update(permissions or {})
        # Real discord.Member is hashable (overwrite dict key).
        self.me = FakeMember.__new__(FakeMember)
        self.me.id, self.me.bot, self.me.roles = 111, True, []
        self.me.guild = self
        self.me.guild_permissions = types.SimpleNamespace(**perms)
        self.me.top_role = FakeRole(50, "Bot", position=10)
        self.general = FakeChannel(self, "general", 1001)
        self.music = FakeChannel(self, "music", 1002)
        self.test = FakeChannel(self, "test", ku_exam.TEST_CHANNEL_ID)
        self.project = FakeChannel(self, "project", 555)
        self.voice_ku = (FakeChannel(self, "Ku", 1003, ctype="voice")
                         if with_voice_ku else None)
        self._next_id = 2000

    def get_role(self, rid):
        return next((r for r in self.roles if r.id == rid), None)

    def get_channel(self, cid):
        return next((c for c in self.channels if c.id == cid), None)

    async def create_role(self, name=None, permissions=None,
                          mentionable=False, hoist=False, reason=None):
        self._next_id += 1
        role = FakeRole(self._next_id, name, position=1,
                        permissions=permissions,
                        mentionable=mentionable)
        self.roles.append(role)
        return role

    async def create_text_channel(self, name, overwrites=None,
                                  topic=None, reason=None):
        self._next_id += 1
        channel = FakeChannel(self, name, self._next_id)
        channel.overwrites = dict(overwrites or {})
        channel.topic = topic
        return channel

    async def invites(self):
        return list(self.invites_list)


class FakeMember:
    def __init__(self, guild, mid, bot=False):
        self.guild, self.id, self.bot, self.roles = guild, mid, bot, []

    async def add_roles(self, role, reason=None):
        self.roles.append(role)


class FakeBot:
    def __init__(self, guild):
        self.guild, self.guilds = guild, [guild]
        self.user = types.SimpleNamespace(id=111)

    def get_channel(self, cid):
        return self.guild.get_channel(cid)

    async def fetch_channel(self, cid):
        return self.guild.get_channel(cid)


def overwrite_for(channel, target):
    return next((ow for obj, ow in channel.overwrites.items()
                 if obj.id == target.id
                 and type(obj).__name__ == type(target).__name__), None)


def run_setup(tmp_path, guild=None, fetch=None):
    guild = guild or FakeGuild()
    bot = FakeBot(guild)
    state = tmp_path / "state.json"
    result = asyncio.run(ku_exam.setup_ku_private(
        bot, guild, fetch=fetch or exam_fetch([OLD]),
        state_path=state))
    return bot, guild, state, result


def ku_channel(guild, result):
    return guild.get_channel(result["channel_id"])


def test_setup_voice_ku_collision_uses_ku_results(tmp_path):
    bot, guild, state, result = run_setup(tmp_path)
    # Existing voice "Ku" → text channel is ku-results, not ku.
    assert result["channel_name"] == "ku-results"
    assert result["channel_created"] and result["role_created"]
    assert result["invite_created"] and result["alerts_on"]
    assert result["warnings"] == [] and result["missing_permissions"] == []
    role = guild.get_role(result["role_id"])
    assert role.name == "KU Result" and role.mentionable
    assert role.permissions.value == 0  # no permissions of its own
    channel = ku_channel(guild, result)
    # Private: @everyone denied, KU role allowed in.
    assert overwrite_for(channel, guild.default_role).view_channel is False
    ow = overwrite_for(channel, role)
    assert ow.view_channel and ow.send_messages and ow.read_message_history
    # KU role hidden from every other channel (existing members
    # without the role are untouched — no @everyone changes there).
    for other in (guild.general, guild.music, guild.test,
                  guild.project, guild.voice_ku):
        assert overwrite_for(other, role).view_channel is False
        assert overwrite_for(other, guild.default_role) is None
    # Permanent invite to the KU channel, stored in state.
    invite = guild.invites_list[0]
    assert invite.channel_id == channel.id
    assert invite.max_age == 0 and invite.max_uses == 0
    saved = json.loads(state.read_text())
    assert saved["ku_private"]["invite_code"] == invite.code
    assert saved["ku_private"]["channel_id"] == channel.id
    assert str(channel.id) in saved["enabled_channels"]  # alerts ON
    assert saved["enabled_channels"][:2] == ["test", "project"]
    # One pinned instructions message with the how-to content.
    assert len(channel.pins_list) == 1
    text = channel.pins_list[0].content
    assert ku_exam.INSTRUCTIONS_MARKER in text
    assert "/ku-check" in text and "every 30 seconds" in text
    assert "Mute Channel" in text and "already ON" in text


def test_setup_rerun_reuses_everything(tmp_path):
    bot, guild, state, first = run_setup(tmp_path)
    second = asyncio.run(ku_exam.setup_ku_private(
        bot, guild, fetch=exam_fetch([OLD]), state_path=state))
    assert second["channel_id"] == first["channel_id"]
    assert second["role_id"] == first["role_id"]
    assert second["invite_url"] == first["invite_url"]
    assert not second["channel_created"] and not second["role_created"]
    assert not second["invite_created"]
    assert not second["instructions_created"]
    assert second["restricted_changed"] == 0
    channel = ku_channel(guild, first)
    assert len(channel.pins_list) == 1  # no duplicate instructions
    assert len([c for c in guild.channels
                if c.name == "ku-results"]) == 1
    assert len(guild.invites_list) == 1


def test_setup_creates_ku_and_adopts_existing_text_ku(tmp_path):
    _, guild, _, result = run_setup(
        tmp_path, guild=FakeGuild(with_voice_ku=False))
    assert result["channel_name"] == "ku" and result["channel_created"]

    guild2 = FakeGuild(with_voice_ku=False)
    existing = FakeChannel(guild2, "ku", 3001)
    _, _, _, result2 = run_setup(tmp_path, guild=guild2)
    assert result2["channel_id"] == existing.id
    assert not result2["channel_created"]


def test_new_result_posts_to_ku_mentioning_role_only(tmp_path):
    bot, guild, state, result = run_setup(tmp_path)
    channel = ku_channel(guild, result)
    channel.sent.clear()
    # Old baselined result never posts to the new KU channel.
    out = asyncio.run(ku_exam.poll_once(
        bot, exam_fetch([OLD]), state))
    assert out["posted"] == 0 and channel.sent == []
    # New result: test (owner) + project (@everyone) + KU (role).
    async def download(url):
        return "Result.pdf", b"%PDF-fake"
    out = asyncio.run(ku_exam.poll_once(
        bot, exam_fetch([NEW, OLD]), state, download=download))
    assert out["posted"] == 1 and out["delivered"] == 3
    assert len(channel.sent) == 1
    assert channel.sent[0].startswith(f"<@&{result['role_id']}>")
    assert "@everyone" not in channel.sent[0]
    am = channel.kwargs[-1]["allowed_mentions"]
    assert am.everyone is False and am.users is False
    assert [r.id for r in am.roles] == [result["role_id"]]
    # Setup survives poll saves (state is rewritten every poll).
    saved = json.loads(state.read_text())
    assert saved["ku_private"]["channel_id"] == channel.id
    assert saved["ku_private"]["invite_code"] == result["invite_code"]
    # Toggle saves preserve it too.
    asyncio.run(ku_exam.set_alerts_enabled(
        bot, guild.music, True, fetch=exam_fetch([NEW, OLD]),
        state_path=state))
    saved = json.loads(state.read_text())
    assert saved["ku_private"]["role_id"] == result["role_id"]


def test_setup_before_first_poll_ku_site_down_no_old_spam(
        tmp_path, monkeypatch):
    async def broken(url, fetch=None, attempts=3):
        raise RuntimeError("ku down")
    monkeypatch.setattr(ku_exam, "_fetch_json_retry", broken)
    guild = FakeGuild()
    bot = FakeBot(guild)
    state = tmp_path / "state.json"
    result = asyncio.run(ku_exam.setup_ku_private(
        bot, guild, state_path=state))
    assert result["alerts_on"]  # enabled despite the outage
    assert any("unreachable" in w for w in result["warnings"])
    saved = json.loads(state.read_text())
    assert saved["baselined"] is False
    assert str(result["channel_id"]) in saved["enabled_channels"]
    monkeypatch.undo()
    channel = ku_channel(guild, result)
    channel.sent.clear()
    out = asyncio.run(ku_exam.poll_once(
        bot, exam_fetch([OLD]), state))  # first poll baselines
    assert out["posted"] == 0 and channel.sent == []
    assert guild.test.sent == [] and guild.project.sent == []
    saved = json.loads(state.read_text())
    assert saved["baselined"] is True
    assert saved["ku_private"]["invite_code"] == result["invite_code"]
    async def download(url):
        return "Result.pdf", b"%PDF-fake"
    out = asyncio.run(ku_exam.poll_once(
        bot, exam_fetch([NEW, OLD]), state, download=download))
    assert out["delivered"] == 3 and len(channel.sent) == 1


def _joined(bot, guild, state, member):
    return asyncio.run(ku_exam.handle_member_join(
        bot, member, state_path=state))


def test_join_via_ku_invite_gets_role_and_one_welcome(tmp_path):
    bot, guild, state, result = run_setup(tmp_path)
    channel = ku_channel(guild, result)
    channel.sent.clear()
    invite = guild.invites_list[0]
    # Someone else's invite: left completely alone.
    other = FakeInvite("othercode", guild.general, uses=1)
    guild.invites_list.append(other)
    asyncio.run(ku_exam.refresh_invite_cache(bot, guild))
    other.uses += 1
    stranger = FakeMember(guild, 7001)
    out = _joined(bot, guild, state, stranger)
    assert out == {"joined_via_ku": False, "reason": "other_invite"}
    assert stranger.roles == [] and channel.sent == []
    # KU invite: role + exactly one welcome mentioning them.
    invite.uses += 1
    student = FakeMember(guild, 7002)
    out = _joined(bot, guild, state, student)
    assert out["joined_via_ku"] and out["role_assigned"]
    assert out["welcomed"]
    assert [r.id for r in student.roles] == [result["role_id"]]
    assert len(channel.sent) == 1
    assert "<@7002>" in channel.sent[0] and "/ku-check" in channel.sent[0]
    am = channel.kwargs[-1]["allowed_mentions"]
    assert am.everyone is False and [u.id for u in am.users] == [7002]
    # Redelivered join event: no second welcome, no duplicate role.
    out = _joined(bot, guild, state, student)
    assert out["joined_via_ku"] is False  # increment already consumed
    assert len(channel.sent) == 1 and len(student.roles) == 1


def test_two_students_joining_at_once_both_get_role(tmp_path):
    bot, guild, state, result = run_setup(tmp_path)
    channel = ku_channel(guild, result)
    channel.sent.clear()
    guild.invites_list[0].uses += 2  # both joins land together
    first, second = FakeMember(guild, 7101), FakeMember(guild, 7102)
    assert _joined(bot, guild, state, first)["role_assigned"]
    assert _joined(bot, guild, state, second)["role_assigned"]
    assert len(channel.sent) == 2


def test_join_when_invites_unavailable_is_honest(tmp_path):
    bot, guild, state, result = run_setup(tmp_path)

    async def forbidden():
        raise RuntimeError("missing manage guild")
    guild.invites = forbidden
    guild.invites_list[0].uses += 1
    student = FakeMember(guild, 7201)
    out = _joined(bot, guild, state, student)
    assert out["reason"] == "invites_unavailable"
    assert student.roles == []  # never guessed/restricted


def test_new_channel_hidden_from_ku_role(tmp_path):
    bot, guild, state, result = run_setup(tmp_path)
    role = guild.get_role(result["role_id"])
    new = FakeChannel(guild, "announcements", 4001)
    assert asyncio.run(ku_exam.on_channel_create(
        bot, new, state_path=state)) is True
    assert overwrite_for(new, role).view_channel is False
    # The KU channel itself is never hidden from the role.
    channel = ku_channel(guild, result)
    assert asyncio.run(ku_exam.on_channel_create(
        bot, channel, state_path=state)) is False
    assert overwrite_for(channel, role).view_channel is True


def test_instructions_pin_dedupe_and_edit(tmp_path):
    guild = FakeGuild()
    bot = FakeBot(guild)
    channel = FakeChannel(guild, "ku-results", 5001)
    stale = FakeMessage(channel, ku_exam.INSTRUCTIONS_MARKER + "\nold")
    asyncio.run(stale.pin())
    mid, created, warning = asyncio.run(
        ku_exam.ensure_instructions(bot, channel, None))
    assert mid == stale.id and not created and warning is None
    assert stale.content == ku_exam.instructions_text()  # updated
    assert channel.sent == []  # nothing new posted
    assert len(channel.pins_list) == 1


def test_missing_permissions_reported(tmp_path):
    guild = FakeGuild(permissions={"manage_guild": False,
                                   "manage_messages": False})
    assert ku_exam.missing_permissions(guild) == [
        "manage_guild", "manage_messages"]
    guild.me.guild_permissions.administrator = True
    assert ku_exam.missing_permissions(guild) == []


def test_env_invite_override_tracked(tmp_path, monkeypatch):
    monkeypatch.setenv("KU_DISCORD_INVITE_URL",
                       "https://discord.gg/customku")
    guild = FakeGuild()
    bot = FakeBot(guild)
    state = tmp_path / "state.json"
    result = asyncio.run(ku_exam.setup_ku_private(
        bot, guild, fetch=exam_fetch([OLD]), state_path=state))
    assert result["invite_url"] == "https://discord.gg/customku"
    assert result["invite_code"] == "customku"
    assert guild.invites_list == []  # no bot invite created
    assert ku_exam.parse_invite_code(
        "https://discord.com/invite/abc-123") == "abc-123"
    assert ku_exam.parse_invite_code("not a link!!") is None
    status = ku_exam.ku_private_status(state)
    assert status["configured"] and status["alerts_on"]
    assert status["invite_url"] == "https://discord.gg/customku"


def test_revoked_invite_recreated_on_setup(tmp_path):
    bot, guild, state, first = run_setup(tmp_path)
    guild.invites_list.clear()  # invite deleted in Discord
    second = asyncio.run(ku_exam.setup_ku_private(
        bot, guild, fetch=exam_fetch([OLD]), state_path=state))
    assert second["invite_created"]
    assert second["invite_code"] != first["invite_code"]


# ── /ku-check ─────────────────────────────────────────────────────────────

PASS_DATA = {"ok": True, "type": "roll", "scannedNotices": 8,
             "scannedPdfs": 6, "matches": [{
                 "notice": "Result of B.E.", "date": "2026-12-28T11:00",
                 "link": "https://exam.ku.edu.np/?p=11841",
                 "pdf": "https://exam.ku.edu.np/wp-content/uploads/R.pdf",
                 "page": 3, "heading": "passed in all subjects",
                 "status": "pass", "roll": "12649", "conflict": False}]}
FAIL_DATA = {"ok": True, "type": "registration", "scannedNotices": 8,
             "matches": [{
                 "notice": "Result of B.E.", "date": "2026-12-28",
                 "link": "https://exam.ku.edu.np/?p=11841",
                 "pdf": "https://exam.ku.edu.np/wp-content/uploads/R.pdf",
                 "page": 9, "status": "fail", "roll": "12650",
                 "reg": "041103-25", "courses": ["MATH 208", "COMP 102"],
                 "conflict": True}]}


def test_ku_check_format_pass_fail_conflict():
    text = ku_exam.format_ku_check(PASS_DATA)
    assert "Passed" in text and "12649" in text and "page: 3" in text
    assert "R.pdf" in text and "verify" in text.lower()
    text = ku_exam.format_ku_check(FAIL_DATA)
    assert "Failed" in text and "MATH 208" in text
    assert "041103-25" in text and "both" in text  # conflict warning
    text = ku_exam.format_ku_check(
        {"ok": True, "type": "name", "scannedNotices": 8, "matches": []})
    assert "Not found" in text and "does **not** mean failed" in text
    assert "symbol" in text  # name-search limit explained
    text = ku_exam.format_ku_check({"ok": False, "error": "down"})
    assert "unavailable" in text and "exam.ku.edu.np" in text
    # Non-KU links from the API are never echoed.
    evil = json.loads(json.dumps(PASS_DATA))
    evil["matches"][0]["pdf"] = "https://evil.example/x.pdf"
    assert "evil.example" not in ku_exam.format_ku_check(evil)


def test_ku_check_fetch_validate_rate_limit(monkeypatch):
    seen = []

    async def fetch(url):
        seen.append(url)
        return PASS_DATA

    data = asyncio.run(ku_exam.fetch_ku_check("041103-25", fetch=fetch))
    assert data["ok"]
    assert seen == ["https://minter.balenshah.tech/api/ku-result"
                    "?q=041103-25"]
    monkeypatch.setenv("KU_RESULT_API_URL", "https://example.test/api")
    asyncio.run(ku_exam.fetch_ku_check("Some Name", fetch=fetch))
    assert seen[-1] == "https://example.test/api?q=Some%20Name"
    for bad in ("", "x", "@everyone", "<@123>", "a" * 61):
        try:
            ku_exam.validate_ku_query(bad)
            raise AssertionError(f"accepted {bad!r}")
        except ValueError:
            pass
    bot = types.SimpleNamespace()
    for i in range(ku_exam.KU_CHECK_RATE_LIMIT):
        assert not ku_exam.ku_check_rate_limited(bot, 42, now=100 + i)
    assert ku_exam.ku_check_rate_limited(bot, 42, now=110)
    assert not ku_exam.ku_check_rate_limited(bot, 43, now=110)
    assert not ku_exam.ku_check_rate_limited(bot, 42, now=1000)


def test_ku_check_channel_gate(tmp_path):
    bot, guild, state, result = run_setup(tmp_path)
    assert ku_exam.ku_check_allowed(ku_exam.TEST_CHANNEL_ID, state)
    assert ku_exam.ku_check_allowed(result["channel_id"], state)
    assert not ku_exam.ku_check_allowed(guild.general.id, state)
    assert not ku_exam.ku_check_allowed(guild.project.id, state)


def test_bot_wiring_source():
    src = (Path(__file__).resolve().parents[1] / "bot.py").read_text()
    assert "intents.members = True" in src
    assert "Server Members Intent" in src  # portal step documented
    for name in ("ku-setup", "ku-invite", "ku-check",
                 "ku-result", "ku-alerts"):
        assert src.count(f'name="{name}"') == 1, name
    assert "async def on_member_join" in src
    assert "async def on_guild_channel_create" in src
    assert "ku_exam.handle_member_join" in src
    assert "ku_exam.setup_ku_private" in src
    # Invite link only ever ephemeral; no self-assign /ku-join
    # (it would hide every other channel from existing members).
    assert 'name="ku-join"' not in src
    assert "can_manage_alerts(interaction)" in src

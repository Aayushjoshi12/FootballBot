"""KU button panel + plain-words parsing tests.

Mocked Discord/fetch only — no network, nothing posted.
Works with real discord.py and with the minimal stub the
other KU test files install in a sandbox without it.
"""
import asyncio
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import discord
except ModuleNotFoundError:
    discord = types.ModuleType("discord")
    sys.modules["discord"] = discord

if not hasattr(discord, "ui"):
    # Minimal ui stub: enough to build the panel/modals and
    # inspect labels/custom_ids. Never replaces real discord.py.
    ui = types.ModuleType("discord.ui")

    class _Item:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)
            self.value = kwargs.get("default")

    class _View:
        def __init__(self, timeout=None):
            self.timeout = timeout
            self.children = []
            for klass in type(self).__mro__:
                for attr in vars(klass).values():
                    spec = getattr(attr, "_button_spec", None)
                    if spec:
                        self.children.append(_Item(**spec))

        def add_item(self, item):
            self.children.append(item)

    def _button(**kwargs):
        def decorate(fn):
            fn._button_spec = kwargs
            return fn
        return decorate

    class _Modal:
        def __init_subclass__(cls, title=None, **kwargs):
            super().__init_subclass__()
            cls.title = title

        def __init__(self, timeout=None, title=None):
            self.timeout = timeout
            self.children = []

        def add_item(self, item):
            self.children.append(item)

    ui.View, ui.Modal = _View, _Modal
    ui.Button = _Item
    ui.button = _button
    ui.TextInput = _Item
    ui.Select = _Item
    ui.ChannelSelect = _Item
    discord.ui = ui
    discord.ButtonStyle = types.SimpleNamespace(
        primary=1, success=3, danger=4, secondary=2)
    discord.ChannelType = types.SimpleNamespace(
        text=0, news=5, voice=2, stage_voice=13)
    discord.SelectOption = lambda **kw: types.SimpleNamespace(**kw)
    discord.Interaction = object
if not hasattr(discord.AllowedMentions, "none"):
    discord.AllowedMentions.none = classmethod(
        lambda cls: cls(everyone=False, roles=False, users=False))

import ku_exam  # noqa: E402
import ku_panel  # noqa: E402


def run(coro):
    return asyncio.run(coro)


# ── Panel shape ───────────────────────────────────────────────────────────

def test_panel_buttons_persistent_and_complete():
    view = ku_panel.KuPanelView()
    assert view.timeout is None  # persistent across restarts
    got = [(c.custom_id, c.label) for c in view.children]
    assert got == list(ku_exam.PANEL_BUTTONS)
    assert [label for _cid, label in got] == [
        "Check Result", "Watch My Code", "My Watch",
        "Turn Alerts On/Off", "Choose Channel", "Help"]


def test_panel_text_and_help_are_buttons_first():
    panel = ku_exam.panel_text()
    assert ku_exam.PANEL_MARKER in panel
    for _cid, label in ku_exam.PANEL_BUTTONS:
        assert label in panel or label in ku_exam.help_text()
    instructions = ku_exam.instructions_text()
    assert "tap the buttons" in instructions.lower()
    assert "already ON" in instructions
    assert "/ku-check" in instructions  # backup still named
    assert "Check Result" in ku_exam.welcome_text(
        types.SimpleNamespace(id=7))


def test_notice_dropdown_options_capped():
    notices = [{"id": 1000 + i, "title": "Result " + "x" * 120,
                "date": "2026-12-28"} for i in range(40)]
    options = ku_exam.ku_notice_select_options(notices)
    assert len(options) == 25  # Discord select cap
    assert options[0][1] == "all"
    assert all(len(label) <= 100 and len(desc) <= 100
               for label, _v, desc in options)
    view = ku_panel.KuNoticeSelectView(notices[:3])
    select = next(c for c in view.children
                  if getattr(c, "custom_id", "") ==
                  "ku:notice-select")
    assert len(select.options) == 4  # All recent + 3 notices


def test_channel_picker_is_a_dropdown():
    view = ku_panel.KuChooseChannelView()
    picker = next(c for c in view.children
                  if getattr(c, "custom_id", "") ==
                  "ku:channel-select")
    assert picker.custom_id == "ku:channel-select"
    assert picker.channel_types  # text/news/voice/stage only


# ── Plain-words parsing ───────────────────────────────────────────────────

def test_parse_check_watch_alerts_help():
    p = ku_exam.parse_ku_request
    assert p("check my result 12649") == {
        "action": "check", "query": "12649"}
    assert p("did I pass 12649")["action"] == "check"
    assert p("my symbol is 12649, result?")["query"] == "12649"
    assert p("my result code is 12730, notify me pass or fail "
             "when it publishes") == {
        "action": "watch_on", "query": "12730"}
    watch = p("notify me when my result comes, code 12730 "
              "computer engineering")
    assert watch["action"] == "watch_on"
    assert watch["program"] == "Computer Engineering"
    assert p("watch my KU result 041103-25")["query"] == \
        "041103-25"
    assert p("stop my ku watch") == {"action": "watch_off"}
    assert p("is my ku watch on") == {"action": "watch_status"}
    assert p("turn on ku alerts in #project") == {
        "action": "alerts_on", "channel_name": "project"}
    assert p("show ku results in this channel") == {
        "action": "alerts_on", "channel_name": None}
    assert p("stop posting ku results here")["action"] == \
        "alerts_off"
    assert p("which channels get ku alerts")["action"] == \
        "alerts_status"
    assert p("ku help") == {"action": "help"}
    assert p("how do I check my result") == {"action": "help"}
    assert p("watch my result") == {
        "action": "need_code", "mode": "watch"}
    assert p("check my result") == {
        "action": "need_code", "mode": "check"}


def test_parse_never_steals_football_or_years():
    p = ku_exam.parse_ku_request
    assert p("follow Barcelona") is None
    assert p("check Barcelona result") is None
    assert p("what games are live") is None
    # A bare year is not a symbol number.
    assert p("ku result 2026") == {"action": "help"}
    # ...unless the user explicitly calls it their symbol.
    assert p("my symbol is 2026 check")["query"] == "2026"
    # Back-compat wrapper shape is unchanged.
    assert ku_exam.parse_ku_watch_request(
        "my result code is 12730, notify me pass or fail when "
        "it publishes") == {"action": "on", "query": "12730"}
    assert ku_exam.parse_ku_watch_request(
        "check my result 12649") is None


# ── Button flows with fake interactions ───────────────────────────────────

class FakeResponse:
    def __init__(self):
        self.sent, self.modals, self.deferred = [], [], False

    def is_done(self):
        return self.deferred or bool(self.sent)

    async def send_message(self, text, **kwargs):
        self.sent.append((text, kwargs))

    async def defer(self, ephemeral=False):
        self.deferred = True

    async def send_modal(self, modal):
        self.modals.append(modal)


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, text, **kwargs):
        self.sent.append((text, kwargs))


class FakeChannel:
    def __init__(self, cid, name="test"):
        self.id, self.name, self.sent = cid, name, []

    async def send(self, text, **kwargs):
        self.sent.append(text)
        return types.SimpleNamespace(id=9001, content=text)


def fake_interaction(channel_id=ku_exam.TEST_CHANNEL_ID,
                     admin=False, owner=False):
    guild = types.SimpleNamespace(id=999, owner_id=424242)
    user = types.SimpleNamespace(
        id=424242 if owner else 7,
        guild_permissions=types.SimpleNamespace(
            administrator=admin))
    bot = types.SimpleNamespace(
        user=types.SimpleNamespace(id=111), guilds=[guild])
    bot.get_channel = lambda cid: FakeChannel(cid)
    return types.SimpleNamespace(
        channel_id=channel_id, channel=FakeChannel(channel_id),
        guild=guild, user=user, client=bot,
        response=FakeResponse(), followup=FakeFollowup(),
        data={})


def test_buttons_refuse_outside_ku_and_test():
    interaction = fake_interaction(channel_id=1001)  # #general
    assert run(ku_panel._guard(interaction)) is False
    text, kwargs = interaction.response.sent[0]
    assert kwargs["ephemeral"] is True
    assert "private" in text


def test_choose_channel_admin_only():
    student = fake_interaction(admin=False)
    run(ku_panel.start_choose_channel(student))
    text, kwargs = student.response.sent[0]
    assert "owner or an administrator" in text
    assert kwargs["ephemeral"] is True
    admin = fake_interaction(admin=True)
    run(ku_panel.start_choose_channel(admin))
    text, kwargs = admin.response.sent[0]
    assert "Choose a channel" in text
    assert isinstance(kwargs["view"], ku_panel.KuChooseChannelView)


def test_check_modal_replies_ephemeral_pass(monkeypatch):
    async def fake_check(query, fetch=None, post_id=None):
        assert query == "12649"
        return {"ok": True, "type": "roll", "matches": [{
            "status": "pass", "notice": "Result of B.E.",
            "date": "2026-12-28", "roll": "12649",
            "link": "https://exam.ku.edu.np/?p=1",
            "pdf": "https://exam.ku.edu.np/wp-content/"
                   "uploads/R.pdf"}]}
    monkeypatch.setattr(ku_exam, "fetch_ku_check", fake_check)
    modal = ku_panel.KuCheckModal()
    # Real discord.py TextInput.value is read-only (set by
    # Discord on submit); the stub allows plain assignment.
    try:
        modal.symbol.value = "12649"
        modal.program.value = ""
    except AttributeError:
        modal.symbol._value = "12649"
        modal.program._value = ""
    interaction = fake_interaction()
    run(modal.on_submit(interaction))
    text, kwargs = interaction.followup.sent[0]
    assert "Passed" in text
    assert kwargs["ephemeral"] is True
    assert isinstance(kwargs["view"], ku_panel.KuNextStepsView)


def test_alerts_toggle_button_admin_flow(tmp_path, monkeypatch):
    state = tmp_path / "s.json"
    state.write_text(json.dumps({
        "seen": [1], "enabled_channels": ["test", "project"],
        "delivered": {"test": [1], "project": [1]},
        "pending": {}, "ku_private": {}, "baselined": True}))
    monkeypatch.setattr(ku_exam, "STATE_PATH", state)
    # set_alerts_enabled/alert_status read STATE_PATH default
    # at call time via their default arg binding; patch the
    # functions' defaults through a wrapper instead.
    real_set = ku_exam.set_alerts_enabled
    real_status = ku_exam.alert_status

    async def fake_fetch(url):
        return []
    monkeypatch.setattr(
        ku_exam, "set_alerts_enabled",
        lambda bot, channel, enabled: real_set(
            bot, channel, enabled, fetch=fake_fetch,
            state_path=state))
    monkeypatch.setattr(
        ku_exam, "alert_status",
        lambda bot, channel=None: real_status(
            bot, channel=channel, state_path=state))
    monkeypatch.setattr(ku_exam, "project_channel_id",
                        lambda bot: _none())
    # Non-admin tap changes nothing.
    student = fake_interaction(admin=False)
    view = ku_panel.KuChannelAlertsView(555)
    run(view._set(student, True))
    text, _kwargs = student.response.sent[0]
    assert "owner or an administrator" in text
    saved = json.loads(state.read_text())
    assert "555" not in saved["enabled_channels"]
    # Admin turns #555 on, then off again.
    admin = fake_interaction(admin=True)
    run(view._set(admin, True))
    text, kwargs = admin.followup.sent[0]
    assert "alerts on" in text and kwargs["ephemeral"] is True
    saved = json.loads(state.read_text())
    assert "555" in saved["enabled_channels"]
    admin2 = fake_interaction(admin=True)
    run(view._set(admin2, False))
    saved = json.loads(state.read_text())
    assert "555" not in saved["enabled_channels"]


async def _none():
    return None


# ── Panel ensuring (KU pinned + test, never general) ─────────────────────

class PanelChannel:
    def __init__(self, cid, name):
        self.id, self.name = cid, name
        self.messages, self.pins_list = [], []
        self._next = 7000

    async def send(self, text, **kwargs):
        self._next += 1
        message = PanelMessage(self, text, self._next)
        message.kwargs = kwargs
        self.messages.append(message)
        return message

    async def fetch_message(self, mid):
        for message in self.messages:
            if message.id == mid:
                return message
        raise RuntimeError("unknown message")

    async def pins(self):
        return list(self.pins_list)


class PanelMessage:
    def __init__(self, channel, content, mid):
        self.channel, self.content, self.id = channel, content, mid
        self.author = types.SimpleNamespace(id=111)
        self.pinned = False
        self.kwargs = {}

    async def edit(self, content=None, view=None):
        self.content = content
        self.kwargs["view"] = view

    async def pin(self, reason=None):
        self.pinned = True
        if self not in self.channel.pins_list:
            self.channel.pins_list.append(self)


def test_ensure_panels_only_ku_and_test(tmp_path):
    ku_channel = PanelChannel(5001, "ku-results")
    test_channel = PanelChannel(ku_exam.TEST_CHANNEL_ID, "test")
    general = PanelChannel(1001, "general")
    channels = {c.id: c for c in (ku_channel, test_channel,
                                  general)}
    bot = types.SimpleNamespace(
        user=types.SimpleNamespace(id=111), guilds=[])
    bot.get_channel = lambda cid: channels.get(cid)

    async def fetch_channel(cid):
        return channels[cid]
    bot.fetch_channel = fetch_channel
    state = tmp_path / "s.json"
    state.write_text(json.dumps({
        "seen": [1], "enabled_channels": ["test"],
        "delivered": {"test": [1]}, "pending": {},
        "ku_private": {"guild_id": 999, "role_id": 222,
                       "channel_id": 5001},
        "baselined": True}))
    out = run(ku_exam.ensure_panels(bot, state))
    assert out["ku_panel"]["created"] is True
    assert out["test_panel"]["created"] is True
    assert len(ku_channel.messages) == 1
    assert len(ku_channel.pins_list) == 1  # pinned instructions
    assert isinstance(ku_channel.messages[0].kwargs.get("view"),
                      ku_panel.KuPanelView)
    assert len(test_channel.messages) == 1
    assert ku_exam.PANEL_MARKER in test_channel.messages[0].content
    assert general.messages == []  # never #general
    # Second run reuses both messages — no duplicates.
    out = run(ku_exam.ensure_panels(bot, state))
    assert out["ku_panel"]["created"] is False
    assert out["test_panel"]["created"] is False
    assert len(ku_channel.messages) == 1
    assert len(test_channel.messages) == 1
    saved = json.loads(state.read_text())
    assert saved["ku_private"]["test_panel_message_id"] == \
        test_channel.messages[0].id
    assert saved["ku_private"]["instructions_message_id"] == \
        ku_channel.messages[0].id


def test_bot_and_assistant_wiring_source():
    root = Path(__file__).resolve().parents[1]
    bot_src = (root / "bot.py").read_text()
    assert "add_view(ku_panel.KuPanelView())" in bot_src
    assert bot_src.count('name="ku-panel"') == 1
    for name in ("ku-check", "ku-watch", "ku-alerts",
                 "ku-setup", "ku-invite"):
        assert bot_src.count(f'name="{name}"') == 1, name
    assistant_src = (root / "assistant.py").read_text()
    assert "parse_ku_request" in assistant_src
    for intent in ("KU_RESULT_CHECK", "KU_ALERTS_ON",
                   "KU_ALERTS_OFF", "KU_HELP"):
        assert intent in assistant_src
    panel_src = (root / "ku_panel.py").read_text()
    assert "timeout=None" in panel_src  # persistent
    assert "ChannelSelect" in panel_src  # channel dropdown
    assert "send_modal" in panel_src
    assert "can_manage_alerts" in panel_src

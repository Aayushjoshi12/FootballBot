"""KU button panel — buttons instead of slash commands.

One persistent view (timeout=None, fixed custom_ids, registered
in bot.setup_hook via add_view) rides the pinned instructions
message in the private KU channel, the panel message in the
test channel, welcome messages, and ephemeral /ask replies.
Because the custom_ids are static, every button keeps working
after a bot restart with no in-memory state.

Flows (every reply ephemeral — only the clicker sees it):
  Check Result       -> dropdown of published results (or All
                        recent) -> modal for symbol/program
                        -> pass/fail reply + next-step buttons
  Watch My Code      -> modal for code/program -> watch on
  My Watch           -> status + turn-off / change buttons
  Turn Alerts On/Off -> this channel's status + On/Off buttons
                        (server owner/admin only)
  Choose Channel     -> channel-picker dropdown -> that
                        channel's status + On/Off buttons
                        (server owner/admin only)
  Help               -> plain how-it-works text

Buttons only work in the KU + test channels (same rule as
/ku-check and /ku-watch); anywhere else the clicker is pointed
at the KU channel privately. Nothing is ever posted publicly
from here, and symbol codes are never logged.
"""
import logging

import discord

import ku_exam

log = logging.getLogger("ku_panel")


async def _maintenance_blocked(interaction) -> bool:
    """Respect maintenance mode like slash commands do."""
    try:
        import maintenance
    except Exception:
        return False
    try:
        if await maintenance.is_on() and not maintenance.is_owner(
                interaction):
            await interaction.response.send_message(
                maintenance.NOTICE, ephemeral=True)
            return True
    except Exception:
        pass
    return False


async def _guard(interaction) -> bool:
    """True when the click may proceed. KU + test channels
    only; otherwise an ephemeral pointer to the KU channel."""
    if await _maintenance_blocked(interaction):
        return False
    channel_id = getattr(interaction, "channel_id", None)
    try:
        allowed = channel_id is not None and \
            ku_exam.ku_check_allowed(int(channel_id))
    except Exception:
        allowed = False
    if allowed:
        return True
    status = ku_exam.ku_private_status()
    where = (f"<#{status['channel_id']}>" if status["configured"]
             else "the private KU channel")
    await interaction.response.send_message(
        f"🎓 Use the KU buttons in {where} — your reply stays "
        "private there.", ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none())
    return False


async def _send(interaction, text, view=None):
    kwargs = {"ephemeral": True,
              "allowed_mentions": discord.AllowedMentions.none()}
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(text[:1900], **kwargs)
    else:
        await interaction.response.send_message(text[:1900],
                                                **kwargs)


def _admin_only_text() -> str:
    return ("🔒 Only the **server owner or an administrator** "
            "can choose which channel KU results post in or "
            "turn channel alerts on/off.\n"
            "For yourself: tap **Watch My Code** and the bot "
            "will ping you pass/fail, or mute this channel "
            "(long-press / right-click → Mute Channel) to stop "
            "notifications just for you.")


# ── Modals ────────────────────────────────────────────────────────────────

class KuCheckModal(discord.ui.Modal, title="Check your KU result"):
    def __init__(self, post_id=None, notice=None):
        super().__init__(timeout=600)
        self.post_id = post_id
        self.notice = notice
        self.symbol = discord.ui.TextInput(
            label="Symbol / registration number",
            placeholder="e.g. 12649 or 041103-25",
            required=True, max_length=60)
        self.program = discord.ui.TextInput(
            label="Program (optional)",
            placeholder="e.g. Computer Engineering",
            required=False, max_length=80)
        self.add_item(self.symbol)
        self.add_item(self.program)

    async def on_submit(self, interaction: discord.Interaction):
        if not await _guard(interaction):
            return
        try:
            query = ku_exam.validate_ku_query(
                str(self.symbol.value))
        except ValueError as exc:
            await _send(interaction, str(exc))
            return
        bot = interaction.client
        if ku_exam.ku_check_rate_limited(bot, interaction.user.id):
            await _send(interaction,
                        "Too many checks — wait a minute and "
                        "try again.")
            return
        await interaction.response.defer(ephemeral=True)
        try:
            data = await ku_exam.fetch_ku_check(
                query, post_id=self.post_id)
        except Exception as exc:  # never log the query itself
            log.warning("[ku] button check lookup failed (%s)",
                        type(exc).__name__)
            await _send(
                interaction,
                "⚠️ KU result lookup is unavailable right now. "
                "Try again shortly, check the KU section on "
                "aayushlife.live, or the official notices at "
                "https://exam.ku.edu.np/",
                view=KuNextStepsView(query=query))
            return
        text = ku_exam.format_ku_check(data, notice=self.notice)
        program = str(self.program.value or "").strip()
        if program and "Not found" in text:
            text += (f"\nProgram you entered: {program} — if "
                     "that program's result is not in the "
                     "notices scanned yet, tap **Watch My "
                     "Code** and I will ping you when it "
                     "publishes.")
        await _send(interaction, text,
                    view=KuNextStepsView(query=query,
                                         program=program))


class KuWatchModal(discord.ui.Modal, title="Watch my KU code"):
    def __init__(self, query="", program=""):
        super().__init__(timeout=600)
        self.code = discord.ui.TextInput(
            label="Symbol / registration code",
            placeholder="e.g. 12730 or 041103-25",
            default=query or None, required=True, max_length=30)
        self.program = discord.ui.TextInput(
            label="Program (optional)",
            placeholder="e.g. Computer Engineering",
            default=program or None, required=False,
            max_length=80)
        self.add_item(self.code)
        self.add_item(self.program)

    async def on_submit(self, interaction: discord.Interaction):
        if not await _guard(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await ku_exam.set_symbol_watch(
                interaction.client, interaction.user.id,
                int(interaction.channel_id),
                str(self.code.value), action="on",
                program=str(self.program.value or "").strip())
        except ValueError as exc:
            await _send(interaction, str(exc),
                        view=KuNextStepsView())
            return
        except Exception as exc:
            log.warning("[ku] button watch failed (%s)",
                        type(exc).__name__)
            await _send(interaction,
                        "⚠️ Could not set the watch right now "
                        "— try again shortly.",
                        view=KuNextStepsView())
            return
        text = watch_on_text(result)
        await _send(interaction, text, view=KuMyWatchView(
            has_watch=True))


def watch_on_text(result: dict) -> str:
    text = (f"🎓 **Watching `{result['query']}`**"
            + (f" ({result['program']})"
               if result.get("program") else "")
            + " — I check every 30 seconds, search each new "
              "result myself, and mention you here **once** "
              "with **pass/fail** (+ failed subjects and the "
              "official PDF) when it publishes.")
    if result.get("found"):
        text += ("\n\nAlready found in the latest published "
                 "result:\n"
                 + ku_exam.format_ku_check(result["found"])
                 + "\nWatch stays on for the next new result.")
    else:
        text += ("\nNot in the latest published results yet — "
                 "that does **not** mean failed.")
    return text


# ── Dropdowns / ephemeral follow-up views ─────────────────────────────────

class KuNoticeSelectView(discord.ui.View):
    """Pick which published result to search, then the modal."""

    def __init__(self, notices):
        super().__init__(timeout=600)
        self.notices = list(notices or [])
        options = [discord.SelectOption(
            label=label, value=value, description=description)
            for label, value, description in
            ku_exam.ku_notice_select_options(self.notices)]
        select = discord.ui.Select(
            placeholder="Choose a published result…",
            options=options, custom_id="ku:notice-select")
        select.callback = self._picked
        self.add_item(select)

    async def _picked(self, interaction: discord.Interaction):
        if not await _guard(interaction):
            return
        value = interaction.data["values"][0]
        if value == "all":
            await interaction.response.send_modal(KuCheckModal())
            return
        post_id = ku_exam.validate_ku_post_id(value)
        notice = ku_exam.find_ku_notice(self.notices, post_id)
        await interaction.response.send_modal(
            KuCheckModal(post_id=post_id, notice=notice))

    @discord.ui.button(label="Skip — search all recent",
                       style=discord.ButtonStyle.secondary,
                       custom_id="ku:notice-skip", row=1)
    async def skip(self, interaction: discord.Interaction,
                   button: discord.ui.Button):
        if not await _guard(interaction):
            return
        await interaction.response.send_modal(KuCheckModal())


class KuNextStepsView(discord.ui.View):
    """Buttons under a check/help reply (ephemeral, timed)."""

    def __init__(self, query="", program=""):
        super().__init__(timeout=600)
        self.query = query
        self.program = program

    @discord.ui.button(label="Watch My Code",
                       style=discord.ButtonStyle.success,
                       custom_id="ku:next-watch")
    async def watch(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        if not await _guard(interaction):
            return
        # Only prefill when the checked query is watchable
        # (symbol/registration, not a name).
        query = self.query
        try:
            query = ku_exam.validate_symbol_query(query)
        except Exception:
            query = ""
        await interaction.response.send_modal(
            KuWatchModal(query=query, program=self.program))

    @discord.ui.button(label="Check Another",
                       style=discord.ButtonStyle.primary,
                       custom_id="ku:next-check")
    async def check(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        await start_check(interaction)

    @discord.ui.button(label="Help",
                       style=discord.ButtonStyle.secondary,
                       custom_id="ku:next-help")
    async def help(self, interaction: discord.Interaction,
                   button: discord.ui.Button):
        if not await _guard(interaction):
            return
        await _send(interaction, ku_exam.help_text(),
                    view=KuNextStepsView())


class KuMyWatchView(discord.ui.View):
    def __init__(self, has_watch=False):
        super().__init__(timeout=600)
        self.has_watch = has_watch

    @discord.ui.button(label="Watch My Code",
                       style=discord.ButtonStyle.success,
                       custom_id="ku:mywatch-on")
    async def watch(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        if not await _guard(interaction):
            return
        await interaction.response.send_modal(KuWatchModal())

    @discord.ui.button(label="Turn Off My Watch",
                       style=discord.ButtonStyle.danger,
                       custom_id="ku:mywatch-off")
    async def off(self, interaction: discord.Interaction,
                  button: discord.ui.Button):
        if not await _guard(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        result = await ku_exam.set_symbol_watch(
            interaction.client, interaction.user.id,
            int(interaction.channel_id), None, action="off")
        text = ("🎓 KU result watch **off** — I will not search "
                "new results for your code or ping you."
                if result["removed"] else
                "🎓 No KU result watch was on for you here.")
        await _send(interaction, text, view=KuNextStepsView())

    @discord.ui.button(label="Check Result",
                       style=discord.ButtonStyle.primary,
                       custom_id="ku:mywatch-check")
    async def check(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        await start_check(interaction)


class KuChannelAlertsView(discord.ui.View):
    """On/Off for ONE chosen channel (owner/admin). The choice
    is explicit: status is shown first, nothing changes until
    the owner/admin taps On or Off."""

    def __init__(self, channel_id: int):
        super().__init__(timeout=600)
        self.channel_id = int(channel_id)

    async def _set(self, interaction, enabled: bool):
        if not await _guard(interaction):
            return
        if not ku_exam.can_manage_alerts(interaction):
            await _send(interaction, _admin_only_text(),
                        view=KuNextStepsView())
            return
        channel = interaction.client.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await interaction.client.fetch_channel(
                    self.channel_id)
            except Exception:
                channel = None
        if channel is None or not callable(
                getattr(channel, "send", None)):
            await _send(interaction,
                        "⚠️ I cannot post in that channel — "
                        "pick another one.",
                        view=KuChooseChannelView())
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await ku_exam.set_alerts_enabled(
                interaction.client, channel, enabled=enabled)
        except Exception as exc:
            log.warning("[ku] button alerts toggle failed (%s)",
                        type(exc).__name__)
            await _send(
                interaction,
                "⚠️ Could not change KU result alerts right "
                "now (KU site unreachable?) — nothing was "
                "changed. Try again shortly.",
                view=KuChannelAlertsView(self.channel_id))
            return
        labels = ku_exam.describe_enabled(
            result["enabled_channels"],
            project_channel_id=await ku_exam.project_channel_id(
                interaction.client))
        listing = ", ".join(labels) or "none"
        if enabled:
            note = ("already on" if not result["changed"] else
                    "on — only **new** results from now will "
                    "post there, old results will not be sent")
            text = (f"✅ KU result alerts {note}: "
                    f"<#{self.channel_id}>\n"
                    f"Enabled channels: {listing}")
        else:
            note = "already off" if not result["changed"] \
                else "off"
            text = (f"🔕 KU result alerts {note}: "
                    f"<#{self.channel_id}> — no new results "
                    f"will post there.\n"
                    f"Enabled channels: {listing}")
        await _send(interaction, text,
                    view=KuChannelAlertsView(self.channel_id))

    @discord.ui.button(label="Turn On",
                       style=discord.ButtonStyle.success,
                       custom_id="ku:alerts-on")
    async def on(self, interaction: discord.Interaction,
                 button: discord.ui.Button):
        await self._set(interaction, True)

    @discord.ui.button(label="Turn Off",
                       style=discord.ButtonStyle.danger,
                       custom_id="ku:alerts-off")
    async def off(self, interaction: discord.Interaction,
                  button: discord.ui.Button):
        await self._set(interaction, False)

    @discord.ui.button(label="Choose Another Channel",
                       style=discord.ButtonStyle.secondary,
                       custom_id="ku:alerts-choose")
    async def choose(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        await start_choose_channel(interaction)


class KuChooseChannelView(discord.ui.View):
    """Native channel-picker dropdown (owner/admin)."""

    def __init__(self):
        super().__init__(timeout=600)
        select = discord.ui.ChannelSelect(
            placeholder="Choose a channel for KU result alerts…",
            channel_types=[
                discord.ChannelType.text,
                discord.ChannelType.news,
                discord.ChannelType.voice,
                discord.ChannelType.stage_voice,
            ],
            custom_id="ku:channel-select")
        select.callback = self._picked
        self.add_item(select)

    async def _picked(self, interaction: discord.Interaction):
        if not await _guard(interaction):
            return
        if not ku_exam.can_manage_alerts(interaction):
            await _send(interaction, _admin_only_text(),
                        view=KuNextStepsView())
            return
        channel = interaction.data["values"][0]
        # ChannelSelect values resolve to channel objects in
        # discord.py; fall back to the raw id if needed.
        channel_id = int(getattr(channel, "id", channel))
        await show_channel_alerts(interaction, channel_id)


async def show_channel_alerts(interaction, channel_id: int):
    """Status + On/Off buttons for one channel (admin only)."""
    if not ku_exam.can_manage_alerts(interaction):
        await _send(interaction, _admin_only_text(),
                    view=KuNextStepsView())
        return
    channel = interaction.client.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await interaction.client.fetch_channel(
                int(channel_id))
        except Exception:
            channel = None
    status = await ku_exam.alert_status(
        interaction.client, channel=channel)
    labels = ku_exam.describe_enabled(
        status["enabled_channels"],
        project_channel_id=await ku_exam.project_channel_id(
            interaction.client))
    listing = "\n".join(f"• {label}" for label in labels) \
        or "• (none — alerts are off everywhere)"
    state = "ON" if status["channel_enabled"] else "OFF"
    await _send(
        interaction,
        f"🎓 KU result alerts are **{state}** in "
        f"<#{int(channel_id)}>.\n"
        f"Tap **Turn On** to show new KU results there, or "
        f"**Turn Off** to stop them there. Turning on never "
        f"sends old results — only new ones from then on.\n"
        f"Enabled channels:\n{listing}",
        view=KuChannelAlertsView(int(channel_id)))


async def start_check(interaction):
    if not await _guard(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    notices = await ku_exam.fetch_ku_notices()
    if not notices:
        # No list right now: straight to the symbol modal
        # (searches all recent) instead of a dead dropdown.
        await _send(
            interaction,
            "🎓 Tap **Enter Symbol** and type your symbol / "
            "registration number — I will search all recent "
            "published results.",
            view=_EnterSymbolView())
        return
    await _send(
        interaction,
        "🎓 **Check your KU result**\n"
        "1. Choose a published result below (or All recent).\n"
        "2. Enter your symbol number.\n"
        "Your reply is private — only you see it.",
        view=KuNoticeSelectView(notices))


class _EnterSymbolView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=600)

    @discord.ui.button(label="Enter Symbol",
                       style=discord.ButtonStyle.primary,
                       custom_id="ku:enter-symbol")
    async def enter(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        if not await _guard(interaction):
            return
        await interaction.response.send_modal(KuCheckModal())


async def start_choose_channel(interaction):
    if not await _guard(interaction):
        return
    if not ku_exam.can_manage_alerts(interaction):
        await _send(interaction, _admin_only_text(),
                    view=KuNextStepsView())
        return
    await _send(
        interaction,
        "🎓 **Choose a channel** for KU result alerts.\n"
        "Pick any channel below, then tap Turn On or Turn "
        "Off for it. Only you see this.",
        view=KuChooseChannelView())


async def show_my_watch(interaction):
    if not await _guard(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    result = await ku_exam.set_symbol_watch(
        interaction.client, interaction.user.id,
        int(interaction.channel_id), None, action="status")
    if result["watches"]:
        lines = []
        for watch in result["watches"]:
            lines.append(
                f"• Watching `{watch['query']}`"
                + (f" ({watch['program']})"
                   if watch.get("program") else ""))
        text = ("🎓 **Your KU watch is ON**\n"
                + "\n".join(lines)
                + "\nI check every 30 seconds and will mention "
                  "you here once with pass/fail when a new "
                  "result contains your code.")
    else:
        text = ("🎓 **No KU watch on for you here.**\n"
                "Tap **Watch My Code**, enter your symbol "
                "number once, and I will search every new "
                "result myself and ping you pass/fail when "
                "yours publishes.")
    await _send(interaction, text, view=KuMyWatchView(
        has_watch=bool(result["watches"])))


# ── The persistent panel ──────────────────────────────────────────────────

class KuPanelView(discord.ui.View):
    """Persistent: timeout=None + static custom_ids matching
    ku_exam.PANEL_BUTTONS. Registered once in setup_hook."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Check Result",
                       style=discord.ButtonStyle.primary,
                       custom_id="ku:check", row=0)
    async def check(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        await start_check(interaction)

    @discord.ui.button(label="Watch My Code",
                       style=discord.ButtonStyle.success,
                       custom_id="ku:watch", row=0)
    async def watch(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        if not await _guard(interaction):
            return
        await interaction.response.send_modal(KuWatchModal())

    @discord.ui.button(label="My Watch",
                       style=discord.ButtonStyle.secondary,
                       custom_id="ku:mywatch", row=0)
    async def my_watch(self, interaction: discord.Interaction,
                       button: discord.ui.Button):
        await show_my_watch(interaction)

    @discord.ui.button(label="Turn Alerts On/Off",
                       style=discord.ButtonStyle.secondary,
                       custom_id="ku:alerts", row=1)
    async def alerts(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        if not await _guard(interaction):
            return
        # This channel first; Choose Channel picks another.
        await show_channel_alerts(
            interaction, int(interaction.channel_id))

    @discord.ui.button(label="Choose Channel",
                       style=discord.ButtonStyle.secondary,
                       custom_id="ku:choose", row=1)
    async def choose(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        await start_choose_channel(interaction)

    @discord.ui.button(label="Help",
                       style=discord.ButtonStyle.secondary,
                       custom_id="ku:help", row=1)
    async def help(self, interaction: discord.Interaction,
                   button: discord.ui.Button):
        if not await _guard(interaction):
            return
        await _send(interaction, ku_exam.help_text(),
                    view=KuNextStepsView())

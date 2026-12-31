"""Football Discord Bot using verified public football-data sources."""
import asyncio
import logging
import time

import discord
from discord import app_commands

import ai_client
import assistant
import db
import health
import history
import http_client as hc
import ku_exam
import ku_panel
import barcelona_reminder
import maintenance
import notify_manager
import scoreboard
import streamlink
from config import (
    DISCORD_BOT_TOKEN,
    ESPN_LEAGUE_MAP,
)
from embeds import (
    match_embed, MatchView,
)
from providers import (
    sportsdb_live_matches,
    sofa_live_matches, apf_live, espn_live, onex_live_matches,
    onex_all_live_matches,
    onex_search,
)
import watch

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
)
log = logging.getLogger("bot")


# Groq primary, Gemini fallback (ai_client.build_ai_model) —
# None when neither key is set; /ask and /watch already answer
# plainly without a model.
ai_model = ai_client.build_ai_model()


def _crosslink_apf(matches: list[dict], apf_matches: list[dict]) -> None:
    """Stamp apf_id onto SofaScore/ESPN matches by matching normalised team names."""
    apf_index = {
        f"{m['home_norm']}|{m['away_norm']}": m["apf_id"]
        for m in apf_matches
        if m.get("apf_id")
    }
    for m in matches:
        if m.get("apf_id") is None:
            key = f"{m.get('home_norm', '')}|{m.get('away_norm', '')}"
            apf_id = apf_index.get(key)
            if apf_id:
                m["apf_id"] = apf_id


async def _tree_interaction_check(interaction: discord.Interaction) -> bool:
    """Global command gate for maintenance mode. /maintenance and
    /shutdown always work (they are how the owner ends it);
    autocomplete has no message response, so it is refused
    silently. Every other command is answered with the short
    maintenance notice and does not run. NOTE: discord.py's tree
    silently drops the interaction when this returns False
    (no on_error call), so the notice MUST be sent here."""
    data = getattr(interaction, "data", None) or {}
    name = data.get("name") if isinstance(data, dict) else None
    if name in ("maintenance", "shutdown"):
        return True
    if interaction.type is not discord.InteractionType.application_command:
        return not await maintenance.is_on()
    if await maintenance.is_on():
        try:
            await interaction.response.send_message(
                maintenance.NOTICE, ephemeral=True)
        except Exception:
            pass
        return False
    return True


def _schedule_shutdown(client, delay: float = 2.0) -> None:
    """Stop the bot process cleanly, after letting the reply
    flush. A clean exit (code 0) is NOT restarted by the systemd
    unit (Restart=on-failure, RestartSec=10 — recorded from the
    17 Nov 2026 deploy), so the bot stays off until the service
    is started again. os._exit(0) is the backstop: even if a
    cleanup step stumbles, the process still exits 0."""
    import os

    async def _shutdown():
        await asyncio.sleep(delay)
        try:
            await client.close()
        finally:
            os._exit(0)

    asyncio.create_task(_shutdown())


class ShutdownConfirmView(discord.ui.View):
    """One-shot confirm for /shutdown. Not persistent: if the bot
    restarts, the buttons die and the owner just runs /shutdown
    again."""

    def __init__(self):
        super().__init__(timeout=60)

    @discord.ui.button(label="Yes, shut down", style=discord.ButtonStyle.danger,
                       custom_id="shutdown:confirm")
    async def confirm(self, interaction: discord.Interaction,
                      button: discord.ui.Button):
        if not maintenance.is_owner(interaction):
            await interaction.response.send_message(
                maintenance.OWNER_NOTICE, ephemeral=True)
            return
        await interaction.response.send_message(
            "🛑 Shutting down…", ephemeral=True)
        _schedule_shutdown(interaction.client)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary,
                       custom_id="shutdown:cancel")
    async def cancel(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        await interaction.response.send_message(
            "Shutdown cancelled.", ephemeral=True)


class FootballBot(discord.Client):
    def __init__(self):
        # members=True is the privileged Server Members intent:
        # on_member_join (KU invite detection) never fires
        # without it. It must ALSO be enabled in the Discord
        # Developer Portal (Bot → Privileged Gateway Intents →
        # Server Members Intent), or login fails with
        # PrivilegedIntentsRequired. Message content is not
        # needed and stays off.
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self._synced_guild_ids = set()
        self._ku_interaction_ids = set()
        # Health monitor uptime (Feature 7).
        self.start_time = time.time()

    async def _sync_commands_once(self):
        """Register slash commands in ONE scope only: guild.

        Previously setup_hook synced globally AND copy_global_to +
        guild sync (repeated in on_ready), so every command existed
        twice in autocomplete (global + guild) and could be invoked
        as two registrations. Now: copy to each not-yet-synced
        guild, sync that guild once, then delete the global
        registrations and restore the local definitions (without
        syncing them) so a future guild can still be copied.
        Repeat on_ready for known guilds syncs nothing."""
        pending = [g for g in self.guilds
                   if g.id not in self._synced_guild_ids]
        if not pending:
            return
        for guild in pending:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            self._synced_guild_ids.add(guild.id)
            log.info("[bot] Synced current commands to %s", guild.name)
        definitions = self.tree.get_commands()
        self.tree.clear_commands(guild=None)
        await self.tree.sync()  # deletes duplicate global registrations
        for command in definitions:
            self.tree.add_command(command, override=True)

    async def setup_hook(self):
        await db.init()
        await watch.load_watches()
        # Maintenance gate for every slash command (see
        # _tree_interaction_check).
        self.tree.interaction_check = _tree_interaction_check
        # Persistent alert buttons: one static view covers every
        # 📊 Detail / 🔄 Live button — the game id is resolved from
        # the message each button sits on, so old buttons keep
        # working after a restart.
        self.add_view(watch.WatchAlertView())
        # Persistent KU button panel (Check Result / Watch My
        # Code / My Watch / Turn Alerts On/Off / Choose
        # Channel / Help): static custom_ids, so the pinned
        # KU message and test-channel panel buttons keep
        # working after every restart.
        self.add_view(ku_panel.KuPanelView())
        # ❌ Remove buttons on watching-list messages are dynamic
        # items (template "panel:remove:<game_id>"): discord.py
        # only dispatches a tap after a restart when the
        # custom_id matches a registered template, so the
        # template itself must be registered here.
        self.add_dynamic_items(watch.RemoveWatchButton)
        # ▶ Watch buttons on /ask replies are dynamic items too
        # (template "panel:watch:<game_id>"), for the same
        # reason — they must keep working after a restart, with
        # no in-memory view state.
        self.add_dynamic_items(watch.WatchGameButton)
        # Guild-scope only (see _sync_commands_once): syncing global
        # too made every command appear twice in autocomplete.
        await self._sync_commands_once()
        barcelona_reminder.ensure_running(self)
        scoreboard.ensure_running(self)
        ku_exam.ensure_running(self)
        log.info("[bot] Setup complete.")

    async def on_ready(self):
        barcelona_reminder.ensure_running(self)
        ku_exam.ensure_running(self)
        log.info("[bot] Ready as %s", self.user)
        await self._sync_commands_once()
        # Baseline KU invite use counts + re-hide any channel
        # created while the bot was down. Never creates the KU
        # role/channel by itself — that is /ku-setup (owner).
        try:
            await ku_exam.on_ready_ku(self)
        except Exception as exc:
            log.warning("[ku] startup KU check failed (%s)",
                        type(exc).__name__)
        await self.change_presence(activity=discord.Game("⚽ Football Live"))

    async def on_resumed(self):
        barcelona_reminder.ensure_running(self)
        ku_exam.ensure_running(self)

    async def on_member_join(self, member):
        # Joined through the tracked KU invite → KU Result role
        # (only the private KU channel visible) + one welcome.
        # Every other join is left completely alone.
        try:
            await ku_exam.handle_member_join(self, member)
        except Exception as exc:
            log.warning("[ku] member-join handling failed (%s)",
                        type(exc).__name__)

    async def on_guild_channel_create(self, channel):
        try:
            await ku_exam.on_channel_create(self, channel)
        except Exception as exc:
            log.warning("[ku] new-channel restriction failed (%s)",
                        type(exc).__name__)

    async def on_invite_create(self, invite):
        ku_exam.on_invite_create(self, invite)

    async def on_invite_delete(self, invite):
        ku_exam.on_invite_delete(self, invite)

    async def close(self):
        reminder_task = getattr(self, "barcelona_task", None)
        if reminder_task is not None:
            reminder_task.cancel()
            await asyncio.gather(reminder_task, return_exceptions=True)
        sb_task = getattr(self, "scoreboard_task", None)
        if sb_task is not None:
            sb_task.cancel()
            await asyncio.gather(sb_task, return_exceptions=True)
        ku_task = getattr(self, "ku_exam_task", None)
        if ku_task is not None:
            ku_task.cancel()
            await asyncio.gather(ku_task, return_exceptions=True)
        await hc.close()
        await db.close()
        await super().close()


bot = FootballBot()


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    """Keep command failures private and useful without leaking internals."""
    original = getattr(error, "original", error)
    log.exception("[command] %s failed", interaction.command, exc_info=original)
    message = "Football data is temporarily unavailable. Please try again shortly."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except (discord.NotFound, discord.HTTPException):
        # Discord may have already expired or acknowledged the interaction.
        log.warning("[command] could not send error response for %s", interaction.command)


# ══════════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════════

async def _send_paginated(interaction: discord.Interaction, embeds: list[discord.Embed]):
    """Send multiple embeds via followup — safe in DMs and guild channels."""
    if not embeds:
        await interaction.followup.send("No data found.")
        return
    for emb in embeds:
        await interaction.followup.send(embed=emb)


async def _defer(interaction: discord.Interaction,
                 ephemeral: bool = False) -> bool:
    """Acknowledge promptly; never make a second error from an expired command.
    Ephemeral replies must defer ephemerally, or the followup cannot be
    ephemeral either — pass ephemeral=True for those commands."""
    try:
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        return True
    except (discord.InteractionResponded, discord.NotFound, discord.HTTPException):
        log.warning("[command] acknowledgement unavailable for %s", interaction.command)
        return False




# ══════════════════════════════════════════════════════════════════════════
# COMMANDS
# ══════════════════════════════════════════════════════════════════════════

@bot.tree.command(name="help", description="Show all commands")
async def cmd_help(interaction: discord.Interaction):
    # Defer first: /help used to answer directly, and on 18 Nov
    # 2026 ~22:44 NPT a slow Discord left it past the 3s window
    # ("application did not respond"). The embed is built locally
    # and is identical either way.
    if not await _defer(interaction, ephemeral=True):
        return
    embed = discord.Embed(
        title="⚽ Football Bot",
        description=(
            "Follow a game and its live panel ticks every second; "
            "goals and big moments send you a notification."
        ),
        color=0x00C851,
    )
    embed.add_field(name="📡 Live", value=(
        "`/live` — all live matches right now\n"
        "`/game` — detail for one game; the reply ticks live every second while the game is on\n"
        "`/scoreboard` — live scoreboard (test channel only)\n"
        "`/stopscoreboard` — stop the scoreboard in this channel"
    ), inline=False)
    embed.add_field(name="👀 Follow a game", value=(
        "`/watch` — follow a game; its panel ticks live, alerts on goals, wickets and cards\n"
        "`/unwatch` — remove a game (its live panel and alerts stop)\n"
        "`/watching` — games this channel follows\n"
        "`/notifications` — manage alerts for watched games\n"
        "`/history` — past matches and alerts that were sent"
    ), inline=False)
    embed.add_field(name="🎓 KU exam results", value=(
        "Tap the **buttons** on the pinned panel in the KU "
        "channel (Check Result / Watch My Code / My Watch / "
        "Turn Alerts On/Off / Choose Channel / Help) — no "
        "commands needed, replies are private\n"
        "`/ku-check` — pick a published result (optional), then "
        "enter your symbol/registration number; reply is private "
        "(KU + test channels)\n"
        "`/ku-panel` — show/refresh the KU button panel "
        "(KU + test channels)\n"
        "`/ku-watch <code>` — bot searches every new result and "
        "pings you pass/fail (or `/ask my result code is 12730, "
        "notify me pass or fail when it publishes`)\n"
        "`/ku-result` — check KU exam results now (test channel only)\n"
        "`/ku-alerts on|off|status` — turn automatic KU result posts "
        "on/off for a channel (server owner/admin)\n"
        "`/ku-setup` — create the private KU channel + invite "
        "(server owner/admin)\n"
        "`/ku-invite` — show the KU channel invite link "
        "(server owner/admin)"
    ), inline=False)
    embed.add_field(name="💬 Ask", value=(
        "`/ask` — plain words: follow a game, list live games, "
        "Barcelona's next match, KU result code watch\n"
        "`/nextbarca` — Barcelona's next match and reminder time"
    ), inline=False)
    embed.add_field(name="🛠 Bot", value=(
        "`/health` — is the bot OK: connection, live data, watches\n"
        "`/maintenance` — silence or resume the bot (server owner)\n"
        "`/shutdown` — stop the bot (server owner)\n"
        "`/help` — this list"
    ), inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="health", description="Check bot, providers, and Barcelona reminders")
async def cmd_health(interaction: discord.Interaction):
    # Defer first, like /help: the embed is local and fast, but
    # the followup health snapshot does real work, and a slow
    # Discord must not leave the command unanswered.
    if not await _defer(interaction, ephemeral=True):
        return
    from http_client import stats_summary
    reminder = barcelona_reminder.health_snapshot(bot)
    embed = discord.Embed(title="🩺 Football Bot Health", color=0x00C851)
    embed.add_field(name="Discord", value=f"Connected • {round(bot.latency * 1000)} ms", inline=True)
    embed.add_field(name="Reminder worker", value=reminder["worker"], inline=True)
    embed.add_field(name="Reminder channel", value="configured" if reminder["channel_configured"] else "missing", inline=True)
    embed.add_field(name="Last reminder poll", value=reminder["last_poll"], inline=False)
    if reminder["last_result"]:
        result = reminder["last_result"]
        embed.add_field(name="Last reminder result", value=(
            f"fixtures: {result.get('fixtures', 0)} • due: {result.get('due', 0)} • "
            f"sent: {result.get('sent', 0)} • errors: {result.get('errors', 0)}"
        ), inline=False)
    embed.add_field(name="Provider status", value=f"```\n{stats_summary()}\n```", inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)
    # Feature 7: the full health snapshot (workers, data
    # freshness, recent recovery attempts) as a followup.
    try:
        summary = await health.snapshot(bot)
        stale = await health.stale_check()
        if stale:
            summary += f"\n\n⚠️ {stale}"
        await interaction.followup.send(summary, ephemeral=True)
    except Exception:
        log.warning("[health] snapshot followup failed", exc_info=True)


@bot.tree.command(name="nextbarca", description="Show Barcelona's next match and reminder time")
async def cmd_nextbarca(interaction: discord.Interaction):
    if not await _defer(interaction):
        return
    nxt = await barcelona_reminder.next_barca_fixture()
    if nxt is None:
        await interaction.followup.send("No upcoming Barcelona fixture is available from the provider yet.")
        return
    kickoff, match = nxt["kickoff"], nxt["match"]
    local = kickoff.astimezone(barcelona_reminder.NEPAL)
    due = barcelona_reminder._send_at(kickoff)
    embed = discord.Embed(title="🔵🔴 Next Barcelona Match", color=0xA50044)
    embed.description = f"**{match.get('home', 'TBD')} vs {match.get('away', 'TBD')}**"
    embed.add_field(name="Kickoff", value=f"<t:{int(kickoff.timestamp())}:F>\n{local.strftime('%I:%M %p')} Nepal time", inline=False)
    embed.add_field(name="Reminder", value=f"<t:{int(due.timestamp())}:F>\n{due.strftime('%I:%M %p')} Nepal time", inline=False)
    await interaction.followup.send(embed=embed)


# ── /maintenance + /shutdown ───────────────────────────────────────────────────
@bot.tree.command(name="maintenance", description="Silence or resume the bot (server owner only)")
@app_commands.describe(mode="off = silence the bot, on = resume the bot")
@app_commands.choices(mode=[
    app_commands.Choice(name="off — silence the bot", value="off"),
    app_commands.Choice(name="on — resume the bot", value="on"),
])
async def cmd_maintenance(interaction: discord.Interaction, mode: str):
    if not maintenance.is_owner(interaction):
        await interaction.response.send_message(
            maintenance.OWNER_NOTICE, ephemeral=True)
        return
    on = (mode == "off")
    await maintenance.set_on(on)
    if on:
        await interaction.response.send_message(
            "🔧 Maintenance mode ON — the bot is silent now: no "
            "scoreboard, no watch alerts, no reminders. Use "
            "/maintenance on to resume.", ephemeral=True)
    else:
        await interaction.response.send_message(
            "✅ Maintenance mode OFF — the bot is back to normal.",
            ephemeral=True)


@bot.tree.command(name="shutdown", description="Stop the bot (server owner only)")
async def cmd_shutdown(interaction: discord.Interaction):
    if not maintenance.is_owner(interaction):
        await interaction.response.send_message(
            maintenance.OWNER_NOTICE, ephemeral=True)
        return
    await interaction.response.send_message(
        "🛑 Shut the bot down? It stays off until the service is "
        "started again.", view=ShutdownConfirmView(), ephemeral=True)


# ── /live ────────────────────────────────────────────────────────────────────────
LIVE_RENDER_CAP = 15  # most embeds one /live reply sends


def _live_has_score(m: dict) -> bool:
    """A game worth showing first: it has a score (0–0 counts) or a minute."""
    return (m.get("home_score") is not None
            or m.get("away_score") is not None
            or isinstance(m.get("minute"), int))


# Statuses that prove a match is in progress / not started yet.
# Providers use different vocabularies, so the gate is deliberately
# default-deny: a match with no live signal at all is dropped rather
# than shown as "live" (18 Nov 2026: scheduled fixtures filled /live).
_LIVE_STATUSES = {"1h", "2h", "ht", "et", "live", "in progress",
                  "half time", "half-time", "1st half", "2nd half",
                  "extra time", "break time", "bt"}
_NOT_LIVE_STATUSES = {"", "scheduled", "ns", "not started", "tbd",
                      "postponed", "pst", "canc", "cancelled",
                      "abandoned", "abd", "ft", "aet",
                      "match finished", "finished"}


def _match_is_live(m: dict) -> bool:
    """Live-only gate for /live: True only for a genuinely
    in-progress match. A minute or a live status proves it; the
    1xBet and SofaScore live feeds are live-only by construction,
    so their matches pass even before a minute/score exists; a
    score with no not-started/finished flag also proves it. Anything
    else (scheduled, finished, or an unrecognised status with no
    minute and no score) is dropped."""
    if m.get("finished"):
        return False
    status = str(m.get("status") or "").strip().lower()
    if status in _NOT_LIVE_STATUSES:
        return False
    if isinstance(m.get("minute"), int):
        return True
    if status in _LIVE_STATUSES:
        return True
    if m.get("provider") in ("onexbet", "sofascore"):
        return True
    if m.get("home_score") is not None or m.get("away_score") is not None:
        return True
    return False


def _is_football_match(m: dict) -> bool:
    """Football-first sort for /live: the football-only providers
    (SportsDB / SofaScore / API-Football / ESPN) are football by
    construction; a 1xBet match is football only when it says so
    (unknown sport sorts after football, never guessed)."""
    if m.get("provider") != "onexbet":
        return True
    return str(m.get("sport") or "").strip().lower() == "football"


def merge_live_matches(sportsdb: list[dict], sofa: list[dict],
                       apf: list[dict], onex: list[dict],
                       espn: list[dict]) -> list[dict]:
    """Merge + dedup the /live providers (SportsDB/SofaScore/
    API-Football first, then ESPN, then 1xBet), preferring games
    with a score/minute — a scoreless game never pushes a live
    score off the cap. LIVE ONLY: every list is passed through
    _match_is_live first, so a scheduled or finished fixture from
    any provider can never appear in /live. FOOTBALL FIRST:
    football matches sort before other sports (18 Nov 2026: /live
    showed 15 games, all cricket, zero football — 1xBet's feed
    is cricket-heavy and filled the cap). Pure: no network, no
    Discord. The caller slices [:LIVE_RENDER_CAP]."""
    sportsdb = [m for m in sportsdb if _match_is_live(m)]
    sofa = [m for m in sofa if _match_is_live(m)]
    apf = [m for m in apf if _match_is_live(m)]
    onex = [m for m in onex if _match_is_live(m)]
    espn = [m for m in espn if _match_is_live(m)]
    seen_pairs = ({(m["home"], m["away"]) for m in sportsdb}
                  | {(m["home"], m["away"]) for m in sofa}
                  | {(m["home"], m["away"]) for m in apf})
    combined = list(sportsdb) + list(sofa) + list(apf)
    for m in espn:
        pair = (m["home"], m["away"])
        if pair not in seen_pairs:
            combined.append(m)
            seen_pairs.add(pair)
    for m in onex:
        pair = (m["home"], m["away"])
        if pair not in seen_pairs:
            combined.append(m)
            seen_pairs.add(pair)
    # Stable sort: football first, then scored games first;
    # merge order kept inside each group.
    combined.sort(key=lambda m: (0 if _is_football_match(m) else 1,
                                 0 if _live_has_score(m) else 1))
    return combined


@bot.tree.command(name="live", description="All live matches right now")
async def cmd_live(interaction: discord.Interaction):
    await interaction.response.defer()
    espn_tasks = [espn_live(slug, lid) for lid, slug in ESPN_LEAGUE_MAP.items()]
    results = await asyncio.gather(
        sportsdb_live_matches(), sofa_live_matches(), apf_live(), onex_all_live_matches(), *espn_tasks,
        return_exceptions=True,
    )
    sportsdb, sofa, apf, onex, *espn_results = results
    sportsdb = sportsdb if isinstance(sportsdb, list) else []
    sofa = sofa if isinstance(sofa, list) else []
    apf  = apf  if isinstance(apf,  list) else []
    onex = onex if isinstance(onex, list) else []
    espn: list = []
    for r in espn_results:
        if isinstance(r, tuple):
            espn.extend(r[0])

    if not onex:
        # Full live list empty — fall back to the featured games
        # rather than showing nothing.
        try:
            featured = await onex_live_matches()
        except Exception:
            featured = []
        onex = featured if isinstance(featured, list) else []

    combined = merge_live_matches(sportsdb, sofa, apf, onex, espn)

    # Cross-link APF fixture IDs onto SofaScore/ESPN matches so Stats/Events buttons work
    _crosslink_apf(combined, apf)

    if not combined:
        await interaction.followup.send("No live matches right now.")
        return
    shown = combined[:LIVE_RENDER_CAP]
    for m in shown:
        await interaction.followup.send(embed=match_embed(m), view=MatchView(m))
    if len(combined) > len(shown):
        await interaction.followup.send(f"…and {len(combined)-len(shown)} more live matches.")


# ── /scoreboard ───────────────────────────────────────────────────────────────
@bot.tree.command(name="ku-result",
                  description="Check KU exam results now (test channel only)")
async def ku_result_cmd(interaction: discord.Interaction):
    # One interaction = one post, even if Discord/gateway redelivers.
    if interaction.id in bot._ku_interaction_ids:
        log.warning("[ku] duplicate interaction %s ignored", interaction.id)
        return
    bot._ku_interaction_ids.add(interaction.id)
    if len(bot._ku_interaction_ids) > 500:
        bot._ku_interaction_ids = {interaction.id}
    if not scoreboard.is_scoreboard_channel(interaction.channel_id):
        await interaction.response.send_message(
            "KU exam results only post in the test channel.",
            ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        result = await ku_exam.poll_once(bot, manual=True)
    except Exception as exc:
        log.warning("[ku] manual check failed (%s)", type(exc).__name__)
        await interaction.followup.send(
            "Could not reach exam.ku.edu.np right now — automatic "
            "checking is still on.", ephemeral=True)
        return
    note = ("Already posting that result above." if result.get("coalesced")
            else "Latest result posted above." if result.get("latest")
            else f"Posted {result.get('posted', 0)} new result(s) above."
            if result.get("posted") else "No result found yet.")
    await interaction.followup.send(note, ephemeral=True)


@bot.tree.command(name="ku-alerts",
                  description="KU exam result alerts per channel: on/off/status (owner/admin)")
@app_commands.describe(
    action="on = new KU results post in the channel, off = stop, status = list enabled channels",
    channel="Channel to change (default: this channel)")
@app_commands.choices(action=[
    app_commands.Choice(name="on — post new KU results here", value="on"),
    app_commands.Choice(name="off — stop KU result posts here", value="off"),
    app_commands.Choice(name="status — list enabled channels", value="status"),
])
async def ku_alerts_cmd(
        interaction: discord.Interaction, action: str,
        channel: discord.TextChannel | discord.VoiceChannel
        | discord.StageChannel | discord.Thread | None = None):
    # Guild owner / administrator only; denial is ephemeral so
    # nobody else sees the attempt.
    if not ku_exam.can_manage_alerts(interaction):
        await interaction.response.send_message(
            "Only the server owner or an administrator can change "
            "KU result alerts.", ephemeral=True)
        return
    target = channel or interaction.channel
    if target is None or not callable(getattr(target, "send", None)):
        await interaction.response.send_message(
            "Pick a channel the bot can post in.", ephemeral=True)
        return
    # Enabling fetches the current KU results to baseline them,
    # which can outlast Discord's 3-second reply window.
    await interaction.response.defer(ephemeral=True)
    try:
        if action == "status":
            status = await ku_exam.alert_status(bot, channel=target)
            labels = ku_exam.describe_enabled(
                status["enabled_channels"],
                project_channel_id=await ku_exam.project_channel_id(bot))
            state = "ON" if status["channel_enabled"] else "OFF"
            listing = "\n".join(f"• {label}" for label in labels) \
                or "• (none — alerts are off everywhere)"
            private = ku_exam.ku_private_status()
            setup_line = (
                f"\nPrivate KU channel: <#{private['channel_id']}> "
                f"(alerts {'ON' if private['alerts_on'] else 'OFF'}; "
                "invite via /ku-invite)"
                if private["configured"] else
                "\nPrivate KU channel: not set up yet "
                "(run /ku-setup)")
            await interaction.followup.send(
                f"🎓 KU result alerts are **{state}** in "
                f"<#{target.id}>.\nEnabled channels:\n{listing}"
                f"{setup_line}",
                ephemeral=True)
            return
        result = await ku_exam.set_alerts_enabled(
            bot, target, enabled=(action == "on"))
    except Exception as exc:
        log.warning("[ku] /ku-alerts %s failed (%s)",
                    action, type(exc).__name__)
        await interaction.followup.send(
            "Could not change KU result alerts right now (KU site "
            "unreachable?) — nothing was changed. Try again shortly.",
            ephemeral=True)
        return
    labels = ku_exam.describe_enabled(
        result["enabled_channels"],
        project_channel_id=await ku_exam.project_channel_id(bot))
    listing = ", ".join(labels) or "none"
    if action == "on":
        note = ("already on" if not result["changed"] else
                "on — only new results from now will post there, "
                "old results will not be sent")
        await interaction.followup.send(
            f"✅ KU result alerts {note}: <#{target.id}>\n"
            f"Enabled channels: {listing}", ephemeral=True)
    else:
        note = "already off" if not result["changed"] else "off"
        await interaction.followup.send(
            f"🔕 KU result alerts {note}: <#{target.id}> — no new "
            f"results will post there.\nEnabled channels: {listing}",
            ephemeral=True)


@bot.tree.command(
    name="ku-setup",
    description="Create/repair the private KU channel, role and invite (owner/admin)")
@app_commands.default_permissions(administrator=True)
async def ku_setup_cmd(interaction: discord.Interaction):
    # Owner/admin only; the invite link is ephemeral (only the
    # person who ran setup sees it) so it can be put on the site
    # deliberately, not leaked by a test-channel post.
    if not ku_exam.can_manage_alerts(interaction):
        await interaction.response.send_message(
            "Only the server owner or an administrator can run "
            "KU setup.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        result = await ku_exam.setup_ku_private(bot, interaction.guild)
    except ku_exam.KuSetupError as exc:
        await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
        return
    except Exception as exc:
        log.warning("[ku] /ku-setup failed (%s)", type(exc).__name__)
        await interaction.followup.send(
            "⚠️ KU setup failed unexpectedly — check the bot log "
            "and its permissions, then run /ku-setup again "
            "(re-running is safe).", ephemeral=True)
        return
    lines = [
        "✅ **Private KU channel ready**",
        f"• Channel: <#{result['channel_id']}> "
        f"(#{result['channel_name']}"
        + (", newly created" if result["channel_created"]
           else ", reused") + ") — private, KU Result role only",
        "• Role: **KU Result**"
        + (" (newly created)" if result["role_created"] else " (reused)")
        + " — hidden from every other channel",
        "• Alerts: **ON** in the KU channel (only new results "
        "from now, PDF attached, KU role mentioned)",
        "• Instructions: pinned in the KU channel",
        f"• Invite link (put this on the site): {result['invite_url']}",
        "People joining through that link join the server, then "
        "automatically get the KU Result role, so they see only "
        "the KU channel. Existing members are unaffected.",
    ]
    for warning in result["warnings"]:
        lines.append(f"⚠️ {warning}")
    await interaction.followup.send("\n".join(lines)[:2000],
                                    ephemeral=True)


@bot.tree.command(
    name="ku-invite",
    description="Show the private KU channel invite link (owner/admin)")
@app_commands.default_permissions(administrator=True)
async def ku_invite_cmd(interaction: discord.Interaction):
    if not ku_exam.can_manage_alerts(interaction):
        await interaction.response.send_message(
            "Only the server owner or an administrator can see "
            "the KU invite link.", ephemeral=True)
        return
    status = ku_exam.ku_private_status()
    if not status["configured"]:
        await interaction.response.send_message(
            "KU private channel is not set up yet — run "
            "`/ku-setup` first (in the test channel).",
            ephemeral=True)
        return
    await interaction.response.send_message(
        f"🎓 KU channel: <#{status['channel_id']}> "
        f"(#{status.get('channel_name', 'ku')})\n"
        f"Alerts there: **{'ON' if status['alerts_on'] else 'OFF'}**\n"
        f"Invite link: {status.get('invite_url') or '(missing — re-run /ku-setup)'}",
        ephemeral=True)


@bot.tree.command(
    name="ku-panel",
    description="Show the KU button panel — check/watch/alerts without commands (KU + test)")
async def ku_panel_cmd(interaction: discord.Interaction):
    # Buttons first: anyone in the KU/test channel can pull up
    # the panel privately; the persistent panels themselves
    # live on the pinned KU message + test channel message
    # (ensured on startup, never posted in #general).
    if not ku_exam.ku_check_allowed(interaction.channel_id):
        status = ku_exam.ku_private_status()
        where = (f"<#{status['channel_id']}>" if status["configured"]
                 else "the private KU channel")
        await interaction.response.send_message(
            f"Use the KU buttons in {where} — your reply stays "
            "private there.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        await ku_exam.ensure_panels(bot)
    except Exception as exc:
        log.warning("[ku] /ku-panel ensure failed (%s)",
                    type(exc).__name__)
    await interaction.followup.send(
        ku_exam.panel_text(), ephemeral=True,
        view=ku_panel.KuPanelView(),
        allowed_mentions=discord.AllowedMentions.none())


async def ku_result_autocomplete(
        interaction: discord.Interaction, current: str):
    """Recent published KU results to pick from (KU + test only).

    Notice titles/dates are public; no symbol is involved here."""
    if not ku_exam.ku_check_allowed(interaction.channel_id):
        return []
    notices = await ku_exam.fetch_ku_notices()
    return [app_commands.Choice(name=name, value=value)
            for name, value in ku_exam.ku_notice_choices(
                notices, current)]


@bot.tree.command(
    name="ku-check",
    description="Check your KU result: pick a published result (optional), then enter your symbol number")
@app_commands.describe(
    result="Optional: choose which published result to search (start typing to see recent results)",
    query="Symbol number (e.g. 12649), registration number (e.g. 041103-25), or name")
@app_commands.autocomplete(result=ku_result_autocomplete)
async def ku_check_cmd(interaction: discord.Interaction,
                       result: str | None = None, query: str = ""):
    # KU + test channels only, ephemeral reply: a student's
    # symbol/registration number is never posted publicly, and
    # the query is never logged or stored.
    if not ku_exam.ku_check_allowed(interaction.channel_id):
        status = ku_exam.ku_private_status()
        where = (f"<#{status['channel_id']}>" if status["configured"]
                 else "the KU channel (not set up yet)")
        await interaction.response.send_message(
            f"Use `/ku-check` in {where} — your reply stays "
            "private there.", ephemeral=True)
        return
    try:
        query = ku_exam.validate_ku_query(query)
        post_id = ku_exam.validate_ku_post_id(result)
    except ValueError as exc:
        await interaction.response.send_message(str(exc),
                                                ephemeral=True)
        return
    notice = None
    if post_id is not None:
        # Resolve the chosen notice before searching, so the
        # reply can be scoped to it even if the API ignores
        # post=. An unresolvable choice is never guessed at.
        notice = ku_exam.find_ku_notice(
            await ku_exam.fetch_ku_notices(), post_id)
        if notice is None:
            await interaction.response.send_message(
                "That result is not in the recent list any more "
                "— run `/ku-check` again and pick a result from "
                "the choices shown, or leave `result` empty to "
                "search all recent results.", ephemeral=True)
            return
    if ku_exam.ku_check_rate_limited(bot, interaction.user.id):
        await interaction.response.send_message(
            "Too many checks — wait a minute and try again.",
            ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        data = await ku_exam.fetch_ku_check(query,
                                            post_id=post_id)
    except Exception as exc:  # never log the query itself
        log.warning("[ku] /ku-check lookup failed (%s)",
                    type(exc).__name__)
        await interaction.followup.send(
            "⚠️ KU result lookup is unavailable right now "
            "(it may not be deployed yet). Try the KU section "
            "on aayushlife.live, or the official notices at "
            "https://exam.ku.edu.np/", ephemeral=True)
        return
    await interaction.followup.send(
        ku_exam.format_ku_check(data, notice=notice),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(
    name="ku-watch",
    description="Watch your KU symbol code — bot pings pass/fail when result publishes")
@app_commands.describe(
    code="Symbol/registration code (e.g. 12730), or: off / status",
    program="Optional program, e.g. Computer Engineering")
async def ku_watch_cmd(interaction: discord.Interaction, code: str,
                       program: str = ""):
    # KU + test only, ephemeral confirm: code stored in bot
    # state to search future results, never logged.
    if not ku_exam.ku_check_allowed(interaction.channel_id):
        status = ku_exam.ku_private_status()
        where = (f"<#{status['channel_id']}>" if status["configured"]
                 else "the private KU channel")
        await interaction.response.send_message(
            f"Use `/ku-watch` in {where} — or say there: "
            f"`/ask my result code is 12730, notify me pass or "
            f"fail when it publishes` (your own code).",
            ephemeral=True)
        return
    raw = (code or "").strip().lower()
    action = raw if raw in ("off", "status") else "on"
    await interaction.response.defer(ephemeral=True)
    try:
        result = await ku_exam.set_symbol_watch(
            bot, interaction.user.id, interaction.channel_id,
            None if action != "on" else code, action=action,
            program=program)
    except ValueError as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
        return
    except Exception as exc:
        log.warning("[ku] /ku-watch failed (%s)", type(exc).__name__)
        await interaction.followup.send(
            "⚠️ Could not set the watch right now — try again "
            "shortly.", ephemeral=True)
        return
    if result["action"] == "off":
        text = ("🎓 KU result watch **off**." if result["removed"]
                else "🎓 No KU result watch was on for you here.")
    elif result["action"] == "status":
        text = ("🎓 Watching " + ", ".join(
            f"`{w['query']}`" for w in result["watches"])
            + " — checked every 30 seconds, pass/fail ping once "
              "when a new result contains your code."
            if result["watches"] else
            "🎓 No KU result watch on for you in this channel.")
    else:
        text = (f"🎓 **Watching `{result['query']}`** — I check "
                f"every 30 seconds, search each new result "
                f"myself, and mention you here once with "
                f"**pass/fail** when it publishes. "
                f"Stop: `/ku-watch off`.")
        if result.get("found"):
            text += ("\n\nAlready found in the latest result:\n"
                     + ku_exam.format_ku_check(result["found"]))
        else:
            text += ("\nNot in the latest published results yet "
                     "— that does not mean failed.")
    await interaction.followup.send(
        text[:1900], ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="scoreboard", description="Live scoreboard in the test channel (NPL + top games)")
async def cmd_scoreboard(interaction: discord.Interaction):
    # Test channel only (incident 18 Nov 2026): never start a
    # scoreboard in #general or any other channel.
    if not scoreboard.is_scoreboard_channel(interaction.channel_id):
        await interaction.response.send_message(
            "The live scoreboard only runs in the test channel — "
            "I can't start it here.",
            ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    already = scoreboard.is_running(interaction.channel_id)
    try:
        posted = await scoreboard.start_for_channel(bot, interaction.channel_id)
    except Exception:
        log.exception("[scoreboard] start failed")
        await interaction.followup.send(
            "Could not start the scoreboard here. Please try again shortly.",
            ephemeral=True)
        return
    if posted:
        if already:
            await interaction.followup.send(
                "📊 The live scoreboard is already running in this "
                "channel — it updates when a score changes.",
                ephemeral=True)
        else:
            await interaction.followup.send(
                "📊 Live scoreboard started in this channel — it updates when "
                "a score changes.", ephemeral=True)
    else:
        # No blame assigned: a failed first post is usually the
        # live feed not answering, not a permissions problem.
        await interaction.followup.send(
            "Could not start the scoreboard here — the live feed "
            "didn't answer. Please try again shortly.", ephemeral=True)


# ── /stopscoreboard ─────────────────────────────────────────────────────────
@bot.tree.command(name="stopscoreboard", description="Stop the live scoreboard in this channel")
async def cmd_stopscoreboard(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    stopped = await scoreboard.stop_for_channel(bot, interaction.channel_id)
    if stopped:
        await interaction.followup.send(
            "📊 Live scoreboard stopped in this channel — it won't update "
            "here any more.",
            ephemeral=True)
    else:
        await interaction.followup.send(
            "No live scoreboard is running in this channel.",
            ephemeral=True)


# ── /game ─────────────────────────────────────────────────────────────────────
async def _send_game_detail(interaction: discord.Interaction,
                            detail: dict, level: str,
                            target: discord.TextChannel | None = None) -> None:
    """Send a /game detail reply and, when the game is live, make
    the reply itself the live panel: the shared 1s tick edits it
    in place (score + MM:SS clock) until full-time, with no new
    messages. When the game already has a panel in this channel
    the reply stays a static detail card. `target` posts the
    detail in another channel instead (user, 29 Nov 2026 — run
    /game from any channel for another channel); the confirmation
    stays here, ephemeral. The panel carries the Aayush TV stream
    link under the Game ID line when one is known."""
    link = await streamlink.stream_link_for(detail.get("home", ""),
                                            detail.get("away", ""))
    body = watch.render_detail(detail, level,
                               updated=watch.now_npt_str(), link=link)
    # The 👀 Watching label counts this game too when it is
    # live: the reply is about to become its live panel (see
    # register_game_panel below), so the count at send time is
    # the live games already watched here, plus this one.
    _live_now = str(detail.get("status") or "") in (
        "1H", "2H", "ET", "PEN", "HT", "Live",
        "1st innings", "2nd innings")
    status = str(detail.get("status") or "")
    game_id = str(detail.get("onex_id") or detail.get("id") or "")
    if target is not None and target.id != interaction.channel_id:
        client = getattr(interaction, "client", None)
        dest = client.get_channel(target.id) if client else None
        if dest is None:
            await interaction.followup.send(
                f"Could not post in <#{target.id}> — I cannot see that channel.",
                ephemeral=True)
            return
        msg = await dest.send(
            body,
            view=watch.WatchAlertView(
                live_count=watch.live_watch_count(target.id)
                + (1 if _live_now else 0)),
            allowed_mentions=discord.AllowedMentions.none())
        if status in ("1H", "2H", "ET", "PEN", "HT", "Live",
                      "1st innings", "2nd innings") and game_id and msg is not None:
            await watch.register_game_panel(
                target.id, game_id, msg.id, body, detail, level,
                link=link)
        await interaction.followup.send(
            f"Detail for **{detail.get('home', '?')} vs "
            f"{detail.get('away', '?')}** posted in <#{target.id}>.",
            ephemeral=True)
        return
    msg = await interaction.followup.send(
        body,
        view=watch.WatchAlertView(
            live_count=watch.live_watch_count(interaction.channel_id)
            + (1 if _live_now else 0)),
        wait=True)
    if status not in ("1H", "2H", "ET", "PEN", "HT", "Live",
                      "1st innings", "2nd innings"):
        return
    if not game_id or msg is None:
        return
    await watch.register_game_panel(
        interaction.channel_id, game_id, msg.id, body, detail, level,
        link=link)


@bot.tree.command(name="game", description="Detail for one game — by ID or team name")
@app_commands.describe(query="Team, league or game ID", detail="Simple or advanced detail", channel="Channel to show the game in (default: this channel)")
@app_commands.choices(detail=[
    app_commands.Choice(name="Simple", value="simple"),
    app_commands.Choice(name="Advanced", value="advanced"),
])
async def cmd_game(interaction: discord.Interaction, query: str, detail: str = "simple",
                   channel: discord.TextChannel | None = None):
    if not await _defer(interaction):
        return
    # A bare sport word ("football", "show any cricket game")
    # is a browse request, not a failed search: list that
    # sport's live games as a pick list.
    sport = watch._sport_from_words(query)
    if sport and watch._is_sport_only_query(query, sport):
        games = await watch.top_live_games(sport=sport)
        if games:
            await interaction.followup.send(
                watch.render_top_games(
                    games, header=watch.sport_list_header(sport)))
        else:
            await interaction.followup.send(
                watch.no_live_sport_message(sport))
        return
    try:
        result = await onex_search(query)
    except Exception:
        log.exception("[game] search failed")
        await interaction.followup.send(
            "Could not reach the live scores right now. Please try again shortly.")
        return
    if result.get("detail"):
        await _send_game_detail(interaction, result["detail"], detail,
                                target=channel)
        return
    games = result.get("games") or []
    if watch.is_barca_query(query):
        # "Barcelona" means the main team, live now. A live
        # main-team game shows normally; anything else gets the
        # plain not-live answer — never the Barcelona II game
        # (18 Nov 2026: it posted a Barcelona II panel) and
        # never another sport's Barcelona (22 Nov 2026: the
        # basketball club's Liga ACB game) — football only.
        live_games = [g for g in games
                      if str(g.get("status") or "").lower()
                      in _LIVE_STATUSES
                      and str(g.get("sport") or "").strip().lower()
                      == "football"]
        if live_games:
            games = live_games
        else:
            reserve = []
            try:
                reserve = (await onex_search("Barcelona II")).get("games") or []
            except Exception:
                reserve = []
            fixture = None
            try:
                fixture = await barcelona_reminder.next_barca_fixture()
            except Exception:
                fixture = None
            await interaction.followup.send(
                barcelona_reminder.not_live_message(reserve, fixture))
            return
    if len(games) == 1:
        try:
            again = await onex_search(str(games[0]["onex_id"]))
        except Exception:
            again = {"detail": None}
        if again.get("detail"):
            await _send_game_detail(interaction, again["detail"], detail,
                                    target=channel)
            return
        await _send_game_detail(interaction, games[0], detail,
                                target=channel)
        return
    if games:
        await interaction.followup.send(watch.render_match_list(games))
        return
    # Suggestions follow the sport the query names, if any — a
    # football query never suggests cricket. When that sport has
    # nothing live, say so instead of listing other sports.
    sport = watch._sport_from_words(query)
    suggestions = await watch.top_live_games(sport=sport)
    if suggestions:
        noun = f"live {sport.lower()} games" if sport else "live games"
        await interaction.followup.send(
            f"No game found for '{query}' — here are the {noun} right now:\n"
            + watch.render_top_games(suggestions, header=""))
        return
    if sport:
        await interaction.followup.send(
            watch.no_live_sport_message(sport))
        return
    await interaction.followup.send(
        f"No game found for '{query}'. Try a team name, a league, "
        "or the game ID from the match page.")


# ── /watch ────────────────────────────────────────────────────────────────────
@bot.tree.command(name="watch", description="Follow one game — alerts here when it changes")
@app_commands.describe(
    what="Game ID, team/league name, or plain words like 'follow Lumbini, send advanced alerts to #general'",
    detail="Simple or advanced alerts (leave blank and the words decide)",
    channel="Channel for the alerts (default: this channel)",
)
@app_commands.choices(detail=[
    app_commands.Choice(name="Simple", value="simple"),
    app_commands.Choice(name="Advanced", value="advanced"),
])
async def cmd_watch(interaction: discord.Interaction, what: str,
                    detail: str | None = None,
                    channel: discord.TextChannel | None = None):
    await interaction.response.defer(ephemeral=True)
    guild = getattr(interaction, "guild", None)
    guild_channels: list[dict] = []
    if guild is not None:
        for ch in getattr(guild, "text_channels", []) or []:
            guild_channels.append({"id": ch.id,
                                   "name": getattr(ch, "name", "")})
    try:
        resolved = await watch.resolve_watch(what, ai_model, guild_channels)
    except Exception:
        log.exception("[watch] resolve failed")
        await interaction.followup.send(
            "Could not work out which game that is. Try a game ID or a team name.",
            ephemeral=True)
        return
    # Precedence: the dropdowns always win. Only when the user
    # leaves them blank do the words/AI decide; otherwise the
    # current channel and simple alerts.
    level = (detail if detail is not None
             else resolved.get("detail") or watch.DETAIL_SIMPLE)
    target = channel
    if target is None and resolved.get("channel_id") is not None:
        try:
            cid = int(resolved["channel_id"])
        except (TypeError, ValueError):
            cid = None
        if cid is not None and guild is not None:
            target = guild.get_channel(cid)
    if target is None:
        target = interaction.channel
    if target is None:
        await interaction.followup.send(
            "Could not tell which channel to watch in.", ephemeral=True)
        return
    channel_note = ""
    if resolved.get("channel_named") and not resolved.get("channel_id"):
        channel_note = (f" (I could not find a channel called "
                        f"'{resolved['channel_named']}' — using this "
                        f"channel instead)")
    if resolved.get("action") == "detail" and resolved.get("game_id"):
        try:
            result = await onex_search(str(resolved["game_id"]))
        except Exception:
            result = {"detail": None}
        if result.get("detail"):
            await interaction.followup.send(
                watch.render_detail(result["detail"], level),
                ephemeral=True,
                view=watch.WatchAlertView(
                    channel_id=interaction.channel_id))
            return
    if resolved.get("action") == "list":
        games = resolved.get("games") or []
        sport = resolved.get("sport")
        if games:
            await interaction.followup.send(
                watch.render_top_games(
                    games, header=watch.sport_list_header(sport)),
                ephemeral=True)
        else:
            msg = (watch.no_live_sport_message(sport) if sport
                   else "No games are live right now — try again when a match is on.")
            await interaction.followup.send(msg, ephemeral=True)
        return
    if resolved.get("action") == "unfollow" and resolved.get("game_id"):
        # Unfollow stops the alerts; the live panel keeps ticking
        # in place while the game is live.
        entry = await watch.set_notify(
            target.id, str(resolved["game_id"]), False)
        if entry:
            await interaction.followup.send(
                f"🔕 Notifications off for **{entry['home']} vs "
                f"{entry['away']}** — the live panel keeps ticking "
                f"here while the game is live.", ephemeral=True)
        else:
            await interaction.followup.send(
                "That game is not watched in this channel.", ephemeral=True)
        return
    if not resolved.get("game_id"):
        if resolved.get("barca_not_live"):
            # "Barcelona" means the main team, live now — the
            # reserve team is never silently picked (18 Nov 2026).
            fixture = None
            try:
                fixture = await barcelona_reminder.next_barca_fixture()
            except Exception:
                fixture = None
            await interaction.followup.send(
                barcelona_reminder.not_live_message(
                    resolved.get("reserve_games") or [], fixture),
                ephemeral=True)
            return
        candidates = resolved.get("candidates") or []
        if candidates:
            await interaction.followup.send(
                "I could not tell exactly which game — did you mean one of these?\n"
                + watch.render_match_list(candidates), ephemeral=True)
        else:
            suggestions = resolved.get("suggestions") or []
            sport = resolved.get("sport")
            if suggestions:
                noun = (f"live {sport.lower()} games" if sport
                        else "live games")
                await interaction.followup.send(
                    f"I could not find a game for '{what}' — here are the {noun} right now:\n"
                    + watch.render_top_games(suggestions, header=""),
                    ephemeral=True)
            elif sport:
                await interaction.followup.send(
                    watch.no_live_sport_message(sport), ephemeral=True)
            else:
                await interaction.followup.send(
                    f"Could not find a game for '{what}'. Try a game ID "
                    "or a team name.", ephemeral=True)
        return
    entry = resolved.get("entry") or {"id": resolved["game_id"], "home": "",
                                      "away": "", "league": "", "status": ""}
    try:
        started = await watch.start_watch(target.id, entry, level)
    except Exception:
        log.exception("[watch] start failed")
        await interaction.followup.send(
            "Could not start watching that game. Please try again shortly.",
            ephemeral=True)
        return
    if not started:
        await interaction.followup.send(
            "Could not find that game right now.", ephemeral=True)
        return
    # The stream link, resolved once by start_watch: it goes out
    # with EVERY /watch reply — live or in advance, first watch
    # or re-follow — so the user gets the same link every time
    # he asks to watch a game. (The panel itself is edited by
    # the 1s tick, so the link never lives in the panel body —
    # for the live same-channel case it goes as its own message.)
    link = started.get("link")
    link_line = f"\n▶ Watch live: {link}" if link else ""
    # The game already has a live panel in this channel (a /game
    # reply): Follow switches its alerts on and the panel keeps
    # ticking — never a second panel message.
    if started.get("panel_exists"):
        await interaction.followup.send(
            f"🔔 Now following **{started['home']} vs {started['away']}** "
            f"({started['league']}) — the live panel in this channel "
            f"keeps ticking; {level} alerts only for goals, wickets "
            f"and cards.{channel_note}{link_line}", ephemeral=True)
        return
    # The panel IS the reply when the game is live: one public
    # message in the target channel, ticking in place every
    # second — not a separate static confirmation. A game that
    # has not started yet gets the text reply instead, and its
    # panel appears on the first tick once it goes live.
    detail = started.get("live_detail")
    live_status = (str(detail.get("status") or "")
                   if isinstance(detail, dict) else "")
    if detail is not None and live_status in (
            "1H", "2H", "ET", "PEN", "HT", "Live",
            "1st innings", "2nd innings"):
        panel = watch.render_panel(detail, updated=watch.now_npt_str(),
                                   link=started.get("link"))
        view = watch.WatchAlertView(
            str(started["game_id"]),
            live_count=watch.live_watch_count(target.id))
        if target.id == interaction.channel_id:
            msg = await interaction.followup.send(
                panel, view=view, wait=True)
            if msg is not None:
                await watch.set_panel_message(
                    target.id, str(started["game_id"]), msg.id, panel)
            if link:
                try:
                    await interaction.followup.send(
                        f"▶ Watch live: **{started['home']} vs "
                        f"{started['away']}**\n{link}")
                except Exception:
                    log.warning("[watch] watch-link send failed")
            return
        await watch.post_panel_now(
            getattr(interaction, "client", None), target.id,
            str(started["game_id"]), detail)
        await interaction.followup.send(
            f"👀 Watching **{started['home']} vs {started['away']}** "
            f"({started['league']}) in <#{target.id}> — the live panel "
            f"is there now.{channel_note}{link_line}", ephemeral=True)
        return
    await interaction.followup.send(
        f"👀 Watching **{started['home']} vs {started['away']}** "
        f"({started['league']}) in <#{target.id}> — a live panel there "
        f"updates every second; {level} alerts only for goals, wickets "
        f"and cards.{channel_note}{link_line}", ephemeral=True)


# ── /unwatch ──────────────────────────────────────────────────────────────────
@bot.tree.command(name="unwatch", description="Remove a game — its live panel and alerts stop")
@app_commands.describe(game="Game ID or team name", channel="Channel the game is watched in (default: this channel)")
async def cmd_unwatch(interaction: discord.Interaction, game: str,
                      channel: discord.TextChannel | None = None):
    await interaction.response.defer(ephemeral=True)
    target_id = channel.id if channel is not None else interaction.channel_id
    target_mention = f" in <#{target_id}>" if channel is not None else " in this channel"
    rows = await watch.list_channel_watches(target_id,
                                            include_view_only=True)
    q = (game or "").strip()
    picked = None
    if q.isdigit():
        picked = next((r for r in rows if r["game_id"] == q), None)
    if picked is None:
        needle = watch._norm(q)
        matches = [r for r in rows
                   if needle and needle in watch._norm(f"{r['home']} {r['away']}")]
        if len(matches) == 1:
            picked = matches[0]
        elif len(matches) > 1:
            await interaction.followup.send(
                "More than one watched game matches — be specific:\n"
                + "\n".join(f"• **{r['home']} vs {r['away']}** (ID `{r['game_id']}`)"
                             for r in matches), ephemeral=True)
            return
    if picked is None:
        await interaction.followup.send(
            f"No watched game matches '{game}'{target_mention}. "
            "Use `/watching` to see what is watched there.", ephemeral=True)
        return
    # Full remove — not just alerts off. The panel stops
    # ticking, its message is deleted (best effort), and the
    # watch leaves the DB. This is the /unwatch command only:
    # the 🔕 Unfollow button stays notifications-only (the
    # panel keeps ticking), and /watch's unfollow action too.
    await watch.delete_panel_message(
        getattr(interaction, "client", None),
        target_id, picked["game_id"])
    entry = await watch.remove_watch(
        target_id, picked["game_id"])
    if entry:
        if channel is not None:
            text = (f"🗑️ Removed **{entry['home']} vs {entry['away']}** "
                    f"in <#{target_id}> — it is no longer refreshing there.")
        else:
            text = (f"🗑️ Removed **{entry['home']} vs {entry['away']}** — "
                    f"it is no longer refreshing in this channel.")
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.followup.send("That watch is already gone.", ephemeral=True)


# ── /watching ─────────────────────────────────────────────────────────────────
@bot.tree.command(name="watching", description="Games this channel is following")
@app_commands.describe(channel="Channel to list (default: this channel)")
async def cmd_watching(interaction: discord.Interaction,
                       channel: discord.TextChannel | None = None):
    # The text lives in watch.render_watching — the 👀 Watching
    # button shows exactly this, from the same helper, so the
    # command and the button can never drift apart.
    # Defer first: render_watching reads the database, and a
    # slow Discord must not leave the command unanswered.
    if not await _defer(interaction, ephemeral=True):
        return
    target_id = channel.id if channel is not None else interaction.channel_id
    await interaction.followup.send(
        await watch.render_watching(
            target_id,
            label=(f"<#{target_id}>" if channel is not None else None)),
        ephemeral=True)


# ── /ask ────────────────────────────────────────────────────────────────────
@bot.tree.command(name="ask", description="Ask about live matches in plain words")
@app_commands.describe(text="e.g. 'follow the Gambia game', or 'my result code is 12730, notify me pass or fail when it publishes'")
async def cmd_ask(interaction: discord.Interaction, text: str):
    guild = getattr(interaction, "guild", None)
    guild_channels: list[dict] = []
    if guild is not None:
        for ch in getattr(guild, "text_channels", []) or []:
            guild_channels.append({"id": ch.id,
                                   "name": getattr(ch, "name", "")})
    await assistant.handle_ask(interaction, text, ai_model, guild_channels)


# ── /notifications ──────────────────────────────────────────────────────────
@bot.tree.command(name="notifications", description="Manage alerts for the games watched in this channel")
async def cmd_notifications(interaction: discord.Interaction):
    await notify_manager.show_notifications(interaction)


# ── /history ────────────────────────────────────────────────────────────────
class HistoryView(discord.ui.View):
    """◀ ▶ pagination for /history. Short-lived (3 min) and
    non-persistent: the pages live only in this view, so after a
    restart the user just runs /history again."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Maintenance mode: a press answers with the short notice
        # and the pages do not turn.
        return not await maintenance.view_blocked(interaction)

    def __init__(self, pages: list[str]):
        super().__init__(timeout=180)
        self.pages = pages
        self.index = 0
        self._refresh()

    def _refresh(self):
        self.prev_button.disabled = self.index <= 0
        self.next_button.disabled = self.index >= len(self.pages) - 1

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        self.index = max(0, self.index - 1)
        self._refresh()
        await interaction.response.edit_message(
            content=self.pages[self.index], view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        self.index = min(len(self.pages) - 1, self.index + 1)
        self._refresh()
        await interaction.response.edit_message(
            content=self.pages[self.index], view=self)


def _history_pages(matches: list[dict], notes: list[dict]) -> list[str]:
    """Match history + notification log as short pages."""
    pages: list[str] = []
    if not matches and not notes:
        return ["📜 No match history yet — finished games and sent "
                "alerts will appear here."]
    for i in range(0, len(matches), 5):
        chunk = matches[i:i + 5]
        lines = ["📜 **Match history**\n"]
        for m in chunk:
            score = ""
            fh, fa = m.get("final_home"), m.get("final_away")
            if fh not in (None, "") or fa not in (None, ""):
                score = f" {fh}–{fa}"
            lines.append(f"• **{m.get('home', '?')} vs {m.get('away', '?')}**"
                         f"{score} — {m.get('status', '')}")
        pages.append("\n".join(lines))
    for i in range(0, len(notes), 8):
        chunk = notes[i:i + 8]
        lines = ["🔔 **Recent alerts sent**\n"]
        for n in chunk:
            lines.append(f"• [{n.get('kind', '')}] "
                         f"{str(n.get('text', ''))[:120]}")
        pages.append("\n".join(lines))
    if len(pages) > 1:
        for i, page in enumerate(pages):
            pages[i] = page + f"\n\nPage {i + 1}/{len(pages)}"
    return pages


@bot.tree.command(name="history", description="Past matches and alerts that were sent")
async def cmd_history(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        matches = await history.recent_matches(limit=25)
    except Exception:
        matches = []
    try:
        notes = await history.recent_notifications(limit=24)
    except Exception:
        notes = []
    pages = _history_pages(matches, notes)
    await interaction.followup.send(pages[0], ephemeral=True,
                                    view=HistoryView(pages)
                                    if len(pages) > 1 else None)


# ══════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════

def _acquire_single_instance_lock():
    """Refuse a second bot process: two gateway sessions would each
    handle the same slash command and watcher (duplicate posts).
    Returns the lock fd to keep open, or None where flock is absent."""
    try:
        import fcntl
    except ImportError:
        return None
    import os
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        ".footballbot.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit("FootballBot already running; refusing duplicate")
    return fd


if __name__ == "__main__":
    _instance_lock_fd = _acquire_single_instance_lock()
    bot.run(DISCORD_BOT_TOKEN, log_handler=None)

"""Persistent reminders and small everyday Discord utilities (no polls)."""

from __future__ import annotations

import logging
import random
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config

log = logging.getLogger("dream_team.utilities")

_REL_RE = re.compile(
    r"^(?:in\s+)?(?:(?P<d>\d+)\s*d(?:ays?)?)?\s*(?:(?P<h>\d+)\s*h(?:ours?|rs?)?)?\s*(?:(?P<m>\d+)\s*m(?:in(?:ute)?s?)?)?\s*(?:(?P<s>\d+)\s*s(?:ec(?:ond)?s?)?)?$",
    re.I,
)
_CLOCK_RE = re.compile(r"^(?:(?P<day>today|tomorrow)\s+)?(?P<hh>\d{1,2}):(?P<mm>\d{2})$", re.I)
_ISO_RE = re.compile(r"^(?P<y>\d{4})-(?P<mo>\d{2})-(?P<d>\d{2})(?:[ T](?P<hh>\d{1,2}):(?P<mm>\d{2}))?$")


def parse_when(text: str, now_utc: datetime | None = None, tz_name: str | None = None) -> datetime | None:
    """Parse relative ('in 30m', '2h30m', '1d') or wall-clock ('tomorrow 20:00', '20:30', '2026-12-31 23:00') times into UTC."""
    raw = (text or "").strip()
    if not raw:
        return None
    now_utc = now_utc or datetime.now(timezone.utc)
    tz = ZoneInfo(tz_name or config.BIRTHDAY_TIMEZONE)

    m = _REL_RE.match(raw)
    if m and any(m.group(k) for k in ("d", "h", "m", "s")):
        delta = timedelta(
            days=int(m.group("d") or 0),
            hours=int(m.group("h") or 0),
            minutes=int(m.group("m") or 0),
            seconds=int(m.group("s") or 0),
        )
        if delta.total_seconds() <= 0:
            return None
        return now_utc + delta

    m = _CLOCK_RE.match(raw)
    if m:
        hh, mm = int(m.group("hh")), int(m.group("mm"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        local_now = now_utc.astimezone(tz)
        target = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        day = (m.group("day") or "").lower()
        if day == "tomorrow" or (not day and target <= local_now):
            target += timedelta(days=1)
        return target.astimezone(timezone.utc)

    m = _ISO_RE.match(raw)
    if m:
        hh = int(m.group("hh") or 12)
        mm = int(m.group("mm") or 0)
        try:
            local_dt = datetime(
                int(m.group("y")), int(m.group("mo")), int(m.group("d")), hh, mm, tzinfo=tz
            )
        except ValueError:
            return None
        return local_dt.astimezone(timezone.utc)

    return None


class UtilitiesCog(commands.Cog):
    """Reminders and lightweight server utilities."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.reminder_loop.start()

    async def cog_unload(self) -> None:
        self.reminder_loop.cancel()

    @tasks.loop(seconds=30)
    async def reminder_loop(self) -> None:
        await self.bot.wait_until_ready()
        now_iso = datetime.now(timezone.utc).isoformat()
        due = self.bot.db.list_due_reminders(now_iso)
        for row in due:
            self.bot.db.mark_reminder_done(row["id"])
            text = f"⏰ <@{row['user_id']}> **Reminder:** {row['message']}"
            try:
                if row["dm"]:
                    user = self.bot.get_user(row["user_id"]) or await self.bot.fetch_user(row["user_id"])
                    await user.send(f"⏰ **Reminder:** {row['message']}")
                else:
                    channel = self.bot.get_channel(row["channel_id"])
                    if isinstance(channel, (discord.TextChannel, discord.Thread)):
                        await channel.send(text)
            except Exception as exc:
                log.warning("Failed to deliver reminder #%s: %s", row["id"], exc)

    @app_commands.command(name="remind", description="Set a reminder (e.g. '30m', '2h', 'tomorrow 20:00')")
    @app_commands.describe(
        when="When to remind you (e.g. '20m', '2h30m', 'tomorrow 19:00', '20:30')",
        message="What to remind you about",
        dm="Send via DM instead of this channel",
    )
    async def remind_cmd(
        self,
        interaction: discord.Interaction,
        when: str,
        message: str,
        dm: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.channel:
            return
        due = parse_when(when)
        if not due or due <= datetime.now(timezone.utc):
            await interaction.response.send_message(
                "Couldn't parse that time. Try `20m`, `2h30m`, `tomorrow 20:00`, or `2026-12-31 23:00`.",
                ephemeral=True,
            )
            return
        rid = self.bot.db.add_reminder(
            guild_id=interaction.guild.id,
            channel_id=interaction.channel.id,
            user_id=interaction.user.id,
            message=message.strip()[:500],
            due_at_iso=due.isoformat(),
            dm=dm,
        )
        ts = int(due.timestamp())
        where = "in your DMs" if dm else "in this channel"
        await interaction.response.send_message(
            f"Reminder **#{rid}** set for <t:{ts}:F> (<t:{ts}:R>) {where}:\n> {message.strip()[:500]}",
            ephemeral=dm,
        )

    @app_commands.command(name="reminders", description="List your active reminders")
    async def reminders_cmd(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        rows = self.bot.db.list_user_reminders(interaction.guild.id, interaction.user.id)
        if not rows:
            await interaction.response.send_message("You have no active reminders.", ephemeral=True)
            return
        lines = []
        for r in rows:
            ts = int(datetime.fromisoformat(r["due_at"]).timestamp())
            tag = " (DM)" if r["dm"] else ""
            lines.append(f"**#{r['id']}** · <t:{ts}:R>{tag} — {r['message']}")
        await interaction.response.send_message(
            "**Your active reminders:**\n" + "\n".join(lines), ephemeral=True
        )

    @app_commands.command(name="remind_cancel", description="Cancel one of your reminders by ID")
    @app_commands.describe(reminder_id="Reminder ID from /reminders")
    async def remind_cancel_cmd(
        self, interaction: discord.Interaction, reminder_id: int
    ) -> None:
        ok = self.bot.db.cancel_reminder(reminder_id, interaction.user.id)
        await interaction.response.send_message(
            f"Canceled reminder **#{reminder_id}**." if ok else f"Reminder **#{reminder_id}** not found.",
            ephemeral=True,
        )

    @app_commands.command(name="decide", description="Pick randomly from comma-separated options")
    @app_commands.describe(options="Comma-separated choices, e.g. 'Valorant, CS2, Lethal Company'")
    async def decide_cmd(self, interaction: discord.Interaction, options: str) -> None:
        parts = [p.strip() for p in options.split(",") if p.strip()]
        if len(parts) < 2:
            await interaction.response.send_message(
                "Give at least 2 comma-separated options (e.g. `Dune 2, Interstellar`).",
                ephemeral=True,
            )
            return
        pick = random.choice(parts)
        embed = discord.Embed(
            title=f"🎯 {pick}",
            description="Picked from: " + " · ".join(f"`{p}`" for p in parts[:12]),
            color=0xA855F7,
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="timestamp", description="Generate a Discord timezone-aware timestamp")
    @app_commands.describe(when="e.g. 'in 2h', 'tomorrow 20:00', '2026-12-31 23:59'")
    async def timestamp_cmd(self, interaction: discord.Interaction, when: str) -> None:
        dt = parse_when(when)
        if not dt:
            await interaction.response.send_message(
                "Couldn't parse that time. Try `in 2h`, `tomorrow 20:00`, or `2026-12-31 23:59`.",
                ephemeral=True,
            )
            return
        ts = int(dt.timestamp())
        await interaction.response.send_message(
            f"Preview: <t:{ts}:F> (<t:{ts}:R>)\n"
            f"Copyable: ``<t:{ts}:F>`` · ``<t:{ts}:R>``",
            ephemeral=True,
        )

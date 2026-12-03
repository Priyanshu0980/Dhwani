"""Per-guild AFK status, ping tracking, and welcome-back summary cog."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import send_error, send_info, send_success

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.afk")


def _format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts or secs:
        parts.append(f"{secs}s")
    return " ".join(parts[:3])


class AfkCog(commands.Cog, name="AFK"):
    """Tracks AFK statuses, missed pings, and welcome-back summaries per server."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="afk",
        description="Set your AFK status with an optional reason.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 45, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 45.0, key=lambda i: i.user.id)
    @app_commands.describe(reason="Why you're stepping away (max 120 chars, defaults to AFK).")
    async def afk(
        self, ctx: commands.Context[DhwaniBot], *, reason: str = "AFK"
    ) -> None:
        if ctx.guild is None:
            await send_error(ctx, "Server Only", "AFK can only be used inside a server.")
            return

        clean_reason = reason.strip()[:120] or "AFK"
        ts = await self.bot.db.set_afk(ctx.guild.id, ctx.author.id, clean_reason)
        await send_info(
            ctx,
            "AFK Set",
            f"{ctx.author.mention} is now AFK: **{clean_reason}**\nSince <t:{ts}:R>",
            footer="Dhwani • AFK System",
        )

    @commands.Cog.listener("on_message")
    async def handle_afk_events(self, message: discord.Message) -> None:
        """Clear AFK on return with ping summary, and record mentions of AFK users."""
        if message.author.bot or message.guild is None:
            return
        if message.type not in (
            discord.MessageType.default,
            discord.MessageType.reply,
        ):
            return

        guild = message.guild
        ctx = await self.bot.get_context(message)
        is_afk_cmd = bool(
            ctx.valid and ctx.command and ctx.command.qualified_name == "afk"
        )

        # 1. Welcome back if the author was AFK (unless they just ran ?afk).
        if not is_afk_cmd:
            record, pings = await self.bot.db.pop_afk_with_pings(
                guild.id, message.author.id
            )
            if record is not None:
                away_for = _format_duration(int(time.time()) - record.since_ts)
                lines = [
                    f"Welcome back {message.author.mention}! You were away for **{away_for}** (since <t:{record.since_ts}:R>)."
                ]
                fields: list[tuple[str, str]] | None = None
                if pings:
                    shown = pings[-15:]
                    ping_lines = [
                        f"• <@{p.pinger_id}> in <#{p.channel_id}> (<t:{p.pinged_at}:R>): "
                        f"`{p.snippet}` — [Jump to message]({p.jump_url})"
                        for p in shown
                    ]
                    if len(pings) > 15:
                        ping_lines.insert(
                            0, f"*Showing latest 15 of {len(pings)} missed pings:*"
                        )
                    fields = [(f"Missed Pings ({len(pings)})", "\n".join(ping_lines))]
                else:
                    lines.append("No one pinged you while you were away.")

                try:
                    await send_success(
                        message,
                        "Welcome Back",
                        "\n".join(lines),
                        fields=fields,
                        footer="Dhwani • AFK System",
                        reply=True,
                    )
                except discord.HTTPException:
                    pass

        # 2. Check if any mentioned users are AFK.
        if not message.mentions:
            return

        afk_ids = await self.bot.db.get_afk_user_ids(guild.id)
        if not afk_ids:
            return

        seen_targets: set[int] = set()
        afk_notices: list[str] = []
        raw_snippet = (
            message.clean_content or message.content or "[attachment/embed]"
        )
        snippet = " ".join(raw_snippet.split())[:100]

        for target in message.mentions:
            if (
                target.bot
                or target.id == message.author.id
                or target.id in seen_targets
                or target.id not in afk_ids
            ):
                continue
            seen_targets.add(target.id)

            afk_rec = await self.bot.db.get_afk(guild.id, target.id)
            if afk_rec is None:
                continue

            await self.bot.db.add_afk_ping(
                guild_id=guild.id,
                target_user_id=target.id,
                pinger_id=message.author.id,
                snippet=snippet,
                channel_id=message.channel.id,
                jump_url=message.jump_url,
            )
            afk_notices.append(
                f"{target.mention} is AFK: **{afk_rec.reason}** (<t:{afk_rec.since_ts}:R>)"
            )

        if afk_notices:
            try:
                await send_info(
                    message,
                    "User AFK",
                    "\n".join(afk_notices),
                    footer="Dhwani • AFK System",
                    reply=True,
                )
            except discord.HTTPException:
                pass


async def setup(bot: DhwaniBot) -> None:
    """Register AfkCog with the bot."""
    await bot.add_cog(AfkCog(bot))

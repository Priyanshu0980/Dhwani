"""Bot-owner telemetry, daily command analytics, and premium guild scaffolding."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import info_embed, send_error, send_info, send_success
from utils.emojis import e
from utils.resolvers import FlexibleMember

if TYPE_CHECKING:
    from database import Database
    from main import DhwaniBot

logger = logging.getLogger("dhwani.telemetry")

_TELEMETRY_CHANNEL_KEY = "telemetry_channel_id"
_telemetry_db: Database | None = None


def register_telemetry_db(db: Database | None) -> None:
    """Register the active Database instance for ``is_premium_guild`` helper calls."""
    global _telemetry_db
    _telemetry_db = db


async def is_premium_guild(guild_id: int, *, db: Database | None = None) -> bool:
    """Return True if *guild_id* currently has an active entry in ``premium_guilds``."""
    active_db = db or _telemetry_db
    if active_db is None:
        return False
    return await active_db.is_premium_guild(guild_id)


def _asset_key(asset: discord.Asset | None) -> str | None:
    return asset.key if asset is not None else None


class TelemetryCog(commands.Cog, name="Telemetry"):
    """Owner-only telemetry listeners, daily usage tracking, and ?botadmin controls."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        register_telemetry_db(self.bot.db)

    async def _get_telemetry_channel(self) -> discord.TextChannel | None:
        raw_id = await self.bot.db.get_bot_setting(_TELEMETRY_CHANNEL_KEY)
        if not raw_id or not raw_id.isdigit():
            return None
        ch = self.bot.get_channel(int(raw_id))
        return ch if isinstance(ch, discord.TextChannel) else None

    async def _send_telemetry_card(
        self, title: str, description: str, *, color: int = 0x5865F2
    ) -> None:
        channel = await self._get_telemetry_channel()
        if channel is None:
            return
        embed = info_embed(title, description, footer="Dhwani Telemetry")
        embed.color = discord.Color(color)
        try:
            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.debug("Could not deliver telemetry card to channel %s.", channel.id)

    # ------------------------------------------------------------------
    # Listeners: Guild Join / Remove / Update & Daily Usage
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        members = guild.member_count or len(guild.members)
        details = f"owner_id={guild.owner_id}"
        try:
            await self.bot.db.record_guild_event(
                guild_id=guild.id,
                guild_name=guild.name,
                event_type="guild_join",
                details=details,
                member_count=members,
            )
        except Exception:
            logger.exception("Failed to record guild_join for %s.", guild.id)

        await self._send_telemetry_card(
            f"{e('dw_success')} Joined Server",
            f"**{guild.name}** (`{guild.id}`) • **{members}** members • Owner <@{guild.owner_id}>",
            color=0x57F287,
        )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        members = guild.member_count or len(guild.members)
        details = f"owner_id={guild.owner_id}"
        try:
            await self.bot.db.record_guild_event(
                guild_id=guild.id,
                guild_name=guild.name,
                event_type="guild_remove",
                details=details,
                member_count=members,
            )
        except Exception:
            logger.exception("Failed to record guild_remove for %s.", guild.id)

        await self._send_telemetry_card(
            f"{e('dw_warn')} Left Server",
            f"**{guild.name}** (`{guild.id}`) • **{members}** members • Owner <@{guild.owner_id}>",
            color=0xED4245,
        )

    @commands.Cog.listener()
    async def on_guild_update(
        self, before: discord.Guild, after: discord.Guild
    ) -> None:
        diffs: list[str] = []
        if before.name != after.name:
            diffs.append(f"name: `{before.name}` → `{after.name}`")
        if _asset_key(before.icon) != _asset_key(after.icon):
            diffs.append("icon updated")
        if _asset_key(before.banner) != _asset_key(after.banner):
            diffs.append("banner updated")
        if _asset_key(before.splash) != _asset_key(after.splash):
            diffs.append("splash updated")
        if before.owner_id != after.owner_id:
            diffs.append(f"owner: <@{before.owner_id}> → <@{after.owner_id}>")

        if not diffs:
            return

        detail_text = ", ".join(diffs)
        members = after.member_count or len(after.members)
        try:
            await self.bot.db.record_guild_event(
                guild_id=after.id,
                guild_name=after.name,
                event_type="guild_update",
                details=detail_text,
                member_count=members,
            )
        except Exception:
            logger.exception("Failed to record guild_update for %s.", after.id)

        await self._send_telemetry_card(
            f"{e('dw_info')} Server Updated",
            f"**{after.name}** (`{after.id}`): {detail_text}",
            color=0x5865F2,
        )

    @commands.Cog.listener()
    async def on_command_completion(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.interaction is not None or ctx.command is None:
            return
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        gid = ctx.guild.id if ctx.guild is not None else 0
        try:
            await self.bot.db.increment_daily_usage(
                date_str=date_str,
                guild_id=gid,
                command_name=ctx.command.qualified_name,
            )
        except Exception:
            logger.debug("Could not increment daily usage for %s.", ctx.command.qualified_name)

    @commands.Cog.listener()
    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: app_commands.Command | app_commands.ContextMenu,
    ) -> None:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        gid = interaction.guild_id or 0
        try:
            await self.bot.db.increment_daily_usage(
                date_str=date_str,
                guild_id=gid,
                command_name=command.qualified_name,
            )
        except Exception:
            logger.debug("Could not increment daily slash usage for %s.", command.qualified_name)

    # ------------------------------------------------------------------
    # Unified Bot-Owner Hybrid Group (?botadmin / /botadmin)
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="botadmin",
        description="Bot Owner telemetry, premium, and global feature flag controls.",
        invoke_without_command=True,
    )
    @commands.is_owner()
    async def botadmin_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        await self.botadmin_help(ctx)

    @botadmin_group.command(
        name="help",
        description="Show Bot Owner telemetry, premium, and TempVoice flag commands.",
    )
    @commands.is_owner()
    async def botadmin_help(self, ctx: commands.Context[DhwaniBot]) -> None:
        flags = await self.bot.db.get_bot_feature_flags()
        fmt = lambda k: "ON" if flags.get(k, False) else "OFF"
        await send_info(
            ctx,
            f"{e('dw_shield')} Bot Admin Reference",
            (
                "`?botadmin telemetry channel #ch` — Set owner guild-event log channel\n"
                "`?botadmin stats` — View servers, users, today's top commands & updates\n"
                "`?botadmin premium <guild_id> <on|off>` — Toggle guild premium status\n"
                "`?botadmin tempvc <waiting|chat|region> <on|off>` — Toggle TempVoice flags\n"
                "`?syncemojis` — Reload `dw_*` emojis • `?setup tempvc` — Owner TempVoice setup\n"
                f"**Flags:** waiting=`{fmt('waiting_room')}` • chat=`{fmt('chat')}` • region=`{fmt('region')}`"
            ),
        )

    @botadmin_group.command(
        name="tempvc",
        description="View or toggle global TempVoice feature flags (waiting, chat, region).",
    )
    @commands.is_owner()
    @app_commands.describe(
        feature="Feature flag (waiting, chat, region, or status).",
        mode="Enable or disable the selected flag (on/off).",
    )
    async def botadmin_tempvc(
        self,
        ctx: commands.Context[DhwaniBot],
        feature: str = "status",
        mode: str | None = None,
    ) -> None:
        clean_feat = feature.strip().lower()
        if clean_feat == "status" and mode is None:
            flags = await self.bot.db.get_bot_feature_flags()
            await send_info(
                ctx,
                f"{e('dw_tempvoice_hub')} Global TempVoice Feature Flags",
                (
                    f"• `waiting_room`: **{'ON' if flags.get('waiting_room') else 'OFF'}**\n"
                    f"• `chat`: **{'ON' if flags.get('chat') else 'OFF'}**\n"
                    f"• `region`: **{'ON' if flags.get('region') else 'OFF'}**"
                ),
            )
            return

        flag_aliases = {
            "waiting": "waiting_room",
            "waiting_room": "waiting_room",
            "chat": "chat",
            "region": "region",
        }
        canonical = flag_aliases.get(clean_feat)
        if canonical is None or mode is None or mode.strip().lower() not in {"on", "off"}:
            await send_error(
                ctx,
                f"{e('dw_error')} Invalid Usage",
                "Use `?botadmin tempvc <waiting|chat|region> <on|off>` or `?botadmin tempvc status`.",
            )
            return

        enabled = mode.strip().lower() == "on"
        await self.bot.db.set_bot_feature_flag(canonical, enabled)
        await send_success(
            ctx,
            f"{e('dw_success')} Feature Flag Updated",
            f"Global TempVoice feature `{canonical}` is now **{'ON' if enabled else 'OFF'}**.",
        )

    @botadmin_group.group(
        name="telemetry",
        description="Configure owner telemetry settings.",
        invoke_without_command=True,
    )
    @commands.is_owner()
    async def botadmin_telemetry(self, ctx: commands.Context[DhwaniBot]) -> None:
        ch = await self._get_telemetry_channel()
        desc = (
            f"Telemetry alerts go to {ch.mention}."
            if ch is not None
            else "No telemetry channel set. Use `?botadmin telemetry channel #channel`."
        )
        await send_info(ctx, f"{e('dw_info')} Telemetry Channel", desc)

    @botadmin_telemetry.command(
        name="channel",
        description="Set the text channel for Bot Owner guild-event telemetry alerts.",
    )
    @commands.is_owner()
    @app_commands.describe(channel="Text channel to receive server join/leave/update cards.")
    async def botadmin_telemetry_channel(
        self,
        ctx: commands.Context[DhwaniBot],
        channel: discord.TextChannel,
    ) -> None:
        await self.bot.db.set_bot_setting(_TELEMETRY_CHANNEL_KEY, str(channel.id))
        await send_success(
            ctx,
            f"{e('dw_success')} Telemetry Channel Set",
            f"Server join, leave, and update alerts will now be sent to {channel.mention}.",
        )

    @botadmin_group.command(
        name="stats",
        description="View server count, total users, today's top commands, and recent updates.",
    )
    @commands.is_owner()
    async def botadmin_stats(self, ctx: commands.Context[DhwaniBot]) -> None:
        guild_count = len(self.bot.guilds)
        total_users = sum(g.member_count or len(g.members) for g in self.bot.guilds)
        premium_count = len(await self.bot.db.list_premium_guild_ids())
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        top_cmds = await self.bot.db.get_top_daily_usage(today, limit=5)
        recent_events = await self.bot.db.get_recent_guild_events(limit=5)

        cmd_text = (
            "\n".join(f"• `{name}` — **{cnt}**" for name, cnt in top_cmds)
            if top_cmds
            else "• No command usage recorded today."
        )
        ev_text = (
            "\n".join(
                f"• `{ev.event_type}` **{ev.guild_name}** (`{ev.guild_id}`) {ev.details}"
                for ev in recent_events
            )
            if recent_events
            else "• No recent guild events."
        )
        await send_info(
            ctx,
            f"{e('dw_shield')} Dhwani Owner Stats",
            (
                f"**Servers:** {guild_count} • **Users:** {total_users:,} • **Premium:** {premium_count}\n\n"
                f"**Top Commands Today ({today} UTC):**\n{cmd_text}\n\n"
                f"**Recent Guild Events:**\n{ev_text}"
            ),
        )

    @botadmin_group.command(
        name="premium",
        description="Toggle a server's Dhwani Premium status (on/off).",
    )
    @commands.is_owner()
    @app_commands.describe(
        guild_id="Target Discord server ID.",
        mode="Enable (on) or disable (off) Dhwani Premium.",
    )
    async def botadmin_premium(
        self,
        ctx: commands.Context[DhwaniBot],
        guild_id: str,
        mode: Literal["on", "off"],
    ) -> None:
        clean_gid = guild_id.strip()
        if not clean_gid.isdigit():
            await send_error(
                ctx,
                f"{e('dw_error')} Invalid Server ID",
                "Provide a valid numeric server ID (`guild_id`).",
            )
            return

        gid = int(clean_gid)
        guild_obj = self.bot.get_guild(gid)
        label = f"**{guild_obj.name}** (`{gid}`)" if guild_obj else f"`{gid}`"
        if mode == "on":
            await self.bot.db.set_premium_guild(gid, tier="pro", granted_by=ctx.author.id)
            await send_success(
                ctx,
                f"{e('dw_success')} Premium Enabled",
                f"Enabled Dhwani Premium (`pro`) for {label}.",
            )
        else:
            await self.bot.db.remove_premium_guild(gid)
            await send_info(
                ctx,
                f"{e('dw_info')} Premium Disabled",
                f"Removed Dhwani Premium from {label}.",
            )

    @botadmin_group.group(
        name="ai",
        description="Manage Dhwani AI overrides.",
        invoke_without_command=True,
    )
    @commands.is_owner()
    async def botadmin_ai(self, ctx: commands.Context[DhwaniBot]) -> None:
        await send_info(
            ctx,
            f"{e('dw_info')} BotAdmin AI",
            "Use `?botadmin ai unignore <member>` to clear AI abuse strikes and cooldowns.",
        )

    @botadmin_ai.command(
        name="unignore",
        description="Clear a member's AI abuse strikes and ignore timer immediately.",
    )
    @commands.is_owner()
    @app_commands.describe(member="Member whose AI strikes and cooldown should be cleared.")
    async def botadmin_ai_unignore(
        self,
        ctx: commands.Context[DhwaniBot],
        member: FlexibleMember,
    ) -> None:
        if ctx.guild is None:
            await send_error(ctx, f"{e('dw_error')} Server Only", "Run this inside a server.")
            return
        from database import AiUserMemory as _MemCls

        mem = await self.bot.db.get_ai_user_memory(ctx.guild.id, member.id)
        await self.bot.db.save_ai_user_memory(
            _MemCls(
                guild_id=ctx.guild.id,
                user_id=member.id,
                affinity=max(0, mem.affinity),
                strikes=0,
                ignored_until=0.0,
                last_mood="neutral",
                facts=mem.facts,
                interaction_count=mem.interaction_count,
                updated_at=datetime.now(timezone.utc).timestamp(),
            )
        )
        await send_success(
            ctx,
            f"{e('dw_success')} AI Unignored",
            f"Cleared AI strikes and cooldown for {member.mention}.",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register TelemetryCog with the bot."""
    await bot.add_cog(TelemetryCog(bot))

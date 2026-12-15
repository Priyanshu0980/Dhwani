"""Server utility commands (?nick / /nick nickname management)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import send_error, send_info, send_success
from utils.emojis import e, sync_application_emojis
from utils.logging_hooks import log_nick_action
from utils.permissions import is_any_mod_member, is_server_or_bot_owner
from utils.resolvers import StrictMember, extract_explicit_member_id

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.utility")

MAX_NICKNAME_LENGTH = 32


class UtilityCog(commands.Cog, name="Utility"):
    """Server utility commands such as nickname management."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def _apply_nick_change(
        self,
        responder: commands.Context[DhwaniBot] | discord.Interaction,
        guild: discord.Guild,
        invoker: discord.Member,
        target: discord.Member,
        nickname: str | None,
    ) -> None:
        can_use = await is_any_mod_member(self.bot, guild, invoker)
        if not can_use:
            await send_error(
                responder,
                "Permission Denied",
                "You are not allowed to use this command.",
            )
            return

        if target.id == guild.owner_id:
            await send_error(
                responder,
                "Cannot Change Owner Nickname",
                "Discord doesn't allow bots to change the Server Owner's nickname.",
            )
            return

        if not guild.me.guild_permissions.manage_nicknames:
            await send_error(
                responder,
                "Bot Missing Permission",
                "Dhwani needs the **Manage Nicknames** permission in this server.",
            )
            return

        if guild.me.top_role <= target.top_role:
            await send_error(
                responder,
                "Role Hierarchy Conflict",
                f"Dhwani's highest role ({guild.me.top_role.mention}) must be strictly higher than {target.mention}'s highest role.",
            )
            return

        # Self-change exception: staff/mods can change their own nickname without being above themselves.
        is_self = target.id == invoker.id
        if not is_self and not await is_server_or_bot_owner(self.bot, guild, invoker):
            if invoker.top_role <= target.top_role:
                await send_error(
                    responder,
                    "Role Hierarchy Conflict",
                    "You are not allowed to change this member's nickname.",
                )
                return

        clean_nick = nickname.strip() if nickname else ""
        new_nick: str | None = (
            None if (not clean_nick or clean_nick.lower() == "reset") else clean_nick
        )

        if new_nick is not None and len(new_nick) > MAX_NICKNAME_LENGTH:
            await send_error(
                responder,
                "Nickname Too Long",
                f"Nicknames cannot exceed {MAX_NICKNAME_LENGTH} characters (got {len(new_nick)}).",
            )
            return

        old_nick = target.nick
        try:
            await target.edit(
                nick=new_nick,
                reason=f"Nickname updated by {invoker} ({invoker.id})",
            )
        except discord.Forbidden:
            await send_error(
                responder,
                "Permission Error",
                f"Discord rejected the nickname update for {target.mention}.",
            )
            return
        except discord.HTTPException as exc:
            logger.exception("Failed to update nickname for %s", target.id)
            await send_error(
                responder,
                "Discord API Error",
                f"Could not update nickname: {exc}",
            )
            return

        await log_nick_action(
            guild,
            invoker,
            target,
            old_nick,
            new_nick,
            db=self.bot.db,
        )

        if new_nick is None:
            desc = f"Cleared {target.mention}'s nickname (reset to **{target.name}**)."
        else:
            desc = f"Changed {target.mention}'s nickname to **{new_nick}**."

        await send_success(
            responder,
            "Nickname Updated",
            desc,
        )

    @commands.command(
        name="nick",
        description="Change or reset a member's nickname (or your own).",
    )
    @commands.guild_only()
    async def nick_prefix(
        self, ctx: commands.Context[DhwaniBot], *, args: str | None = None
    ) -> None:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return

        raw = (args or "").strip()
        if not raw:
            await self._apply_nick_change(ctx, ctx.guild, ctx.author, ctx.author, None)
            return

        parts = raw.split(maxsplit=1)
        first_token = parts[0]
        target: discord.Member | None = None
        nickname_part: str | None = raw

        # Detect explicit @mention or numeric member ID as the first argument.
        explicit_id = extract_explicit_member_id(first_token)
        if explicit_id is not None:
            target = await StrictMember.resolve(ctx.guild, first_token)
            nickname_part = parts[1] if len(parts) > 1 else None
        else:
            target = ctx.author

        await self._apply_nick_change(ctx, ctx.guild, ctx.author, target, nickname_part)

    @app_commands.command(
        name="nick",
        description="Change or reset a member's nickname (defaults to yourself).",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        member="Member whose nickname to change (leave blank for yourself).",
        nickname="New nickname (leave blank or enter 'reset' to clear).",
    )
    async def nick_slash(
        self,
        interaction: discord.Interaction,
        member: StrictMember = None,  # type: ignore[assignment]
        nickname: str | None = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await send_error(
                interaction,
                "Server Only",
                "This command can only be used inside a server.",
            )
            return

        target = member or interaction.user
        await self._apply_nick_change(
            interaction, interaction.guild, interaction.user, target, nickname
        )

    # ------------------------------------------------------------------
    # Avatar & Banner Utility Commands
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="avatar",
        aliases=["av"],
        description="Show a user's global Discord avatar.",
    )
    @app_commands.describe(user="User whose avatar to view (defaults to yourself).")
    async def avatar_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        user: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        target = user or ctx.author
        asset = (target.avatar or target.default_avatar).with_size(1024)
        await send_info(
            ctx,
            f"Global Avatar — {target.display_name}",
            f"[Open High-Res (1024px)]({asset.url})",
            image_url=asset.url,
        )

    @commands.hybrid_command(
        name="banner",
        description="Show a user's global Discord profile banner.",
    )
    @app_commands.describe(user="User whose global banner to view (defaults to yourself).")
    async def banner_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        user: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        target = user or ctx.author
        try:
            fetched = await self.bot.fetch_user(target.id)
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                "Could Not Fetch User",
                f"Failed to fetch profile banner: {exc}",
            )
            return

        if fetched.banner is None:
            await send_info(
                ctx,
                f"Global Banner — {fetched.display_name}",
                f"{fetched.mention} does not have a global Discord profile banner set.",
            )
            return

        banner_url = fetched.banner.with_size(1024).url
        await send_info(
            ctx,
            f"Global Banner — {fetched.display_name}",
            f"[Open High-Res (1024px)]({banner_url})",
            image_url=banner_url,
        )

    @commands.hybrid_command(
        name="serveravatar",
        aliases=["sav"],
        description="Show a member's server-specific avatar.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member whose server avatar to view (defaults to yourself).")
    async def server_avatar_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        member: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        if ctx.guild is None:
            return
        target = member or ctx.author
        if not isinstance(target, discord.Member):
            return

        if target.guild_avatar is not None:
            url = target.guild_avatar.with_size(1024).url
            await send_info(
                ctx,
                f"Server Avatar — {target.display_name}",
                f"[Open High-Res (1024px)]({url})",
                image_url=url,
            )
            return

        global_asset = (target.avatar or target.default_avatar).with_size(1024)
        await send_info(
            ctx,
            f"Server Avatar — {target.display_name}",
            (
                f"{target.mention} has no server-specific avatar in **{ctx.guild.name}** "
                f"and is using their [default global avatar]({global_asset.url}) instead."
            ),
            image_url=global_asset.url,
        )

    @commands.hybrid_command(
        name="serverbanner",
        aliases=["sbanner"],
        description="Show a member's server-specific banner.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member whose server banner to view (defaults to yourself).")
    async def server_banner_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        member: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        if ctx.guild is None:
            return
        target = member or ctx.author
        if not isinstance(target, discord.Member):
            return

        banner_asset = target.guild_banner
        if banner_asset is None:
            try:
                fetched_member = await ctx.guild.fetch_member(target.id)
                banner_asset = fetched_member.guild_banner
            except discord.HTTPException:
                banner_asset = None

        if banner_asset is None:
            await send_info(
                ctx,
                f"Server Banner — {target.display_name}",
                f"{target.mention} does not have a server-specific banner set in **{ctx.guild.name}**.",
            )
            return

        url = banner_asset.with_size(1024).url
        await send_info(
            ctx,
            f"Server Banner — {target.display_name}",
            f"[Open High-Res (1024px)]({url})",
            image_url=url,
        )

    @commands.command(
        name="sync",
        description="Sync Dhwani's slash command tree globally and/or to this server (Bot Owner only).",
    )
    @commands.is_owner()
    async def sync_commands_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        scope: str = "both",
    ) -> None:
        """Manually sync slash commands so newly enabled modules appear immediately."""
        clean_scope = scope.strip().lower()
        if clean_scope not in {"both", "global", "guild"}:
            await send_error(
                ctx,
                f"{e('dw_error')} Invalid Sync Scope",
                "Use `?sync`, `?sync guild`, or `?sync global`.",
            )
            return

        global_count: int | None = None
        guild_count: int | None = None
        try:
            if clean_scope in {"both", "global"} or ctx.guild is None:
                global_cmds = await ctx.bot.tree.sync()
                global_count = len(global_cmds)
            if ctx.guild is not None and clean_scope in {"both", "guild"}:
                ctx.bot.tree.copy_global_to(guild=ctx.guild)
                guild_cmds = await ctx.bot.tree.sync(guild=ctx.guild)
                guild_count = len(guild_cmds)
        except discord.HTTPException:
            await send_error(
                ctx,
                f"{e('dw_error')} Slash Sync Failed",
                "Discord rejected the slash command tree sync. Check logs and retry shortly.",
            )
            return

        parts: list[str] = []
        if global_count is not None:
            parts.append(f"**{global_count}** global command(s)")
        if guild_count is not None and ctx.guild is not None:
            parts.append(f"**{guild_count}** command(s) in **{ctx.guild.name}**")
        await send_success(
            ctx,
            f"{e('dw_success')} Slash Commands Synced",
            f"Synced {' and '.join(parts)}.",
        )

    @commands.command(
        name="syncemojis",
        description="Re-sync Dhwani's dw_* Discord Application Emojis without restarting.",
    )
    @commands.is_owner()
    async def sync_emojis_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Reload all dw_* application emojis into the live cache (Bot Owner only)."""
        try:
            count = await sync_application_emojis(ctx.bot)
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                f"{e('dw_error')} Emoji Sync Failed",
                f"Could not fetch application emojis from Discord: {exc}",
            )
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Application Emojis Synced",
            f"Active `dw_*` application emojis cached: **{count}**.",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register UtilityCog with the bot."""
    await bot.add_cog(UtilityCog(bot))

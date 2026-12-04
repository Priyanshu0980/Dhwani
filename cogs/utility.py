"""Server utility commands (?nick / /nick nickname management)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import send_error, send_info, send_success
from utils.logging_hooks import log_nick_action
from utils.permissions import is_any_mod_member, is_server_or_bot_owner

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
                "Only the **Server Owner**, **Server Administrators**, **Management**, or configured **Mod Roles** can change nicknames.",
                footer="Dhwani • Nickname Manager",
            )
            return

        if target.id == guild.owner_id:
            await send_error(
                responder,
                "Cannot Change Owner Nickname",
                "Discord doesn't allow bots to change the Server Owner's nickname.",
                footer="Dhwani • Nickname Manager",
            )
            return

        if not guild.me.guild_permissions.manage_nicknames:
            await send_error(
                responder,
                "Bot Missing Permission",
                "Dhwani needs the **Manage Nicknames** permission in this server.",
                footer="Dhwani • Nickname Manager",
            )
            return

        if guild.me.top_role <= target.top_role:
            await send_error(
                responder,
                "Role Hierarchy Conflict",
                f"Dhwani's highest role ({guild.me.top_role.mention}) must be strictly higher than {target.mention}'s highest role.",
                footer="Dhwani • Nickname Manager",
            )
            return

        # Self-change exception: staff/mods can change their own nickname without being above themselves.
        is_self = target.id == invoker.id
        if not is_self and not await is_server_or_bot_owner(self.bot, guild, invoker):
            if invoker.top_role <= target.top_role:
                await send_error(
                    responder,
                    "Role Hierarchy Conflict",
                    f"Your highest role must be strictly higher than {target.mention}'s highest role.",
                    footer="Dhwani • Nickname Manager",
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
                footer="Dhwani • Nickname Manager",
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
                footer="Dhwani • Nickname Manager",
            )
            return
        except discord.HTTPException as exc:
            logger.exception("Failed to update nickname for %s", target.id)
            await send_error(
                responder,
                "Discord API Error",
                f"Could not update nickname: {exc}",
                footer="Dhwani • Nickname Manager",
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
            footer=f"Dhwani • Updated by {invoker.display_name}",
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
        stripped_id = first_token.strip("<@!>")
        if stripped_id.isdigit() and (
            first_token.startswith("<@") or len(stripped_id) >= 15
        ):
            member_id = int(stripped_id)
            target = ctx.guild.get_member(member_id)
            if target is None:
                try:
                    target = await ctx.guild.fetch_member(member_id)
                except (discord.NotFound, discord.HTTPException):
                    target = None
            if target is None:
                await send_error(
                    ctx,
                    "Member Not Found",
                    "Could not find that member in this server.",
                    footer="Dhwani • Nickname Manager",
                )
                return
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
        member: discord.Member | None = None,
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
        user: discord.User | None = None,
    ) -> None:
        target = user or ctx.author
        asset = (target.avatar or target.default_avatar).with_size(1024)
        await send_info(
            ctx,
            f"Global Avatar — {target.display_name}",
            f"[Open High-Res (1024px)]({asset.url})",
            image_url=asset.url,
            footer=f"Dhwani • Requested by {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="banner",
        description="Show a user's global Discord profile banner.",
    )
    @app_commands.describe(user="User whose global banner to view (defaults to yourself).")
    async def banner_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        user: discord.User | None = None,
    ) -> None:
        target = user or ctx.author
        try:
            fetched = await self.bot.fetch_user(target.id)
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                "Could Not Fetch User",
                f"Failed to fetch profile banner: {exc}",
                footer="Dhwani • Profile Viewer",
            )
            return

        if fetched.banner is None:
            await send_info(
                ctx,
                f"Global Banner — {fetched.display_name}",
                f"{fetched.mention} does not have a global Discord profile banner set.",
                footer=f"Dhwani • Requested by {ctx.author.display_name}",
            )
            return

        banner_url = fetched.banner.with_size(1024).url
        await send_info(
            ctx,
            f"Global Banner — {fetched.display_name}",
            f"[Open High-Res (1024px)]({banner_url})",
            image_url=banner_url,
            footer=f"Dhwani • Requested by {ctx.author.display_name}",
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
        member: discord.Member | None = None,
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
                footer=f"Dhwani • {ctx.guild.name}",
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
            footer=f"Dhwani • {ctx.guild.name}",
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
        member: discord.Member | None = None,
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
                footer=f"Dhwani • {ctx.guild.name}",
            )
            return

        url = banner_asset.with_size(1024).url
        await send_info(
            ctx,
            f"Server Banner — {target.display_name}",
            f"[Open High-Res (1024px)]({url})",
            image_url=url,
            footer=f"Dhwani • {ctx.guild.name}",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register UtilityCog with the bot."""
    await bot.add_cog(UtilityCog(bot))

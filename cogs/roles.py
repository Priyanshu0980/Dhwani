"""Per-server perk role assignment (/grant, /revoke) and dynamic ?<perk> @user toggle."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import error_embed, success_embed
from utils.permissions import check_perk_role_safety, is_staff_member

if TYPE_CHECKING:
    from main import ShaantiNivasBot

logger = logging.getLogger("dhwani.roles")


class RolesCog(commands.Cog, name="Roles"):
    """Allows authorized staff per server to grant, revoke, or toggle perk roles."""

    def __init__(self, bot: ShaantiNivasBot) -> None:
        self.bot = bot

    async def _perk_role_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild_id is None:
            return []
        perks = await self.bot.db.get_perk_roles(interaction.guild_id)
        needle = current.strip().lower()
        return [
            app_commands.Choice(name=alias[:100], value=alias[:100])
            for alias in perks
            if needle in alias.lower()
        ][:25]

    async def _execute_role_change(
        self,
        guild: discord.Guild,
        invoker: discord.Member,
        target_member: discord.Member,
        role_alias: str,
        mode: Literal["grant", "revoke", "toggle"],
    ) -> discord.Embed:
        if not await is_staff_member(self.bot, guild, invoker):
            return error_embed(
                "Permission Denied",
                "You need a configured **Staff Role**, **Bot Admin**, or **Server Owner** status to manage perk roles.",
                footer="Dhwani • Role Manager",
            )

        clean_alias = role_alias.strip()
        perk_entry = await self.bot.db.get_perk_role(guild.id, clean_alias)
        if perk_entry is None:
            return error_embed(
                "Perk Not Configured",
                f"`{clean_alias}` is not a configured perk role in **{guild.name}**.",
                footer="Dhwani • Role Manager",
            )

        canonical_alias, role_id = perk_entry
        target_role = guild.get_role(role_id)
        if target_role is None:
            return error_embed(
                "Role Not Found",
                f"Role `{role_id}` (`{canonical_alias}`) no longer exists in **{guild.name}**.",
                footer="Dhwani • Role Manager",
            )

        if not guild.me.guild_permissions.manage_roles:
            return error_embed(
                "Bot Missing Permission",
                "Dhwani needs the **Manage Roles** permission in this server.",
                footer="Dhwani • Role Manager",
            )

        safe, safety_reason = check_perk_role_safety(guild, target_role)
        if not safe:
            return error_embed(
                "Role Blocked",
                safety_reason or "This role cannot be modified by Dhwani.",
                footer="Dhwani • Role Manager",
            )

        has_role = target_role in target_member.roles
        if mode == "toggle":
            action: Literal["grant", "revoke"] = "revoke" if has_role else "grant"
        else:
            if mode == "grant" and has_role:
                return error_embed(
                    "Already Assigned",
                    f"{target_member.mention} already has {target_role.mention}.",
                    footer="Dhwani • Role Manager",
                )
            if mode == "revoke" and not has_role:
                return error_embed(
                    "Role Not Present",
                    f"{target_member.mention} does not have {target_role.mention}.",
                    footer="Dhwani • Role Manager",
                )
            action = mode

        reason = f"Perk '{canonical_alias}' {action}ed by {invoker} ({invoker.id})"
        try:
            if action == "grant":
                await target_member.add_roles(target_role, reason=reason)
            else:
                await target_member.remove_roles(target_role, reason=reason)
        except discord.Forbidden:
            return error_embed(
                "Permission Error",
                f"Discord rejected the role update for {target_role.mention}. Check Dhwani's role position.",
                footer="Dhwani • Role Manager",
            )
        except discord.HTTPException as exc:
            logger.exception("Failed to %s role %s for %s", action, role_id, target_member.id)
            return error_embed(
                "Discord API Error",
                f"Could not update role due to an unexpected Discord error: {exc}",
                footer="Dhwani • Role Manager",
            )

        logger.info(
            "Dhwani | Staff %s (%s) %sed perk '%s' (%s) for %s (%s) in guild %s",
            invoker,
            invoker.id,
            action,
            target_role.name,
            target_role.id,
            target_member,
            target_member.id,
            guild.id,
        )

        title = "Perk Role Added" if action == "grant" else "Perk Role Removed"
        verb = "added to" if action == "grant" else "removed from"
        embed = success_embed(
            title,
            f"{target_role.mention} has been **{verb}** {target_member.mention}.",
            footer="Dhwani • Role Manager",
        )
        embed.add_field(name="Perk", value=f"`{canonical_alias}`", inline=True)
        embed.add_field(name="Staff", value=invoker.mention, inline=True)
        return embed

    @staticmethod
    async def _resolve_target_member(
        guild: discord.Guild, message: discord.Message, args: list[str]
    ) -> discord.Member | None:
        if message.mentions:
            target = message.mentions[0]
            if isinstance(target, discord.Member):
                return target
            return guild.get_member(target.id)

        if not args:
            return None
        raw_id = args[0].strip("<@!>")
        if not raw_id.isdigit():
            return None
        member_id = int(raw_id)
        member = guild.get_member(member_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(member_id)
        except (discord.NotFound, discord.HTTPException):
            return None

    @commands.Cog.listener("on_message")
    async def handle_dynamic_perk_toggle(self, message: discord.Message) -> None:
        """Listen for dynamic ?<perk-name> @user prefix toggles."""
        if message.author.bot or message.guild is None:
            return
        if not isinstance(message.author, discord.Member):
            return

        prefixes = await self.bot.db.get_prefixes(message.guild.id)
        matched_prefix = next(
            (p for p in prefixes if message.content.startswith(p)), None
        )
        if matched_prefix is None:
            return

        remainder = message.content[len(matched_prefix) :].strip()
        if not remainder:
            return

        parts = remainder.split()
        alias = parts[0].lower()

        # Do not intercept built-in commands (handled by commands.Bot.process_commands).
        if self.bot.get_command(alias) is not None:
            return

        perk_entry = await self.bot.db.get_perk_role(message.guild.id, alias)
        if perk_entry is None:
            return

        target_member = await self._resolve_target_member(
            message.guild, message, parts[1:]
        )
        if target_member is None:
            await message.channel.send(
                embed=error_embed(
                    "Missing Member",
                    f"Mention a valid member: `{matched_prefix}{perk_entry[0]} @user`",
                    footer="Dhwani • Role Manager",
                )
            )
            return

        result_embed = await self._execute_role_change(
            message.guild,
            message.author,
            target_member,
            perk_entry[0],
            mode="toggle",
        )
        await message.channel.send(embed=result_embed)

    @commands.hybrid_command(
        name="grant",
        description="Grant a configured perk role to a member.",
    )
    @commands.guild_only()
    @app_commands.describe(
        member="The member who should receive the perk role.",
        role="The perk role alias to grant.",
    )
    @app_commands.autocomplete(role=_perk_role_autocomplete)
    async def grant_role(
        self,
        ctx: commands.Context[ShaantiNivasBot],
        member: discord.Member,
        role: str,
    ) -> None:
        """Grant a configured perk role to a guild member."""
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            await ctx.send(
                embed=error_embed("Server Only", "This command can only be used inside a server.")
            )
            return
        embed = await self._execute_role_change(
            ctx.guild, ctx.author, member, role, mode="grant"
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="revoke",
        description="Revoke a configured perk role from a member.",
    )
    @commands.guild_only()
    @app_commands.describe(
        member="The member whose perk role should be removed.",
        role="The perk role alias to revoke.",
    )
    @app_commands.autocomplete(role=_perk_role_autocomplete)
    async def revoke_role(
        self,
        ctx: commands.Context[ShaantiNivasBot],
        member: discord.Member,
        role: str,
    ) -> None:
        """Revoke a configured perk role from a guild member."""
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            await ctx.send(
                embed=error_embed("Server Only", "This command can only be used inside a server.")
            )
            return
        embed = await self._execute_role_change(
            ctx.guild, ctx.author, member, role, mode="revoke"
        )
        await ctx.send(embed=embed)


async def setup(bot: ShaantiNivasBot) -> None:
    """Register the RolesCog with the bot."""
    await bot.add_cog(RolesCog(bot))

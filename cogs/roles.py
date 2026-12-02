"""Per-server custom role assignment cog (/grant and /revoke) with dynamic autocomplete."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

if TYPE_CHECKING:
    from main import ShaantiNivasBot

logger = logging.getLogger("dhwani.roles")


def _error_embed(title: str, description: str) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.red(),
    )
    embed.set_footer(text="Dhwani • Role Manager")
    return embed


def _success_embed(
    action: Literal["grant", "revoke"],
    member: discord.Member,
    role: discord.Role,
    moderator: discord.Member,
) -> discord.Embed:
    is_grant = action == "grant"
    title = "Perk Role Granted" if is_grant else "Perk Role Revoked"
    verb = "granted to" if is_grant else "revoked from"
    color = discord.Color.green() if is_grant else discord.Color.orange()

    embed = discord.Embed(
        title=title,
        description=f"{role.mention} has been {verb} {member.mention}.",
        color=color,
    )
    embed.add_field(name="Member", value=f"{member} (`{member.id}`)", inline=True)
    embed.add_field(name="Role", value=role.mention, inline=True)
    embed.add_field(name="Staff", value=moderator.mention, inline=True)
    embed.set_footer(text="Dhwani • Role Manager")
    return embed


class RolesCog(commands.Cog, name="Roles"):
    """Allows authorized staff roles per server to grant/revoke perk roles."""

    def __init__(self, bot: ShaantiNivasBot) -> None:
        self.bot = bot

    async def _has_staff_access(
        self, guild_id: int, invoker: discord.Member
    ) -> tuple[bool, str | None]:
        allowed_ids = set(await self.bot.db.get_staff_roles(guild_id))
        if not allowed_ids:
            return (
                False,
                "No staff roles are configured for this server yet. An admin can add one with `/config add-staff`.",
            )
        invoker_role_ids = {r.id for r in invoker.roles}
        if not (invoker_role_ids & allowed_ids):
            return (
                False,
                "You do not have an authorized staff role to manage perk roles.",
            )
        return True, None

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

    async def _modify_perk_role(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        role_alias: str,
        action: Literal["grant", "revoke"],
    ) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=_error_embed(
                    "Server Only",
                    "This command can only be used inside a Discord server.",
                ),
                ephemeral=True,
            )
            return

        authorized, denial_reason = await self._has_staff_access(
            guild.id, interaction.user
        )
        if not authorized:
            await interaction.response.send_message(
                embed=_error_embed("Permission Denied", denial_reason or "Access denied."),
                ephemeral=True,
            )
            return

        clean_alias = role_alias.strip()
        perk_entry = await self.bot.db.get_perk_role(guild.id, clean_alias)
        if perk_entry is None:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Perk Not Configured",
                    (
                        f"**{clean_alias}** is not a configured perk role in **{guild.name}**. "
                        "Use `/config add-perk` to configure perk roles."
                    ),
                ),
                ephemeral=True,
            )
            return

        canonical_alias, role_id = perk_entry
        target_role = guild.get_role(role_id)
        if target_role is None:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Role Not Found",
                    (
                        f"Could not find role `{role_id}` (**{canonical_alias}**) in **{guild.name}**. "
                        "An admin can update it with `/config add-perk`."
                    ),
                ),
                ephemeral=True,
            )
            return

        bot_member = guild.me
        if not bot_member.guild_permissions.manage_roles:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Bot Missing Permission",
                    "Dhwani needs the **Manage Roles** permission in this server to modify roles.",
                ),
                ephemeral=True,
            )
            return

        if target_role.managed:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Managed Role",
                    f"{target_role.mention} is managed by an integration and cannot be assigned manually.",
                ),
                ephemeral=True,
            )
            return

        if bot_member.top_role <= target_role:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Role Hierarchy Conflict",
                    (
                        f"Dhwani's highest role ({bot_member.top_role.mention}) must be positioned "
                        f"**above** {target_role.mention} in Server Settings -> Roles."
                    ),
                ),
                ephemeral=True,
            )
            return

        has_role = target_role in member.roles
        if action == "grant" and has_role:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Already Assigned",
                    f"{member.mention} already has {target_role.mention}.",
                ),
                ephemeral=True,
            )
            return

        if action == "revoke" and not has_role:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Role Not Present",
                    f"{member.mention} does not have {target_role.mention}.",
                ),
                ephemeral=True,
            )
            return

        reason = f"Perk role {action}ed by {interaction.user} ({interaction.user.id})"
        try:
            if action == "grant":
                await member.add_roles(target_role, reason=reason)
            else:
                await member.remove_roles(target_role, reason=reason)
        except discord.Forbidden:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Permission Error",
                    f"Discord rejected the role update for {target_role.mention}. Check Dhwani's role position and permissions.",
                ),
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            logger.exception("Failed to %s role %s for %s", action, role_id, member.id)
            await interaction.response.send_message(
                embed=_error_embed(
                    "Discord API Error",
                    f"Could not update role due to an unexpected Discord error: {exc}",
                ),
                ephemeral=True,
            )
            return

        logger.info(
            "Dhwani | Staff %s (%s) %sed role '%s' (%s) for %s (%s) in guild %s",
            interaction.user,
            interaction.user.id,
            action,
            target_role.name,
            target_role.id,
            member,
            member.id,
            guild.id,
        )

        await interaction.response.send_message(
            embed=_success_embed(action, member, target_role, interaction.user),
            ephemeral=True,
        )

    @app_commands.command(
        name="grant",
        description="Grant a configured perk role to a member.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        member="The member who should receive the perk role.",
        role="The perk role to grant.",
    )
    @app_commands.autocomplete(role=_perk_role_autocomplete)
    async def grant_role(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        role: str,
    ) -> None:
        """Grant a configured perk role to a guild member."""
        await self._modify_perk_role(interaction, member, role, "grant")

    @app_commands.command(
        name="revoke",
        description="Revoke a configured perk role from a member.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        member="The member whose perk role should be removed.",
        role="The perk role to revoke.",
    )
    @app_commands.autocomplete(role=_perk_role_autocomplete)
    async def revoke_role(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        role: str,
    ) -> None:
        """Revoke a configured perk role from a guild member."""
        await self._modify_perk_role(interaction, member, role, "revoke")


async def setup(bot: ShaantiNivasBot) -> None:
    """Register the RolesCog with the bot."""
    await bot.add_cog(RolesCog(bot))

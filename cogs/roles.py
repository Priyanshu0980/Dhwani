"""Configurable custom role assignment cog (/grant and /revoke)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from utils.config import ConfigError, load_config

if TYPE_CHECKING:
    from main import ShaantiNivasBot

logger = logging.getLogger("dhwani.roles")


def _build_perk_role_choices() -> list[app_commands.Choice[str]]:
    """Build slash command choices dynamically from config.json."""
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.warning("Dhwani could not load perk roles for choices: %s", exc)
        return []

    choices: list[app_commands.Choice[str]] = []
    for label in cfg.roles.perk_roles:
        # Discord enforces a maximum of 25 choices per parameter.
        if len(choices) >= 25:
            logger.warning("Dhwani found more than 25 perk roles; truncating choices.")
            break
        choices.append(app_commands.Choice(name=label[:100], value=label[:100]))
    return choices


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
    """Allows authorized staff roles to grant/revoke perk roles without Manage Roles."""

    def __init__(self, bot: ShaantiNivasBot) -> None:
        self.bot = bot

    def _has_staff_access(self, invoker: discord.Member) -> tuple[bool, str | None]:
        allowed_ids = set(self.bot.config.roles.allowed_staff_role_ids)
        if not allowed_ids:
            return (
                False,
                "No staff roles are configured in `config.json` (`roles.allowed_staff_role_ids`).",
            )
        invoker_role_ids = {r.id for r in invoker.roles}
        if not (invoker_role_ids & allowed_ids):
            return (
                False,
                "You do not have an authorized staff role to manage perk roles.",
            )
        return True, None

    async def _modify_perk_role(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        role_choice: app_commands.Choice[str],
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

        authorized, denial_reason = self._has_staff_access(interaction.user)
        if not authorized:
            await interaction.response.send_message(
                embed=_error_embed("Permission Denied", denial_reason or "Access denied."),
                ephemeral=True,
            )
            return

        role_label = role_choice.value
        role_id = self.bot.config.roles.perk_roles.get(role_label, 0)
        if role_id <= 0:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Role Not Configured",
                    f"The perk role **{role_label}** does not have a valid Role ID in `config.json`.",
                ),
                ephemeral=True,
            )
            return

        target_role = guild.get_role(role_id)
        if target_role is None:
            await interaction.response.send_message(
                embed=_error_embed(
                    "Role Not Found",
                    f"Could not find role `{role_id}` (**{role_label}**) in **{guild.name}**.",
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
                    f"Discord rejected the role update for {target_role.mention}. Check my role position and permissions.",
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
    @app_commands.choices(role=_build_perk_role_choices())
    async def grant_role(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        role: app_commands.Choice[str],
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
    @app_commands.choices(role=_build_perk_role_choices())
    async def revoke_role(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        role: app_commands.Choice[str],
    ) -> None:
        """Revoke a configured perk role from a guild member."""
        await self._modify_perk_role(interaction, member, role, "revoke")


async def setup(bot: ShaantiNivasBot) -> None:
    """Register the RolesCog with the bot."""
    await bot.add_cog(RolesCog(bot))

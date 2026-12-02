"""In-Discord per-server configuration commands (/config)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands

if TYPE_CHECKING:
    from main import ShaantiNivasBot

logger = logging.getLogger("dhwani.setup")


def _config_embed(
    title: str,
    description: str,
    color: discord.Color = discord.Color.blurple(),
) -> discord.Embed:
    embed = discord.Embed(title=title, description=description, color=color)
    embed.set_footer(text="Dhwani • Server Configuration")
    return embed


@app_commands.guild_only()
class SetupCog(
    commands.GroupCog,
    group_name="config",
    group_description="Configure Dhwani's roles, chat channels, and permissions for this server.",
):
    """Server-isolated /config commands for Administrators, Bot Admins, and Bot Owner."""

    def __init__(self, bot: ShaantiNivasBot) -> None:
        self.bot = bot
        super().__init__()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Restrict /config commands to Server Admins, Bot Admins, or the Bot Owner."""
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            raise app_commands.NoPrivateMessage(
                "Configuration commands can only be used inside a server."
            )

        if interaction.user.guild_permissions.administrator:
            return True

        if await self.bot.is_owner(interaction.user):
            return True

        member_role_ids = {r.id for r in interaction.user.roles}
        if await self.bot.db.is_bot_admin(guild.id, interaction.user.id, member_role_ids):
            return True

        raise app_commands.CheckFailure(
            "Only **Server Administrators**, configured **Dhwani Bot Admins**, or the **Bot Owner** can use `/config` commands."
        )

    async def _perk_name_autocomplete(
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

    async def _toggle_role_entry(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        *,
        adding: bool,
        label: str,
        db_action: Callable[[int, int], Awaitable[bool]],
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return

        if adding and role.is_default():
            await interaction.response.send_message(
                embed=_config_embed(
                    "Invalid Role",
                    "You cannot configure `@everyone` for this setting.",
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
            return

        changed = await db_action(guild.id, role.id)
        if adding:
            if changed:
                await interaction.response.send_message(
                    embed=_config_embed(
                        f"{label} Added",
                        f"{role.mention} has been added to **{label}s** for **{guild.name}**.",
                        discord.Color.green(),
                    ),
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    embed=_config_embed(
                        "Already Configured",
                        f"{role.mention} is already a **{label}** in **{guild.name}**.",
                        discord.Color.orange(),
                    ),
                    ephemeral=True,
                )
        else:
            if changed:
                await interaction.response.send_message(
                    embed=_config_embed(
                        f"{label} Removed",
                        f"{role.mention} has been removed from **{label}s**.",
                        discord.Color.green(),
                    ),
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    embed=_config_embed(
                        "Not Found",
                        f"{role.mention} was not listed in **{label}s**.",
                        discord.Color.orange(),
                    ),
                    ephemeral=True,
                )

    @app_commands.command(
        name="add-perk",
        description="Add or update a perk role alias for /grant and /revoke.",
    )
    @app_commands.describe(
        name="Display name shown in /grant and /revoke (e.g. Media, GIF, React).",
        role="The Discord role to assign when that perk is granted.",
    )
    async def add_perk(
        self,
        interaction: discord.Interaction,
        name: str,
        role: discord.Role,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return

        clean_name = name.strip()
        if not clean_name or len(clean_name) > 80:
            await interaction.response.send_message(
                embed=_config_embed(
                    "Invalid Perk Name",
                    "Perk name must be between 1 and 80 characters.",
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
            return

        if role.is_default() or role.managed:
            await interaction.response.send_message(
                embed=_config_embed(
                    "Invalid Role",
                    f"{role.mention} cannot be assigned as a perk role (managed or `@everyone`).",
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
            return

        created = await self.bot.db.upsert_perk_role(guild.id, clean_name, role.id)
        verb = "Added" if created else "Updated"
        desc = f"{verb} perk **{clean_name}** -> {role.mention}."

        if guild.me.top_role <= role:
            desc += (
                f"\n\n**Heads up:** Dhwani's highest role ({guild.me.top_role.mention}) "
                f"is currently below {role.mention}. Move Dhwani's role higher before using `/grant`."
            )

        await interaction.response.send_message(
            embed=_config_embed(f"Perk Role {verb}", desc, discord.Color.green()),
            ephemeral=True,
        )

    @app_commands.command(
        name="remove-perk",
        description="Remove a configured perk role alias from this server.",
    )
    @app_commands.describe(name="The perk role alias to remove.")
    @app_commands.autocomplete(name=_perk_name_autocomplete)
    async def remove_perk(
        self, interaction: discord.Interaction, name: str
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return

        clean_name = name.strip()
        removed = await self.bot.db.remove_perk_role(guild.id, clean_name)
        if removed:
            await interaction.response.send_message(
                embed=_config_embed(
                    "Perk Role Removed",
                    f"Removed perk **{clean_name}** from **{guild.name}**.",
                    discord.Color.green(),
                ),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                embed=_config_embed(
                    "Perk Not Found",
                    f"No perk named **{clean_name}** is configured in **{guild.name}**.",
                    discord.Color.orange(),
                ),
                ephemeral=True,
            )

    @app_commands.command(
        name="add-staff",
        description="Authorize a role to use /grant and /revoke.",
    )
    @app_commands.describe(role="The staff role to authorize.")
    async def add_staff(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        await self._toggle_role_entry(
            interaction,
            role,
            adding=True,
            label="Staff Role",
            db_action=self.bot.db.add_staff_role,
        )

    @app_commands.command(
        name="remove-staff",
        description="Revoke /grant and /revoke access from a staff role.",
    )
    @app_commands.describe(role="The staff role to remove.")
    async def remove_staff(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        await self._toggle_role_entry(
            interaction,
            role,
            adding=False,
            label="Staff Role",
            db_action=self.bot.db.remove_staff_role,
        )

    @app_commands.command(
        name="add-chat-channel",
        description="Allow Dhwani to chat naturally in a channel without @mentions.",
    )
    @app_commands.describe(channel="The text channel to enable auto-chat in.")
    async def add_chat_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return

        added = await self.bot.db.add_chat_channel(guild.id, channel.id)
        if not added:
            await interaction.response.send_message(
                embed=_config_embed(
                    "Already Enabled",
                    f"Dhwani is already set to chat freely in {channel.mention}.",
                    discord.Color.orange(),
                ),
                ephemeral=True,
            )
            return

        perms = channel.permissions_for(guild.me)
        desc = f"Dhwani will now reply naturally in {channel.mention}."
        if not perms.view_channel or not perms.send_messages:
            desc += (
                "\n\n**Heads up:** Dhwani needs **View Channel** and **Send Messages** "
                f"permissions in {channel.mention}."
            )

        await interaction.response.send_message(
            embed=_config_embed("Chat Channel Added", desc, discord.Color.green()),
            ephemeral=True,
        )

    @app_commands.command(
        name="remove-chat-channel",
        description="Stop Dhwani from auto-replying in a channel (mentions/replies still work).",
    )
    @app_commands.describe(channel="The text channel to remove from auto-chat.")
    async def remove_chat_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return

        removed = await self.bot.db.remove_chat_channel(guild.id, channel.id)
        if removed:
            await interaction.response.send_message(
                embed=_config_embed(
                    "Chat Channel Removed",
                    f"Dhwani will no longer auto-reply in {channel.mention}.",
                    discord.Color.green(),
                ),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                embed=_config_embed(
                    "Not Found",
                    f"{channel.mention} was not configured as an AI chat channel.",
                    discord.Color.orange(),
                ),
                ephemeral=True,
            )

    @app_commands.command(
        name="add-admin",
        description="Grant Dhwani Bot Admin access (manage /config) to a role.",
    )
    @app_commands.describe(role="The role to grant Dhwani Bot Admin access.")
    async def add_admin(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        await self._toggle_role_entry(
            interaction,
            role,
            adding=True,
            label="Bot Admin Role",
            db_action=lambda gid, rid: self.bot.db.add_bot_admin(gid, rid, "role"),
        )

    @app_commands.command(
        name="remove-admin",
        description="Revoke Dhwani Bot Admin access from a role.",
    )
    @app_commands.describe(role="The role to remove from Dhwani Bot Admins.")
    async def remove_admin(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        await self._toggle_role_entry(
            interaction,
            role,
            adding=False,
            label="Bot Admin Role",
            db_action=lambda gid, rid: self.bot.db.remove_bot_admin(gid, rid, "role"),
        )

    @app_commands.command(
        name="view",
        description="View all Dhwani settings configured for this server.",
    )
    async def view(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return

        settings = await self.bot.db.get_guild_settings(guild.id)

        def _fmt_role(role_id: int) -> str:
            role = guild.get_role(role_id)
            return role.mention if role else f"`Deleted Role ({role_id})`"

        def _fmt_channel(channel_id: int) -> str:
            channel = guild.get_channel(channel_id)
            return channel.mention if channel else f"`Deleted Channel ({channel_id})`"

        staff_text = (
            ", ".join(_fmt_role(rid) for rid in settings.staff_roles)
            if settings.staff_roles
            else "None configured — use `/config add-staff`"
        )
        perk_text = (
            "\n".join(
                f"• **{alias}** -> {_fmt_role(rid)}"
                for alias, rid in settings.perk_roles.items()
            )
            if settings.perk_roles
            else "None configured — use `/config add-perk`"
        )
        chat_text = (
            ", ".join(_fmt_channel(cid) for cid in settings.chat_channels)
            if settings.chat_channels
            else "None (responds to `@mentions` and replies only)"
        )

        admin_parts = [_fmt_role(rid) for rid in settings.admin_roles]
        admin_parts.extend(f"<@{uid}>" for uid in settings.admin_users)
        admin_text = (
            ", ".join(admin_parts)
            if admin_parts
            else "None extra (Server Administrators & Bot Owner always allowed)"
        )

        embed = _config_embed(
            f"Dhwani Settings — {guild.name}",
            "All settings below are isolated to this server.",
            discord.Color.blurple(),
        )
        embed.add_field(name="Staff Roles (/grant, /revoke)", value=staff_text, inline=False)
        embed.add_field(name="Perk Roles", value=perk_text, inline=False)
        embed.add_field(name="AI Auto-Chat Channels", value=chat_text, inline=False)
        embed.add_field(name="Bot Admins", value=admin_text, inline=False)

        if settings.perk_roles and not guild.me.guild_permissions.manage_roles:
            embed.add_field(
                name="Permission Warning",
                value="Dhwani is missing **Manage Roles** permission in this server.",
                inline=False,
            )

        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: ShaantiNivasBot) -> None:
    """Register the SetupCog with the bot."""
    await bot.add_cog(SetupCog(bot))

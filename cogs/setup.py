"""Per-server admin, prefix, staff, and perk configuration commands."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import error_embed, info_embed, neutral_embed, success_embed
from utils.permissions import (
    check_perk_role_safety,
    is_bot_admin,
    is_server_or_bot_owner,
)

if TYPE_CHECKING:
    from main import ShaantiNivasBot

logger = logging.getLogger("dhwani.setup")

MAX_PREFIX_LENGTH = 10


def _validate_prefix(raw: str) -> tuple[str | None, str | None]:
    clean = raw.strip()
    if not clean:
        return None, "Prefix cannot be empty."
    if any(ch.isspace() for ch in clean):
        return None, "Prefix cannot contain spaces."
    if len(clean) > MAX_PREFIX_LENGTH:
        return None, f"Prefix cannot be longer than {MAX_PREFIX_LENGTH} characters."
    return clean, None


class SetupCog(commands.Cog, name="Setup"):
    """Prefix, Bot Admin, Staff Role, and Perk Role setup commands."""

    def __init__(self, bot: ShaantiNivasBot) -> None:
        self.bot = bot

    async def _require_bot_admin(self, ctx: commands.Context[ShaantiNivasBot]) -> bool:
        if ctx.guild is None:
            await ctx.send(
                embed=error_embed("Server Only", "This command can only be used inside a server.")
            )
            return False
        if not await is_bot_admin(self.bot, ctx.guild, ctx.author):
            await ctx.send(
                embed=error_embed(
                    "Permission Denied",
                    "Only the **Server Owner**, configured **Bot Admins**, or the **Bot Owner** can use this command.",
                )
            )
            return False
        return True

    async def _require_owner(self, ctx: commands.Context[ShaantiNivasBot]) -> bool:
        if ctx.guild is None:
            await ctx.send(
                embed=error_embed("Server Only", "This command can only be used inside a server.")
            )
            return False
        if not await is_server_or_bot_owner(self.bot, ctx.guild, ctx.author):
            await ctx.send(
                embed=error_embed(
                    "Owner Only",
                    "Only the **Server Owner** (or **Bot Owner**) can manage Bot Admins.",
                )
            )
            return False
        return True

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

    # ------------------------------------------------------------------
    # Dynamic Prefix Commands: set/add/remove/list prefix
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="set",
        description="Server configuration setters.",
    )
    @commands.guild_only()
    async def set_group(self, ctx: commands.Context[ShaantiNivasBot]) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.send(
                embed=neutral_embed(
                    "Usage",
                    f"Use `{ctx.prefix}set prefix <prefix>` to replace the primary prefix.",
                )
            )

    @set_group.command(
        name="prefix",
        description="Set or replace this server's primary command prefix.",
    )
    @app_commands.describe(prefix="New primary prefix (max 10 characters, no spaces).")
    async def set_prefix(
        self, ctx: commands.Context[ShaantiNivasBot], prefix: str
    ) -> None:
        if not await self._require_bot_admin(ctx) or ctx.guild is None:
            return
        clean, err = _validate_prefix(prefix)
        if err or clean is None:
            await ctx.send(embed=error_embed("Invalid Prefix", err or "Invalid prefix."))
            return

        ok, msg = await self.bot.db.set_primary_prefix(ctx.guild.id, clean)
        if ok:
            prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
            formatted = ", ".join(f"`{p}`" for p in prefixes)
            await ctx.send(
                embed=success_embed(
                    "Primary Prefix Updated",
                    f"{msg}\nActive prefixes: {formatted}",
                )
            )
        else:
            await ctx.send(embed=neutral_embed("No Change", msg))

    @commands.hybrid_group(
        name="add",
        description="Add server configuration entries.",
    )
    @commands.guild_only()
    async def add_group(self, ctx: commands.Context[ShaantiNivasBot]) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.send(
                embed=neutral_embed(
                    "Usage",
                    f"Use `{ctx.prefix}add prefix <prefix>` to add an extra prefix (max 3).",
                )
            )

    @add_group.command(
        name="prefix",
        description="Add an extra command prefix for this server (max 3).",
    )
    @app_commands.describe(prefix="Prefix to add (max 10 characters, no spaces).")
    async def add_prefix(
        self, ctx: commands.Context[ShaantiNivasBot], prefix: str
    ) -> None:
        if not await self._require_bot_admin(ctx) or ctx.guild is None:
            return
        clean, err = _validate_prefix(prefix)
        if err or clean is None:
            await ctx.send(embed=error_embed("Invalid Prefix", err or "Invalid prefix."))
            return

        ok, msg = await self.bot.db.add_prefix(ctx.guild.id, clean)
        if ok:
            prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
            formatted = ", ".join(f"`{p}`" for p in prefixes)
            await ctx.send(
                embed=success_embed(
                    "Prefix Added",
                    f"{msg}\nActive prefixes ({len(prefixes)}/3): {formatted}",
                )
            )
        else:
            await ctx.send(embed=error_embed("Cannot Add Prefix", msg))

    @commands.hybrid_group(
        name="remove",
        description="Remove server configuration entries.",
    )
    @commands.guild_only()
    async def remove_group(self, ctx: commands.Context[ShaantiNivasBot]) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.send(
                embed=neutral_embed(
                    "Usage",
                    f"Use `{ctx.prefix}remove prefix <prefix>` to remove a prefix.",
                )
            )

    @remove_group.command(
        name="prefix",
        description="Remove an existing command prefix from this server.",
    )
    @app_commands.describe(prefix="The prefix to remove.")
    async def remove_prefix(
        self, ctx: commands.Context[ShaantiNivasBot], prefix: str
    ) -> None:
        if not await self._require_bot_admin(ctx) or ctx.guild is None:
            return
        clean = prefix.strip()
        if not clean:
            await ctx.send(embed=error_embed("Invalid Prefix", "Provide the prefix to remove."))
            return

        ok, msg = await self.bot.db.remove_prefix(ctx.guild.id, clean)
        if ok:
            prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
            formatted = ", ".join(f"`{p}`" for p in prefixes)
            await ctx.send(
                embed=success_embed(
                    "Prefix Removed",
                    f"{msg}\nActive prefixes ({len(prefixes)}/3): {formatted}",
                )
            )
        else:
            await ctx.send(embed=error_embed("Cannot Remove Prefix", msg))

    @commands.hybrid_group(
        name="list",
        description="List server configuration entries.",
    )
    @commands.guild_only()
    async def list_group(self, ctx: commands.Context[ShaantiNivasBot]) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.send(
                embed=neutral_embed(
                    "Usage",
                    f"Use `{ctx.prefix}list prefix` to view active prefixes.",
                )
            )

    @list_group.command(
        name="prefix",
        description="Display all active command prefixes for this server.",
    )
    async def list_prefix(self, ctx: commands.Context[ShaantiNivasBot]) -> None:
        if not await self._require_bot_admin(ctx) or ctx.guild is None:
            return
        prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
        lines = [
            f"`{idx}.` `{pfx}`" + (" *(Primary)*" if idx == 1 else "")
            for idx, pfx in enumerate(prefixes, start=1)
        ]
        await ctx.send(
            embed=info_embed(
                f"Active Prefixes — {ctx.guild.name}",
                "\n".join(lines),
                footer=f"Dhwani • {len(prefixes)}/3 prefixes configured",
            )
        )

    # ------------------------------------------------------------------
    # Bot Admin Management (Server Owner / Bot Owner only)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="add-admin",
        description="Grant Dhwani Bot Admin access to a user (Server Owner only).",
    )
    @commands.guild_only()
    @app_commands.describe(user="The member to grant Bot Admin access.")
    async def add_admin(
        self, ctx: commands.Context[ShaantiNivasBot], user: discord.Member
    ) -> None:
        if not await self._require_owner(ctx) or ctx.guild is None:
            return
        if user.bot:
            await ctx.send(
                embed=error_embed("Invalid User", "Bots cannot be added as Bot Admins.")
            )
            return

        added = await self.bot.db.add_bot_admin(ctx.guild.id, user.id)
        if added:
            await ctx.send(
                embed=success_embed(
                    "Bot Admin Added",
                    f"{user.mention} now has **Dhwani Bot Admin** access in **{ctx.guild.name}**.",
                )
            )
        else:
            await ctx.send(
                embed=neutral_embed(
                    "Already Bot Admin",
                    f"{user.mention} is already a Dhwani Bot Admin.",
                )
            )

    @commands.hybrid_command(
        name="remove-admin",
        description="Revoke Dhwani Bot Admin access from a user (Server Owner only).",
    )
    @commands.guild_only()
    @app_commands.describe(user="The member whose Bot Admin access should be revoked.")
    async def remove_admin(
        self, ctx: commands.Context[ShaantiNivasBot], user: discord.Member
    ) -> None:
        if not await self._require_owner(ctx) or ctx.guild is None:
            return

        removed = await self.bot.db.remove_bot_admin(ctx.guild.id, user.id)
        if removed:
            await ctx.send(
                embed=success_embed(
                    "Bot Admin Removed",
                    f"Revoked **Dhwani Bot Admin** access from {user.mention}.",
                )
            )
        else:
            await ctx.send(
                embed=error_embed(
                    "Not a Bot Admin",
                    f"{user.mention} was not listed as a Dhwani Bot Admin.",
                )
            )

    # ------------------------------------------------------------------
    # Staff & Perk Role Setup
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="staff",
        description="Toggle a role as an authorized Staff role for perk commands.",
    )
    @commands.guild_only()
    @app_commands.describe(role="The role to toggle as an authorized Staff role.")
    async def staff_role(
        self, ctx: commands.Context[ShaantiNivasBot], role: discord.Role
    ) -> None:
        if not await self._require_bot_admin(ctx) or ctx.guild is None:
            return
        if role.is_default():
            await ctx.send(
                embed=error_embed(
                    "Invalid Role",
                    "`@everyone` cannot be configured as a Staff role.",
                )
            )
            return

        added = await self.bot.db.toggle_staff_role(ctx.guild.id, role.id)
        if added:
            await ctx.send(
                embed=success_embed(
                    "Staff Role Enabled",
                    f"{role.mention} can now assign and toggle perk roles in **{ctx.guild.name}**.",
                )
            )
        else:
            await ctx.send(
                embed=neutral_embed(
                    "Staff Role Disabled",
                    f"{role.mention} has been removed from Staff roles in **{ctx.guild.name}**.",
                )
            )

    @commands.hybrid_command(
        name="perk",
        description="Bind a short alias to a perk role (e.g. ?perk media @Media).",
    )
    @commands.guild_only()
    @app_commands.describe(
        name="Short command alias (e.g. media, gif, react).",
        role="The Discord role to bind to that alias.",
    )
    async def perk_bind(
        self,
        ctx: commands.Context[ShaantiNivasBot],
        name: str,
        role: discord.Role,
    ) -> None:
        if not await self._require_bot_admin(ctx) or ctx.guild is None:
            return

        clean_name = name.strip().lower()
        if not clean_name or len(clean_name) > 40 or any(ch.isspace() for ch in clean_name):
            await ctx.send(
                embed=error_embed(
                    "Invalid Alias",
                    "Perk alias must be 1–40 characters with no spaces (e.g., `media`).",
                )
            )
            return

        if self.bot.get_command(clean_name) is not None:
            await ctx.send(
                embed=error_embed(
                    "Reserved Name",
                    f"`{clean_name}` is a built-in command name. Choose a different perk alias.",
                )
            )
            return

        safe, reason = check_perk_role_safety(ctx.guild, role)
        if not safe:
            await ctx.send(
                embed=error_embed(
                    "This role can't be added.",
                    reason or "This role can't be added.",
                )
            )
            return

        created = await self.bot.db.upsert_perk_role(ctx.guild.id, clean_name, role.id)
        verb = "Bound" if created else "Updated"
        primary = (await self.bot.db.get_prefixes_ordered(ctx.guild.id))[0]
        await ctx.send(
            embed=success_embed(
                f"Perk Role {verb}",
                (
                    f"{verb} `{clean_name}` -> {role.mention}.\n"
                    f"Authorized staff can now toggle it with `{primary}{clean_name} @user` "
                    f"(or `/grant` / `/revoke`)."
                ),
            )
        )

    @commands.hybrid_command(
        name="remove-perk",
        description="Remove a bound perk role alias from this server.",
    )
    @commands.guild_only()
    @app_commands.describe(name="The perk alias to remove.")
    @app_commands.autocomplete(name=_perk_name_autocomplete)
    async def remove_perk(
        self, ctx: commands.Context[ShaantiNivasBot], name: str
    ) -> None:
        if not await self._require_bot_admin(ctx) or ctx.guild is None:
            return

        clean_name = name.strip().lower()
        removed = await self.bot.db.remove_perk_role(ctx.guild.id, clean_name)
        if removed:
            await ctx.send(
                embed=success_embed(
                    "Perk Removed",
                    f"Removed perk alias `{clean_name}` from **{ctx.guild.name}**.",
                )
            )
        else:
            await ctx.send(
                embed=error_embed(
                    "Perk Not Found",
                    f"No perk alias named `{clean_name}` exists in **{ctx.guild.name}**.",
                )
            )

    @commands.hybrid_command(
        name="config",
        description="View all Dhwani settings configured for this server.",
    )
    @commands.guild_only()
    async def view_config(self, ctx: commands.Context[ShaantiNivasBot]) -> None:
        if not await self._require_bot_admin(ctx) or ctx.guild is None:
            return

        guild = ctx.guild
        settings = await self.bot.db.get_guild_settings(guild.id)

        def _fmt_role(role_id: int) -> str:
            role = guild.get_role(role_id)
            return role.mention if role else f"`Deleted Role ({role_id})`"

        def _fmt_channel(channel_id: int) -> str:
            channel = guild.get_channel(channel_id)
            return channel.mention if channel else f"`Deleted Channel ({channel_id})`"

        prefix_text = ", ".join(f"`{p}`" for p in settings.prefixes)
        staff_text = (
            ", ".join(_fmt_role(rid) for rid in settings.staff_roles)
            if settings.staff_roles
            else "None configured"
        )
        perk_text = (
            "\n".join(
                f"• `{alias}` -> {_fmt_role(rid)}"
                for alias, rid in settings.perk_roles.items()
            )
            if settings.perk_roles
            else "None configured"
        )
        chat_text = (
            ", ".join(_fmt_channel(cid) for cid in settings.chat_channels)
            if settings.chat_channels
            else "None (responds to `@mentions` and replies only)"
        )
        admin_text = (
            ", ".join(f"<@{uid}>" for uid in settings.bot_admins)
            if settings.bot_admins
            else "None extra (Server Owner & Bot Owner always allowed)"
        )

        embed = info_embed(
            f"Dhwani Configuration — {guild.name}",
            "All settings below are isolated to this server.",
            footer="Dhwani • Server Configuration",
        )
        embed.add_field(name="Prefixes", value=prefix_text, inline=False)
        embed.add_field(name="Bot Admins", value=admin_text, inline=False)
        embed.add_field(name="Staff Roles", value=staff_text, inline=False)
        embed.add_field(name="Perk Roles", value=perk_text, inline=False)
        embed.add_field(name="Activated AI Channels", value=chat_text, inline=False)
        embed.add_field(
            name="24/7 Music Mode",
            value="Enabled" if settings.always_on_247 else "Disabled",
            inline=True,
        )

        await ctx.send(embed=embed)


async def setup(bot: ShaantiNivasBot) -> None:
    """Register SetupCog with the bot."""
    await bot.add_cog(SetupCog(bot))

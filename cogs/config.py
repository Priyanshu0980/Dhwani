"""Role configuration module (?config ...) backed by SQLite."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import (
    error_embed,
    info_embed,
    neutral_embed,
    send_error,
    send_info,
    send_neutral,
    send_success,
    success_embed,
)
from utils.permissions import (
    check_perk_role_safety,
    is_bot_admin,
    is_owner_or_server_admin,
    validate_binded_hierarchy,
    validate_management_hierarchy,
    validate_mod_hierarchy,
)

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.config")

MAX_SECTION_ITEMS = 12


def _format_truncated(items: list[str], limit: int = MAX_SECTION_ITEMS) -> str:
    if not items:
        return "None configured"
    if len(items) <= limit:
        return "\n".join(items)
    shown = items[:limit]
    remaining = len(items) - limit
    shown.append(f"...and **{remaining}** more")
    return "\n".join(shown)


def _format_inline_truncated(items: list[str], limit: int = MAX_SECTION_ITEMS) -> str:
    if not items:
        return "None configured"
    if len(items) <= limit:
        return ", ".join(items)
    shown = ", ".join(items[:limit])
    return f"{shown} ...and **{len(items) - limit}** more"


class ConfigCog(commands.Cog, name="Config"):
    """Server configuration commands (?config ...) for roles and Bot Admins."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def _require_config_access(
        self, ctx: commands.Context[DhwaniBot]
    ) -> bool:
        if ctx.guild is None:
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return False
        if not await is_bot_admin(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only the **Server Owner**, **Server Administrators**, and **Bot Admins** can use `?config` commands.",
                footer="Dhwani • Configuration",
            )
            return False
        return True

    async def _validate_bind_name(
        self,
        ctx: commands.Context[DhwaniBot],
        raw_name: str,
        *,
        allowed_owner: tuple[str, int],
    ) -> str | None:
        clean = raw_name.strip().lower()
        if (
            not clean
            or len(clean) > 40
            or any(ch.isspace() for ch in clean)
            or "," in clean
        ):
            await send_error(
                ctx,
                "Invalid Bind Name",
                "Bind name must be 1–40 characters with no spaces or commas (e.g. `media`, `trial-mod`).",
                footer="Dhwani • Configuration",
            )
            return None

        if clean in self.bot.all_commands:
            await send_error(
                ctx,
                "Command Collision",
                f"`{clean}` matches a built-in bot command or alias. Choose a different bind name.",
                footer="Dhwani • Configuration",
            )
            return None

        assert ctx.guild is not None
        owner = await self.bot.db.bind_name_owner(ctx.guild.id, clean)
        if owner is not None and owner != allowed_owner:
            tier_label = "Mod role" if owner[0] == "mod" else "Binded role"
            await send_error(
                ctx,
                "Duplicate Bind Name",
                f"`{clean}` is already bound to a {tier_label} (<@&{owner[1]}>) in this server.",
                footer="Dhwani • Configuration",
            )
            return None

        return clean

    # ------------------------------------------------------------------
    # ?config Overview & Group
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="config",
        description="View or manage server role configuration.",
        fallback="overview",
    )
    @commands.guild_only()
    async def config_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Display the server configuration overview card."""
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        guild = ctx.guild
        settings = await self.bot.db.get_guild_settings(guild.id)

        def _fmt_role(rid: int) -> str:
            r = guild.get_role(rid)
            return r.mention if r else f"`Deleted Role ({rid})`"

        admin_items = [f"<@{uid}>" for uid in settings.bot_admins]
        mgmt_items = [_fmt_role(rid) for rid in settings.management_roles]
        mod_items = [
            f"• `{entry.bind_name}` -> {_fmt_role(entry.role_id)}"
            for entry in settings.mod_roles
        ]
        binded_items = [
            f"• `{entry.bind_name}` -> {_fmt_role(entry.role_id)}"
            for entry in settings.binded_roles
        ]
        vc_mod_items = [_fmt_role(rid) for rid in settings.vc_mod_roles]
        chat_mod_items = [_fmt_role(rid) for rid in settings.chat_mod_roles]
        jail_display = (
            _fmt_role(settings.jail_role_id)
            if settings.jail_role_id is not None
            else "None configured"
        )

        def _fmt_ch(cid: int | None) -> str:
            if cid is None:
                return "None configured"
            ch = guild.get_channel(cid)
            return ch.mention if ch else f"`Deleted Channel ({cid})`"

        setup_label = "✅ Complete" if settings.setup_complete else "❌ Incomplete (`?setup`)"

        await send_info(
            ctx,
            f"Server Configuration — {guild.name}",
            f"Strict hierarchy: **Dhwani > Management > Mod > Binded Perks**\n**Setup Status:** {setup_label}",
            fields=[
                ("Bot Admins", _format_inline_truncated(admin_items)),
                ("Management Roles", _format_inline_truncated(mgmt_items)),
                ("Mod Roles", _format_truncated(mod_items)),
                ("Binded Roles", _format_truncated(binded_items)),
                ("VC Mods", _format_inline_truncated(vc_mod_items)),
                ("Chat Mods", _format_inline_truncated(chat_mod_items)),
                ("Jail Role", jail_display),
                (
                    "Channels",
                    (
                        f"**Jail:** {_fmt_ch(settings.jail_channel_id)}\n"
                        f"**Punishments:** {_fmt_ch(settings.punishment_log_channel_id)}\n"
                        f"**Mod Logs:** {_fmt_ch(settings.mod_log_channel_id)}"
                    ),
                ),
            ],
            footer="Dhwani • Configuration",
        )

    # ------------------------------------------------------------------
    # Bot Admin Toggle (Owner / Server Administrator ONLY)
    # ------------------------------------------------------------------

    @config_group.command(
        name="bot-admin",
        description="Toggle Bot Admin status for a user (Server Owner / Admins only).",
    )
    @app_commands.describe(user="Member to toggle as a Dhwani Bot Admin.")
    async def config_bot_admin(
        self, ctx: commands.Context[DhwaniBot], user: discord.Member
    ) -> None:
        if ctx.guild is None:
            await send_error(ctx, "Server Only", "This command can only be used inside a server.")
            return
        if not await is_owner_or_server_admin(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only the **Server Owner** or **Server Administrators** can add or remove Bot Admins.",
                footer="Dhwani • Configuration",
            )
            return
        if user.bot:
            await send_error(
                ctx,
                "Invalid User",
                "Bots cannot be added as Bot Admins.",
                footer="Dhwani • Configuration",
            )
            return

        added = await self.bot.db.toggle_bot_admin(ctx.guild.id, user.id)
        if added:
            await send_success(
                ctx,
                "Bot Admin Added",
                f"{user.mention} is now a **Bot Admin** in **{ctx.guild.name}**.",
                footer="Dhwani • Configuration",
            )
        else:
            await send_neutral(
                ctx,
                "Bot Admin Removed",
                f"Removed **Bot Admin** access from {user.mention}.",
                footer="Dhwani • Configuration",
            )

    # ------------------------------------------------------------------
    # Management Role Commands
    # ------------------------------------------------------------------

    @config_group.command(
        name="management",
        description="Add a role as a Management role.",
    )
    @app_commands.describe(role="The role to add as Management.")
    async def config_management(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        safe, safety_reason = check_perk_role_safety(ctx.guild, role)
        if not safe:
            await send_error(
                ctx,
                "This role can't be added.",
                safety_reason or "This role can't be added.",
                footer="Dhwani • Configuration",
            )
            return

        if await self.bot.db.get_mod_role_by_id(ctx.guild.id, role.id):
            await send_error(
                ctx,
                "Role Tier Conflict",
                f"{role.mention} is already registered as a **Mod** role.",
                footer="Dhwani • Configuration",
            )
            return
        if await self.bot.db.get_binded_role_by_id(ctx.guild.id, role.id):
            await send_error(
                ctx,
                "Role Tier Conflict",
                f"{role.mention} is already registered as a **Binded** role.",
                footer="Dhwani • Configuration",
            )
            return

        mod_entries = await self.bot.db.get_mod_roles(ctx.guild.id)
        binded_entries = await self.bot.db.get_binded_roles(ctx.guild.id)
        ok_pos, pos_reason = validate_management_hierarchy(
            ctx.guild, role, mod_entries, binded_entries
        )
        if not ok_pos:
            await send_error(
                ctx,
                "Role Hierarchy Conflict",
                pos_reason or "Management role position is too low.",
                footer="Dhwani • Configuration",
            )
            return

        added = await self.bot.db.add_management_role(ctx.guild.id, role.id)
        if added:
            await send_success(
                ctx,
                "Management Role Added",
                f"{role.mention} is now a **Management** role in **{ctx.guild.name}**.",
                footer="Dhwani • Configuration",
            )
        else:
            await send_neutral(
                ctx,
                "Already Configured",
                f"{role.mention} is already a **Management** role.",
                footer="Dhwani • Configuration",
            )

    @config_group.command(
        name="management-remove",
        description="Remove a role from Management roles.",
    )
    @app_commands.describe(role="The Management role to remove.")
    async def config_management_remove(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        removed = await self.bot.db.remove_management_role(ctx.guild.id, role.id)
        if removed:
            await send_success(
                ctx,
                "Management Role Removed",
                f"Removed {role.mention} from **Management** roles.",
                footer="Dhwani • Configuration",
            )
        else:
            await send_error(
                ctx,
                "Not Found",
                f"{role.mention} is not configured as a **Management** role.",
                footer="Dhwani • Configuration",
            )

    @config_group.command(
        name="management-list",
        description="List all Management roles in this server.",
    )
    async def config_management_list(
        self, ctx: commands.Context[DhwaniBot]
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        role_ids = await self.bot.db.get_management_roles(ctx.guild.id)
        items = [
            (r.mention if (r := ctx.guild.get_role(rid)) else f"`Deleted Role ({rid})`")
            for rid in role_ids
        ]
        await send_info(
            ctx,
            f"Management Roles — {ctx.guild.name}",
            _format_truncated([f"• {x}" for x in items])
            if items
            else "No Management roles configured.",
            footer="Dhwani • Configuration",
        )

    # ------------------------------------------------------------------
    # Mod Role & Permission Mapping Commands
    # ------------------------------------------------------------------

    @config_group.command(
        name="mod",
        description="Register a role as a Mod role with a trigger bind name.",
    )
    @app_commands.describe(
        role="The Discord role to register as Mod.",
        name="Short lowercase trigger alias (e.g. mod, trial-mod).",
    )
    async def config_mod(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role, name: str
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        safe, safety_reason = check_perk_role_safety(ctx.guild, role)
        if not safe:
            await send_error(
                ctx,
                "This role can't be added.",
                safety_reason or "This role can't be added.",
                footer="Dhwani • Configuration",
            )
            return

        if await self.bot.db.is_management_role(ctx.guild.id, role.id):
            await send_error(
                ctx,
                "Role Tier Conflict",
                f"{role.mention} is already a **Management** role.",
                footer="Dhwani • Configuration",
            )
            return
        if await self.bot.db.get_binded_role_by_id(ctx.guild.id, role.id):
            await send_error(
                ctx,
                "Role Tier Conflict",
                f"{role.mention} is already registered as a **Binded** role.",
                footer="Dhwani • Configuration",
            )
            return

        clean_name = await self._validate_bind_name(
            ctx, name, allowed_owner=("mod", role.id)
        )
        if clean_name is None:
            return

        mgmt_ids = await self.bot.db.get_management_roles(ctx.guild.id)
        binded_entries = await self.bot.db.get_binded_roles(ctx.guild.id)
        ok_pos, pos_reason = validate_mod_hierarchy(
            ctx.guild, role, mgmt_ids, binded_entries
        )
        if not ok_pos:
            await send_error(
                ctx,
                "Role Hierarchy Conflict",
                pos_reason or "Mod role position violates server hierarchy.",
                footer="Dhwani • Configuration",
            )
            return

        created = await self.bot.db.upsert_mod_role(ctx.guild.id, role.id, clean_name)
        verb = "Registered" if created else "Updated"
        await send_success(
            ctx,
            f"Mod Role {verb}",
            f"{verb} {role.mention} as a **Mod** role with bind name `{clean_name}`.",
            footer="Dhwani • Configuration",
        )

    @config_group.command(
        name="mod-delete",
        description="Remove a role from Mod roles and clear its perk mappings.",
    )
    @app_commands.describe(role="The Mod role to delete.")
    async def config_mod_delete(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        deleted = await self.bot.db.delete_mod_role(ctx.guild.id, role.id)
        if deleted:
            await send_success(
                ctx,
                "Mod Role Deleted",
                f"Removed {role.mention} from **Mod** roles and cleared its binded role permissions.",
                footer="Dhwani • Configuration",
            )
        else:
            await send_error(
                ctx,
                "Not Found",
                f"{role.mention} is not registered as a **Mod** role.",
                footer="Dhwani • Configuration",
            )

    @config_group.command(
        name="mod-list",
        description="List all Mod roles, or list binded roles mapped to a specific Mod role.",
    )
    @app_commands.describe(role="Optional Mod role to inspect allowed binded roles for.")
    async def config_mod_list(
        self,
        ctx: commands.Context[DhwaniBot],
        role: discord.Role | None = None,
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        guild = ctx.guild
        if role is None:
            mods = await self.bot.db.get_mod_roles(guild.id)
            items = [
                f"• `{m.bind_name}` -> {(r.mention if (r := guild.get_role(m.role_id)) else f'`Deleted ({m.role_id})`')}"
                for m in mods
            ]
            await send_info(
                ctx,
                f"Mod Roles — {guild.name}",
                _format_truncated(items) if items else "No Mod roles configured.",
                footer="Dhwani • Configuration",
            )
            return

        mod_entry = await self.bot.db.get_mod_role_by_id(guild.id, role.id)
        if mod_entry is None:
            await send_error(
                ctx,
                "Not a Mod Role",
                f"{role.mention} is not registered as a **Mod** role.",
                footer="Dhwani • Configuration",
            )
            return

        allowed = await self.bot.db.get_mod_allowed_binded_roles(guild.id, [role.id])
        items = [
            f"• `{b.bind_name}` -> {(r.mention if (r := guild.get_role(b.role_id)) else f'`Deleted ({b.role_id})`')}"
            for b in allowed
        ]
        await send_info(
            ctx,
            f"Allowed Perks for {role.name}",
            _format_truncated(items)
            if items
            else f"{role.mention} has no binded roles mapped yet. Use `config mod-add`.",
            footer="Dhwani • Configuration",
        )

    @config_group.command(
        name="mod-add",
        description="Map comma-separated binded role names to a Mod role.",
    )
    @app_commands.describe(
        role="The configured Mod role.",
        names="Comma-separated bind names (e.g. media, gif, react).",
    )
    async def config_mod_add(
        self,
        ctx: commands.Context[DhwaniBot],
        role: discord.Role,
        *,
        names: str,
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        if await self.bot.db.get_mod_role_by_id(ctx.guild.id, role.id) is None:
            await send_error(
                ctx,
                "Not a Mod Role",
                f"{role.mention} is not a configured **Mod** role. Register it with `config mod @role <name>` first.",
                footer="Dhwani • Configuration",
            )
            return

        tokens = [t.strip().lower() for t in names.split(",") if t.strip()]
        if not tokens:
            await send_error(
                ctx,
                "Missing Names",
                "Provide one or more comma-separated bind names (e.g. `media, gif`).",
                footer="Dhwani • Configuration",
            )
            return

        mapped: list[str] = []
        already: list[str] = []
        unknown: list[str] = []

        for token in dict.fromkeys(tokens):
            entry = await self.bot.db.get_binded_role_by_name(ctx.guild.id, token)
            if entry is None:
                unknown.append(f"`{token}`")
                continue
            added = await self.bot.db.map_mod_permission(
                ctx.guild.id, role.id, entry.role_id
            )
            if added:
                mapped.append(f"`{entry.bind_name}`")
            else:
                already.append(f"`{entry.bind_name}`")

        lines: list[str] = []
        if mapped:
            lines.append(f"**Mapped to {role.mention}:** " + ", ".join(mapped))
        if already:
            lines.append("**Already mapped:** " + ", ".join(already))
        if unknown:
            lines.append("**Unknown bind names:** " + ", ".join(unknown))

        if mapped:
            await send_success(
                ctx,
                "Mod Permissions Updated",
                "\n".join(lines),
                footer="Dhwani • Configuration",
            )
        elif already:
            await send_neutral(
                ctx,
                "No New Mappings",
                "\n".join(lines),
                footer="Dhwani • Configuration",
            )
        else:
            await send_error(
                ctx,
                "No Valid Bind Names",
                "\n".join(lines),
                footer="Dhwani • Configuration",
            )

    @config_group.command(
        name="mod-remove",
        description="Unmap comma-separated binded role names from a Mod role.",
    )
    @app_commands.describe(
        role="The configured Mod role.",
        names="Comma-separated bind names to remove (e.g. media, gif).",
    )
    async def config_mod_remove(
        self,
        ctx: commands.Context[DhwaniBot],
        role: discord.Role,
        *,
        names: str,
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        if await self.bot.db.get_mod_role_by_id(ctx.guild.id, role.id) is None:
            await send_error(
                ctx,
                "Not a Mod Role",
                f"{role.mention} is not a configured **Mod** role.",
                footer="Dhwani • Configuration",
            )
            return

        tokens = [t.strip().lower() for t in names.split(",") if t.strip()]
        if not tokens:
            await send_error(
                ctx,
                "Missing Names",
                "Provide one or more comma-separated bind names.",
                footer="Dhwani • Configuration",
            )
            return

        removed_list: list[str] = []
        not_mapped: list[str] = []
        unknown: list[str] = []

        for token in dict.fromkeys(tokens):
            entry = await self.bot.db.get_binded_role_by_name(ctx.guild.id, token)
            if entry is None:
                unknown.append(f"`{token}`")
                continue
            removed = await self.bot.db.unmap_mod_permission(
                ctx.guild.id, role.id, entry.role_id
            )
            if removed:
                removed_list.append(f"`{entry.bind_name}`")
            else:
                not_mapped.append(f"`{entry.bind_name}`")

        lines: list[str] = []
        if removed_list:
            lines.append(f"**Unmapped from {role.mention}:** " + ", ".join(removed_list))
        if not_mapped:
            lines.append("**Not mapped:** " + ", ".join(not_mapped))
        if unknown:
            lines.append("**Unknown bind names:** " + ", ".join(unknown))

        if removed_list:
            await send_success(
                ctx,
                "Mod Permissions Updated",
                "\n".join(lines),
                footer="Dhwani • Configuration",
            )
        else:
            await send_error(
                ctx,
                "Nothing Unmapped",
                "\n".join(lines),
                footer="Dhwani • Configuration",
            )

    # ------------------------------------------------------------------
    # Binded (Assignable Perk) Role Commands
    # ------------------------------------------------------------------

    @config_group.command(
        name="role",
        description="Bind @role to a name, or omit bind_name to unbind @role.",
    )
    @app_commands.describe(
        role="The Discord role to bind or unbind.",
        bind_name="Lowercase trigger alias (omit to unbind this role).",
    )
    async def config_role(
        self,
        ctx: commands.Context[DhwaniBot],
        role: discord.Role,
        bind_name: str | None = None,
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        if bind_name is None or not bind_name.strip():
            removed = await self.bot.db.delete_binded_role(ctx.guild.id, role.id)
            if removed:
                await send_success(
                    ctx,
                    "Role Unbound",
                    f"Removed {role.mention} from binded roles.",
                    footer="Dhwani • Configuration",
                )
            else:
                await send_error(
                    ctx,
                    "Not Bound",
                    f"{role.mention} is not currently bound. Pass a `bind_name` to bind it.",
                    footer="Dhwani • Configuration",
                )
            return

        safe, safety_reason = check_perk_role_safety(ctx.guild, role)
        if not safe:
            await send_error(
                ctx,
                "This role can't be added.",
                safety_reason or "This role can't be added.",
                footer="Dhwani • Configuration",
            )
            return

        if await self.bot.db.is_management_role(ctx.guild.id, role.id):
            await send_error(
                ctx,
                "Role Tier Conflict",
                f"{role.mention} is already registered as a **Management** role.",
                footer="Dhwani • Configuration",
            )
            return
        if await self.bot.db.get_mod_role_by_id(ctx.guild.id, role.id):
            await send_error(
                ctx,
                "Role Tier Conflict",
                f"{role.mention} is already registered as a **Mod** role.",
                footer="Dhwani • Configuration",
            )
            return

        clean_name = await self._validate_bind_name(
            ctx, bind_name, allowed_owner=("binded", role.id)
        )
        if clean_name is None:
            return

        mgmt_ids = await self.bot.db.get_management_roles(ctx.guild.id)
        mod_entries = await self.bot.db.get_mod_roles(ctx.guild.id)
        ok_pos, pos_reason = validate_binded_hierarchy(
            ctx.guild, role, mgmt_ids, mod_entries
        )
        if not ok_pos:
            await send_error(
                ctx,
                "Role Hierarchy Conflict",
                pos_reason or "Binded role must be positioned below Mod and Management roles.",
                footer="Dhwani • Configuration",
            )
            return

        created = await self.bot.db.upsert_binded_role(
            ctx.guild.id, role.id, clean_name
        )
        verb = "Bound" if created else "Updated"
        await send_success(
            ctx,
            f"Role {verb}",
            f"{verb} `{clean_name}` -> {role.mention}.",
            footer="Dhwani • Configuration",
        )

    @config_group.command(
        name="role-list",
        description="List all binded roles and their bind names.",
    )
    async def config_role_list(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        entries = await self.bot.db.get_binded_roles(ctx.guild.id)
        items = [
            f"• `{e.bind_name}` -> {(r.mention if (r := ctx.guild.get_role(e.role_id)) else f'`Deleted ({e.role_id})`')}"
            for e in entries
        ]
        await send_info(
            ctx,
            f"Binded Roles — {ctx.guild.name}",
            _format_truncated(items) if items else "No binded roles configured yet.",
            footer="Dhwani • Configuration",
        )

    # ------------------------------------------------------------------
    # VC Mod, Chat Mod & Jail Role Config Commands
    # ------------------------------------------------------------------

    async def _handle_tier_mod_toggle(
        self,
        ctx: commands.Context[DhwaniBot],
        *,
        tier_label: str,
        role: discord.Role | None,
        get_fn,
        toggle_fn,
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        current_ids = await get_fn(ctx.guild.id)
        if role is None:
            items = [
                f"• {(r.mention if (r := ctx.guild.get_role(rid)) else f'`Deleted Role ({rid})`')}"
                for rid in current_ids
            ]
            await send_info(
                ctx,
                f"{tier_label} Roles — {ctx.guild.name}",
                _format_truncated(items)
                if items
                else f"No {tier_label} roles configured.",
                footer="Dhwani • Configuration",
            )
            return

        if role.id not in current_ids and (role.is_default() or role.managed):
            await send_error(
                ctx,
                "This role can't be added.",
                "Managed or `@everyone` roles cannot be added.",
                footer="Dhwani • Configuration",
            )
            return

        added = await toggle_fn(ctx.guild.id, role.id)
        if added:
            await send_success(
                ctx,
                f"{tier_label} Role Added",
                f"{role.mention} now has **{tier_label}** access in **{ctx.guild.name}**.",
                footer="Dhwani • Configuration",
            )
        else:
            await send_neutral(
                ctx,
                f"{tier_label} Role Removed",
                f"Removed {role.mention} from **{tier_label}** roles.",
                footer="Dhwani • Configuration",
            )

    @config_group.command(
        name="vc-mod",
        aliases=["vcmod"],
        description="Toggle a VC Mod role, or omit @role to list VC Mod roles.",
    )
    @app_commands.describe(role="Optional role to toggle as a VC Mod role.")
    async def config_vc_mod(
        self,
        ctx: commands.Context[DhwaniBot],
        role: discord.Role | None = None,
    ) -> None:
        await self._handle_tier_mod_toggle(
            ctx,
            tier_label="VC Mod",
            role=role,
            get_fn=self.bot.db.get_vc_mod_roles,
            toggle_fn=self.bot.db.toggle_vc_mod_role,
        )

    @config_group.command(
        name="chat-mod",
        aliases=["chatmod"],
        description="Toggle a Chat Mod role, or omit @role to list Chat Mod roles.",
    )
    @app_commands.describe(role="Optional role to toggle as a Chat Mod role.")
    async def config_chat_mod(
        self,
        ctx: commands.Context[DhwaniBot],
        role: discord.Role | None = None,
    ) -> None:
        await self._handle_tier_mod_toggle(
            ctx,
            tier_label="Chat Mod",
            role=role,
            get_fn=self.bot.db.get_chat_mod_roles,
            toggle_fn=self.bot.db.toggle_chat_mod_role,
        )

    @config_group.command(
        name="jail-role",
        description="Set the @Jailed role, or omit @role to view the current jail role.",
    )
    @app_commands.describe(role="Optional role to use for jailing members.")
    async def config_jail_role(
        self,
        ctx: commands.Context[DhwaniBot],
        role: discord.Role | None = None,
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        if role is None:
            jail_role_id = await self.bot.db.get_jail_role_id(ctx.guild.id)
            if jail_role_id is None:
                desc = "No jail role is currently configured. Use `?config jail-role @role` to set one."
            else:
                resolved = ctx.guild.get_role(jail_role_id)
                desc = (
                    f"Current jail role: {resolved.mention}"
                    if resolved
                    else f"Configured jail role (`Deleted Role {jail_role_id}`) no longer exists. Set a new one with `?config jail-role @role`."
                )
            await send_info(
                ctx,
                f"Jail Role — {ctx.guild.name}",
                desc,
                footer="Dhwani • Configuration",
            )
            return

        if role.is_default() or role.managed:
            await send_error(
                ctx,
                "Invalid Jail Role",
                "Managed or `@everyone` roles cannot be used as the jail role.",
                footer="Dhwani • Configuration",
            )
            return

        if ctx.guild.me.top_role <= role:
            await send_error(
                ctx,
                "Role Hierarchy Conflict",
                f"{role.mention} must be positioned strictly **below** Dhwani's highest role ({ctx.guild.me.top_role.mention}).",
                footer="Dhwani • Configuration",
            )
            return

        await self.bot.db.set_jail_role_id(ctx.guild.id, role.id)
        await send_success(
            ctx,
            "Jail Role Updated",
            f"Set {role.mention} as the server's **Jail Role** in **{ctx.guild.name}**.",
            footer="Dhwani • Configuration",
        )

    # ------------------------------------------------------------------
    # Jail & Log Channel Config Commands (?config jail/punishments/modlogs)
    # ------------------------------------------------------------------

    async def _handle_channel_config(
        self,
        ctx: commands.Context[DhwaniBot],
        *,
        label: str,
        config_cmd: str,
        channel: discord.TextChannel | None,
        get_fn,
        set_fn,
    ) -> None:
        if not await self._require_config_access(ctx) or ctx.guild is None:
            return

        if channel is None:
            cid = await get_fn(ctx.guild.id)
            if cid is None:
                desc = f"No **{label}** channel is configured. Use `?config {config_cmd} #channel` to set one."
            else:
                resolved = ctx.guild.get_channel(cid)
                desc = (
                    f"Current **{label}** channel: {resolved.mention}"
                    if resolved
                    else f"Configured **{label}** channel (`Deleted {cid}`) no longer exists. Set a new one with `?config {config_cmd} #channel`."
                )
            await send_info(
                ctx,
                f"{label} — {ctx.guild.name}",
                desc,
                footer="Dhwani • Configuration",
            )
            return

        perms = channel.permissions_for(ctx.guild.me)
        if not (perms.view_channel and perms.send_messages):
            await send_error(
                ctx,
                "Channel Permission Missing",
                f"Dhwani needs **View Channel** and **Send Messages** in {channel.mention}.",
                footer="Dhwani • Configuration",
            )
            return

        await set_fn(ctx.guild.id, channel.id)
        await send_success(
            ctx,
            f"{label} Updated",
            f"Set {channel.mention} as the server's **{label}** in **{ctx.guild.name}**.",
            footer="Dhwani • Configuration",
        )

    @config_group.command(
        name="jail",
        description="Set the #jail channel, or omit #channel to view the current one.",
    )
    @app_commands.describe(channel="Optional text channel used for jailed members.")
    async def config_jail_channel(
        self,
        ctx: commands.Context[DhwaniBot],
        channel: discord.TextChannel | None = None,
    ) -> None:
        await self._handle_channel_config(
            ctx,
            label="Jail Channel",
            config_cmd="jail",
            channel=channel,
            get_fn=self.bot.db.get_jail_channel_id,
            set_fn=self.bot.db.set_jail_channel_id,
        )

    @config_group.command(
        name="punishments",
        description="Set the #punishments log channel, or omit #channel to view it.",
    )
    @app_commands.describe(channel="Optional text channel for VC & Chat punishment logs.")
    async def config_punishments_channel(
        self,
        ctx: commands.Context[DhwaniBot],
        channel: discord.TextChannel | None = None,
    ) -> None:
        await self._handle_channel_config(
            ctx,
            label="Punishment Log Channel",
            config_cmd="punishments",
            channel=channel,
            get_fn=self.bot.db.get_punishment_log_channel_id,
            set_fn=self.bot.db.set_punishment_log_channel_id,
        )

    @config_group.command(
        name="modlogs",
        description="Set the #modlogs channel, or omit #channel to view it.",
    )
    @app_commands.describe(channel="Optional text channel for role & nickname logs.")
    async def config_modlogs_channel(
        self,
        ctx: commands.Context[DhwaniBot],
        channel: discord.TextChannel | None = None,
    ) -> None:
        await self._handle_channel_config(
            ctx,
            label="Mod Log Channel",
            config_cmd="modlogs",
            channel=channel,
            get_fn=self.bot.db.get_mod_log_channel_id,
            set_fn=self.bot.db.set_mod_log_channel_id,
        )

    # ------------------------------------------------------------------
    # Master ?setup Command (Server Owner & Server Admins Only)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="setup",
        description="Inspect Dhwani setup status and auto-create missing roles/channels (Admin only).",
    )
    @commands.guild_only()
    async def setup_command(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.guild is None:
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return
        if not await is_owner_or_server_admin(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only the **Server Owner** or **Server Administrators** can run `?setup`.",
                footer="Dhwani • Master Setup",
            )
            return

        status = await _collect_setup_status(self.bot, ctx.guild)
        view = SetupView(bot=self.bot, guild=ctx.guild, invoker_id=ctx.author.id, status=status)
        sent = await ctx.send(
            embed=view.build_status_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent


@dataclass(slots=True)
class SetupStatus:
    """Snapshot of the 4 core roles and 3 core channels required for Dhwani setup."""

    mgmt_roles: list[discord.Role]
    vc_mod_roles: list[discord.Role]
    chat_mod_roles: list[discord.Role]
    jail_role: discord.Role | None
    jail_channel: discord.TextChannel | None
    punishments_channel: discord.TextChannel | None
    modlogs_channel: discord.TextChannel | None
    setup_complete: bool

    @property
    def all_configured(self) -> bool:
        return bool(
            self.mgmt_roles
            and self.vc_mod_roles
            and self.chat_mod_roles
            and self.jail_role is not None
            and self.jail_channel is not None
            and self.punishments_channel is not None
            and self.modlogs_channel is not None
        )


async def _collect_setup_status(
    bot: DhwaniBot, guild: discord.Guild
) -> SetupStatus:
    mgmt_ids = await bot.db.get_management_roles(guild.id)
    vc_mod_ids = await bot.db.get_vc_mod_roles(guild.id)
    chat_mod_ids = await bot.db.get_chat_mod_roles(guild.id)
    jail_role_id = await bot.db.get_jail_role_id(guild.id)
    jail_ch_id = await bot.db.get_jail_channel_id(guild.id)
    punish_ch_id = await bot.db.get_punishment_log_channel_id(guild.id)
    modlog_ch_id = await bot.db.get_mod_log_channel_id(guild.id)
    setup_complete = await bot.db.is_setup_complete(guild.id)

    def _valid_roles(ids: list[int]) -> list[discord.Role]:
        return [r for rid in ids if (r := guild.get_role(rid)) is not None]

    def _valid_text_channel(cid: int | None) -> discord.TextChannel | None:
        if cid is None:
            return None
        ch = guild.get_channel(cid)
        return ch if isinstance(ch, discord.TextChannel) else None

    return SetupStatus(
        mgmt_roles=_valid_roles(mgmt_ids),
        vc_mod_roles=_valid_roles(vc_mod_ids),
        chat_mod_roles=_valid_roles(chat_mod_ids),
        jail_role=guild.get_role(jail_role_id) if jail_role_id is not None else None,
        jail_channel=_valid_text_channel(jail_ch_id),
        punishments_channel=_valid_text_channel(punish_ch_id),
        modlogs_channel=_valid_text_channel(modlog_ch_id),
        setup_complete=setup_complete,
    )


class SetupView(discord.ui.View):
    """Interactive setup status card with Auto-Setup, Manual Complete, and Cancel."""

    def __init__(
        self,
        *,
        bot: DhwaniBot,
        guild: discord.Guild,
        invoker_id: int,
        status: SetupStatus,
    ) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.guild = guild
        self.invoker_id = invoker_id
        self.status = status
        self.message: discord.Message | None = None
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.auto_setup_button.disabled = self.status.all_configured
        self.complete_manual_button.disabled = not self.status.all_configured

    def _disable_all(self) -> None:
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True  # type: ignore[attr-defined]

    def build_status_embed(self) -> discord.Embed:
        s = self.status

        def _role_line(label: str, roles: list[discord.Role] | discord.Role | None) -> str:
            if isinstance(roles, list):
                if roles:
                    return f"✅ **{label}:** " + ", ".join(r.mention for r in roles[:4])
                return f"❌ **{label}:** Missing (`?config ...`)"
            if roles is not None:
                return f"✅ **{label}:** {roles.mention}"
            return f"❌ **{label}:** Missing (`?config jail-role @role`)"

        def _ch_line(label: str, ch: discord.TextChannel | None, cmd: str) -> str:
            if ch is not None:
                return f"✅ **{label}:** {ch.mention}"
            return f"❌ **{label}:** Missing (`?config {cmd} #channel`)"

        roles_block = "\n".join(
            [
                _role_line("Management Role", s.mgmt_roles),
                _role_line("VC Mod Role", s.vc_mod_roles),
                _role_line("Chat Mod Role", s.chat_mod_roles),
                _role_line("Jailed Role", s.jail_role),
            ]
        )
        channels_block = "\n".join(
            [
                _ch_line("Jail Channel", s.jail_channel, "jail"),
                _ch_line("Punishments Channel", s.punishments_channel, "punishments"),
                _ch_line("Mod Logs Channel", s.modlogs_channel, "modlogs"),
            ]
        )
        state_note = (
            "Setup is currently **complete**."
            if s.setup_complete
            else "Setup is **incomplete** — auto-create missing items or configure them manually with `?config`."
        )
        return info_embed(
            f"Dhwani Setup — {self.guild.name}",
            state_note,
            fields=[
                ("4 Core Roles", roles_block),
                ("3 Core Channels", channels_block),
            ],
            footer="Dhwani • Master Setup (120s)",
            guild_id=self.guild.id,
        )

    async def _check_invoker(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not For You",
                    f"Only <@{self.invoker_id}> can control this setup prompt.",
                    guild_id=self.guild.id,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return True

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass

    @discord.ui.button(
        label="Auto-Setup Missing Items",
        style=discord.ButtonStyle.success,
    )
    async def auto_setup_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_invoker(interaction):
            return

        guild = interaction.guild
        if guild is None:
            return

        me_perms = guild.me.guild_permissions
        if not (me_perms.manage_roles and me_perms.manage_channels):
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(
                    "Bot Missing Permissions",
                    "Dhwani needs **Manage Roles** and **Manage Channels** permissions for Auto-Setup.",
                    footer="Dhwani • Master Setup",
                    guild_id=guild.id,
                ),
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.stop()
            return

        await interaction.response.defer()
        status = await _collect_setup_status(self.bot, guild)
        created_notes: list[str] = []

        try:
            # 1. Create missing roles (Management > VC Mod > Chat Mod > Jailed).
            role_tiers: list[tuple[str, discord.Role, bool]] = []

            if status.mgmt_roles:
                mgmt_role = status.mgmt_roles[0]
                role_tiers.append(("mgmt", mgmt_role, False))
            else:
                mgmt_role = await guild.create_role(
                    name="Management",
                    permissions=discord.Permissions.none(),
                    reason="Dhwani Auto-Setup: Management role",
                )
                await self.bot.db.add_management_role(guild.id, mgmt_role.id)
                role_tiers.append(("mgmt", mgmt_role, True))
                created_notes.append(f"Created role {mgmt_role.mention} (**Management**)")

            if status.vc_mod_roles:
                vc_mod_role = status.vc_mod_roles[0]
                role_tiers.append(("vcmod", vc_mod_role, False))
            else:
                vc_mod_role = await guild.create_role(
                    name="VC Mod",
                    permissions=discord.Permissions.none(),
                    reason="Dhwani Auto-Setup: VC Mod role",
                )
                await self.bot.db.toggle_vc_mod_role(guild.id, vc_mod_role.id)
                role_tiers.append(("vcmod", vc_mod_role, True))
                created_notes.append(f"Created role {vc_mod_role.mention} (**VC Mod**)")

            if status.chat_mod_roles:
                chat_mod_role = status.chat_mod_roles[0]
                role_tiers.append(("chatmod", chat_mod_role, False))
            else:
                chat_mod_role = await guild.create_role(
                    name="Chat Mod",
                    permissions=discord.Permissions.none(),
                    reason="Dhwani Auto-Setup: Chat Mod role",
                )
                await self.bot.db.toggle_chat_mod_role(guild.id, chat_mod_role.id)
                role_tiers.append(("chatmod", chat_mod_role, True))
                created_notes.append(f"Created role {chat_mod_role.mention} (**Chat Mod**)")

            if status.jail_role is not None:
                jail_role = status.jail_role
                role_tiers.append(("jail", jail_role, False))
            else:
                jail_role = await guild.create_role(
                    name="Jailed",
                    permissions=discord.Permissions.none(),
                    reason="Dhwani Auto-Setup: Jailed role",
                )
                await self.bot.db.set_jail_role_id(guild.id, jail_role.id)
                role_tiers.append(("jail", jail_role, True))
                created_notes.append(f"Created role {jail_role.mention} (**Jailed**)")

            # Position newly created roles strictly below Dhwani in hierarchy order.
            positions: dict[discord.abc.Snowflake, int] = {}
            ceiling = guild.me.top_role.position
            for _, r_obj, was_created in role_tiers:
                if not was_created:
                    ceiling = min(ceiling, r_obj.position)
                else:
                    target_pos = max(1, ceiling - 1)
                    positions[r_obj] = target_pos
                    ceiling = target_pos

            if positions:
                try:
                    await guild.edit_role_positions(
                        positions=positions,
                        reason="Dhwani Auto-Setup: align role hierarchy",
                    )
                except discord.HTTPException:
                    logger.warning(
                        "Could not reorder newly created setup roles in guild %s.",
                        guild.id,
                        exc_info=True,
                    )

            # Collect all configured staff roles for private channel overwrites.
            fresh_status = await _collect_setup_status(self.bot, guild)
            staff_roles = list(
                {
                    r.id: r
                    for r in (
                        fresh_status.mgmt_roles
                        + fresh_status.vc_mod_roles
                        + fresh_status.chat_mod_roles
                    )
                }.values()
            )

            # 2. Create missing category & channels (#jail, #punishments, #modlogs).
            category: discord.CategoryChannel | None = discord.utils.find(
                lambda c: c.name.lower() in {"dhwani logs / moderation", "dhwani moderation"},
                guild.categories,
            )
            if category is None and (
                fresh_status.jail_channel is None
                or fresh_status.punishments_channel is None
                or fresh_status.modlogs_channel is None
            ):
                category = await guild.create_category(
                    name="Dhwani Logs / Moderation",
                    reason="Dhwani Auto-Setup: moderation category",
                )
                created_notes.append(f"Created category **{category.name}**")

            staff_only_overwrites: dict[
                discord.Role | discord.Member, discord.PermissionOverwrite
            ] = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    embed_links=True,
                    read_message_history=True,
                ),
            }
            for s_role in staff_roles:
                staff_only_overwrites[s_role] = discord.PermissionOverwrite(
                    view_channel=True,
                    read_message_history=True,
                )

            if fresh_status.punishments_channel is not None:
                punishments_ch = fresh_status.punishments_channel
            else:
                punishments_ch = await guild.create_text_channel(
                    name="punishments",
                    category=category,
                    overwrites=staff_only_overwrites,
                    reason="Dhwani Auto-Setup: punishment logs channel",
                )
                await self.bot.db.set_punishment_log_channel_id(
                    guild.id, punishments_ch.id
                )
                created_notes.append(f"Created channel {punishments_ch.mention}")

            if fresh_status.modlogs_channel is not None:
                modlogs_ch = fresh_status.modlogs_channel
            else:
                modlogs_ch = await guild.create_text_channel(
                    name="modlogs",
                    category=category,
                    overwrites=staff_only_overwrites,
                    reason="Dhwani Auto-Setup: mod logs channel",
                )
                await self.bot.db.set_mod_log_channel_id(guild.id, modlogs_ch.id)
                created_notes.append(f"Created channel {modlogs_ch.mention}")

            if fresh_status.jail_channel is not None:
                jail_ch = fresh_status.jail_channel
            else:
                jail_overwrites = dict(staff_only_overwrites)
                jail_overwrites[jail_role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                )
                jail_ch = await guild.create_text_channel(
                    name="jail",
                    category=category,
                    overwrites=jail_overwrites,
                    reason="Dhwani Auto-Setup: jail channel",
                )
                await self.bot.db.set_jail_channel_id(guild.id, jail_ch.id)
                created_notes.append(f"Created channel {jail_ch.mention}")

            # 3. Ensure @Jailed can view/talk in #jail and cannot view existing public channels.
            try:
                await jail_ch.set_permissions(
                    jail_role,
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    reason="Dhwani Auto-Setup: allow @Jailed in #jail",
                )
            except discord.HTTPException:
                pass

            excluded_ids = {jail_ch.id, punishments_ch.id, modlogs_ch.id}
            hidden_count = 0
            for ch in guild.channels:
                if isinstance(ch, discord.CategoryChannel) or ch.id in excluded_ids:
                    continue
                if ch.permissions_for(guild.default_role).view_channel:
                    try:
                        await ch.set_permissions(
                            jail_role,
                            view_channel=False,
                            reason="Dhwani Auto-Setup: hide public channel from @Jailed",
                        )
                        hidden_count += 1
                    except discord.HTTPException:
                        pass

            created_notes.append(
                f"Configured {jail_role.mention} isolation across **{hidden_count}** public channel(s)"
            )

            await self.bot.db.set_setup_complete(guild.id, True)
            self.status = await _collect_setup_status(self.bot, guild)
            self._disable_all()
            await interaction.edit_original_response(
                embed=success_embed(
                    "Auto-Setup Complete",
                    (
                        f"**{guild.name}** is now configured and ready to use **Dhwani**!\n\n"
                        + "\n".join(f"• {line}" for line in created_notes)
                    ),
                    footer="Dhwani • Master Setup",
                    guild_id=guild.id,
                ),
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.stop()
        except discord.HTTPException as exc:
            self._disable_all()
            await interaction.edit_original_response(
                embed=error_embed(
                    "Auto-Setup Failed",
                    f"Encountered a Discord error during setup: {exc}",
                    footer="Dhwani • Master Setup",
                    guild_id=guild.id,
                ),
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.stop()

    @discord.ui.button(
        label="Complete Setup Manually",
        style=discord.ButtonStyle.primary,
    )
    async def complete_manual_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_invoker(interaction):
            return
        guild = interaction.guild
        if guild is None:
            return

        fresh = await _collect_setup_status(self.bot, guild)
        if not fresh.all_configured:
            self.status = fresh
            self._sync_buttons()
            await interaction.response.edit_message(
                embed=self.build_status_embed(),
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await self.bot.db.set_setup_complete(guild.id, True)
        self.status = await _collect_setup_status(self.bot, guild)
        self._disable_all()
        await interaction.response.edit_message(
            embed=success_embed(
                "Setup Completed",
                f"All 4 core roles and 3 core channels are verified. **Dhwani** is now unlocked in **{guild.name}**!",
                footer="Dhwani • Master Setup",
                guild_id=guild.id,
            ),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.stop()

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.danger,
    )
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_invoker(interaction):
            return
        self._disable_all()
        await interaction.response.edit_message(
            embed=neutral_embed(
                "Setup Cancelled",
                "No setup changes were finalized. Run `?setup` again whenever you're ready.",
                footer="Dhwani • Master Setup",
                guild_id=self.guild.id,
            ),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.stop()


async def setup(bot: DhwaniBot) -> None:
    """Register ConfigCog with the bot."""
    await bot.add_cog(ConfigCog(bot))

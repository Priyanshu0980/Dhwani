"""Role configuration module (?config ...) backed by SQLite."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import send_error, send_info, send_neutral, send_success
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

        await send_info(
            ctx,
            f"Server Configuration — {guild.name}",
            "Strict hierarchy: **Dhwani > Management > Mod > Binded Perks**",
            fields=[
                ("Bot Admins", _format_inline_truncated(admin_items)),
                ("Management Roles", _format_inline_truncated(mgmt_items)),
                ("Mod Roles", _format_truncated(mod_items)),
                ("Binded Roles", _format_truncated(binded_items)),
                ("VC Mods", _format_inline_truncated(vc_mod_items)),
                ("Chat Mods", _format_inline_truncated(chat_mod_items)),
                ("Jail Role", jail_display),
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


async def setup(bot: DhwaniBot) -> None:
    """Register ConfigCog with the bot."""
    await bot.add_cog(ConfigCog(bot))

"""Unified tiered role management cog (?role group & interactive multi-select dropdown)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import (
    error_embed,
    info_embed,
    send_error,
    send_info,
    send_neutral,
    send_success,
    success_embed,
)
from utils.permissions import (
    can_assign_perk,
    check_perk_role_safety,
    is_management_member,
    is_server_or_bot_owner,
    is_staff_member,
)

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.roles")


class RoleAssignSelect(discord.ui.Select):
    """Multi-select dropdown listing roles the invoker can assign/remove."""

    def __init__(
        self,
        options: list[discord.SelectOption],
        preselected_ids: set[int],
    ) -> None:
        super().__init__(
            placeholder="Select roles to assign (unselect to remove)...",
            min_values=0,
            max_values=len(options),
            options=options,
        )
        self.preselected_ids = preselected_ids

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, RoleMenuView):
            return
        if interaction.user.id != view.invoker_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not Your Menu",
                    f"Only <@{view.invoker_id}> can interact with this role menu.",
                )
            )
            return

        view.selected_role_ids = {int(v) for v in self.values}
        await interaction.response.defer()


class RoleMenuView(discord.ui.View):
    """Interactive dropdown + Submit button for ?role @user."""

    def __init__(
        self,
        bot: DhwaniBot,
        guild_id: int,
        invoker_id: int,
        target_member_id: int,
        assignable_roles: list[tuple[str, discord.Role]],
        initial_assigned_ids: set[int],
    ) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.guild_id = guild_id
        self.invoker_id = invoker_id
        self.target_member_id = target_member_id
        self.assignable_roles = assignable_roles
        self.selected_role_ids: set[int] = set(initial_assigned_ids)

        options: list[discord.SelectOption] = []
        for label, role in assignable_roles[:25]:
            has_role = role.id in initial_assigned_ids
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    value=str(role.id),
                    description=(
                        f"@{role.name} • Currently assigned"
                        if has_role
                        else f"@{role.name} • Not assigned"
                    )[:100],
                    default=has_role,
                )
            )

        self.select_menu = RoleAssignSelect(options, initial_assigned_ids)
        self.add_item(self.select_menu)

    def _disable_all(self) -> None:
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True  # type: ignore[attr-defined]

    @discord.ui.button(label="Submit", style=discord.ButtonStyle.success, row=1)
    async def submit_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not Your Menu",
                    f"Only <@{self.invoker_id}> can submit these role changes.",
                )
            )
            return

        guild = interaction.guild
        if guild is None:
            return
        target_member = guild.get_member(self.target_member_id)
        if target_member is None:
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(
                    "Member Left",
                    "That member is no longer in this server.",
                    footer="Dhwani • Role Manager",
                ),
                view=self,
            )
            self.stop()
            return

        if not guild.me.guild_permissions.manage_roles:
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(
                    "Bot Missing Permission",
                    "Dhwani needs the **Manage Roles** permission in this server.",
                    footer="Dhwani • Role Manager",
                ),
                view=self,
            )
            self.stop()
            return

        current_member_role_ids = {r.id for r in target_member.roles}
        to_add: list[discord.Role] = []
        to_remove: list[discord.Role] = []
        skipped: list[str] = []

        for label, role in self.assignable_roles[:25]:
            fresh_role = guild.get_role(role.id)
            if fresh_role is None:
                continue
            should_have = fresh_role.id in self.selected_role_ids
            currently_has = fresh_role.id in current_member_role_ids
            if should_have == currently_has:
                continue

            safe, reason = check_perk_role_safety(guild, fresh_role)
            if not safe:
                skipped.append(f"{fresh_role.mention} ({reason})")
                continue

            if should_have:
                to_add.append(fresh_role)
            else:
                to_remove.append(fresh_role)

        if not to_add and not to_remove and not skipped:
            self._disable_all()
            await interaction.response.edit_message(
                embed=info_embed(
                    "No Changes Made",
                    f"{target_member.mention}'s roles are unchanged.",
                    footer="Dhwani • Role Manager",
                ),
                view=self,
            )
            self.stop()
            return

        audit_reason = f"Interactive role menu submitted by {interaction.user} ({interaction.user.id})"
        try:
            if to_add:
                await target_member.add_roles(*to_add, reason=audit_reason)
            if to_remove:
                await target_member.remove_roles(*to_remove, reason=audit_reason)
        except discord.Forbidden:
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(
                    "Permission Error",
                    "Discord rejected the role update. Check Dhwani's role position.",
                    footer="Dhwani • Role Manager",
                ),
                view=self,
            )
            self.stop()
            return
        except discord.HTTPException as exc:
            logger.exception("Failed interactive role update for %s", target_member.id)
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(
                    "Discord API Error",
                    f"Role update failed: {exc}",
                    footer="Dhwani • Role Manager",
                ),
                view=self,
            )
            self.stop()
            return

        summary_lines: list[str] = [f"Updated roles for {target_member.mention}:"]
        if to_add:
            summary_lines.append("**Added:** " + ", ".join(r.mention for r in to_add))
        if to_remove:
            summary_lines.append("**Removed:** " + ", ".join(r.mention for r in to_remove))
        if skipped:
            summary_lines.append("**Skipped:** " + "; ".join(skipped))

        self._disable_all()
        await interaction.response.edit_message(
            embed=success_embed(
                "Roles Updated",
                "\n".join(summary_lines),
                footer=f"Dhwani • Updated by {interaction.user.display_name}",
            ),
            view=self,
        )
        self.stop()


class RolesCog(commands.Cog, name="Roles"):
    """Unified ?role command group with tiered permissions and interactive menu."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def _role_name_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild_id is None:
            return []
        entries = await self.bot.db.get_perk_roles_detailed(interaction.guild_id)
        needle = current.strip().lower()
        choices = [
            app_commands.Choice(name=e.alias_name[:100], value=e.alias_name[:100])
            for e in entries
            if needle in e.alias_name.lower()
        ]
        return choices[:25]

    async def _collect_assignable_roles(
        self, guild: discord.Guild, invoker: discord.Member
    ) -> list[tuple[str, discord.Role]]:
        """Collect all bound perk roles (and Staff roles for Management+) invoker may assign."""
        entries = await self.bot.db.get_perk_roles_detailed(guild.id)
        result: list[tuple[str, discord.Role]] = []
        seen_role_ids: set[int] = set()

        for entry in entries:
            if not await can_assign_perk(self.bot, guild, invoker, entry):
                continue
            role = guild.get_role(entry.role_id)
            if role is None or role.id in seen_role_ids:
                continue
            safe, _ = check_perk_role_safety(guild, role)
            if not safe:
                continue
            seen_role_ids.add(role.id)
            result.append((entry.alias_name, role))

        if await is_management_member(self.bot, guild, invoker):
            for staff_rid in await self.bot.db.get_staff_roles(guild.id):
                if staff_rid in seen_role_ids:
                    continue
                staff_role = guild.get_role(staff_rid)
                if staff_role is None:
                    continue
                if guild.me.top_role <= staff_role or staff_role.is_default() or staff_role.managed:
                    continue
                seen_role_ids.add(staff_role.id)
                result.append((f"Staff: {staff_role.name}", staff_role))

        return result[:25]

    async def _modify_bound_or_staff_role(
        self,
        ctx: commands.Context[DhwaniBot],
        name: str,
        member: discord.Member,
        action: Literal["add", "remove"],
    ) -> None:
        guild = ctx.guild
        if guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(ctx, "Server Only", "This command can only be used inside a server.")
            return

        if not await is_staff_member(self.bot, guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "You need a configured **Staff Role**, **Management Role**, **Bot Admin**, or **Server Owner** status.",
                footer="Dhwani • Role Manager",
            )
            return

        clean_name = name.strip()
        target_role: discord.Role | None = None
        display_label = clean_name

        perk_entry = await self.bot.db.get_perk_role_entry(guild.id, clean_name)
        if perk_entry is not None:
            if not await can_assign_perk(self.bot, guild, ctx.author, perk_entry):
                await send_error(
                    ctx,
                    "Tier Restricted",
                    f"Your staff tier is not authorized to manage `{perk_entry.alias_name}`.",
                    footer="Dhwani • Role Manager",
                )
                return
            target_role = guild.get_role(perk_entry.role_id)
            display_label = perk_entry.alias_name
        elif await is_management_member(self.bot, guild, ctx.author):
            # Allow Management / Owner to grant/revoke configured Staff roles by name or mention.
            raw_rid = clean_name.strip("<@&>")
            for staff_rid in await self.bot.db.get_staff_roles(guild.id):
                sr = guild.get_role(staff_rid)
                if sr and (
                    sr.name.lower() == clean_name.lower()
                    or (raw_rid.isdigit() and int(raw_rid) == sr.id)
                ):
                    target_role = sr
                    display_label = sr.name
                    break

        if target_role is None:
            await send_error(
                ctx,
                "Role Not Found",
                f"Could not find a bound role named `{clean_name}` in **{guild.name}**.",
                footer="Dhwani • Role Manager",
            )
            return

        if not guild.me.guild_permissions.manage_roles:
            await send_error(
                ctx,
                "Bot Missing Permission",
                "Dhwani needs the **Manage Roles** permission in this server.",
                footer="Dhwani • Role Manager",
            )
            return

        if perk_entry is not None:
            safe, safety_reason = check_perk_role_safety(guild, target_role)
            if not safe:
                await send_error(
                    ctx,
                    "Role Blocked",
                    safety_reason or "This role cannot be modified by Dhwani.",
                    footer="Dhwani • Role Manager",
                )
                return
        elif guild.me.top_role <= target_role:
            await send_error(
                ctx,
                "Role Hierarchy Conflict",
                f"Dhwani's highest role ({guild.me.top_role.mention}) must be above {target_role.mention}.",
                footer="Dhwani • Role Manager",
            )
            return

        has_role = target_role in member.roles
        if action == "add" and has_role:
            await send_error(
                ctx,
                "Already Assigned",
                f"{member.mention} already has {target_role.mention}.",
                footer="Dhwani • Role Manager",
            )
            return
        if action == "remove" and not has_role:
            await send_error(
                ctx,
                "Role Not Present",
                f"{member.mention} does not have {target_role.mention}.",
                footer="Dhwani • Role Manager",
            )
            return

        reason = f"Role '{display_label}' {action}ed by {ctx.author} ({ctx.author.id})"
        try:
            if action == "add":
                await member.add_roles(target_role, reason=reason)
            else:
                await member.remove_roles(target_role, reason=reason)
        except discord.Forbidden:
            await send_error(
                ctx,
                "Permission Error",
                f"Discord rejected the role update for {target_role.mention}. Check Dhwani's role position.",
                footer="Dhwani • Role Manager",
            )
            return
        except discord.HTTPException as exc:
            logger.exception("Failed to %s role %s for %s", action, target_role.id, member.id)
            await send_error(
                ctx,
                "Discord API Error",
                f"Could not update role: {exc}",
                footer="Dhwani • Role Manager",
            )
            return

        title = "Role Added" if action == "add" else "Role Removed"
        verb = "added to" if action == "add" else "removed from"
        await send_success(
            ctx,
            title,
            f"{target_role.mention} (`{display_label}`) has been **{verb}** {member.mention}.",
            footer=f"Dhwani • Staff: {ctx.author.display_name}",
        )

    # ------------------------------------------------------------------
    # Unified ?role Command Group (+ Interactive ?role @user)
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="role",
        description="Tiered role management and interactive role menu.",
        fallback="menu",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to open the interactive role dropdown for.")
    async def role_group(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member | None = None,
    ) -> None:
        """Open the interactive role dropdown for @member, or show ?role help."""
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return

        if member is None:
            prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
            p = prefixes[0]
            await send_info(
                ctx,
                "Role Commands",
                (
                    f"`{p}role @user` — Open interactive multi-select role menu\n"
                    f"`{p}role add <name> @user` • `{p}role remove <name> @user`\n"
                    f"`{p}role list [@staff_role]`\n"
                    f"`{p}role set <name> @role [@staff_role]` • `{p}role delete <name>`\n"
                    f"`{p}role staff @role` • `{p}role management @role` • `{p}role bot-admin @user`"
                ),
                footer="Dhwani • Role Manager",
            )
            return

        if not await is_staff_member(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "You need a configured **Staff Role**, **Management Role**, **Bot Admin**, or **Server Owner** status.",
                footer="Dhwani • Role Manager",
            )
            return

        assignable = await self._collect_assignable_roles(ctx.guild, ctx.author)
        if not assignable:
            await send_error(
                ctx,
                "No Assignable Roles",
                "There are no assignable roles configured for your tier (or Dhwani's role is below them). Use `role set` first.",
                footer="Dhwani • Role Manager",
            )
            return

        member_role_ids = {r.id for r in member.roles}
        initial_assigned = {r.id for _, r in assignable if r.id in member_role_ids}
        view = RoleMenuView(
            bot=self.bot,
            guild_id=ctx.guild.id,
            invoker_id=ctx.author.id,
            target_member_id=member.id,
            assignable_roles=assignable,
            initial_assigned_ids=initial_assigned,
        )

        current_text = (
            ", ".join(r.mention for _, r in assignable if r.id in initial_assigned)
            or "None"
        )
        await ctx.send(
            embed=info_embed(
                f"Manage Roles — {member.display_name}",
                (
                    f"Select roles below for {member.mention} and click **Submit**.\n"
                    f"**Currently held:** {current_text}"
                ),
                footer=f"Dhwani • Requested by {ctx.author.display_name}",
            ),
            view=view,
        )

    @role_group.command(
        name="bot-admin",
        description="Toggle Bot Admin status for a user (Owner only).",
    )
    @app_commands.describe(user="User to toggle as a Dhwani Bot Admin.")
    async def role_bot_admin(
        self, ctx: commands.Context[DhwaniBot], user: discord.Member
    ) -> None:
        if ctx.guild is None:
            return
        if not await is_server_or_bot_owner(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Owner Only",
                "Only the **Server Owner** (or **Bot Owner**) can assign Bot Admins.",
                footer="Dhwani • Role Manager",
            )
            return
        if user.bot:
            await send_error(
                ctx,
                "Invalid User",
                "Bots cannot be added as Bot Admins.",
                footer="Dhwani • Role Manager",
            )
            return

        added = await self.bot.db.toggle_bot_admin(ctx.guild.id, user.id)
        if added:
            await send_success(
                ctx,
                "Bot Admin Added",
                f"{user.mention} now has **Bot Admin** access in **{ctx.guild.name}**.",
                footer="Dhwani • Role Manager",
            )
        else:
            await send_neutral(
                ctx,
                "Bot Admin Removed",
                f"Revoked **Bot Admin** access from {user.mention}.",
                footer="Dhwani • Role Manager",
            )

    @role_group.command(
        name="management",
        description="Toggle a role as a Management role (Owner only).",
    )
    @app_commands.describe(role="Role to toggle as Management.")
    async def role_management(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if ctx.guild is None:
            return
        if not await is_server_or_bot_owner(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Owner Only",
                "Only the **Server Owner** (or **Bot Owner**) can assign Management roles.",
                footer="Dhwani • Role Manager",
            )
            return
        if role.is_default():
            await send_error(
                ctx,
                "Invalid Role",
                "`@everyone` cannot be configured as a Management role.",
                footer="Dhwani • Role Manager",
            )
            return

        added = await self.bot.db.toggle_management_role(ctx.guild.id, role.id)
        if added:
            await send_success(
                ctx,
                "Management Role Added",
                f"{role.mention} can now manage Staff roles and all perk roles in **{ctx.guild.name}**.",
                footer="Dhwani • Role Manager",
            )
        else:
            await send_neutral(
                ctx,
                "Management Role Removed",
                f"Removed {role.mention} from Management roles.",
                footer="Dhwani • Role Manager",
            )

    @role_group.command(
        name="staff",
        description="Toggle a role as a Staff role (Owner / Management).",
    )
    @app_commands.describe(role="Role to toggle as Staff.")
    async def role_staff(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return
        if not await is_management_member(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only the **Server Owner**, **Bot Admins**, or **Management Roles** can manage Staff roles.",
                footer="Dhwani • Role Manager",
            )
            return
        if role.is_default():
            await send_error(
                ctx,
                "Invalid Role",
                "`@everyone` cannot be configured as a Staff role.",
                footer="Dhwani • Role Manager",
            )
            return

        added = await self.bot.db.toggle_staff_role(ctx.guild.id, role.id)
        if added:
            await send_success(
                ctx,
                "Staff Role Added",
                f"{role.mention} is now an authorized **Staff** role in **{ctx.guild.name}**.",
                footer="Dhwani • Role Manager",
            )
        else:
            await send_neutral(
                ctx,
                "Staff Role Removed",
                f"Removed {role.mention} from Staff roles.",
                footer="Dhwani • Role Manager",
            )

    @role_group.command(
        name="set",
        description="Bind an assignable role to a short name (optionally scoped to a staff role).",
    )
    @app_commands.describe(
        name="Short alias name (e.g. media, gif, react, spam-wl).",
        role="The Discord role to bind.",
        staff_role="Optional specific Staff role allowed to assign this (defaults to all Staff).",
    )
    async def role_set(
        self,
        ctx: commands.Context[DhwaniBot],
        name: str,
        role: discord.Role,
        staff_role: discord.Role | None = None,
    ) -> None:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return
        if not await is_management_member(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only **Management**, **Bot Admins**, or the **Server Owner** can bind roles.",
                footer="Dhwani • Role Manager",
            )
            return

        clean_name = name.strip().lower()
        if not clean_name or len(clean_name) > 40 or any(ch.isspace() for ch in clean_name):
            await send_error(
                ctx,
                "Invalid Alias",
                "Role alias must be 1–40 characters with no spaces (e.g. `media`, `spam-wl`).",
                footer="Dhwani • Role Manager",
            )
            return

        safe, reason = check_perk_role_safety(ctx.guild, role)
        if not safe:
            await send_error(
                ctx,
                "This role can't be added.",
                reason or "This role can't be added.",
                footer="Dhwani • Role Manager",
            )
            return

        if staff_role is not None and staff_role.is_default():
            await send_error(
                ctx,
                "Invalid Staff Scope",
                "`@everyone` cannot be used as a staff scope.",
                footer="Dhwani • Role Manager",
            )
            return

        staff_scope_id = staff_role.id if staff_role else None
        created = await self.bot.db.upsert_perk_role(
            ctx.guild.id, clean_name, role.id, staff_scope_id
        )
        verb = "Bound" if created else "Updated"
        scope_label = staff_role.mention if staff_role else "All Staff roles"
        await send_success(
            ctx,
            f"Role {verb}",
            f"{verb} `{clean_name}` -> {role.mention}\n**Allowed Staff Scope:** {scope_label}",
            footer="Dhwani • Role Manager",
        )

    @role_group.command(
        name="delete",
        description="Unbind a previously configured role alias.",
    )
    @app_commands.describe(name="The bound role alias to remove.")
    @app_commands.autocomplete(name=_role_name_autocomplete)
    async def role_delete(
        self, ctx: commands.Context[DhwaniBot], name: str
    ) -> None:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return
        if not await is_management_member(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only **Management**, **Bot Admins**, or the **Server Owner** can delete role bindings.",
                footer="Dhwani • Role Manager",
            )
            return

        removed = await self.bot.db.remove_perk_role(ctx.guild.id, name.strip().lower())
        if removed:
            await send_success(
                ctx,
                "Binding Removed",
                f"Removed bound role alias `{name.strip().lower()}`.",
                footer="Dhwani • Role Manager",
            )
        else:
            await send_error(
                ctx,
                "Not Found",
                f"No bound role named `{name.strip().lower()}` exists.",
                footer="Dhwani • Role Manager",
            )

    @role_group.command(
        name="add",
        description="Assign a bound role to a member.",
    )
    @app_commands.describe(
        name="Bound role alias (or Staff role name for Management).",
        member="Member to receive the role.",
    )
    @app_commands.autocomplete(name=_role_name_autocomplete)
    async def role_add(
        self,
        ctx: commands.Context[DhwaniBot],
        name: str,
        member: discord.Member,
    ) -> None:
        await self._modify_bound_or_staff_role(ctx, name, member, "add")

    @role_group.command(
        name="remove",
        description="Remove a bound role from a member.",
    )
    @app_commands.describe(
        name="Bound role alias (or Staff role name for Management).",
        member="Member to remove the role from.",
    )
    @app_commands.autocomplete(name=_role_name_autocomplete)
    async def role_remove(
        self,
        ctx: commands.Context[DhwaniBot],
        name: str,
        member: discord.Member,
    ) -> None:
        await self._modify_bound_or_staff_role(ctx, name, member, "remove")

    @role_group.command(
        name="list",
        description="List bound roles that a specific staff role (or all staff) can assign.",
    )
    @app_commands.describe(
        staff_role="Optional staff role to filter assignable roles by."
    )
    async def role_list(
        self,
        ctx: commands.Context[DhwaniBot],
        staff_role: discord.Role | None = None,
    ) -> None:
        if ctx.guild is None:
            return
        entries = await self.bot.db.get_perk_roles_detailed(
            ctx.guild.id, staff_role_id=staff_role.id if staff_role else None
        )
        if not entries:
            scope = f" for {staff_role.mention}" if staff_role else ""
            await send_info(
                ctx,
                "Bound Roles",
                f"No assignable roles are configured{scope} yet. Use `role set <name> @role`.",
                footer="Dhwani • Role Manager",
            )
            return

        lines: list[str] = []
        for entry in entries:
            role = ctx.guild.get_role(entry.role_id)
            role_disp = role.mention if role else f"`Deleted ({entry.role_id})`"
            if entry.staff_role_id:
                sr = ctx.guild.get_role(entry.staff_role_id)
                scope_disp = sr.mention if sr else f"`Staff {entry.staff_role_id}`"
            else:
                scope_disp = "All Staff"
            lines.append(f"• `{entry.alias_name}` -> {role_disp} *({scope_disp})*")

        title = (
            f"Assignable Roles ({staff_role.name})"
            if staff_role
            else f"Assignable Roles — {ctx.guild.name}"
        )
        await send_info(
            ctx,
            title,
            "\n".join(lines),
            footer=f"Dhwani • {len(entries)} role(s) bound",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register the RolesCog with the bot."""
    await bot.add_cog(RolesCog(bot))

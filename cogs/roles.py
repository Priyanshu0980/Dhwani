"""Member-facing role toggles (?<bind_name> @user) and ?role add/remove dropdowns."""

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
    send_success,
    success_embed,
)
from utils.logging_hooks import log_role_action
from utils.permissions import (
    check_perk_role_safety,
    get_member_mod_role_ids,
    is_management_member,
)

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.roles")


class RoleActionSelect(discord.ui.Select):
    """Multi-select dropdown listing roles available to add or remove."""

    def __init__(
        self,
        options: list[discord.SelectOption],
        mode: Literal["add", "remove"],
    ) -> None:
        verb = "add" if mode == "add" else "remove"
        super().__init__(
            placeholder=f"Select role(s) to {verb}...",
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, RoleActionView):
            return
        if interaction.user.id != view.invoker_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not Your Menu",
                    f"Only <@{view.invoker_id}> can interact with this menu.",
                ),
                ephemeral=True,
            )
            return

        view.selected_role_ids = {int(v) for v in self.values}
        await interaction.response.defer()


class RoleActionView(discord.ui.View):
    """Interactive multi-select dropdown + Submit button for ?role add/remove @user."""

    def __init__(
        self,
        bot: DhwaniBot,
        guild_id: int,
        invoker_id: int,
        target_member_id: int,
        mode: Literal["add", "remove"],
        candidates: list[tuple[str, discord.Role]],
    ) -> None:
        super().__init__(timeout=60)
        self.bot = bot
        self.guild_id = guild_id
        self.invoker_id = invoker_id
        self.target_member_id = target_member_id
        self.mode = mode
        self.candidates = candidates[:25]
        self.selected_role_ids: set[int] = set()
        self.message: discord.Message | None = None

        options = [
            discord.SelectOption(
                label=label[:100],
                value=str(role.id),
                description=f"@{role.name}"[:100],
            )
            for label, role in self.candidates
        ]
        self.add_item(RoleActionSelect(options, mode))

    def _disable_all(self) -> None:
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True  # type: ignore[attr-defined]

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Submit", style=discord.ButtonStyle.success, row=1)
    async def submit_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not Your Menu",
                    f"Only <@{self.invoker_id}> can submit these role changes.",
                ),
                ephemeral=True,
            )
            return

        if not self.selected_role_ids:
            await interaction.response.send_message(
                embed=error_embed(
                    "No Roles Selected",
                    "Pick at least one role from the dropdown before clicking **Submit**.",
                ),
                ephemeral=True,
            )
            return

        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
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

        member_role_ids = {r.id for r in target_member.roles}
        roles_to_apply: list[discord.Role] = []
        skipped: list[str] = []

        for _, role in self.candidates:
            if role.id not in self.selected_role_ids:
                continue
            fresh = guild.get_role(role.id)
            if fresh is None:
                continue
            safe, reason = check_perk_role_safety(guild, fresh)
            if not safe:
                skipped.append(f"{fresh.mention} ({reason})")
                continue
            if self.mode == "add" and fresh.id not in member_role_ids:
                roles_to_apply.append(fresh)
            elif self.mode == "remove" and fresh.id in member_role_ids:
                roles_to_apply.append(fresh)

        if not roles_to_apply:
            self._disable_all()
            msg = (
                "No eligible roles were modified."
                if not skipped
                else "Skipped roles: " + "; ".join(skipped)
            )
            await interaction.response.edit_message(
                embed=info_embed("No Changes Applied", msg, footer="Dhwani • Role Manager"),
                view=self,
            )
            self.stop()
            return

        audit_reason = f"Role {self.mode} menu by {interaction.user} ({interaction.user.id})"
        try:
            if self.mode == "add":
                await target_member.add_roles(*roles_to_apply, reason=audit_reason)
                added, removed = roles_to_apply, []
            else:
                await target_member.remove_roles(*roles_to_apply, reason=audit_reason)
                added, removed = [], roles_to_apply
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
            logger.exception("Interactive role %s failed for %s", self.mode, target_member.id)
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

        await log_role_action(
            guild,
            interaction.user,
            target_member,
            added_roles=added,
            removed_roles=removed,
            source_command=f"role {self.mode}",
            db=self.bot.db,
        )

        verb = "Added" if self.mode == "add" else "Removed"
        prep = "to" if self.mode == "add" else "from"
        desc = f"**{verb} {prep} {target_member.mention}:** " + ", ".join(
            r.mention for r in roles_to_apply
        )
        if skipped:
            desc += "\n**Skipped:** " + "; ".join(skipped)

        self._disable_all()
        result_embed_fn = success_embed if self.mode == "add" else error_embed
        await interaction.response.edit_message(
            embed=result_embed_fn(
                f"Roles {verb}",
                desc,
                footer=f"Dhwani • Staff: {interaction.user.display_name}",
                guild_id=guild.id,
            ),
            view=self,
        )
        self.stop()


class RolesCog(commands.Cog, name="Roles"):
    """Tiered dynamic toggle commands (?<bind_name> @user) and ?role add/remove."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def _collect_manageable_roles(
        self, guild: discord.Guild, invoker: discord.Member
    ) -> list[tuple[str, discord.Role]]:
        """Collect all Mod and/or Binded roles that invoker is authorized to manage."""
        is_mgmt = await is_management_member(self.bot, guild, invoker)
        items: list[tuple[str, discord.Role]] = []
        seen_ids: set[int] = set()

        if is_mgmt:
            mod_entries = await self.bot.db.get_mod_roles(guild.id)
            for entry in mod_entries:
                role = guild.get_role(entry.role_id)
                if role is None or role.id in seen_ids:
                    continue
                safe, _ = check_perk_role_safety(guild, role)
                if not safe:
                    continue
                seen_ids.add(role.id)
                items.append((f"[Mod] {entry.bind_name} (@{role.name})", role))

            binded_entries = await self.bot.db.get_binded_roles(guild.id)
        else:
            held_mod_ids = await get_member_mod_role_ids(self.bot, guild, invoker)
            if not held_mod_ids:
                return []
            binded_entries = await self.bot.db.get_mod_allowed_binded_roles(
                guild.id, held_mod_ids
            )

        for entry in binded_entries:
            role = guild.get_role(entry.role_id)
            if role is None or role.id in seen_ids:
                continue
            safe, _ = check_perk_role_safety(guild, role)
            if not safe:
                continue
            seen_ids.add(role.id)
            items.append((f"{entry.bind_name} (@{role.name})", role))

        return items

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

    async def _toggle_role_via_bind(
        self,
        message: discord.Message,
        guild: discord.Guild,
        invoker: discord.Member,
        target_member: discord.Member,
        role_id: int,
        bind_name: str,
        source_cmd: str,
    ) -> None:
        target_role = guild.get_role(role_id)
        if target_role is None:
            await send_error(
                message.channel,
                "Role Not Found",
                f"The role bound to `{bind_name}` (`{role_id}`) no longer exists in **{guild.name}**.",
                footer="Dhwani • Role Manager",
            )
            return

        if not guild.me.guild_permissions.manage_roles:
            await send_error(
                message.channel,
                "Bot Missing Permission",
                "Dhwani needs the **Manage Roles** permission in this server.",
                footer="Dhwani • Role Manager",
            )
            return

        safe, safety_reason = check_perk_role_safety(guild, target_role)
        if not safe:
            await send_error(
                message.channel,
                "Role Blocked",
                safety_reason or "This role cannot be modified by Dhwani.",
                footer="Dhwani • Role Manager",
            )
            return

        has_role = target_role in target_member.roles
        reason = f"Dynamic toggle '{bind_name}' by {invoker} ({invoker.id})"
        try:
            if has_role:
                await target_member.remove_roles(target_role, reason=reason)
                added, removed = [], [target_role]
                title = "Role Removed"
                verb = "removed from"
            else:
                await target_member.add_roles(target_role, reason=reason)
                added, removed = [target_role], []
                title = "Role Added"
                verb = "added to"
        except discord.Forbidden:
            await send_error(
                message.channel,
                "Permission Error",
                f"Discord rejected the role update for {target_role.mention}. Check Dhwani's role position.",
                footer="Dhwani • Role Manager",
            )
            return
        except discord.HTTPException as exc:
            logger.exception("Toggle role %s failed for %s", target_role.id, target_member.id)
            await send_error(
                message.channel,
                "Discord API Error",
                f"Could not update role: {exc}",
                footer="Dhwani • Role Manager",
            )
            return

        await log_role_action(
            guild,
            invoker,
            target_member,
            added_roles=added,
            removed_roles=removed,
            source_command=source_cmd,
            db=self.bot.db,
        )

        sender = send_error if has_role else send_success
        await sender(
            message.channel,
            title,
            f"{target_role.mention} (`{bind_name}`) has been **{verb}** {target_member.mention}.",
            footer=f"Dhwani • Staff: {invoker.display_name}",
        )

    # ------------------------------------------------------------------
    # Dynamic ?<bind_name> @user Listener (Mod & Binded Roles)
    # ------------------------------------------------------------------

    @commands.Cog.listener("on_message")
    async def handle_dynamic_role_toggle(self, message: discord.Message) -> None:
        """Listen for ?<mod-bind-name> @user and ?<perk-bind-name> @user toggles."""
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

        # Built-in bot commands & aliases always take priority over dynamic binds.
        if alias in self.bot.all_commands:
            return

        guild = message.guild
        invoker = message.author
        is_mgmt = await is_management_member(self.bot, guild, invoker)

        # 1. Check Mod role bind name (Owner / Admins / Management only).
        mod_entry = await self.bot.db.get_mod_role_by_name(guild.id, alias)
        if mod_entry is not None:
            if not is_mgmt:
                await send_error(
                    message.channel,
                    "Permission Denied",
                    "Only the **Server Owner**, **Server Administrators**, or **Management Roles** can toggle Mod roles.",
                    footer="Dhwani • Role Manager",
                )
                return

            target_member = await self._resolve_target_member(
                guild, message, parts[1:]
            )
            if target_member is None:
                await send_error(
                    message.channel,
                    "Missing Member",
                    f"Mention a valid member: `{matched_prefix}{mod_entry.bind_name} @user`",
                    footer="Dhwani • Role Manager",
                )
                return

            await self._toggle_role_via_bind(
                message,
                guild,
                invoker,
                target_member,
                mod_entry.role_id,
                mod_entry.bind_name,
                f"{matched_prefix}{mod_entry.bind_name}",
            )
            return

        # 2. Check Binded perk role bind name (Management+ OR mapped Mod role).
        binded_entry = await self.bot.db.get_binded_role_by_name(guild.id, alias)
        if binded_entry is None:
            return

        if not is_mgmt:
            held_mod_ids = await get_member_mod_role_ids(self.bot, guild, invoker)
            allowed_binded = await self.bot.db.get_mod_allowed_binded_roles(
                guild.id, held_mod_ids
            )
            if not any(b.role_id == binded_entry.role_id for b in allowed_binded):
                await send_error(
                    message.channel,
                    "Permission Denied",
                    f"You are not authorized to assign `{binded_entry.bind_name}`.",
                    footer="Dhwani • Role Manager",
                )
                return

        target_member = await self._resolve_target_member(guild, message, parts[1:])
        if target_member is None:
            await send_error(
                message.channel,
                "Missing Member",
                f"Mention a valid member: `{matched_prefix}{binded_entry.bind_name} @user`",
                footer="Dhwani • Role Manager",
            )
            return

        await self._toggle_role_via_bind(
            message,
            guild,
            invoker,
            target_member,
            binded_entry.role_id,
            binded_entry.bind_name,
            f"{matched_prefix}{binded_entry.bind_name}",
        )

    # ------------------------------------------------------------------
    # Interactive Dropdown Commands (?role add @user & ?role remove @user)
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="role",
        description="Assign or remove roles using an interactive dropdown menu.",
    )
    @commands.guild_only()
    async def role_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.invoked_subcommand is not None or ctx.guild is None:
            return
        prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
        p = prefixes[0]
        await send_info(
            ctx,
            "Role Assignment Commands",
            (
                f"`{p}role add @user` — Open a dropdown of roles you can add to `@user`\n"
                f"`{p}role remove @user` — Open a dropdown of roles you can remove from `@user`\n"
                f"`{p}<bind_name> @user` — Instantly toggle a bound role on `@user`"
            ),
            footer="Dhwani • Role Manager",
        )

    @role_group.command(
        name="add",
        description="Open a multi-select menu to add authorized roles to a member.",
    )
    @app_commands.describe(member="The member to add roles to.")
    async def role_add(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        await self._open_role_menu(ctx, member, mode="add")

    @role_group.command(
        name="remove",
        description="Open a multi-select menu to remove authorized roles from a member.",
    )
    @app_commands.describe(member="The member to remove roles from.")
    async def role_remove(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        await self._open_role_menu(ctx, member, mode="remove")

    async def _open_role_menu(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        *,
        mode: Literal["add", "remove"],
    ) -> None:
        guild = ctx.guild
        if guild is None or not isinstance(ctx.author, discord.Member):
            return

        manageable = await self._collect_manageable_roles(guild, ctx.author)
        if not manageable:
            await send_error(
                ctx,
                "Permission Denied",
                "You do not have permission to manage any roles (or none are configured for your tier).",
                footer="Dhwani • Role Manager",
            )
            return

        member_role_ids = {r.id for r in member.roles}
        if mode == "add":
            candidates = [
                (label, role)
                for label, role in manageable
                if role.id not in member_role_ids
            ]
            empty_msg = f"{member.mention} already has every role you are authorized to assign."
            title = f"Add Roles — {member.display_name}"
            desc = f"Select role(s) to **add** to {member.mention}, then click **Submit**."
        else:
            candidates = [
                (label, role)
                for label, role in manageable
                if role.id in member_role_ids
            ]
            empty_msg = f"{member.mention} does not hold any roles you are authorized to remove."
            title = f"Remove Roles — {member.display_name}"
            desc = f"Select role(s) to **remove** from {member.mention}, then click **Submit**."

        if not candidates:
            await send_info(ctx, "No Roles Available", empty_msg, footer="Dhwani • Role Manager")
            return

        view = RoleActionView(
            bot=self.bot,
            guild_id=guild.id,
            invoker_id=ctx.author.id,
            target_member_id=member.id,
            mode=mode,
            candidates=candidates,
        )
        sent = await ctx.send(
            embed=info_embed(
                title,
                desc,
                footer=f"Dhwani • Requested by {ctx.author.display_name}",
            ),
            view=view,
        )
        view.message = sent


async def setup(bot: DhwaniBot) -> None:
    """Register RolesCog with the bot."""
    await bot.add_cog(RolesCog(bot))

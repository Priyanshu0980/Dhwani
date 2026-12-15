"""Chat moderation, warnings, timeouts, role-saving jails, purge, cases, history, and channel locks."""

from __future__ import annotations

import datetime
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.duration import format_expiry, split_duration_and_reason
from utils.embeds import (
    error_embed,
    info_embed,
    send_error,
    send_info,
    send_success,
)
from utils.logging_hooks import log_chat_mod_action, log_mod_notice
from utils.permissions import (
    ROLE_HIERARCHY_FIX_MSG,
    check_manageable_role,
    is_chat_mod_member,
    is_management_member,
    is_owner_or_server_admin,
)
from utils.resolvers import FlexibleMember, StrictMember, extract_explicit_member_id

if TYPE_CHECKING:
    from database import CaseRecord, ChatHistoryRecord, ChatWarningRecord
    from main import DhwaniBot

logger = logging.getLogger("dhwani.chatmod")

CHAT_MOD_PER_PAGE = 6
DEFAULT_MOD_SECONDS = 4 * 3600  # 4 hours
DEFAULT_MOD_LABEL = "4h"
MIN_MUTE_SECONDS = 60  # 1 minute
MAX_TIMEOUT_SECONDS = 28 * 86400  # 28 days (Discord API limit)
MIN_JAIL_SECONDS = 3600  # 1 hour
DEFAULT_REASON = "No reason provided."
AUTO_JAIL_REASON = "Automatic jail: Received 3 warnings within 24 hours."
AUTO_JAIL_THRESHOLD = 3
WARN_WINDOW_SECONDS = 86400  # 24 hours
MAX_PURGE_AMOUNT = 50


def _format_warning_lines(entries: list[ChatWarningRecord]) -> str:
    """Format active warning entries into bullet lines."""
    lines: list[str] = []
    for entry in entries:
        lines.append(
            f"• **Warn ID `#{entry.id}`** — by <@{entry.actor_id}> <t:{entry.created_at}:R>\n"
            f"  ↳ *{entry.reason}*"
        )
    return "\n".join(lines)


def _format_chat_history_lines(entries: list[ChatHistoryRecord]) -> str:
    """Format chat moderation history entries into bullet lines."""
    lines: list[str] = []
    for entry in entries:
        dur_text = f" (`{entry.duration}`)" if entry.duration else ""
        lines.append(
            f"• **{entry.action_type.upper()}**{dur_text} by <@{entry.actor_id}> <t:{entry.created_at}:R>\n"
            f"  ↳ *{entry.reason}*"
        )
    return "\n".join(lines)


def _format_case_lines(entries: list[CaseRecord]) -> str:
    """Format unified moderation case entries into bullet lines."""
    lines: list[str] = []
    for entry in entries:
        dur_part = f" • Duration: `{entry.duration}`" if entry.duration else ""
        lines.append(
            f"• **Case `{entry.case_id}`** | **{entry.action_type.upper()}** — <t:{entry.created_at}:R>\n"
            f"  Target: <@{entry.target_id}> • Mod: <@{entry.actor_id}>{dur_part}\n"
            f"  ↳ *{entry.reason}*"
        )
    return "\n".join(lines)


class ChatModPaginationView(discord.ui.View):
    """Reusable 6-item pagination view locked to the command invoker (60s timeout)."""

    def __init__(
        self,
        *,
        invoker_id: int,
        title: str,
        guild_id: int,
        records: list[Any],
        formatter: Callable[[list[Any]], str],
    ) -> None:
        super().__init__(timeout=60)
        self.invoker_id = invoker_id
        self.title = title
        self.guild_id = guild_id
        self.records = records
        self.formatter = formatter
        self.per_page = CHAT_MOD_PER_PAGE
        self.page = 0
        self.total_pages = max(1, (len(records) + self.per_page - 1) // self.per_page)
        self.message: discord.Message | None = None
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def build_embed(self) -> discord.Embed:
        start = self.page * self.per_page
        page_entries = self.records[start : start + self.per_page]
        return info_embed(
            self.title,
            self.formatter(page_entries),
            footer=f"Dhwani • Page {self.page + 1}/{self.total_pages} ({len(self.records)} total)",
            guild_id=self.guild_id,
        )

    async def on_timeout(self) -> None:
        self.previous_button.disabled = True
        self.next_button.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass

    async def _check_invoker(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not For You",
                    f"Only <@{self.invoker_id}> can navigate these pages.",
                    guild_id=self.guild_id,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return True

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_invoker(interaction):
            return
        if self.page > 0:
            self.page -= 1
        self._sync_buttons()
        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_invoker(interaction):
            return
        if self.page < self.total_pages - 1:
            self.page += 1
        self._sync_buttons()
        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class CasesPaginationView(discord.ui.View):
    """6-item paginated ?cases viewer with All / Received / Issued filters."""

    def __init__(
        self,
        *,
        invoker_id: int,
        member_id: int,
        member_display_name: str,
        guild_id: int,
        all_cases: list[CaseRecord],
    ) -> None:
        super().__init__(timeout=60)
        self.invoker_id = invoker_id
        self.member_id = member_id
        self.member_display_name = member_display_name
        self.guild_id = guild_id
        self.all_cases = all_cases
        self.per_page = CHAT_MOD_PER_PAGE
        self.mode: Literal["all", "received", "issued"] = "all"
        self.page = 0
        self.message: discord.Message | None = None
        self._sync_controls()

    def _filtered_cases(self) -> list[CaseRecord]:
        if self.mode == "received":
            return [c for c in self.all_cases if c.target_id == self.member_id]
        if self.mode == "issued":
            return [c for c in self.all_cases if c.actor_id == self.member_id]
        return self.all_cases

    def _sync_controls(self) -> None:
        filtered = self._filtered_cases()
        total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
        self.page = min(self.page, total_pages - 1)
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= total_pages - 1

        self.filter_all_button.style = (
            discord.ButtonStyle.primary
            if self.mode == "all"
            else discord.ButtonStyle.secondary
        )
        self.filter_received_button.style = (
            discord.ButtonStyle.primary
            if self.mode == "received"
            else discord.ButtonStyle.secondary
        )
        self.filter_issued_button.style = (
            discord.ButtonStyle.primary
            if self.mode == "issued"
            else discord.ButtonStyle.secondary
        )

    def build_embed(self) -> discord.Embed:
        filtered = self._filtered_cases()
        total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
        start = self.page * self.per_page
        page_entries = filtered[start : start + self.per_page]
        body = (
            _format_case_lines(page_entries)
            if page_entries
            else f"No **{self.mode}** cases found for <@{self.member_id}>."
        )
        return info_embed(
            f"Cases — {self.member_display_name}",
            body,
            footer=(
                f"Dhwani • Page {self.page + 1}/{total_pages} • "
                f"Filter: {self.mode.title()} ({len(filtered)} case(s))"
            ),
            guild_id=self.guild_id,
        )

    async def _check_invoker(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not For You",
                    f"Only <@{self.invoker_id}> can inspect or filter these cases.",
                    guild_id=self.guild_id,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return True

    async def _apply_mode(
        self,
        interaction: discord.Interaction,
        mode: Literal["all", "received", "issued"],
    ) -> None:
        if not await self._check_invoker(interaction):
            return
        self.mode = mode
        self.page = 0
        self._sync_controls()
        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def on_timeout(self) -> None:
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True  # type: ignore[attr-defined]
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, row=0)
    async def previous_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_invoker(interaction):
            return
        if self.page > 0:
            self.page -= 1
        self._sync_controls()
        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, row=0)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_invoker(interaction):
            return
        filtered = self._filtered_cases()
        total_pages = max(1, (len(filtered) + self.per_page - 1) // self.per_page)
        if self.page < total_pages - 1:
            self.page += 1
        self._sync_controls()
        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="All", style=discord.ButtonStyle.primary, row=1)
    async def filter_all_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._apply_mode(interaction, "all")

    @discord.ui.button(label="Received", style=discord.ButtonStyle.secondary, row=1)
    async def filter_received_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._apply_mode(interaction, "received")

    @discord.ui.button(label="Issued", style=discord.ButtonStyle.secondary, row=1)
    async def filter_issued_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._apply_mode(interaction, "issued")


class ChatModCog(commands.Cog, name="ChatMod"):
    """Chat moderation commands: warn, mute, jail, purge, chathistory, cases, lock/unlock."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        if not self.jail_expiry_loop.is_running():
            self.jail_expiry_loop.start()

    async def cog_unload(self) -> None:
        if self.jail_expiry_loop.is_running():
            self.jail_expiry_loop.cancel()

    # ------------------------------------------------------------------
    # Permission & Target Hierarchy Helpers
    # ------------------------------------------------------------------

    async def _require_chat_mod(self, ctx: commands.Context[DhwaniBot]) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return False
        if not await is_chat_mod_member(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "You are not allowed to use this command.",
            )
            return False
        return True

    async def _require_management(self, ctx: commands.Context[DhwaniBot]) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return False
        if not await is_management_member(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "You are not allowed to use this command.",
            )
            return False
        return True

    async def _require_admin(self, ctx: commands.Context[DhwaniBot]) -> bool:
        if ctx.guild is None:
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return False
        if not await is_owner_or_server_admin(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "You are not allowed to use this command.",
            )
            return False
        return True

    async def _can_target_member(
        self,
        guild: discord.Guild,
        invoker: discord.Member,
        target: discord.Member,
    ) -> tuple[bool, str | None]:
        if self.bot.user and target.id == self.bot.user.id:
            return False, "You cannot target Dhwani with this command."
        if target.bot:
            return False, "You cannot target a bot with this command."
        if target.id == invoker.id:
            return False, "You cannot target yourself with this command."
        if target.id == guild.owner_id:
            return False, "You cannot target the **Server Owner**."
        if target.guild_permissions.administrator:
            return False, "You are not allowed to target this member."

        mgmt_ids = set(await self.bot.db.get_management_roles(guild.id))
        if (
            {r.id for r in target.roles} & mgmt_ids
        ) and not await is_owner_or_server_admin(self.bot, guild, invoker):
            return False, "You are not allowed to target this member."

        if invoker.id != guild.owner_id and target.top_role >= invoker.top_role:
            return False, "You are not allowed to target this member."

        return True, None

    async def _try_dm_notice(
        self,
        member: discord.Member,
        title: str,
        description: str,
        *,
        sender: Callable[..., Any] = send_error,
    ) -> bool:
        try:
            await sender(member, title, description)
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    # ------------------------------------------------------------------
    # Shared Jail / Unjail Execution & 30s Expiry Loop
    # ------------------------------------------------------------------

    async def _resolve_jail_role(
        self, guild: discord.Guild
    ) -> tuple[discord.Role | None, str | None]:
        jail_role_id = await self.bot.db.get_jail_role_id(guild.id)
        if jail_role_id is None:
            return (
                None,
                "No jail role is configured yet. Ask a Bot Admin to run `?config jail-role @role`.",
            )
        jail_role = guild.get_role(jail_role_id)
        if jail_role is None:
            return (
                None,
                "The configured jail role no longer exists. Ask a Bot Admin to set a new one with `?config jail-role @role`.",
            )
        if not guild.me.guild_permissions.manage_roles:
            return None, "Dhwani needs **Manage Roles** permission to jail or unjail members."
        ok, hierarchy_err = check_manageable_role(guild, jail_role)
        if not ok:
            return None, hierarchy_err
        return jail_role, None

    async def _resolve_muted_role(
        self, guild: discord.Guild
    ) -> tuple[discord.Role | None, bool, str | None]:
        """Return (muted_role, was_explicit_id_missing, warning_message)."""
        muted_role_id = await self.bot.db.get_muted_role_id(guild.id)
        if muted_role_id is not None:
            role = guild.get_role(muted_role_id)
            if role is None:
                return (
                    None,
                    True,
                    "The configured Muted role no longer exists. Re-select one with `?config mute-role @role`.",
                )
            ok, err = check_manageable_role(guild, role)
            if not ok:
                return role, False, err
            return role, False, None

        fallback = discord.utils.find(
            lambda r: not r.is_default() and not r.managed and r.name.lower() == "muted",
            guild.roles,
        )
        if fallback is None:
            return None, False, None
        ok, err = check_manageable_role(guild, fallback)
        if not ok:
            return fallback, False, err
        return fallback, False, None

    async def _apply_jail(
        self,
        *,
        guild: discord.Guild,
        member: discord.Member,
        actor: discord.Member | discord.ClientUser,
        duration_secs: int,
        duration_label: str,
        reason: str,
        history_action: str,
    ) -> tuple[bool, str | None, int | None, str | None]:
        jail_role, err = await self._resolve_jail_role(guild)
        if jail_role is None:
            return False, err, None, None

        existing = await self.bot.db.get_active_jail(guild.id, member.id)
        if existing is not None or jail_role in member.roles:
            return False, "This member is already jailed.", None, None

        removable = [
            r
            for r in member.roles
            if not r.is_default()
            and not r.managed
            and not r.is_premium_subscriber()
            and r.id != jail_role.id
            and r < guild.me.top_role
        ]
        saved_ids = [r.id for r in removable]
        expires_at = int(time.time()) + duration_secs

        try:
            if removable:
                await member.remove_roles(
                    *removable,
                    reason=f"{history_action} by {actor}: {reason}",
                )
            await member.add_roles(
                jail_role,
                reason=f"{history_action} by {actor}: {reason}",
            )
        except discord.HTTPException as exc:
            return False, f"Failed to update roles for {member.mention}: {exc}", None, None

        await self.bot.db.upsert_active_jail(
            guild.id,
            member.id,
            saved_ids,
            expires_at,
            actor.id,
            reason,
        )
        await self.bot.db.add_chat_punishment_history(
            guild.id,
            member.id,
            history_action,
            actor.id,
            duration_label,
            reason,
        )
        case_id = await self.bot.db.create_case(
            guild_id=guild.id,
            module="chatmod",
            action_type=history_action,
            target_id=member.id,
            actor_id=actor.id,
            duration=duration_label,
            reason=reason,
        )
        await log_chat_mod_action(
            guild,
            history_action,
            actor,
            member,
            f"saved_roles={len(saved_ids)}, reason={reason}",
            case_id=case_id,
            duration=duration_label,
            db=self.bot.db,
        )
        await self._try_dm_notice(
            member,
            f"Jailed — {guild.name}",
            (
                f"You have been jailed in **{guild.name}**.\n"
                f"**Case ID:** `{case_id}`\n"
                f"**Duration:** `{duration_label}` (expires <t:{expires_at}:R>)\n"
                f"**Reason:** {reason}"
            ),
            sender=send_error,
        )
        return True, None, expires_at, case_id

    async def _release_jail(
        self,
        *,
        guild: discord.Guild,
        member: discord.Member,
        actor: discord.Member | discord.ClientUser,
        reason: str,
    ) -> tuple[bool, str | None, int, str | None]:
        record = await self.bot.db.get_active_jail(guild.id, member.id)
        jail_role_id = await self.bot.db.get_jail_role_id(guild.id)
        jail_role = guild.get_role(jail_role_id) if jail_role_id is not None else None

        if record is None and (jail_role is None or jail_role not in member.roles):
            return False, f"{member.mention} is not currently jailed.", 0, None

        if not guild.me.guild_permissions.manage_roles:
            return False, "Dhwani needs **Manage Roles** permission.", 0, None

        if jail_role is not None and jail_role in member.roles:
            if guild.me.top_role <= jail_role:
                return (
                    False,
                    f"Dhwani's highest role must be strictly above {jail_role.mention} to remove it.",
                    0,
                    None,
                )
            try:
                await member.remove_roles(
                    jail_role, reason=f"unjail by {actor}: {reason}"
                )
            except discord.HTTPException as exc:
                return False, f"Could not remove {jail_role.mention}: {exc}", 0, None

        restored_count = 0
        if record is not None and record.saved_role_ids:
            to_restore = [
                r
                for rid in record.saved_role_ids
                if (r := guild.get_role(rid)) is not None
                and not r.is_default()
                and not r.managed
                and not r.is_premium_subscriber()
                and (jail_role is None or r.id != jail_role.id)
                and r < guild.me.top_role
                and r not in member.roles
            ]
            if to_restore:
                try:
                    await member.add_roles(
                        *to_restore, reason=f"unjail role restore by {actor}: {reason}"
                    )
                    restored_count = len(to_restore)
                except discord.HTTPException:
                    logger.warning(
                        "Failed to restore one or more roles for user %s in guild %s.",
                        member.id,
                        guild.id,
                        exc_info=True,
                    )

        await self.bot.db.delete_active_jail(guild.id, member.id)
        await self.bot.db.add_chat_punishment_history(
            guild.id,
            member.id,
            "unjail",
            actor.id,
            None,
            reason,
        )
        case_id = await self.bot.db.create_case(
            guild_id=guild.id,
            module="chatmod",
            action_type="unjail",
            target_id=member.id,
            actor_id=actor.id,
            duration=None,
            reason=reason,
        )
        await log_chat_mod_action(
            guild,
            "unjail",
            actor,
            member,
            f"restored_roles={restored_count}, reason={reason}",
            case_id=case_id,
            db=self.bot.db,
        )
        await self._try_dm_notice(
            member,
            f"Unjailed — {guild.name}",
            (
                f"You have been released from jail in **{guild.name}**.\n"
                f"**Case ID:** `{case_id}`\n"
                f"**Reason:** {reason}"
            ),
            sender=send_success,
        )
        return True, None, restored_count, case_id

    @tasks.loop(seconds=30)
    async def jail_expiry_loop(self) -> None:
        now = int(time.time())
        expired = await self.bot.db.get_expired_active_jails(now)
        for rec in expired:
            guild = self.bot.get_guild(rec.guild_id)
            if guild is None:
                continue

            actor = self.bot.user or guild.me
            member = guild.get_member(rec.user_id)
            if member is None:
                await self.bot.db.delete_active_jail(rec.guild_id, rec.user_id)
                await self.bot.db.add_chat_punishment_history(
                    rec.guild_id,
                    rec.user_id,
                    "unjail",
                    actor.id,
                    None,
                    "Jail duration expired (member left server).",
                )
                await self.bot.db.create_case(
                    guild_id=rec.guild_id,
                    module="chatmod",
                    action_type="unjail",
                    target_id=rec.user_id,
                    actor_id=actor.id,
                    duration=None,
                    reason="Jail duration expired (member left server).",
                )
                continue

            ok, err, _, _ = await self._release_jail(
                guild=guild,
                member=member,
                actor=actor,
                reason="Jail duration expired.",
            )
            if not ok:
                logger.warning(
                    "Auto-unjail failed for user %s in guild %s: %s",
                    rec.user_id,
                    rec.guild_id,
                    err,
                )

        expired_mutes = await self.bot.db.get_expired_active_mutes(now)
        for mrec in expired_mutes:
            guild = self.bot.get_guild(mrec.guild_id)
            if guild is not None:
                muted_role, _, _ = await self._resolve_muted_role(guild)
                member = guild.get_member(mrec.user_id)
                if (
                    member is not None
                    and muted_role is not None
                    and muted_role in member.roles
                    and guild.me.guild_permissions.manage_roles
                    and check_manageable_role(guild, muted_role)[0]
                ):
                    try:
                        await member.remove_roles(muted_role, reason="Mute duration expired")
                    except discord.HTTPException:
                        pass
            await self.bot.db.delete_active_mute(mrec.guild_id, mrec.user_id)

    @jail_expiry_loop.before_loop
    async def _before_jail_expiry_loop(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------
    # Warnings (?warn, ?unwarn, ?warnings)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="warn",
        description="Warn a member with a mandatory reason (auto-jails on 3 active warnings in 24h).",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to warn.", reason="Mandatory reason for the warning.")
    async def warn(
        self,
        ctx: commands.Context[DhwaniBot],
        member: FlexibleMember,
        *,
        reason: str | None = None,
    ) -> None:
        if not await self._require_chat_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        if reason is None or not reason.strip():
            await send_error(
                ctx,
                "Reason Required",
                "Please provide a reason for the warning.",
            )
            return

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(
                ctx,
                "Action Blocked",
                block_reason or "Cannot target member.",
            )
            return

        clean_reason = reason.strip()[:200]
        now = int(time.time())
        warn_id = await self.bot.db.add_chat_warning(
            ctx.guild.id, member.id, ctx.author.id, clean_reason, created_at=now
        )
        await self.bot.db.add_chat_punishment_history(
            ctx.guild.id,
            member.id,
            "warn",
            ctx.author.id,
            None,
            clean_reason,
            created_at=now,
        )
        case_id = await self.bot.db.create_case(
            guild_id=ctx.guild.id,
            module="chatmod",
            action_type="warn",
            target_id=member.id,
            actor_id=ctx.author.id,
            duration=None,
            reason=clean_reason,
            case_id=warn_id,
            created_at=now,
        )
        await log_chat_mod_action(
            ctx.guild,
            "warn",
            ctx.author,
            member,
            f"warn_id={warn_id}, reason={clean_reason}",
            case_id=case_id,
            db=self.bot.db,
        )

        dm_sent = await self._try_dm_notice(
            member,
            f"Warning Received — {ctx.guild.name}",
            (
                f"You received a warning in **{ctx.guild.name}**.\n"
                f"**Warn / Case ID:** `#{warn_id}`\n"
                f"**Reason:** {clean_reason}"
            ),
            sender=send_error,
        )

        recent_count = await self.bot.db.count_recent_active_warnings(
            ctx.guild.id, member.id, now - WARN_WINDOW_SECONDS
        )
        auto_jail_note = ""
        if recent_count >= AUTO_JAIL_THRESHOLD:
            jailed, jail_err, expires_at, jail_case_id = await self._apply_jail(
                guild=ctx.guild,
                member=member,
                actor=self.bot.user or ctx.author,
                duration_secs=DEFAULT_MOD_SECONDS,
                duration_label=DEFAULT_MOD_LABEL,
                reason=AUTO_JAIL_REASON,
                history_action="auto-jail",
            )
            if jailed and expires_at is not None:
                auto_jail_note = (
                    f"\n\n**Auto-Jail Triggered (`{recent_count}` warnings in 24h):** "
                    f"Jailed for `4h` (Case `{jail_case_id}`, expires {format_expiry(expires_at)})."
                )
            else:
                auto_jail_note = (
                    f"\n\n**Auto-Jail Triggered (`{recent_count}` warnings in 24h):** "
                    f"Skipped — {jail_err}"
                )

        dm_note = "User notified via DM." if dm_sent else "User has DMs closed."
        await send_error(
            ctx,
            "Member Warned",
            (
                f"Issued warning **`#{warn_id}`** (Case `{case_id}`) to {member.mention}.\n"
                f"**Reason:** {clean_reason}\n"
                f"**24h Active Warnings:** `{recent_count}/{AUTO_JAIL_THRESHOLD}` • {dm_note}"
                f"{auto_jail_note}"
            ),
        )

    @commands.hybrid_command(
        name="unwarn",
        description="Remove an active warning from a member by 5-char Warn ID.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to unwarn.", warn_id="5-character Warn ID (e.g. 5AF4J).")
    async def unwarn(
        self,
        ctx: commands.Context[DhwaniBot],
        member: FlexibleMember,
        warn_id: str,
    ) -> None:
        if not await self._require_chat_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(
                ctx,
                "Action Blocked",
                block_reason or "Cannot target member.",
            )
            return

        clean_warn_id = warn_id.strip().lstrip("#").upper()
        removed = await self.bot.db.deactivate_chat_warning(
            ctx.guild.id, member.id, clean_warn_id
        )
        if removed is None:
            await send_error(
                ctx,
                "Warning Not Found",
                f"No active warning **`#{clean_warn_id}`** was found for {member.mention}.",
            )
            return

        history_reason = f"Removed Warn #{removed.id} ({removed.reason})"[:200]
        await self.bot.db.add_chat_punishment_history(
            ctx.guild.id,
            member.id,
            "unwarn",
            ctx.author.id,
            None,
            history_reason,
        )
        case_id = await self.bot.db.create_case(
            guild_id=ctx.guild.id,
            module="chatmod",
            action_type="unwarn",
            target_id=member.id,
            actor_id=ctx.author.id,
            duration=None,
            reason=history_reason,
        )
        await log_chat_mod_action(
            ctx.guild,
            "unwarn",
            ctx.author,
            member,
            f"warn_id={removed.id}",
            case_id=case_id,
            db=self.bot.db,
        )
        await send_success(
            ctx,
            "Warning Removed",
            f"Deactivated warning **`#{removed.id}`** for {member.mention}.\n**Case ID:** `{case_id}`\n**Original Reason:** {removed.reason}",
        )

    @commands.hybrid_command(
        name="warnings",
        description="View a member's active warnings.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member whose active warnings to inspect (defaults to yourself).")
    async def warnings(
        self,
        ctx: commands.Context[DhwaniBot],
        member: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        if not await self._require_chat_mod(ctx) or ctx.guild is None:
            return
        target = member or ctx.author
        assert isinstance(target, discord.Member)

        records = await self.bot.db.get_active_chat_warnings(
            ctx.guild.id, target.id, limit=150
        )
        if not records:
            await send_info(
                ctx,
                f"Active Warnings — {target.display_name}",
                f"{target.mention} has no active warnings in **{ctx.guild.name}**.",
            )
            return

        title = f"Active Warnings — {target.display_name}"
        if len(records) <= CHAT_MOD_PER_PAGE:
            await send_info(
                ctx,
                title,
                _format_warning_lines(records),
                footer=f"Dhwani • Page 1/1 ({len(records)} total)",
            )
            return

        view = ChatModPaginationView(
            invoker_id=ctx.author.id,
            title=title,
            guild_id=ctx.guild.id,
            records=records,
            formatter=_format_warning_lines,
        )
        sent = await ctx.send(
            embed=view.build_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent

    # ------------------------------------------------------------------
    # Timeouts (?mute, ?unmute)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="mute",
        description="Timeout a member in chat (min 1m, default 4h, max 28d).",
    )
    @commands.guild_only()
    @app_commands.describe(
        member="Member to timeout.",
        duration="Optional duration (1m to 28d; defaults to 4h).",
        reason="Optional reason.",
    )
    async def mute(
        self,
        ctx: commands.Context[DhwaniBot],
        member: FlexibleMember,
        duration: str | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        if not await self._require_chat_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(
                ctx,
                "Action Blocked",
                block_reason or "Cannot target member.",
            )
            return
        if not ctx.guild.me.guild_permissions.moderate_members:
            await send_error(
                ctx,
                "Bot Missing Permission",
                "Dhwani needs **Moderate Members** (Timeout) permission.",
            )
            return
        if member.top_role >= ctx.guild.me.top_role:
            await send_error(
                ctx,
                "Role Hierarchy Error",
                f"Dhwani's highest role must be strictly above {member.mention}'s highest role.",
            )
            return

        secs, duration_label, clean_reason = split_duration_and_reason(
            duration,
            reason,
            default_seconds=DEFAULT_MOD_SECONDS,
            default_label=DEFAULT_MOD_LABEL,
            default_reason=DEFAULT_REASON,
        )
        assert secs is not None and duration_label is not None
        if secs < MIN_MUTE_SECONDS:
            await send_error(
                ctx,
                "Duration Too Short",
                "Minimum mute duration is **1 minute** (`1m`).",
            )
            return
        if secs > MAX_TIMEOUT_SECONDS:
            await send_error(
                ctx,
                "Duration Too Long",
                "Discord timeouts cannot exceed **28 days** (`28d`).",
            )
            return

        try:
            await member.timeout(
                datetime.timedelta(seconds=secs),
                reason=f"mute by {ctx.author}: {clean_reason}",
            )
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                "Mute Failed",
                f"Could not timeout {member.mention}: {exc}",
            )
            return

        expires_at = int(time.time()) + secs
        muted_role, _, warn_err = await self._resolve_muted_role(ctx.guild)
        if (
            muted_role is not None
            and warn_err is None
            and ctx.guild.me.guild_permissions.manage_roles
            and muted_role not in member.roles
        ):
            try:
                await member.add_roles(muted_role, reason=f"mute by {ctx.author}: {clean_reason}")
            except discord.HTTPException:
                pass
        await self.bot.db.upsert_active_mute(
            ctx.guild.id,
            member.id,
            expires_at,
            ctx.author.id,
            clean_reason,
        )
        await self.bot.db.add_chat_punishment_history(
            ctx.guild.id,
            member.id,
            "mute",
            ctx.author.id,
            duration_label,
            clean_reason,
        )
        case_id = await self.bot.db.create_case(
            guild_id=ctx.guild.id,
            module="chatmod",
            action_type="mute",
            target_id=member.id,
            actor_id=ctx.author.id,
            duration=duration_label,
            reason=clean_reason,
        )
        await log_chat_mod_action(
            ctx.guild,
            "mute",
            ctx.author,
            member,
            clean_reason,
            case_id=case_id,
            duration=duration_label,
            db=self.bot.db,
        )
        await send_error(
            ctx,
            "Member Muted",
            f"Timed out {member.mention} for `{duration_label}`.\n**Case ID:** `{case_id}`\n**Expires:** {format_expiry(expires_at)}\n**Reason:** {clean_reason}",
        )

    @commands.hybrid_command(
        name="unmute",
        description="Remove a member's chat timeout.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to unmute.", reason="Optional reason.")
    async def unmute(
        self,
        ctx: commands.Context[DhwaniBot],
        member: FlexibleMember,
        *,
        reason: str = DEFAULT_REASON,
    ) -> None:
        if not await self._require_chat_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(
                ctx,
                "Action Blocked",
                block_reason or "Cannot target member.",
            )
            return
        if not ctx.guild.me.guild_permissions.moderate_members:
            await send_error(
                ctx,
                "Bot Missing Permission",
                "Dhwani needs **Moderate Members** permission.",
            )
            return
        active_mute_rec = await self.bot.db.get_active_mute(ctx.guild.id, member.id)
        muted_role, _, warn_err = await self._resolve_muted_role(ctx.guild)
        has_muted_role = muted_role is not None and muted_role in member.roles
        if not member.is_timed_out() and active_mute_rec is None and not has_muted_role:
            await send_error(
                ctx,
                "Not Muted",
                f"{member.mention} is not currently timed out.",
            )
            return

        clean_reason = reason.strip()[:200] or DEFAULT_REASON
        try:
            if member.is_timed_out():
                await member.timeout(None, reason=f"unmute by {ctx.author}: {clean_reason}")
            if (
                has_muted_role
                and muted_role is not None
                and warn_err is None
                and ctx.guild.me.guild_permissions.manage_roles
            ):
                await member.remove_roles(muted_role, reason=f"unmute by {ctx.author}: {clean_reason}")
        except discord.Forbidden:
            await send_error(ctx, "Unmute Failed", ROLE_HIERARCHY_FIX_MSG)
            return
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                "Unmute Failed",
                f"Could not unmute {member.mention}: {exc}",
            )
            return

        await self.bot.db.delete_active_mute(ctx.guild.id, member.id)

        await self.bot.db.add_chat_punishment_history(
            ctx.guild.id, member.id, "unmute", ctx.author.id, None, clean_reason
        )
        case_id = await self.bot.db.create_case(
            guild_id=ctx.guild.id,
            module="chatmod",
            action_type="unmute",
            target_id=member.id,
            actor_id=ctx.author.id,
            duration=None,
            reason=clean_reason,
        )
        await log_chat_mod_action(
            ctx.guild,
            "unmute",
            ctx.author,
            member,
            clean_reason,
            case_id=case_id,
            db=self.bot.db,
        )
        await send_success(
            ctx,
            "Member Unmuted",
            f"Removed chat timeout for {member.mention}.\n**Case ID:** `{case_id}`\n**Reason:** {clean_reason}",
        )

    # ------------------------------------------------------------------
    # Jail (?jail, ?unjail)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="jail",
        description="Strip removable roles and assign @Jailed (min 1h, default 4h).",
    )
    @commands.guild_only()
    @app_commands.describe(
        member="Member to jail.",
        duration="Optional duration (min 1h; defaults to 4h).",
        reason="Optional reason.",
    )
    async def jail(
        self,
        ctx: commands.Context[DhwaniBot],
        member: FlexibleMember,
        duration: str | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        if not await self._require_chat_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(
                ctx,
                "Action Blocked",
                block_reason or "Cannot target member.",
            )
            return

        secs, duration_label, clean_reason = split_duration_and_reason(
            duration,
            reason,
            default_seconds=DEFAULT_MOD_SECONDS,
            default_label=DEFAULT_MOD_LABEL,
            default_reason=DEFAULT_REASON,
        )
        assert secs is not None and duration_label is not None
        if secs < MIN_JAIL_SECONDS:
            await send_error(
                ctx,
                "Duration Too Short",
                "Minimum jail duration is **1 hour** (`1h`).",
            )
            return

        jailed, err, expires_at, case_id = await self._apply_jail(
            guild=ctx.guild,
            member=member,
            actor=ctx.author,
            duration_secs=secs,
            duration_label=duration_label,
            reason=clean_reason,
            history_action="jail",
        )
        if not jailed or expires_at is None or case_id is None:
            await send_error(
                ctx,
                "Jail Failed",
                err or "Could not jail member.",
            )
            return

        await send_error(
            ctx,
            "Member Jailed",
            f"Jailed {member.mention} for `{duration_label}`.\n**Case ID:** `{case_id}`\n**Expires:** {format_expiry(expires_at)}\n**Reason:** {clean_reason}",
        )

    @commands.hybrid_command(
        name="unjail",
        description="Release a member from jail and restore their saved roles.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to unjail.", reason="Optional reason.")
    async def unjail(
        self,
        ctx: commands.Context[DhwaniBot],
        member: FlexibleMember,
        *,
        reason: str = DEFAULT_REASON,
    ) -> None:
        if not await self._require_chat_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(
                ctx,
                "Action Blocked",
                block_reason or "Cannot target member.",
            )
            return

        clean_reason = reason.strip()[:200] or DEFAULT_REASON
        released, err, restored_count, case_id = await self._release_jail(
            guild=ctx.guild,
            member=member,
            actor=ctx.author,
            reason=clean_reason,
        )
        if not released or case_id is None:
            await send_error(
                ctx,
                "Unjail Failed",
                err or f"{member.mention} is not currently jailed.",
            )
            return

        await send_success(
            ctx,
            "Member Unjailed",
            f"Unjailed {member.mention} and restored **{restored_count}** saved role(s).\n**Case ID:** `{case_id}`\n**Reason:** {clean_reason}",
        )

    # ------------------------------------------------------------------
    # Purge (?purge <amount>, ?purge @user <amount>, ?purge bots <amount>)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="purge",
        description="Delete up to 50 recent messages (all, @user, or bots).",
    )
    @commands.guild_only()
    @commands.cooldown(1, 30, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 30.0, key=lambda i: i.user.id)
    @app_commands.describe(
        target="Number of messages (1-50), @user mention, or 'bots'.",
        amount="Number of messages (1-50) when filtering by @user or 'bots'.",
    )
    async def purge(
        self,
        ctx: commands.Context[DhwaniBot],
        target: str,
        amount: int | None = None,
    ) -> None:
        def _reset_cooldown() -> None:
            if ctx.command is not None:
                ctx.command.reset_cooldown(ctx)

        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            _reset_cooldown()
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return

        channel = ctx.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            _reset_cooldown()
            await send_error(
                ctx,
                "Unsupported Channel",
                "Messages can only be purged inside a server text channel.",
            )
            return

        raw_target = target.strip()
        target_member: discord.Member | None = None
        bots_only = False
        purge_amount: int

        if raw_target.lower() == "bots":
            if not await self._require_management(ctx):
                _reset_cooldown()
                return
            if amount is None:
                _reset_cooldown()
                await send_error(
                    ctx,
                    "Missing Amount",
                    "Specify how many bot messages to delete: `?purge bots <1-50>`.",
                )
                return
            bots_only = True
            purge_amount = amount
        else:
            if not await self._require_chat_mod(ctx):
                _reset_cooldown()
                return

            if amount is None and raw_target.lstrip("+-").isdigit():
                purge_amount = int(raw_target)
            else:
                try:
                    target_member = await StrictMember().convert(ctx, raw_target)
                except commands.MemberNotFound:
                    _reset_cooldown()
                    if amount is not None or extract_explicit_member_id(raw_target) is not None:
                        raise
                    await send_error(
                        ctx,
                        "Invalid Purge Target",
                        "Use `?purge <1-50>`, `?purge @user <1-50>`, or `?purge bots <1-50>`.",
                    )
                    return

                if amount is None:
                    _reset_cooldown()
                    await send_error(
                        ctx,
                        "Missing Amount",
                        f"Specify how many messages from {target_member.mention} to delete (1–{MAX_PURGE_AMOUNT}).",
                    )
                    return
                purge_amount = amount

        if purge_amount < 1 or purge_amount > MAX_PURGE_AMOUNT:
            _reset_cooldown()
            await send_error(
                ctx,
                "Invalid Purge Amount",
                f"You can purge between **1** and **{MAX_PURGE_AMOUNT}** messages at once.",
            )
            return

        me_perms = channel.permissions_for(ctx.guild.me)
        if not me_perms.manage_messages or not me_perms.read_message_history:
            _reset_cooldown()
            await send_error(
                ctx,
                "Bot Missing Permission",
                "Dhwani needs **Manage Messages** and **Read Message History** permissions here.",
            )
            return

        if ctx.interaction is None and ctx.message is not None:
            try:
                await ctx.message.delete()
            except discord.HTTPException:
                pass
        else:
            await ctx.defer()

        try:
            if bots_only:
                matched = 0

                def _bot_check(m: discord.Message) -> bool:
                    nonlocal matched
                    if matched >= purge_amount:
                        return False
                    if m.author.bot:
                        matched += 1
                        return True
                    return False

                deleted = await channel.purge(
                    limit=200,
                    check=_bot_check,
                    reason=f"purge bots ({purge_amount}) by {ctx.author}",
                )
                scope_label = "bot message(s)"
                log_details = f"mode=bots, requested={purge_amount}, deleted={len(deleted)}"
            elif target_member is not None:
                matched = 0

                def _member_check(m: discord.Message) -> bool:
                    nonlocal matched
                    if matched >= purge_amount:
                        return False
                    if m.author.id == target_member.id:
                        matched += 1
                        return True
                    return False

                deleted = await channel.purge(
                    limit=200,
                    check=_member_check,
                    reason=f"purge user {target_member.id} ({purge_amount}) by {ctx.author}",
                )
                scope_label = f"message(s) by {target_member.mention}"
                log_details = f"mode=user:{target_member.id}, requested={purge_amount}, deleted={len(deleted)}"
            else:
                deleted = await channel.purge(
                    limit=purge_amount,
                    reason=f"purge ({purge_amount}) by {ctx.author}",
                )
                scope_label = "message(s)"
                log_details = f"mode=all, requested={purge_amount}, deleted={len(deleted)}"
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                "Purge Failed",
                f"Could not delete messages: {exc}",
            )
            return

        await log_chat_mod_action(
            ctx.guild,
            "purge",
            ctx.author,
            channel,
            log_details,
            db=self.bot.db,
        )
        confirm_msg = await send_success(
            ctx,
            "Channel Purged",
            f"Deleted **{len(deleted)}** {scope_label}.",
        )
        if confirm_msg is not None:
            try:
                await confirm_msg.delete(delay=5)
            except discord.HTTPException:
                pass

    # ------------------------------------------------------------------
    # Chat History (?chathistory / ?history) & Unified Cases (?cases)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="chathistory",
        aliases=["history"],
        description="View a member's chat punishment history (6 per page).",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member whose chat punishment history to inspect.")
    async def chathistory(
        self, ctx: commands.Context[DhwaniBot], member: FlexibleMember
    ) -> None:
        if not await self._require_chat_mod(ctx) or ctx.guild is None:
            return

        records = await self.bot.db.get_chat_punishment_history(
            ctx.guild.id, member.id, limit=150
        )
        if not records:
            await send_info(
                ctx,
                f"Chat History — {member.display_name}",
                f"{member.mention} has no recorded chat punishments in **{ctx.guild.name}**.",
            )
            return

        title = f"Chat History — {member.display_name}"
        if len(records) <= CHAT_MOD_PER_PAGE:
            await send_info(
                ctx,
                title,
                _format_chat_history_lines(records),
                footer=f"Dhwani • Page 1/1 ({len(records)} total)",
            )
            return

        view = ChatModPaginationView(
            invoker_id=ctx.author.id,
            title=title,
            guild_id=ctx.guild.id,
            records=records,
            formatter=_format_chat_history_lines,
        )
        sent = await ctx.send(
            embed=view.build_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent

    @commands.hybrid_command(
        name="cases",
        description="Inspect unified Chat & VC moderation cases for a member (Management+).",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member whose received and issued cases to inspect (defaults to yourself).")
    async def cases(
        self,
        ctx: commands.Context[DhwaniBot],
        member: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        if not await self._require_management(ctx) or ctx.guild is None:
            return
        target = member or ctx.author
        assert isinstance(target, discord.Member)

        all_cases = await self.bot.db.get_user_cases(
            ctx.guild.id, target.id, role_filter="all", limit=150
        )
        if not all_cases:
            await send_info(
                ctx,
                f"Cases — {target.display_name}",
                f"No moderation cases found involving {target.mention} in **{ctx.guild.name}**.",
            )
            return

        view = CasesPaginationView(
            invoker_id=ctx.author.id,
            member_id=target.id,
            member_display_name=target.display_name,
            guild_id=ctx.guild.id,
            all_cases=all_cases,
        )
        sent = await ctx.send(
            embed=view.build_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent

    # ------------------------------------------------------------------
    # Channel Lock / Unlock (?lock, ?unlock — Server Admin / Owner only)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="lock",
        description="Lock the current text channel for @everyone (Server Admin / Owner only).",
    )
    @commands.guild_only()
    async def lock(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        channel = ctx.channel
        if not isinstance(channel, discord.TextChannel):
            await send_error(
                ctx,
                "Text Channel Only",
                "`?lock` can only be used inside a standard text channel.",
            )
            return

        if not ctx.guild.me.guild_permissions.manage_channels:
            await send_error(
                ctx,
                "Bot Missing Permission",
                "Dhwani needs **Manage Channels** permission to lock channels.",
            )
            return

        overwrite = channel.overwrites_for(ctx.guild.default_role)
        overwrite.send_messages = False
        try:
            await channel.set_permissions(
                ctx.guild.default_role,
                overwrite=overwrite,
                reason=f"Channel locked by {ctx.author} ({ctx.author.id})",
            )
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                "Lock Failed",
                f"Could not lock {channel.mention}: {exc}",
            )
            return

        assert isinstance(ctx.author, (discord.Member, discord.ClientUser))
        await log_chat_mod_action(
            ctx.guild,
            "lock",
            ctx.author,
            channel,
            "send_messages=False for @everyone",
            db=self.bot.db,
        )
        await send_error(
            ctx,
            "Channel Locked",
            f"Locked {channel.mention} — `@everyone` can no longer send messages here.",
        )

    @commands.hybrid_command(
        name="unlock",
        description="Unlock the current text channel for @everyone (Server Admin / Owner only).",
    )
    @commands.guild_only()
    async def unlock(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        channel = ctx.channel
        if not isinstance(channel, discord.TextChannel):
            await send_error(
                ctx,
                "Text Channel Only",
                "`?unlock` can only be used inside a standard text channel.",
            )
            return

        if not ctx.guild.me.guild_permissions.manage_channels:
            await send_error(
                ctx,
                "Bot Missing Permission",
                "Dhwani needs **Manage Channels** permission to unlock channels.",
            )
            return

        overwrite = channel.overwrites_for(ctx.guild.default_role)
        overwrite.send_messages = None
        try:
            await channel.set_permissions(
                ctx.guild.default_role,
                overwrite=overwrite,
                reason=f"Channel unlocked by {ctx.author} ({ctx.author.id})",
            )
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                "Unlock Failed",
                f"Could not unlock {channel.mention}: {exc}",
            )
            return

        assert isinstance(ctx.author, (discord.Member, discord.ClientUser))
        await log_chat_mod_action(
            ctx.guild,
            "unlock",
            ctx.author,
            channel,
            "send_messages=None for @everyone",
            db=self.bot.db,
        )
        await send_success(
            ctx,
            "Channel Unlocked",
            f"Unlocked {channel.mention} — `@everyone` message permissions restored to default.",
        )

    # ------------------------------------------------------------------
    # Rejoin Persistence Listener (Jailed & Muted)
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Re-apply active jail or unexpired mute restrictions if a member rejoins."""
        if member.bot:
            return
        guild = member.guild
        now = int(time.time())

        # 1. Active Jail Persistence
        jail_rec = await self.bot.db.get_active_jail(guild.id, member.id)
        if jail_rec is not None:
            if jail_rec.expires_at is not None and jail_rec.expires_at <= now:
                await self.bot.db.delete_active_jail(guild.id, member.id)
            else:
                jail_role_id = await self.bot.db.get_jail_role_id(guild.id)
                jail_role = guild.get_role(jail_role_id) if jail_role_id is not None else None
                if jail_role is None:
                    await log_mod_notice(
                        guild,
                        "Rejoin Jail Warning",
                        f"{member.mention} rejoined while jailed, but the configured Jailed role no longer exists.",
                        is_warning=True,
                        db=self.bot.db,
                    )
                else:
                    ok, hierarchy_err = check_manageable_role(guild, jail_role)
                    if not ok:
                        await log_mod_notice(
                            guild,
                            "Rejoin Jail Warning",
                            f"{member.mention} rejoined while jailed, but could not re-apply {jail_role.mention}: {hierarchy_err}",
                            is_warning=True,
                            db=self.bot.db,
                        )
                    else:
                        try:
                            await member.add_roles(
                                jail_role, reason="Rejoin jail persistence"
                            )
                            await log_mod_notice(
                                guild,
                                "Jail Re-Applied on Rejoin",
                                f"{member.mention} rejoined while jailed and had {jail_role.mention} re-applied.",
                                is_warning=False,
                                db=self.bot.db,
                            )
                        except (discord.Forbidden, discord.HTTPException):
                            await log_mod_notice(
                                guild,
                                "Rejoin Jail Warning",
                                f"{member.mention} rejoined while jailed, but Dhwani lacked permission to assign {jail_role.mention}.",
                                is_warning=True,
                                db=self.bot.db,
                            )

        # 2. Unexpired Mute Persistence
        mute_rec = await self.bot.db.get_active_mute(guild.id, member.id)
        if mute_rec is not None:
            if mute_rec.expires_at <= now:
                await self.bot.db.delete_active_mute(guild.id, member.id)
                return

            muted_role, deleted_explicit, warn_err = await self._resolve_muted_role(guild)
            role_reapplied = False
            timeout_reapplied = False

            if deleted_explicit or (muted_role is not None and warn_err is not None):
                await log_mod_notice(
                    guild,
                    "Rejoin Mute Warning",
                    f"{member.mention} rejoined while muted: {warn_err}",
                    is_warning=True,
                    db=self.bot.db,
                )
            elif muted_role is not None:
                try:
                    await member.add_roles(muted_role, reason="Rejoin mute persistence")
                    role_reapplied = True
                except (discord.Forbidden, discord.HTTPException):
                    await log_mod_notice(
                        guild,
                        "Rejoin Mute Warning",
                        f"{member.mention} rejoined while muted, but Dhwani could not assign {muted_role.mention}.",
                        is_warning=True,
                        db=self.bot.db,
                    )

            remaining_secs = min(MAX_TIMEOUT_SECONDS, max(60, mute_rec.expires_at - now))
            if guild.me.guild_permissions.moderate_members:
                try:
                    await member.timeout(
                        datetime.timedelta(seconds=remaining_secs),
                        reason="Rejoin mute persistence",
                    )
                    timeout_reapplied = True
                except discord.HTTPException:
                    pass

            if role_reapplied or timeout_reapplied:
                await log_mod_notice(
                    guild,
                    "Mute Re-Applied on Rejoin",
                    f"{member.mention} rejoined while muted and had their restriction re-applied.",
                    is_warning=False,
                    db=self.bot.db,
                )


async def setup(bot: DhwaniBot) -> None:
    """Register ChatModCog with the bot."""
    await bot.add_cog(ChatModCog(bot))

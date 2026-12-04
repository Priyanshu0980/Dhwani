"""Voice Channel (VC) requests, moderation, bans, vcdragme, vchistory, pullall, and vcbomb."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.duration import (
    format_expiry as _format_expiry,
    parse_duration,
    split_duration_and_reason as _split_duration_and_reason,
)
from utils.embeds import (
    error_embed,
    info_embed,
    neutral_embed,
    send_error,
    send_info,
    send_neutral,
    send_success,
)
from utils.logging_hooks import log_vc_action
from utils.permissions import (
    is_management_member,
    is_owner_or_server_admin,
    is_vc_mod_member,
)

if TYPE_CHECKING:
    from database import VcHistoryRecord
    from main import DhwaniBot

logger = logging.getLogger("dhwani.vc")

VC_BOMB_DURATION_SECONDS = 300  # Fixed 5-minute duration
VC_BOMB_INTERVAL_SECONDS = 10   # Move every 10 seconds


def is_public_vc(channel: discord.VoiceChannel | discord.StageChannel) -> bool:
    """Return True if @everyone can view+connect and no member has manage_channels=True."""
    perms = channel.permissions_for(channel.guild.default_role)
    if not (perms.view_channel and perms.connect):
        return False
    for target, overwrite in channel.overwrites.items():
        if isinstance(target, discord.Member) and overwrite.manage_channels is True:
            return False
    return True


def is_non_hidden_vc(channel: discord.VoiceChannel | discord.StageChannel) -> bool:
    """Return True if @everyone is allowed to view_channel."""
    perms = channel.permissions_for(channel.guild.default_role)
    return bool(perms.view_channel)


class VcRequestView(discord.ui.View):
    """Interactive Accept / Reject buttons for ?vcreq and ?vcinv."""

    def __init__(
        self,
        *,
        mode: Literal["req", "inv"],
        guild_id: int,
        requester_id: int,
        target_id: int,
    ) -> None:
        super().__init__(timeout=60)
        self.mode = mode
        self.guild_id = guild_id
        self.requester_id = requester_id
        self.target_id = target_id
        self.message: discord.Message | None = None

    def _disable_all(self) -> None:
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True  # type: ignore[attr-defined]

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(
                    embed=neutral_embed(
                        "Request Timed Out",
                        f"<@{self.target_id}> did not respond in time.",
                        footer="Dhwani • VC Request",
                    ),
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success)
    async def accept_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.target_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not For You",
                    f"Only <@{self.target_id}> can respond to this request.",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        guild = interaction.guild
        if guild is None:
            return
        requester = guild.get_member(self.requester_id)
        target = guild.get_member(self.target_id)

        if (
            requester is None
            or target is None
            or requester.voice is None
            or requester.voice.channel is None
            or target.voice is None
            or target.voice.channel is None
        ):
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(
                    "VC State Changed",
                    "One of you is no longer in a voice channel.",
                    footer="Dhwani • VC Request",
                ),
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.stop()
            return

        if not guild.me.guild_permissions.move_members:
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(
                    "Bot Missing Permission",
                    "Dhwani needs **Move Members** permission to move users between VCs.",
                    footer="Dhwani • VC Request",
                ),
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.stop()
            return

        if self.mode == "req":
            mover = requester
            dest = target.voice.channel
            desc = f"Moved {requester.mention} into {dest.mention} (accepted by {target.mention})."
        else:
            mover = target
            dest = requester.voice.channel
            desc = f"Moved {target.mention} into {dest.mention} (accepted {requester.mention}'s invite)."

        try:
            await mover.move_to(
                dest,
                reason=f"VC {self.mode} accepted by {target} ({target.id})",
            )
        except discord.HTTPException as exc:
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(
                    "Move Failed",
                    f"Could not move {mover.mention}: {exc}",
                    footer="Dhwani • VC Request",
                ),
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.stop()
            return

        self._disable_all()
        await interaction.response.edit_message(
            embed=success_embed(
                "Request Accepted",
                desc,
                footer="Dhwani • VC Request",
            ),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.stop()

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.danger)
    async def reject_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.target_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not For You",
                    f"Only <@{self.target_id}> can respond to this request.",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        self._disable_all()
        await interaction.response.edit_message(
            embed=error_embed(
                "Request Rejected",
                f"<@{self.target_id}> declined <@{self.requester_id}>'s VC request.",
                footer="Dhwani • VC Request",
            ),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.stop()


VC_HISTORY_PER_PAGE = 6


def _format_vc_history_lines(entries: list[VcHistoryRecord]) -> str:
    """Render a slice of VC history entries into formatted bullet lines."""
    lines: list[str] = []
    for entry in entries:
        dur_text = f" (`{entry.duration}`)" if entry.duration else ""
        lines.append(
            f"• **{entry.action_type.upper()}**{dur_text} by <@{entry.actor_id}> <t:{entry.created_at}:R>\n"
            f"  ↳ *{entry.reason}*"
        )
    return "\n".join(lines)


class VcHistoryView(discord.ui.View):
    """Interactive 6-item pagination view for ?vchistory."""

    def __init__(
        self,
        *,
        invoker_id: int,
        member_display_name: str,
        guild_id: int,
        records: list[VcHistoryRecord],
    ) -> None:
        super().__init__(timeout=60)
        self.invoker_id = invoker_id
        self.member_display_name = member_display_name
        self.guild_id = guild_id
        self.records = records
        self.per_page = VC_HISTORY_PER_PAGE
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
            f"VC History — {self.member_display_name}",
            _format_vc_history_lines(page_entries),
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


class VcCog(commands.Cog, name="VC"):
    """Voice Channel requests, moderation, persistent bans, vcdragme, vchistory, and vcbomb."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        # (guild_id, user_id) -> (end_time_epoch, task)
        self._active_bombs: dict[tuple[int, int], tuple[float, asyncio.Task[None]]] = {}

    async def cog_load(self) -> None:
        if not self.vc_expiry_loop.is_running():
            self.vc_expiry_loop.start()

    async def cog_unload(self) -> None:
        if self.vc_expiry_loop.is_running():
            self.vc_expiry_loop.cancel()
        for _, task in list(self._active_bombs.values()):
            task.cancel()
        self._active_bombs.clear()

    # ------------------------------------------------------------------
    # Hierarchy & Permission Checks
    # ------------------------------------------------------------------

    async def can_use_vc_mod(
        self, guild: discord.Guild, member: discord.Member
    ) -> bool:
        """VC Mod access check (Owner / Admin / Management / VC Mod roles)."""
        return await is_vc_mod_member(self.bot, guild, member)

    async def _require_vc_mod(
        self, ctx: commands.Context[DhwaniBot]
    ) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return False
        if not await self.can_use_vc_mod(ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only the **Server Owner**, **Server Administrators**, **Management Roles**, or **VC Mod Roles** can use this command.",
                footer="Dhwani • VC Moderation",
            )
            return False
        return True

    async def _require_management(
        self, ctx: commands.Context[DhwaniBot]
    ) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return False
        if not await is_management_member(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only the **Server Owner**, **Server Administrators**, or **Management Roles** can use this command.",
                footer="Dhwani • VC Moderation",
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
                "Only the **Server Owner** or **Server Administrators** can use this command.",
                footer="Dhwani • VC Admin",
            )
            return False
        return True

    async def _can_target_member(
        self,
        guild: discord.Guild,
        invoker: discord.Member,
        target: discord.Member,
        *,
        allow_bot: bool = False,
    ) -> tuple[bool, str | None]:
        if self.bot.user and target.id == self.bot.user.id:
            return False, "You cannot target Dhwani with this command."
        if not allow_bot and target.bot:
            return False, "You cannot target a bot with this command."
        if target.id == guild.owner_id:
            return False, "You cannot target the **Server Owner**."

        if invoker.id != guild.owner_id:
            if target.guild_permissions.administrator:
                return False, "You cannot target a **Server Administrator**."
            mgmt_ids = set(await self.bot.db.get_management_roles(guild.id))
            if (
                {r.id for r in target.roles} & mgmt_ids
            ) and not await is_owner_or_server_admin(self.bot, guild, invoker):
                return False, "You cannot target a **Management Role** holder."
            if target.top_role >= invoker.top_role:
                return (
                    False,
                    "Your highest role must be strictly higher than the target's highest role.",
                )

        return True, None

    async def _record_vc_case(
        self,
        *,
        guild: discord.Guild,
        action_type: str,
        target: discord.Member,
        actor: discord.Member,
        duration: str | None,
        reason: str,
        details: str | None = None,
    ) -> str:
        """Create a unified 5-char case and send the punishment log."""
        case_id = await self.bot.db.create_case(
            guild_id=guild.id,
            module="vc",
            action_type=action_type,
            target_id=target.id,
            actor_id=actor.id,
            duration=duration,
            reason=reason,
        )
        await log_vc_action(
            guild,
            action_type,
            actor,
            target,
            details or reason,
            case_id=case_id,
            duration=duration,
            db=self.bot.db,
        )
        return case_id

    # ------------------------------------------------------------------
    # Background Punishment Expiry & Voice State Enforcement
    # ------------------------------------------------------------------

    @tasks.loop(seconds=15)
    async def vc_expiry_loop(self) -> None:
        now = int(time.time())
        expired = await self.bot.db.get_expired_vc_punishments(now)
        for rec in expired:
            if rec.type == "ban":
                await self.bot.db.delete_vc_punishment(
                    rec.guild_id, rec.user_id, "ban"
                )
                continue

            guild = self.bot.get_guild(rec.guild_id)
            member = guild.get_member(rec.user_id) if guild else None

            if (
                guild is not None
                and member is not None
                and member.voice is not None
                and member.voice.channel is not None
            ):
                try:
                    if rec.type == "mute" and member.voice.mute:
                        await member.edit(mute=False, reason="VC mute duration expired")
                    elif rec.type == "deaf" and member.voice.deaf:
                        await member.edit(
                            deafen=False, reason="VC deafen duration expired"
                        )
                    await self.bot.db.delete_vc_punishment(
                        rec.guild_id, rec.user_id, rec.type
                    )
                    await log_vc_action(
                        guild,
                        f"auto-un{rec.type}",
                        guild.me,
                        member,
                        "Expired VC punishment reverted",
                        db=self.bot.db,
                    )
                except discord.HTTPException:
                    await self.bot.db.mark_vc_punishment_pending_revert(
                        rec.guild_id, rec.user_id, rec.type
                    )
            else:
                await self.bot.db.mark_vc_punishment_pending_revert(
                    rec.guild_id, rec.user_id, rec.type
                )

    @vc_expiry_loop.before_loop
    async def _before_vc_expiry_loop(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener("on_voice_state_update")
    async def enforce_vc_punishments(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Enforce active VC mutes/deafens/bans, revert pending expiries, and resume vcbomb on rejoin."""
        if member.bot or after.channel is None:
            return

        guild = member.guild

        # 0. Active VC Bomb rejoin bounce (only if newly joining or changing VC while bomb is active).
        bomb_entry = self._active_bombs.get((guild.id, member.id))
        if (
            bomb_entry is not None
            and before.channel is None
            and time.time() < bomb_entry[0]
            and guild.me.guild_permissions.move_members
        ):
            choices = [
                ch
                for ch in guild.voice_channels
                if is_public_vc(ch) and ch.id != after.channel.id
            ]
            if choices:
                try:
                    await member.move_to(
                        random.choice(choices), reason="VC bomb active (rejoin)"
                    )
                except discord.HTTPException:
                    pass

        records = await self.bot.db.get_user_vc_punishments(guild.id, member.id)
        if not records:
            return

        now = int(time.time())
        by_type = {rec.type: rec for rec in records}

        # 1. VC Ban check (only disconnects from public, non-TempVoice channels).
        ban_rec = by_type.get("ban")
        if ban_rec is not None:
            if ban_rec.expires_at is not None and ban_rec.expires_at <= now:
                await self.bot.db.delete_vc_punishment(guild.id, member.id, "ban")
            elif is_public_vc(after.channel) and guild.me.guild_permissions.move_members:
                try:
                    await member.move_to(
                        None, reason=f"VC banned: {ban_rec.reason}"
                    )
                    return
                except discord.HTTPException:
                    pass

        # 2. VC Mute enforcement / pending revert.
        mute_rec = by_type.get("mute")
        if mute_rec is not None and guild.me.guild_permissions.mute_members:
            is_expired = (
                mute_rec.pending_revert
                or (mute_rec.expires_at is not None and mute_rec.expires_at <= now)
            )
            if is_expired:
                try:
                    if after.mute:
                        await member.edit(
                            mute=False, reason="Expired/lifted VC mute reverted on join"
                        )
                    await self.bot.db.delete_vc_punishment(
                        guild.id, member.id, "mute"
                    )
                except discord.HTTPException:
                    pass
            elif not after.mute:
                try:
                    await member.edit(
                        mute=True, reason=f"Active VC mute: {mute_rec.reason}"
                    )
                except discord.HTTPException:
                    pass

        # 3. VC Deafen enforcement / pending revert.
        deaf_rec = by_type.get("deaf")
        if deaf_rec is not None and guild.me.guild_permissions.deafen_members:
            is_expired = (
                deaf_rec.pending_revert
                or (deaf_rec.expires_at is not None and deaf_rec.expires_at <= now)
            )
            if is_expired:
                try:
                    if after.deaf:
                        await member.edit(
                            deafen=False,
                            reason="Expired/lifted VC deafen reverted on join",
                        )
                    await self.bot.db.delete_vc_punishment(
                        guild.id, member.id, "deaf"
                    )
                except discord.HTTPException:
                    pass
            elif not after.deaf:
                try:
                    await member.edit(
                        deafen=True, reason=f"Active VC deafen: {deaf_rec.reason}"
                    )
                except discord.HTTPException:
                    pass

    # ------------------------------------------------------------------
    # Member VC Commands (?vcreq, ?vcinv — 10s cooldown)
    # ------------------------------------------------------------------

    async def _send_vc_request(
        self,
        ctx: commands.Context[DhwaniBot],
        target: discord.Member,
        mode: Literal["req", "inv"],
    ) -> None:
        guild = ctx.guild
        if guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(ctx, "Server Only", "This command can only be used inside a server.")
            return

        if target.bot or target.id == ctx.author.id:
            await send_error(
                ctx,
                "Invalid Target",
                "Pick another human member to send a VC request to.",
                footer="Dhwani • VC Request",
            )
            return

        invoker_vc = ctx.author.voice.channel if ctx.author.voice else None
        target_vc = target.voice.channel if target.voice else None
        if invoker_vc is None or target_vc is None:
            await send_error(
                ctx,
                "Both Must Be in VC",
                "Both of the members must be in a voice channel",
                footer="Dhwani • VC Request",
            )
            return

        if not is_non_hidden_vc(invoker_vc) or not is_non_hidden_vc(target_vc):
            await send_error(
                ctx,
                "Hidden Channel",
                "VC requests cannot be used when either user is in a hidden voice channel.",
                footer="Dhwani • VC Request",
            )
            return

        if invoker_vc.id == target_vc.id:
            await send_error(
                ctx,
                "Already Together",
                f"You and {target.mention} are already in {invoker_vc.mention}.",
                footer="Dhwani • VC Request",
            )
            return

        view = VcRequestView(
            mode=mode,
            guild_id=guild.id,
            requester_id=ctx.author.id,
            target_id=target.id,
        )
        if mode == "req":
            title = "VC Join Request"
            desc = (
                f"{ctx.author.mention} wants to join you in {target_vc.mention}.\n"
                f"Click **Accept** to move them in, or **Reject** to decline."
            )
        else:
            title = "VC Invite"
            desc = (
                f"{ctx.author.mention} invited you to join {invoker_vc.mention}.\n"
                f"Click **Accept** to be moved there, or **Reject** to decline."
            )

        await log_vc_action(
            guild, f"vc{mode}", ctx.author, target, f"channel={target_vc.name}", db=self.bot.db
        )
        sent = await ctx.send(
            content=target.mention,
            embed=info_embed(title, desc, footer="Dhwani • VC Request (60s)"),
            view=view,
            allowed_mentions=discord.AllowedMentions(users=[target]),
        )
        view.message = sent

    @commands.hybrid_command(
        name="vcreq",
        description="Request to join another member's voice channel.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member whose voice channel you want to join.")
    async def vcreq(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        await self._send_vc_request(ctx, member, mode="req")

    @commands.hybrid_command(
        name="vcinv",
        description="Invite another member to move into your voice channel.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member to invite to your voice channel.")
    async def vcinv(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        await self._send_vc_request(ctx, member, mode="inv")

    # ------------------------------------------------------------------
    # Management VC Moderation Commands (2s cooldown)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="vcpull",
        description="Pull a member from their VC into your current VC.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member to pull into your voice channel.")
    async def vcpull(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        if not await self._require_management(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, reason = await self._can_target_member(
            ctx.guild, ctx.author, member, allow_bot=True
        )
        if not ok:
            await send_error(ctx, "Action Blocked", reason or "Cannot target member.", footer="Dhwani • VC Moderation")
            return

        invoker_vc = ctx.author.voice.channel if ctx.author.voice else None
        target_vc = member.voice.channel if member.voice else None
        if invoker_vc is None:
            await send_error(ctx, "Not in VC", "Join a voice channel first.", footer="Dhwani • VC Moderation")
            return
        if target_vc is None:
            await send_error(ctx, "Target Not in VC", f"{member.mention} is not in a voice channel.", footer="Dhwani • VC Moderation")
            return
        if target_vc.id == invoker_vc.id:
            await send_error(ctx, "Already Here", f"{member.mention} is already in {invoker_vc.mention}.", footer="Dhwani • VC Moderation")
            return
        if not ctx.guild.me.guild_permissions.move_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Move Members** permission.", footer="Dhwani • VC Moderation")
            return

        try:
            await member.move_to(invoker_vc, reason=f"vcpull by {ctx.author}")
        except discord.HTTPException as exc:
            await send_error(ctx, "Pull Failed", f"Could not move {member.mention}: {exc}", footer="Dhwani • VC Moderation")
            return

        await log_vc_action(ctx.guild, "vcpull", ctx.author, member, f"Moved to {invoker_vc.name}", db=self.bot.db)
        await send_success(
            ctx,
            "Member Pulled",
            f"Moved {member.mention} into {invoker_vc.mention}.",
            footer=f"Dhwani • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcdrag",
        description="Move a member from their current VC to a target voice channel.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member to move.", channel="Destination voice channel.")
    async def vcdrag(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        channel: discord.VoiceChannel | discord.StageChannel,
    ) -> None:
        if not await self._require_management(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, reason = await self._can_target_member(
            ctx.guild, ctx.author, member, allow_bot=True
        )
        if not ok:
            await send_error(ctx, "Action Blocked", reason or "Cannot target member.", footer="Dhwani • VC Moderation")
            return

        if member.voice is None or member.voice.channel is None:
            await send_error(ctx, "Target Not in VC", f"{member.mention} is not in a voice channel.", footer="Dhwani • VC Moderation")
            return
        if member.voice.channel.id == channel.id:
            await send_error(ctx, "Already There", f"{member.mention} is already in {channel.mention}.", footer="Dhwani • VC Moderation")
            return
        if not ctx.guild.me.guild_permissions.move_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Move Members** permission.", footer="Dhwani • VC Moderation")
            return

        try:
            await member.move_to(channel, reason=f"vcdrag by {ctx.author}")
        except discord.HTTPException as exc:
            await send_error(ctx, "Drag Failed", f"Could not move {member.mention}: {exc}", footer="Dhwani • VC Moderation")
            return

        await log_vc_action(ctx.guild, "vcdrag", ctx.author, member, f"Dragged to {channel.name}", db=self.bot.db)
        await send_success(
            ctx,
            "Member Moved",
            f"Dragged {member.mention} into {channel.mention}.",
            footer=f"Dhwani • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcdragme",
        description="Move yourself into a member's non-hidden voice channel.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member whose voice channel you want to move into.")
    async def vcdragme(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        if not await self._require_vc_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        if member.id == ctx.author.id:
            await send_error(ctx, "Invalid Target", "You cannot drag yourself to yourself.", footer="Dhwani • VC Moderation")
            return

        invoker_vc = ctx.author.voice.channel if ctx.author.voice else None
        target_vc = member.voice.channel if member.voice else None
        if invoker_vc is None or target_vc is None:
            await send_error(
                ctx,
                "Both Must Be in VC",
                "Both of the members must be in a voice channel",
                footer="Dhwani • VC Moderation",
            )
            return

        if not is_non_hidden_vc(target_vc):
            await send_error(
                ctx,
                "Hidden Channel",
                f"{target_vc.mention} is hidden and cannot be entered via `?vcdragme`.",
                footer="Dhwani • VC Moderation",
            )
            return

        if invoker_vc.id == target_vc.id:
            await send_error(ctx, "Already Together", f"You are already in {target_vc.mention}.", footer="Dhwani • VC Moderation")
            return

        if not ctx.guild.me.guild_permissions.move_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Move Members** permission.", footer="Dhwani • VC Moderation")
            return

        try:
            await ctx.author.move_to(
                target_vc, reason=f"vcdragme to {member} ({member.id})"
            )
        except discord.HTTPException as exc:
            await send_error(ctx, "Move Failed", f"Could not move you into {target_vc.mention}: {exc}", footer="Dhwani • VC Moderation")
            return

        await log_vc_action(ctx.guild, "vcdragme", ctx.author, member, f"Moved self to {target_vc.name}", db=self.bot.db)
        await send_success(
            ctx,
            "Moved to Channel",
            f"Moved {ctx.author.mention} into {target_vc.mention} with {member.mention}.",
            footer=f"Dhwani • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcdc",
        description="Disconnect a member from their current voice channel.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member to disconnect.", reason="Optional reason.")
    async def vcdc(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        *,
        reason: str = "No reason provided",
    ) -> None:
        if not await self._require_management(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(
            ctx.guild, ctx.author, member, allow_bot=True
        )
        if not ok:
            await send_error(ctx, "Action Blocked", block_reason or "Cannot target member.", footer="Dhwani • VC Moderation")
            return

        if member.voice is None or member.voice.channel is None:
            await send_error(ctx, "Target Not in VC", f"{member.mention} is not in a voice channel.", footer="Dhwani • VC Moderation")
            return
        if not ctx.guild.me.guild_permissions.move_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Move Members** permission.", footer="Dhwani • VC Moderation")
            return

        clean_reason = reason.strip()[:200] or "No reason provided"
        old_vc = member.voice.channel
        try:
            await member.move_to(None, reason=f"vcdc by {ctx.author}: {clean_reason}")
        except discord.HTTPException as exc:
            await send_error(ctx, "Disconnect Failed", f"Could not disconnect {member.mention}: {exc}", footer="Dhwani • VC Moderation")
            return

        await self.bot.db.add_vc_punishment_history(
            ctx.guild.id, member.id, "dc", ctx.author.id, None, clean_reason
        )
        case_id = await self._record_vc_case(
            guild=ctx.guild,
            action_type="vcdc",
            target=member,
            actor=ctx.author,
            duration=None,
            reason=clean_reason,
            details=f"Disconnected from {old_vc.name} ({clean_reason})",
        )
        await send_success(
            ctx,
            "Member Disconnected",
            f"Disconnected {member.mention} from {old_vc.mention}.\n**Case ID:** `{case_id}`\n**Reason:** {clean_reason}",
            footer=f"Dhwani • Case {case_id} • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcmute",
        description="Server voice-mute a member (persists if not currently in VC).",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(
        member="Member to voice-mute.",
        duration="Optional duration (e.g. 10m, 2h, 1h30m).",
        reason="Optional reason.",
    )
    async def vcmute(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        duration: str | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        if not await self._require_vc_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(ctx, "Action Blocked", block_reason or "Cannot target member.", footer="Dhwani • VC Moderation")
            return
        if not ctx.guild.me.guild_permissions.mute_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Mute Members** permission.", footer="Dhwani • VC Moderation")
            return

        secs, duration_label, clean_reason = _split_duration_and_reason(duration, reason)
        expires_at = int(time.time()) + secs if secs is not None else None

        await self.bot.db.upsert_vc_punishment(
            ctx.guild.id,
            member.id,
            "mute",
            expires_at,
            clean_reason,
            ctx.author.id,
            pending_revert=0,
        )
        await self.bot.db.add_vc_punishment_history(
            ctx.guild.id,
            member.id,
            "mute",
            ctx.author.id,
            duration_label or "Indefinite",
            clean_reason,
        )

        in_vc = member.voice is not None and member.voice.channel is not None
        if in_vc:
            try:
                await member.edit(mute=True, reason=f"vcmute by {ctx.author}: {clean_reason}")
            except discord.HTTPException as exc:
                await send_error(ctx, "VC Mute Failed", f"Could not mute {member.mention}: {exc}", footer="Dhwani • VC Moderation")
                return

        case_id = await self._record_vc_case(
            guild=ctx.guild,
            action_type="vcmute",
            target=member,
            actor=ctx.author,
            duration=duration_label or "Indefinite",
            reason=clean_reason,
        )
        note = (
            "Applied immediately in VC."
            if in_vc
            else "The member is currently not connected to a voice channel. This will take effect once they join."
        )
        await send_success(
            ctx,
            "VC Mute Applied",
            f"Server-muted {member.mention}.\n**Case ID:** `{case_id}`\n**Expires:** {_format_expiry(expires_at)}\n**Reason:** {clean_reason}\n{note}",
            footer=f"Dhwani • Case {case_id} • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcunmute",
        description="Lift a member's VC mute.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member to unmute.", reason="Optional reason.")
    async def vcunmute(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        *,
        reason: str = "No reason provided",
    ) -> None:
        if not await self._require_vc_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(ctx, "Action Blocked", block_reason or "Cannot target member.", footer="Dhwani • VC Moderation")
            return
        if not ctx.guild.me.guild_permissions.mute_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Mute Members** permission.", footer="Dhwani • VC Moderation")
            return

        clean_reason = reason.strip()[:200] or "No reason provided"
        if member.voice is not None and member.voice.channel is not None:
            try:
                await member.edit(mute=False, reason=f"vcunmute by {ctx.author}: {clean_reason}")
            except discord.HTTPException as exc:
                await send_error(ctx, "VC Unmute Failed", f"Could not unmute {member.mention}: {exc}", footer="Dhwani • VC Moderation")
                return
            await self.bot.db.delete_vc_punishment(ctx.guild.id, member.id, "mute")
            note = "Unmuted immediately in VC."
        else:
            existing = await self.bot.db.get_vc_punishment(ctx.guild.id, member.id, "mute")
            if existing is not None:
                await self.bot.db.mark_vc_punishment_pending_revert(
                    ctx.guild.id, member.id, "mute"
                )
            note = "The member is currently not connected to a voice channel. This will take effect once they join."

        await self.bot.db.add_vc_punishment_history(
            ctx.guild.id, member.id, "unmute", ctx.author.id, None, clean_reason
        )
        case_id = await self._record_vc_case(
            guild=ctx.guild,
            action_type="vcunmute",
            target=member,
            actor=ctx.author,
            duration=None,
            reason=clean_reason,
        )
        await send_success(
            ctx,
            "VC Mute Lifted",
            f"Removed VC mute for {member.mention}.\n**Case ID:** `{case_id}`\n**Reason:** {clean_reason}\n{note}",
            footer=f"Dhwani • Case {case_id} • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcdeaf",
        description="Server voice-deafen a member (persists if not currently in VC).",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(
        member="Member to voice-deafen.",
        duration="Optional duration (e.g. 10m, 2h, 1h30m).",
        reason="Optional reason.",
    )
    async def vcdeaf(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        duration: str | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        if not await self._require_vc_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(ctx, "Action Blocked", block_reason or "Cannot target member.", footer="Dhwani • VC Moderation")
            return
        if not ctx.guild.me.guild_permissions.deafen_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Deafen Members** permission.", footer="Dhwani • VC Moderation")
            return

        secs, duration_label, clean_reason = _split_duration_and_reason(duration, reason)
        expires_at = int(time.time()) + secs if secs is not None else None

        await self.bot.db.upsert_vc_punishment(
            ctx.guild.id,
            member.id,
            "deaf",
            expires_at,
            clean_reason,
            ctx.author.id,
            pending_revert=0,
        )
        await self.bot.db.add_vc_punishment_history(
            ctx.guild.id,
            member.id,
            "deaf",
            ctx.author.id,
            duration_label or "Indefinite",
            clean_reason,
        )

        in_vc = member.voice is not None and member.voice.channel is not None
        if in_vc:
            try:
                await member.edit(deafen=True, reason=f"vcdeaf by {ctx.author}: {clean_reason}")
            except discord.HTTPException as exc:
                await send_error(ctx, "VC Deafen Failed", f"Could not deafen {member.mention}: {exc}", footer="Dhwani • VC Moderation")
                return

        case_id = await self._record_vc_case(
            guild=ctx.guild,
            action_type="vcdeaf",
            target=member,
            actor=ctx.author,
            duration=duration_label or "Indefinite",
            reason=clean_reason,
        )
        note = (
            "Applied immediately in VC."
            if in_vc
            else "The member is currently not connected to a voice channel. This will take effect once they join."
        )
        await send_success(
            ctx,
            "VC Deafen Applied",
            f"Server-deafened {member.mention}.\n**Case ID:** `{case_id}`\n**Expires:** {_format_expiry(expires_at)}\n**Reason:** {clean_reason}\n{note}",
            footer=f"Dhwani • Case {case_id} • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcundeaf",
        description="Lift a member's VC deafen.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member to undeafen.", reason="Optional reason.")
    async def vcundeaf(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        *,
        reason: str = "No reason provided",
    ) -> None:
        if not await self._require_vc_mod(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(ctx, "Action Blocked", block_reason or "Cannot target member.", footer="Dhwani • VC Moderation")
            return
        if not ctx.guild.me.guild_permissions.deafen_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Deafen Members** permission.", footer="Dhwani • VC Moderation")
            return

        clean_reason = reason.strip()[:200] or "No reason provided"
        if member.voice is not None and member.voice.channel is not None:
            try:
                await member.edit(deafen=False, reason=f"vcundeaf by {ctx.author}: {clean_reason}")
            except discord.HTTPException as exc:
                await send_error(ctx, "VC Undeafen Failed", f"Could not undeafen {member.mention}: {exc}", footer="Dhwani • VC Moderation")
                return
            await self.bot.db.delete_vc_punishment(ctx.guild.id, member.id, "deaf")
            note = "Undeafened immediately in VC."
        else:
            existing = await self.bot.db.get_vc_punishment(ctx.guild.id, member.id, "deaf")
            if existing is not None:
                await self.bot.db.mark_vc_punishment_pending_revert(
                    ctx.guild.id, member.id, "deaf"
                )
            note = "The member is currently not connected to a voice channel. This will take effect once they join."

        await self.bot.db.add_vc_punishment_history(
            ctx.guild.id, member.id, "undeaf", ctx.author.id, None, clean_reason
        )
        case_id = await self._record_vc_case(
            guild=ctx.guild,
            action_type="vcundeaf",
            target=member,
            actor=ctx.author,
            duration=None,
            reason=clean_reason,
        )
        await send_success(
            ctx,
            "VC Deafen Lifted",
            f"Removed VC deafen for {member.mention}.\n**Case ID:** `{case_id}`\n**Reason:** {clean_reason}\n{note}",
            footer=f"Dhwani • Case {case_id} • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcban",
        description="Ban a member from joining public, non-TempVoice VCs.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(
        member="Member to VC-ban.",
        duration="Optional duration (e.g. 30m, 2h, 1d).",
        reason="Optional reason.",
    )
    async def vcban(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        duration: str | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        if not await self._require_management(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(ctx, "Action Blocked", block_reason or "Cannot target member.", footer="Dhwani • VC Moderation")
            return
        if not ctx.guild.me.guild_permissions.move_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Move Members** permission.", footer="Dhwani • VC Moderation")
            return

        secs, duration_label, clean_reason = _split_duration_and_reason(duration, reason)
        expires_at = int(time.time()) + secs if secs is not None else None

        await self.bot.db.upsert_vc_punishment(
            ctx.guild.id,
            member.id,
            "ban",
            expires_at,
            clean_reason,
            ctx.author.id,
            pending_revert=0,
        )
        await self.bot.db.add_vc_punishment_history(
            ctx.guild.id,
            member.id,
            "ban",
            ctx.author.id,
            duration_label or "Indefinite",
            clean_reason,
        )

        disconnected = False
        if (
            member.voice is not None
            and member.voice.channel is not None
            and is_public_vc(member.voice.channel)
        ):
            try:
                await member.move_to(None, reason=f"vcban by {ctx.author}: {clean_reason}")
                disconnected = True
            except discord.HTTPException:
                pass

        case_id = await self._record_vc_case(
            guild=ctx.guild,
            action_type="vcban",
            target=member,
            actor=ctx.author,
            duration=duration_label or "Indefinite",
            reason=clean_reason,
        )
        extra = (
            " Disconnected from public VC."
            if disconnected
            else " They will be blocked from all public VCs."
        )
        await send_success(
            ctx,
            "VC Ban Applied",
            f"VC-banned {member.mention}.{extra}\n**Case ID:** `{case_id}`\n**Expires:** {_format_expiry(expires_at)}\n**Reason:** {clean_reason}",
            footer=f"Dhwani • Case {case_id} • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vcunban",
        description="Remove a member's VC ban.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member to unban from VCs.", reason="Optional reason.")
    async def vcunban(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member,
        *,
        reason: str = "No reason provided",
    ) -> None:
        if not await self._require_management(ctx) or ctx.guild is None:
            return

        clean_reason = reason.strip()[:200] or "No reason provided"
        removed = await self.bot.db.delete_vc_punishment(ctx.guild.id, member.id, "ban")
        if not removed:
            await send_error(
                ctx,
                "Not VC Banned",
                f"{member.mention} does not have an active VC ban.",
                footer="Dhwani • VC Moderation",
            )
            return

        await self.bot.db.add_vc_punishment_history(
            ctx.guild.id, member.id, "unban", ctx.author.id, None, clean_reason
        )
        case_id = await self._record_vc_case(
            guild=ctx.guild,
            action_type="vcunban",
            target=member,
            actor=ctx.author,
            duration=None,
            reason=clean_reason,
        )
        await send_success(
            ctx,
            "VC Ban Removed",
            f"Lifted the VC ban for {member.mention}.\n**Case ID:** `{case_id}`\n**Reason:** {clean_reason}",
            footer=f"Dhwani • Case {case_id} • Staff: {ctx.author.display_name}",
        )

    @commands.hybrid_command(
        name="vchistory",
        description="View a member's past VC punishment history.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 2, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.describe(member="Member whose VC punishment history to inspect.")
    async def vchistory(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        if not await self._require_vc_mod(ctx) or ctx.guild is None:
            return

        records = await self.bot.db.get_vc_punishment_history(
            ctx.guild.id, member.id, limit=150
        )
        if not records:
            await send_info(
                ctx,
                f"VC History — {member.display_name}",
                f"{member.mention} has no recorded VC punishments in **{ctx.guild.name}**.",
                footer="Dhwani • VC History",
            )
            return

        if len(records) <= VC_HISTORY_PER_PAGE:
            await send_info(
                ctx,
                f"VC History — {member.display_name}",
                _format_vc_history_lines(records),
                footer=f"Dhwani • Page 1/1 ({len(records)} total)",
            )
            return

        view = VcHistoryView(
            invoker_id=ctx.author.id,
            member_display_name=member.display_name,
            guild_id=ctx.guild.id,
            records=records,
        )
        sent = await ctx.send(
            embed=view.build_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent

    # ------------------------------------------------------------------
    # Admin-Only VC Commands (?vcpullall, ?vcbomb, ?vcbomb stop)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="vcpullall",
        description="Pull all non-bot members from a VC into your current VC (Admin only).",
    )
    @commands.guild_only()
    @app_commands.describe(channel="Source voice channel to pull members from.")
    async def vcpullall(
        self,
        ctx: commands.Context[DhwaniBot],
        channel: discord.VoiceChannel | discord.StageChannel,
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        dest_vc = ctx.author.voice.channel if ctx.author.voice else None
        if dest_vc is None:
            await send_error(ctx, "Not in VC", "Join a voice channel first.", footer="Dhwani • VC Admin")
            return
        if dest_vc.id == channel.id:
            await send_error(ctx, "Same Channel", f"You are already in {channel.mention}.", footer="Dhwani • VC Admin")
            return
        if not ctx.guild.me.guild_permissions.move_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Move Members** permission.", footer="Dhwani • VC Admin")
            return

        targets = [m for m in list(channel.members) if not m.bot]
        if not targets:
            await send_error(
                ctx,
                "No Members Found",
                f"There are no non-bot members in {channel.mention}.",
                footer="Dhwani • VC Admin",
            )
            return

        await ctx.defer()
        moved = 0
        for member in targets:
            try:
                await member.move_to(
                    dest_vc, reason=f"vcpullall by {ctx.author} ({ctx.author.id})"
                )
                moved += 1
            except discord.HTTPException:
                pass
            await asyncio.sleep(0.4)

        await log_vc_action(
            ctx.guild,
            "vcpullall",
            ctx.author,
            channel,
            f"Moved {moved}/{len(targets)} members to {dest_vc.name}",
            db=self.bot.db,
        )
        await send_success(
            ctx,
            "Pull All Complete",
            f"Moved **{moved}** of **{len(targets)}** member(s) from {channel.mention} into {dest_vc.mention}.",
            footer=f"Dhwani • Admin: {ctx.author.display_name}",
        )

    @commands.hybrid_group(
        name="vcbomb",
        description="Rapidly move a member across public VCs every 10s for 5 minutes (Admin only).",
        fallback="start",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to VC-bomb.")
    async def vcbomb_group(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        assert isinstance(ctx.author, discord.Member)

        ok, block_reason = await self._can_target_member(ctx.guild, ctx.author, member)
        if not ok:
            await send_error(ctx, "Action Blocked", block_reason or "Cannot target member.", footer="Dhwani • VC Admin")
            return

        if member.voice is None or member.voice.channel is None:
            await send_error(
                ctx,
                "Target Not in VC",
                f"{member.mention} must currently be in a voice channel.",
                footer="Dhwani • VC Admin",
            )
            return

        if not ctx.guild.me.guild_permissions.move_members:
            await send_error(ctx, "Bot Missing Permission", "Dhwani needs **Move Members** permission.", footer="Dhwani • VC Admin")
            return

        bomb_key = (ctx.guild.id, member.id)
        existing = self._active_bombs.get(bomb_key)
        if existing is not None and not existing[1].done() and time.time() < existing[0]:
            await send_error(
                ctx,
                "Already Active",
                f"A VC bomb is already running on {member.mention}. Run `vcbomb stop @user` to cancel it.",
                footer="Dhwani • VC Admin",
            )
            return

        public_vcs = [
            ch for ch in ctx.guild.voice_channels if is_public_vc(ch)
        ]
        if len(public_vcs) < 2:
            await send_error(
                ctx,
                "Not Enough Public VCs",
                "Need at least **2** public, non-TempVoice voice channels for `?vcbomb`.",
                footer="Dhwani • VC Admin",
            )
            return

        guild = ctx.guild
        target_id = member.id
        end_time = time.time() + VC_BOMB_DURATION_SECONDS

        async def _bomb_runner() -> None:
            try:
                while time.time() < end_time:
                    target = guild.get_member(target_id)
                    if target is None:
                        break

                    if target.voice is not None and target.voice.channel is not None:
                        current_id = target.voice.channel.id
                        choices = [
                            ch
                            for ch in guild.voice_channels
                            if is_public_vc(ch) and ch.id != current_id
                        ]
                        if choices:
                            try:
                                await target.move_to(
                                    random.choice(choices), reason="VC bomb active"
                                )
                            except discord.HTTPException:
                                pass

                    remaining = end_time - time.time()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(VC_BOMB_INTERVAL_SECONDS, remaining))
            except asyncio.CancelledError:
                raise
            finally:
                self._active_bombs.pop(bomb_key, None)

        task = asyncio.create_task(_bomb_runner())
        self._active_bombs[bomb_key] = (end_time, task)

        await self.bot.db.add_vc_punishment_history(
            ctx.guild.id,
            member.id,
            "bomb",
            ctx.author.id,
            "5m",
            f"Bounced across {len(public_vcs)} public VCs",
        )
        case_id = await self._record_vc_case(
            guild=ctx.guild,
            action_type="vcbomb",
            target=member,
            actor=ctx.author,
            duration="5m",
            reason=f"Bounced across {len(public_vcs)} public VCs",
            details=f"Started 5m VC bomb across {len(public_vcs)} public VCs",
        )
        await send_neutral(
            ctx,
            "VC Bomb Started",
            f"Bouncing {member.mention} across **{len(public_vcs)}** public VCs every **10s** until <t:{int(end_time)}:T> (persists if they leave & rejoin).\n**Case ID:** `{case_id}`\nUse `vcbomb stop {member.mention}` to cancel early.",
            footer=f"Dhwani • Case {case_id} • Admin: {ctx.author.display_name}",
        )

    @vcbomb_group.command(
        name="stop",
        description="Stop an active VC bomb on a member (Admin only).",
    )
    @app_commands.describe(member="Member whose VC bomb should be stopped.")
    async def vcbomb_stop(
        self, ctx: commands.Context[DhwaniBot], member: discord.Member
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        bomb_key = (ctx.guild.id, member.id)
        entry = self._active_bombs.pop(bomb_key, None)
        if entry is None or entry[1].done():
            await send_error(
                ctx,
                "Not Active",
                f"There is no active VC bomb running on {member.mention}.",
                footer="Dhwani • VC Admin",
            )
            return

        entry[1].cancel()
        await log_vc_action(ctx.guild, "vcbomb_stop", ctx.author, member, "Stopped early", db=self.bot.db)
        await send_success(
            ctx,
            "VC Bomb Stopped",
            f"Stopped the VC bomb on {member.mention}.",
            footer=f"Dhwani • Admin: {ctx.author.display_name}",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register VcCog with the bot."""
    await bot.add_cog(VcCog(bot))

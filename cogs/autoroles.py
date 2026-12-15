"""Hybrid AutoRoles module: VC AutoRoles, Server Tag AutoRoles, and Vanity Status AutoRoles."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.telemetry import is_premium_guild
from utils.embeds import info_embed, send_error, send_info, send_success
from utils.emojis import e
from utils.permissions import check_manageable_role

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.autoroles")

FREE_VCROLE_LIMIT = 1
PREMIUM_VCROLE_LIMIT = 3
TAG_REFRESH_DELAY_SECS = 0.35

_VANITY_PREFIX_RE = re.compile(
    r"^(?:https?://)?(?:(?:www\.)?discord\.com/invite/|(?:www\.)?discord\.gg/|\.gg/)",
    re.IGNORECASE,
)


def normalize_vanity_slug(raw: str) -> str:
    """Normalize a vanity invite/slash input into a clean lowercase slug."""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    cleaned = _VANITY_PREFIX_RE.sub("", cleaned)
    cleaned = cleaned.strip("/")
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return ""
    return cleaned.lower()


def vanity_matches_status(status_text: str, slug: str) -> bool:
    """Match ``discord.gg/<slug>``, ``.gg/<slug>``, ``discord.com/invite/<slug>``, or ``/<slug>`` cleanly."""
    if not status_text or not slug:
        return False
    pattern = re.compile(
        rf"(?:^|\s)(?:(?:https?://)?(?:discord\.gg|discord\.com/invite|\.gg)/|/){re.escape(slug)}(?=$|[\s.,!?\"'\)\]:;])",
        re.IGNORECASE,
    )
    return pattern.search(status_text) is not None


def _has_server_tag(user_or_member: discord.abc.User, guild_id: int) -> bool:
    """Return True if user/member actively displays *guild_id*'s Discord Server Tag."""
    pg = getattr(user_or_member, "primary_guild", None)
    if pg is None:
        return False
    return bool(getattr(pg, "identity_enabled", False) and getattr(pg, "id", None) == guild_id)


def _extract_custom_status_texts(member: discord.Member) -> list[str]:
    texts: list[str] = []
    for act in getattr(member, "activities", ()) or ():
        if isinstance(act, discord.CustomActivity):
            for candidate in (getattr(act, "state", None), getattr(act, "name", None)):
                if isinstance(candidate, str) and candidate.strip():
                    texts.append(candidate.strip())
    return texts


class AutoRolesCog(commands.Cog, name="AutoRoles"):
    """Voice, Server Tag, and Vanity Status AutoRoles."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        self._vc_synced_once = False

    async def _require_manage_roles(self, ctx: commands.Context[DhwaniBot]) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return False
        if (
            ctx.author.id == ctx.guild.owner_id
            or ctx.author.guild_permissions.administrator
            or ctx.author.guild_permissions.manage_roles
            or await self.bot.is_owner(ctx.author)
        ):
            return True
        await send_error(ctx, "Permission Denied", "You are not allowed to use this command.")
        return False

    async def _validate_role_target(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> bool:
        assert ctx.guild is not None
        if not ctx.guild.me.guild_permissions.manage_roles:
            await send_error(
                ctx,
                "Bot Missing Permission",
                "Dhwani needs **Manage Roles** permission to manage autoroles.",
            )
            return False
        ok, err_msg = check_manageable_role(ctx.guild, role)
        if not ok:
            await send_error(ctx, "Role Hierarchy Error", err_msg)
            return False
        return True

    async def _count_live_vcroles(self, guild: discord.Guild) -> int:
        entries = await self.bot.db.get_vcroles(guild.id)
        live = 0
        for entry in entries:
            if guild.get_role(entry.role_id) is None:
                await self.bot.db.remove_vcrole(guild.id, entry.target_type, entry.role_id)
            else:
                live += 1
        return live

    # ------------------------------------------------------------------
    # Real-Time Listeners
    # ------------------------------------------------------------------

    @commands.Cog.listener("on_ready")
    async def _sync_vcroles_on_ready(self) -> None:
        if self._vc_synced_once:
            return
        self._vc_synced_once = True
        try:
            guild_ids = await self.bot.db.get_all_vcroles_guild_ids()
        except Exception:
            logger.exception("Failed loading vcrole guild IDs on startup.")
            return

        for gid in guild_ids:
            guild = self.bot.get_guild(gid)
            if guild is None or not guild.me.guild_permissions.manage_roles:
                continue
            entries = await self.bot.db.get_vcroles(gid)
            human_roles: list[discord.Role] = []
            bot_roles: list[discord.Role] = []
            for entry in entries:
                role = guild.get_role(entry.role_id)
                if role is None:
                    continue
                if not check_manageable_role(guild, role)[0]:
                    continue
                if entry.target_type == "bots":
                    bot_roles.append(role)
                else:
                    human_roles.append(role)

            if not human_roles and not bot_roles:
                continue

            for member in list(guild.members):
                target_roles = bot_roles if member.bot else human_roles
                if not target_roles:
                    continue
                in_vc = member.voice is not None and member.voice.channel is not None
                if in_vc:
                    missing = [r for r in target_roles if r not in member.roles]
                    if missing:
                        try:
                            await member.add_roles(*missing, reason="VC AutoRole startup sync")
                        except (discord.Forbidden, discord.HTTPException):
                            pass
                else:
                    extra = [r for r in target_roles if r in member.roles]
                    if extra:
                        try:
                            await member.remove_roles(*extra, reason="VC AutoRole startup sync")
                        except (discord.Forbidden, discord.HTTPException):
                            pass

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        joined = before.channel is None and after.channel is not None
        left = before.channel is not None and after.channel is None
        if not joined and not left:
            return  # Switching VCs must not flicker roles.

        guild = member.guild
        if not guild.me.guild_permissions.manage_roles:
            return
        target_type = "bots" if member.bot else "humans"
        entries = await self.bot.db.get_vcroles(guild.id, target_type)
        if not entries:
            return

        valid_roles: list[discord.Role] = []
        for entry in entries:
            role = guild.get_role(entry.role_id)
            if role is not None and check_manageable_role(guild, role)[0]:
                valid_roles.append(role)
        if not valid_roles:
            return

        if joined:
            to_add = [r for r in valid_roles if r not in member.roles]
            if to_add:
                try:
                    await member.add_roles(*to_add, reason="VC AutoRole join")
                except (discord.Forbidden, discord.HTTPException):
                    pass
        elif left:
            to_remove = [r for r in valid_roles if r in member.roles]
            if to_remove:
                try:
                    await member.remove_roles(*to_remove, reason="VC AutoRole leave")
                except (discord.Forbidden, discord.HTTPException):
                    pass

    async def _sync_member_tag_roles(
        self, guild: discord.Guild, member: discord.Member
    ) -> None:
        if member.bot or not guild.me.guild_permissions.manage_roles:
            return
        role_ids = await self.bot.db.get_tagroles(guild.id)
        if not role_ids:
            return

        valid_roles = [
            role
            for rid in role_ids
            if (role := guild.get_role(rid)) is not None
            and check_manageable_role(guild, role)[0]
        ]
        if not valid_roles:
            return

        if _has_server_tag(member, guild.id):
            to_add = [r for r in valid_roles if r not in member.roles]
            if to_add:
                try:
                    await member.add_roles(*to_add, reason="Server Tag AutoRole")
                except (discord.Forbidden, discord.HTTPException):
                    pass
        else:
            to_remove = [r for r in valid_roles if r in member.roles]
            if to_remove:
                try:
                    await member.remove_roles(*to_remove, reason="Server Tag AutoRole removed")
                except (discord.Forbidden, discord.HTTPException):
                    pass

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if after.bot:
            return
        b_pg = getattr(before, "primary_guild", None)
        a_pg = getattr(after, "primary_guild", None)
        if (
            getattr(b_pg, "id", None),
            getattr(b_pg, "identity_enabled", None),
        ) == (
            getattr(a_pg, "id", None),
            getattr(a_pg, "identity_enabled", None),
        ):
            return
        await self._sync_member_tag_roles(after.guild, after)

    @commands.Cog.listener()
    async def on_user_update(
        self, before: discord.User, after: discord.User
    ) -> None:
        if after.bot:
            return
        b_pg = getattr(before, "primary_guild", None)
        a_pg = getattr(after, "primary_guild", None)
        if (
            getattr(b_pg, "id", None),
            getattr(b_pg, "identity_enabled", None),
        ) == (
            getattr(a_pg, "id", None),
            getattr(a_pg, "identity_enabled", None),
        ):
            return

        tag_guild_ids = set(await self.bot.db.get_all_tagrole_guild_ids())
        if not tag_guild_ids:
            return
        for guild in list(self.bot.guilds):
            if guild.id not in tag_guild_ids:
                continue
            member = guild.get_member(after.id)
            if member is not None:
                await self._sync_member_tag_roles(guild, member)

    @commands.Cog.listener()
    async def on_presence_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if after.bot:
            return
        guild = after.guild
        if not guild.me.guild_permissions.manage_roles:
            return
        entries = await self.bot.db.get_vanityroles(guild.id)
        if not entries:
            return

        status_texts = _extract_custom_status_texts(after)
        to_add: list[discord.Role] = []
        to_remove: list[discord.Role] = []
        for entry in entries:
            role = guild.get_role(entry.role_id)
            if role is None or not check_manageable_role(guild, role)[0]:
                continue
            matched = any(vanity_matches_status(t, entry.vanity_slug) for t in status_texts)
            if matched and role not in after.roles:
                to_add.append(role)
            elif not matched and role in after.roles:
                to_remove.append(role)

        if to_add:
            try:
                await after.add_roles(*to_add, reason="Vanity Status AutoRole")
            except (discord.Forbidden, discord.HTTPException):
                pass
        if to_remove:
            try:
                await after.remove_roles(*to_remove, reason="Vanity Status AutoRole cleared")
            except (discord.Forbidden, discord.HTTPException):
                pass

    # ------------------------------------------------------------------
    # ?vcrole / /vcrole Hybrid Group
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="vcrole",
        description="Manage Voice Channel AutoRoles for humans and bots.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def vcrole_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        await self.vcrole_list(ctx)

    @vcrole_group.group(
        name="humans",
        description="Manage VC AutoRoles for human members.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def vcrole_humans_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        await self.vcrole_list(ctx)

    @vcrole_humans_group.command(
        name="add",
        description="Automatically give a role when a human joins any voice channel.",
    )
    @commands.guild_only()
    @app_commands.describe(role="Role to assign while in voice.")
    async def vcrole_humans_add(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        if not await self._validate_role_target(ctx, role):
            return

        existing = await self.bot.db.get_vcroles(ctx.guild.id, "humans")
        if any(e_.role_id == role.id for e_ in existing):
            await send_info(ctx, "Already Configured", f"{role.mention} is already a human VC role.")
            return

        is_prem = await is_premium_guild(ctx.guild.id, db=self.bot.db)
        cap = PREMIUM_VCROLE_LIMIT if is_prem else FREE_VCROLE_LIMIT
        if await self._count_live_vcroles(ctx.guild) >= cap:
            tier_msg = "Premium servers" if is_prem else "Free servers"
            await send_error(
                ctx,
                "VC Role Limit Reached",
                f"{tier_msg} can bind up to **{cap}** VC AutoRole(s). Remove one before adding another.",
            )
            return

        await self.bot.db.add_vcrole(ctx.guild.id, "humans", role.id)
        await send_success(
            ctx,
            f"{e('dw_success')} Human VC Role Added",
            f"Human members joining voice will receive {role.mention}.",
        )

    @vcrole_humans_group.command(
        name="remove",
        description="Remove a human VC AutoRole.",
    )
    @commands.guild_only()
    @app_commands.describe(role="Human VC role to remove.")
    async def vcrole_humans_remove(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        removed = await self.bot.db.remove_vcrole(ctx.guild.id, "humans", role.id)
        if not removed:
            await send_error(ctx, "Not Found", f"{role.mention} is not configured as a human VC role.")
            return
        await send_success(
            ctx,
            f"{e('dw_success')} Human VC Role Removed",
            f"Removed {role.mention} from human VC AutoRoles.",
        )

    @vcrole_group.group(
        name="bots",
        description="Manage VC AutoRoles for bots (Dhwani Premium).",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def vcrole_bots_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        await self.vcrole_list(ctx)

    @vcrole_bots_group.command(
        name="add",
        description="Automatically give a role when a bot joins voice (Dhwani Premium).",
    )
    @commands.guild_only()
    @app_commands.describe(role="Role to assign when bots join voice.")
    async def vcrole_bots_add(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        if not await is_premium_guild(ctx.guild.id, db=self.bot.db):
            await send_error(
                ctx,
                "Premium Feature",
                "Bot VC AutoRoles are a **Dhwani Premium** feature.",
            )
            return
        if not await self._validate_role_target(ctx, role):
            return

        existing = await self.bot.db.get_vcroles(ctx.guild.id, "bots")
        if any(e_.role_id == role.id for e_ in existing):
            await send_info(ctx, "Already Configured", f"{role.mention} is already a bot VC role.")
            return

        if await self._count_live_vcroles(ctx.guild) >= PREMIUM_VCROLE_LIMIT:
            await send_error(
                ctx,
                "VC Role Limit Reached",
                f"Premium servers can bind up to **{PREMIUM_VCROLE_LIMIT}** VC AutoRoles.",
            )
            return

        await self.bot.db.add_vcrole(ctx.guild.id, "bots", role.id)
        await send_success(
            ctx,
            f"{e('dw_success')} Bot VC Role Added",
            f"Bots joining voice will receive {role.mention}.",
        )

    @vcrole_bots_group.command(
        name="remove",
        description="Remove a bot VC AutoRole.",
    )
    @commands.guild_only()
    @app_commands.describe(role="Bot VC role to remove.")
    async def vcrole_bots_remove(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        removed = await self.bot.db.remove_vcrole(ctx.guild.id, "bots", role.id)
        if not removed:
            await send_error(ctx, "Not Found", f"{role.mention} is not configured as a bot VC role.")
            return
        await send_success(
            ctx,
            f"{e('dw_success')} Bot VC Role Removed",
            f"Removed {role.mention} from bot VC AutoRoles.",
        )

    @vcrole_group.command(
        name="list",
        description="View configured VC AutoRoles for this server.",
    )
    @commands.guild_only()
    async def vcrole_list(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        entries = await self.bot.db.get_vcroles(ctx.guild.id)
        is_prem = await is_premium_guild(ctx.guild.id, db=self.bot.db)
        cap = PREMIUM_VCROLE_LIMIT if is_prem else FREE_VCROLE_LIMIT
        if not entries:
            await send_info(
                ctx,
                f"VC AutoRoles — {ctx.guild.name}",
                f"No VC AutoRoles configured (limit: **{cap}**). Use `/vcrole humans add @role`.",
            )
            return

        lines: list[str] = []
        for entry in entries:
            role = ctx.guild.get_role(entry.role_id)
            label = role.mention if role else f"`Deleted Role {entry.role_id}`"
            lines.append(f"• **{entry.target_type.title()}:** {label}")
        await send_info(
            ctx,
            f"VC AutoRoles ({len(entries)}/{cap})",
            "\n".join(lines),
        )

    # ------------------------------------------------------------------
    # ?tagrole / /tagrole Hybrid Group
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="tagrole",
        description="Assign roles automatically to members wearing this server's Tag.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def tagrole_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        await self.tagrole_list(ctx)

    @tagrole_group.command(
        name="add",
        description="Bind a role awarded to members wearing this server's Tag.",
    )
    @commands.guild_only()
    @app_commands.describe(role="Role to grant for wearing the Server Tag.")
    async def tagrole_add(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        if not await self._validate_role_target(ctx, role):
            return
        added = await self.bot.db.add_tagrole(ctx.guild.id, role.id)
        if not added:
            await send_info(ctx, "Already Configured", f"{role.mention} is already a Server Tag role.")
            return
        await send_success(
            ctx,
            f"{e('dw_success')} Tag Role Added",
            f"Members wearing **{ctx.guild.name}**'s server tag will receive {role.mention}.",
        )

    @tagrole_group.command(
        name="remove",
        description="Unbind a Server Tag AutoRole.",
    )
    @commands.guild_only()
    @app_commands.describe(role="Server Tag role to remove.")
    async def tagrole_remove(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        removed = await self.bot.db.remove_tagrole(ctx.guild.id, role.id)
        if not removed:
            await send_error(ctx, "Not Found", f"{role.mention} is not configured as a Server Tag role.")
            return
        await send_success(
            ctx,
            f"{e('dw_success')} Tag Role Removed",
            f"Removed {role.mention} from Server Tag AutoRoles.",
        )

    @tagrole_group.command(
        name="list",
        description="List configured Server Tag AutoRoles.",
    )
    @commands.guild_only()
    async def tagrole_list(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        role_ids = await self.bot.db.get_tagroles(ctx.guild.id)
        if not role_ids:
            await send_info(
                ctx,
                f"Server Tag AutoRoles — {ctx.guild.name}",
                "No Server Tag roles configured. Use `/tagrole add @role`.",
            )
            return
        lines = [
            f"• {r.mention}" if (r := ctx.guild.get_role(rid)) else f"• `Deleted Role {rid}`"
            for rid in role_ids
        ]
        await send_info(ctx, f"Server Tag AutoRoles — {ctx.guild.name}", "\n".join(lines))

    @tagrole_group.command(
        name="refresh",
        description="Scan members and sync Server Tag AutoRoles where mismatched.",
    )
    @commands.guild_only()
    async def tagrole_refresh(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        if not ctx.guild.me.guild_permissions.manage_roles:
            await send_error(
                ctx,
                "Bot Missing Permission",
                "Dhwani needs **Manage Roles** permission to refresh Server Tag roles.",
            )
            return

        role_ids = await self.bot.db.get_tagroles(ctx.guild.id)
        valid_roles = [
            role
            for rid in role_ids
            if (role := ctx.guild.get_role(rid)) is not None
            and check_manageable_role(ctx.guild, role)[0]
        ]
        if not valid_roles:
            await send_error(
                ctx,
                "No Manageable Tag Roles",
                "No valid, manageable Server Tag roles are configured yet.",
            )
            return

        progress_msg = await ctx.send(
            embed=info_embed(
                "Syncing Server Tag Roles",
                f"Scanning **{len(ctx.guild.members)}** cached member(s) for tag mismatches...",
                guild_id=ctx.guild.id,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

        added_count = 0
        removed_count = 0
        scanned = 0
        for member in list(ctx.guild.members):
            if member.bot:
                continue
            scanned += 1
            has_tag = _has_server_tag(member, ctx.guild.id)
            if has_tag:
                to_add = [r for r in valid_roles if r not in member.roles]
                if to_add:
                    try:
                        await member.add_roles(*to_add, reason="Server Tag refresh")
                        added_count += 1
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                    await asyncio.sleep(TAG_REFRESH_DELAY_SECS)
            else:
                to_remove = [r for r in valid_roles if r in member.roles]
                if to_remove:
                    try:
                        await member.remove_roles(*to_remove, reason="Server Tag refresh")
                        removed_count += 1
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                    await asyncio.sleep(TAG_REFRESH_DELAY_SECS)

        summary_embed = info_embed(
            f"{e('dw_success')} Server Tag Sync Complete",
            (
                f"Scanned **{scanned}** human member(s) — "
                f"added roles to **{added_count}** and removed from **{removed_count}**."
            ),
            guild_id=ctx.guild.id,
        )
        summary_embed.color = discord.Color(0x57F287)
        try:
            await progress_msg.edit(
                embed=summary_embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            await ctx.send(embed=summary_embed, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------------
    # ?vanityrole / /vanityrole Hybrid Group
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="vanityrole",
        description="Assign roles automatically when members put your vanity invite in status.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def vanityrole_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        await self.vanityrole_list(ctx)

    @vanityrole_group.command(
        name="add",
        description="Bind a role to a vanity invite slug (defaults to this server's vanity URL).",
    )
    @commands.guild_only()
    @app_commands.describe(
        role="Role to grant while the vanity link appears in status.",
        vanity_text="Optional invite/slash text (e.g. /shantinivas or discord.gg/shantinivas).",
    )
    async def vanityrole_add(
        self,
        ctx: commands.Context[DhwaniBot],
        role: discord.Role,
        vanity_text: str | None = None,
    ) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        if not await self._validate_role_target(ctx, role):
            return

        raw_input = vanity_text.strip() if vanity_text else (ctx.guild.vanity_url_code or "")
        if not raw_input:
            await send_error(
                ctx,
                "Vanity Text Required",
                "This server has no Discord Vanity URL. Provide text like `/vanityrole add @role /yourslug`.",
            )
            return

        slug = normalize_vanity_slug(raw_input)
        if not slug:
            await send_error(
                ctx,
                "Invalid Vanity Slug",
                "Provide a valid single-token vanity slug (for example `/shantinivas` or `discord.gg/shantinivas`).",
            )
            return

        await self.bot.db.add_vanityrole(ctx.guild.id, role.id, slug)
        await send_success(
            ctx,
            f"{e('dw_success')} Vanity Role Configured",
            f"Members with `/{slug}` or `discord.gg/{slug}` in their status will receive {role.mention}.",
        )

    @vanityrole_group.command(
        name="remove",
        description="Remove a Vanity Status AutoRole.",
    )
    @commands.guild_only()
    @app_commands.describe(role="Vanity AutoRole to remove.")
    async def vanityrole_remove(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        removed = await self.bot.db.remove_vanityrole(ctx.guild.id, role.id)
        if not removed:
            await send_error(ctx, "Not Found", f"{role.mention} is not configured as a Vanity role.")
            return
        await send_success(
            ctx,
            f"{e('dw_success')} Vanity Role Removed",
            f"Removed {role.mention} from Vanity AutoRoles.",
        )

    @vanityrole_group.command(
        name="list",
        description="List configured Vanity Status AutoRoles.",
    )
    @commands.guild_only()
    async def vanityrole_list(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_manage_roles(ctx) or ctx.guild is None:
            return
        entries = await self.bot.db.get_vanityroles(ctx.guild.id)
        if not entries:
            await send_info(
                ctx,
                f"Vanity AutoRoles — {ctx.guild.name}",
                "No Vanity roles configured. Use `/vanityrole add @role [/slug]`.",
            )
            return
        lines = []
        for entry in entries:
            role = ctx.guild.get_role(entry.role_id)
            label = role.mention if role else f"`Deleted Role {entry.role_id}`"
            lines.append(f"• {label} → `/{entry.vanity_slug}` (`discord.gg/{entry.vanity_slug}`)")
        await send_info(ctx, f"Vanity AutoRoles — {ctx.guild.name}", "\n".join(lines))


async def setup(bot: DhwaniBot) -> None:
    """Register AutoRolesCog with the bot."""
    await bot.add_cog(AutoRolesCog(bot))

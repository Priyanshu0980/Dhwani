"""Server utility commands (?nick, ?avatar, ?userinfo, ?serverinfo, ?sync, ?syncemojis)."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import HAS_MEDIA_GALLERY, send_error, send_info, send_success
from utils.emojis import e, sync_application_emojis
from utils.logging_hooks import log_nick_action
from utils.permissions import is_any_mod_member, is_server_or_bot_owner
from utils.resolvers import (
    FlexibleMember,
    StrictMember,
    extract_explicit_member_id,
    fetch_member_by_id,
)

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.utility")

MAX_NICKNAME_LENGTH = 32
_CARD_DARK_ACCENT = 0x2B2D31

_FLAG_BADGE_MAP: tuple[tuple[str, str], ...] = (
    ("staff", "🛡️"),
    ("partner", "♾️"),
    ("early_supporter", "👑"),
    ("bug_hunter_level_2", "🪲"),
    ("bug_hunter", "🐛"),
    ("hypesquad_bravery", "🟣"),
    ("hypesquad_brilliance", "🔴"),
    ("hypesquad_balance", "🟢"),
    ("hypesquad", "🏰"),
    ("active_developer", "⚡"),
    ("early_verified_bot_developer", "🔧"),
    ("verified_bot_developer", "🔧"),
    ("verified_bot", "🤖"),
    ("discord_certified_moderator", "⚖️"),
)

_KEY_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("administrator", "Administrator"),
    ("manage_guild", "Manage Server"),
    ("manage_roles", "Manage Roles"),
    ("manage_channels", "Manage Channels"),
    ("manage_messages", "Manage Messages"),
    ("moderate_members", "Timeout Members"),
    ("ban_members", "Ban Members"),
    ("kick_members", "Kick Members"),
    ("manage_nicknames", "Manage Nicknames"),
    ("manage_webhooks", "Manage Webhooks"),
    ("manage_expressions", "Manage Expressions"),
    ("view_audit_log", "View Audit Log"),
    ("mention_everyone", "Mention Everyone"),
    ("move_members", "Move VC Members"),
    ("mute_members", "Mute VC Members"),
    ("deafen_members", "Deafen VC Members"),
)


def _format_dt_str(dt: datetime | None) -> str:
    if dt is None:
        return "Unknown"
    return dt.strftime("%m/%d/%Y, %I:%M %p")


def _build_badge_prefix(target: discord.User | discord.Member) -> str:
    badges: list[str] = []
    flags = getattr(target, "public_flags", None)
    if flags is not None:
        seen_icons: set[str] = set()
        for attr, icon in _FLAG_BADGE_MAP:
            if getattr(flags, attr, False) and icon not in seen_icons:
                seen_icons.add(icon)
                badges.append(icon)
    if isinstance(target, discord.Member) and getattr(target, "premium_since", None) is not None:
        badges.append("💎")
    return (" ".join(badges) + " ") if badges else ""


def _compute_join_position(guild: discord.Guild | None, target: discord.User | discord.Member) -> str:
    if guild is None or not isinstance(target, discord.Member) or target.joined_at is None:
        return "N/A"
    joined_members = [m for m in guild.members if m.joined_at is not None]
    joined_members.sort(key=lambda m: (m.joined_at, m.id))  # type: ignore[arg-type, return-value]
    for idx, mem in enumerate(joined_members, start=1):
        if mem.id == target.id:
            return str(idx)
    return "N/A"


class _UserInfoTabButton(discord.ui.Button["UserInfoView"]):
    """Interactive tab switcher for UserInfoView."""

    def __init__(self, label: str, tab_key: str, *, active: bool) -> None:
        super().__init__(
            label=label,
            style=discord.ButtonStyle.success if active else discord.ButtonStyle.secondary,
            custom_id=f"dhwani:ui_tab:{tab_key}",
        )
        self.tab_key = tab_key

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await view.handle_tab_click(interaction, self.tab_key)


class UserInfoView(discord.ui.LayoutView):
    """Components V2 multi-tab profile card for ?userinfo / /userinfo."""

    def __init__(
        self,
        *,
        bot: DhwaniBot,
        invoker_id: int,
        guild: discord.Guild | None,
        target: discord.User | discord.Member,
        fetched_user: discord.User | None = None,
        active_tab: str = "info",
    ) -> None:
        super().__init__(timeout=120.0)
        self.bot = bot
        self.invoker_id = invoker_id
        self.guild = guild
        self.target = target
        self.fetched_user = fetched_user
        self.active_tab = active_tab
        self.message: discord.Message | None = None
        self._tab_buttons: list[_UserInfoTabButton] = []
        self._build_layout(name_history=[])

    def _tab_row(self, *, disabled: bool = False) -> discord.ui.ActionRow[UserInfoView]:
        tabs = (
            ("Info", "info"),
            ("Permissions", "permissions"),
            ("Names", "names"),
            ("Avatar", "avatar"),
        )
        self._tab_buttons = []
        for label, key in tabs:
            btn = _UserInfoTabButton(label, key, active=(self.active_tab == key))
            btn.disabled = disabled
            self._tab_buttons.append(btn)
        return discord.ui.ActionRow(*self._tab_buttons)

    def _build_layout(
        self,
        *,
        name_history: list[tuple[int, str, str, str, int]],
        disabled: bool = False,
    ) -> None:
        self.clear_items()
        t = self.target
        badges_prefix = _build_badge_prefix(t)
        header = discord.ui.TextDisplay(f"### {badges_prefix}{t.name} ({t.id})")
        tab_row = self._tab_row(disabled=disabled)

        items: list[discord.ui.Item[UserInfoView]] = [
            header,
            tab_row,
            discord.ui.Separator(),
        ]

        thumb_url = t.display_avatar.with_size(512).url
        mutual_count = len(getattr(t, "mutual_guilds", ()))

        if self.active_tab == "info":
            created_ts = int(t.created_at.timestamp())
            lines = [f"**Created:** {_format_dt_str(t.created_at)} (<t:{created_ts}:R>)"]
            if isinstance(t, discord.Member) and t.joined_at is not None:
                joined_ts = int(t.joined_at.timestamp())
                lines.append(f"**Joined:** {_format_dt_str(t.joined_at)} (<t:{joined_ts}:R>)")

            if isinstance(t, discord.Member):
                sorted_roles = sorted(
                    (r for r in t.roles if not r.is_default()),
                    key=lambda r: r.position,
                    reverse=True,
                )
                role_count = len(sorted_roles)
                lines.append("")
                lines.append(f"**Roles ({role_count})**")
                if role_count == 0:
                    lines.append("*None*")
                else:
                    shown = " ".join(r.mention for r in sorted_roles[:15])
                    extra = role_count - 15
                    if extra > 0:
                        shown = f"{shown} +{extra} more"
                    lines.append(shown)

                join_pos = _compute_join_position(self.guild, t)
                footer_text = f"-# Join position: {join_pos} • {mutual_count} mutual servers"
            else:
                lines.append("")
                lines.append("*Global Discord account (not currently in this server)*")
                footer_text = f"-# Not in server • {mutual_count} mutual servers"

            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay("\n".join(lines)),
                    accessory=discord.ui.Thumbnail(thumb_url),
                )
            )
            items.append(discord.ui.TextDisplay(footer_text))

        elif self.active_tab == "permissions":
            if not isinstance(t, discord.Member):
                perm_text = "*User is not in this server, so no server permissions apply.*"
            else:
                perms = t.guild_permissions
                if self.guild is not None and t.id == self.guild.owner_id:
                    badges = ["**Server Owner** (All Permissions)"]
                elif perms.administrator:
                    badges = ["**Administrator** (All Permissions)"]
                else:
                    badges = [
                        f"• {label}"
                        for attr, label in _KEY_PERMISSIONS
                        if getattr(perms, attr, False)
                    ]
                perm_body = "\n".join(badges) if badges else "*Standard member permissions only.*"
                perm_text = f"**Key Server Permissions**\n{perm_body}"

            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay(perm_text),
                    accessory=discord.ui.Thumbnail(thumb_url),
                )
            )
            items.append(
                discord.ui.TextDisplay(f"-# User ID: {t.id} • {mutual_count} mutual servers")
            )

        elif self.active_tab == "names":
            if not name_history:
                history_body = "*No recorded name changes yet.*"
            else:
                kind_labels = {
                    "nickname": "Nick",
                    "username": "User",
                    "display_name": "Display",
                }
                rows: list[str] = []
                for _, old_n, new_n, kind, ts in name_history[:15]:
                    tag = kind_labels.get(kind, kind.title())
                    safe_old = old_n.replace("`", "'")
                    safe_new = new_n.replace("`", "'")
                    rows.append(f"`{tag}` `{safe_old}` → `{safe_new}` • <t:{ts}:R>")
                history_body = "\n".join(rows)

            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay(f"**Recent Name History**\n{history_body}"),
                    accessory=discord.ui.Thumbnail(thumb_url),
                )
            )
            items.append(
                discord.ui.TextDisplay("-# Tracks up to the latest 15 username & nickname updates")
            )

        else:  # avatar tab
            global_av = (t.avatar or t.default_avatar).with_size(1024).url
            display_av = t.display_avatar.with_size(1024).url
            link_lines = [
                f"**Global Avatar:** [High-Res (1024px)]({global_av})",
                f"**Display Avatar:** [High-Res (1024px)]({display_av})",
            ]
            featured_url = display_av

            if isinstance(t, discord.Member) and t.guild_avatar is not None:
                sav_url = t.guild_avatar.with_size(1024).url
                link_lines.append(f"**Server Avatar:** [High-Res (1024px)]({sav_url})")
                featured_url = sav_url

            banner_obj = self.fetched_user.banner if self.fetched_user is not None else None
            if banner_obj is not None:
                ban_url = banner_obj.with_size(1024).url
                link_lines.append(f"**Global Banner:** [High-Res (1024px)]({ban_url})")

            if isinstance(t, discord.Member) and t.guild_banner is not None:
                sban_url = t.guild_banner.with_size(1024).url
                link_lines.append(f"**Server Banner:** [High-Res (1024px)]({sban_url})")

            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay("**Profile Assets**\n" + "\n".join(link_lines)),
                    accessory=discord.ui.Thumbnail(thumb_url),
                )
            )
            if HAS_MEDIA_GALLERY:
                gallery_items = [discord.MediaGalleryItem(featured_url)]
                if banner_obj is not None:
                    gallery_items.append(discord.MediaGalleryItem(banner_obj.with_size(1024).url))
                items.append(discord.ui.MediaGallery(*gallery_items))

        container = discord.ui.Container(*items, accent_color=_CARD_DARK_ACCENT)
        self.add_item(container)

    async def handle_tab_click(self, interaction: discord.Interaction, tab_key: str) -> None:
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                f"Only <@{self.invoker_id}> can switch tabs on this card.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        self.active_tab = tab_key
        history: list[tuple[int, str, str, str, int]] = []
        if tab_key == "names":
            gid = self.guild.id if self.guild is not None else None
            history = await self.bot.db.get_user_name_history(
                self.target.id, guild_id=gid, limit=15
            )
        elif tab_key == "avatar" and self.fetched_user is None:
            try:
                self.fetched_user = await self.bot.fetch_user(self.target.id)
            except discord.HTTPException:
                self.fetched_user = None

        self._build_layout(name_history=history)
        await interaction.response.edit_message(
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def on_timeout(self) -> None:
        self._build_layout(name_history=[], disabled=True)
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass


class ServerInfoView(discord.ui.LayoutView):
    """Components V2 layout card for ?serverinfo / /serverinfo."""

    def __init__(
        self,
        *,
        guild: discord.Guild,
        shard_count: int,
        owner_name: str,
    ) -> None:
        super().__init__(timeout=None)
        created_ts = int(guild.created_at.timestamp())
        created_str = _format_dt_str(guild.created_at)

        header = discord.ui.TextDisplay(
            f"### {guild.name}\n"
            f"-# Server created on {created_str} (<t:{created_ts}:R>) by {owner_name}."
        )

        shard_num = (guild.shard_id or 0) + 1
        total_shards = max(1, shard_count)
        verification = str(guild.verification_level).replace("_", " ").title()
        boosts = guild.premium_subscription_count or 0
        top_text = discord.ui.TextDisplay(
            f"**Shard:** {shard_num}/{total_shards}\n"
            f"**Verification:** {verification}\n"
            f"**Boosts:** {boosts} (level {guild.premium_tier})"
        )

        top_block: discord.ui.Item[ServerInfoView]
        if guild.icon is not None:
            top_block = discord.ui.Section(
                top_text,
                accessory=discord.ui.Thumbnail(guild.icon.with_size(512).url),
            )
        else:
            top_block = top_text

        total_members = guild.member_count or len(guild.members)
        bot_count = sum(1 for m in guild.members if m.bot)
        human_count = max(0, total_members - bot_count)

        tag_members = [
            m
            for m in guild.members
            if getattr(getattr(m, "primary_guild", None), "identity_enabled", False)
            and getattr(getattr(m, "primary_guild", None), "id", None) == guild.id
        ]
        has_tag_feature = "GUILD_TAGS" in getattr(guild, "features", ())
        stat_lines = [
            f"**Members ({total_members})**",
            f"Total: {total_members} • Humans: {human_count} • Bots: {bot_count}",
        ]
        if tag_members or has_tag_feature:
            tag_label: str | None = None
            for tm in tag_members:
                pg = getattr(tm, "primary_guild", None)
                t_val = getattr(pg, "tag", None)
                if t_val:
                    tag_label = str(t_val)
                    break
            wearing_cnt = len(tag_members)
            pct = round((wearing_cnt / total_members) * 100, 1) if total_members > 0 else 0.0
            stat_lines.extend(
                [
                    "",
                    "**Server Tag**",
                    f"Tag: {tag_label or 'Enabled'} • Wearing: {wearing_cnt} ({pct}% of members)",
                ]
            )

        text_cnt = len(guild.text_channels)
        voice_cnt = len(guild.voice_channels)
        cat_cnt = len(guild.categories)
        total_chans = len(guild.channels)
        stat_lines.extend(
            [
                "",
                f"**Channels ({total_chans})**",
                f"Text: {text_cnt} • Voice: {voice_cnt} • Category: {cat_cnt}",
                "",
                "**Counts**",
                f"Roles: {len(guild.roles)}/250 • Emojis: {len(guild.emojis)}/{guild.emoji_limit * 2} • Boosters: {len(guild.premium_subscribers)}",
            ]
        )

        splash_btn = (
            discord.ui.Button(
                label="Splash",
                style=discord.ButtonStyle.link,
                url=guild.splash.with_size(1024).url,
                emoji="🖼️",
            )
            if guild.splash is not None
            else discord.ui.Button(
                label="Splash",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                emoji="🖼️",
            )
        )
        banner_btn = (
            discord.ui.Button(
                label="Banner",
                style=discord.ButtonStyle.link,
                url=guild.banner.with_size(1024).url,
                emoji="🎨",
            )
            if guild.banner is not None
            else discord.ui.Button(
                label="Banner",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                emoji="🎨",
            )
        )
        icon_btn = (
            discord.ui.Button(
                label="Icon",
                style=discord.ButtonStyle.link,
                url=guild.icon.with_size(1024).url,
                emoji="🏷️",
            )
            if guild.icon is not None
            else discord.ui.Button(
                label="Icon",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                emoji="🏷️",
            )
        )

        container = discord.ui.Container(
            header,
            discord.ui.Separator(),
            top_block,
            discord.ui.TextDisplay("\n".join(stat_lines)),
            discord.ui.Separator(),
            discord.ui.ActionRow(splash_btn, banner_btn, icon_btn),
            accent_color=_CARD_DARK_ACCENT,
        )
        self.add_item(container)


class ServerAssetView(discord.ui.LayoutView):
    """Compact dark Components V2 card for ?server banner / ?server avatar."""

    def __init__(self, *, title: str, asset_url: str) -> None:
        super().__init__(timeout=None)
        items: list[discord.ui.Item[ServerAssetView]] = [
            discord.ui.TextDisplay(f"### {title}"),
        ]
        if HAS_MEDIA_GALLERY:
            items.append(discord.ui.MediaGallery(discord.MediaGalleryItem(asset_url)))
        items.append(
            discord.ui.ActionRow(
                discord.ui.Button(
                    label="Open Original",
                    style=discord.ButtonStyle.link,
                    url=asset_url,
                )
            )
        )
        self.add_item(discord.ui.Container(*items, accent_color=_CARD_DARK_ACCENT))


class UtilityCog(commands.Cog, name="Utility"):
    """Server utility commands such as nickname management."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def _apply_nick_change(
        self,
        responder: commands.Context[DhwaniBot] | discord.Interaction,
        guild: discord.Guild,
        invoker: discord.Member,
        target: discord.Member,
        nickname: str | None,
    ) -> None:
        can_use = await is_any_mod_member(self.bot, guild, invoker)
        if not can_use:
            await send_error(
                responder,
                "Permission Denied",
                "You are not allowed to use this command.",
            )
            return

        if target.id == guild.owner_id:
            await send_error(
                responder,
                "Cannot Change Owner Nickname",
                "Discord doesn't allow bots to change the Server Owner's nickname.",
            )
            return

        if not guild.me.guild_permissions.manage_nicknames:
            await send_error(
                responder,
                "Bot Missing Permission",
                "Dhwani needs the **Manage Nicknames** permission in this server.",
            )
            return

        if guild.me.top_role <= target.top_role:
            await send_error(
                responder,
                "Role Hierarchy Conflict",
                f"Dhwani's highest role ({guild.me.top_role.mention}) must be strictly higher than {target.mention}'s highest role.",
            )
            return

        # Self-change exception: staff/mods can change their own nickname without being above themselves.
        is_self = target.id == invoker.id
        if not is_self and not await is_server_or_bot_owner(self.bot, guild, invoker):
            if invoker.top_role <= target.top_role:
                await send_error(
                    responder,
                    "Role Hierarchy Conflict",
                    "You are not allowed to change this member's nickname.",
                )
                return

        clean_nick = nickname.strip() if nickname else ""
        new_nick: str | None = (
            None if (not clean_nick or clean_nick.lower() == "reset") else clean_nick
        )

        if new_nick is not None and len(new_nick) > MAX_NICKNAME_LENGTH:
            await send_error(
                responder,
                "Nickname Too Long",
                f"Nicknames cannot exceed {MAX_NICKNAME_LENGTH} characters (got {len(new_nick)}).",
            )
            return

        old_nick = target.nick
        try:
            await target.edit(
                nick=new_nick,
                reason=f"Nickname updated by {invoker} ({invoker.id})",
            )
        except discord.Forbidden:
            await send_error(
                responder,
                "Permission Error",
                f"Discord rejected the nickname update for {target.mention}.",
            )
            return
        except discord.HTTPException as exc:
            logger.exception("Failed to update nickname for %s", target.id)
            await send_error(
                responder,
                "Discord API Error",
                f"Could not update nickname: {exc}",
            )
            return

        await log_nick_action(
            guild,
            invoker,
            target,
            old_nick,
            new_nick,
            db=self.bot.db,
        )

        if new_nick is None:
            desc = f"Cleared {target.mention}'s nickname (reset to **{target.name}**)."
        else:
            desc = f"Changed {target.mention}'s nickname to **{new_nick}**."

        await send_success(
            responder,
            "Nickname Updated",
            desc,
        )

    @commands.command(
        name="nick",
        description="Change or reset a member's nickname (or your own).",
    )
    @commands.guild_only()
    async def nick_prefix(
        self, ctx: commands.Context[DhwaniBot], *, args: str | None = None
    ) -> None:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return

        raw = (args or "").strip()
        if not raw:
            await self._apply_nick_change(ctx, ctx.guild, ctx.author, ctx.author, None)
            return

        parts = raw.split(maxsplit=1)
        first_token = parts[0]
        target: discord.Member | None = None
        nickname_part: str | None = raw

        # Detect explicit @mention or numeric member ID as the first argument.
        explicit_id = extract_explicit_member_id(first_token)
        if explicit_id is not None:
            target = await StrictMember.resolve(ctx.guild, first_token)
            nickname_part = parts[1] if len(parts) > 1 else None
        else:
            target = ctx.author

        await self._apply_nick_change(ctx, ctx.guild, ctx.author, target, nickname_part)

    @app_commands.command(
        name="nick",
        description="Change or reset a member's nickname (defaults to yourself).",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        member="Member whose nickname to change (leave blank for yourself).",
        nickname="New nickname (leave blank or enter 'reset' to clear).",
    )
    async def nick_slash(
        self,
        interaction: discord.Interaction,
        member: StrictMember = None,  # type: ignore[assignment]
        nickname: str | None = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await send_error(
                interaction,
                "Server Only",
                "This command can only be used inside a server.",
            )
            return

        target = member or interaction.user
        await self._apply_nick_change(
            interaction, interaction.guild, interaction.user, target, nickname
        )

    # ------------------------------------------------------------------
    # Avatar & Banner Utility Commands
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="avatar",
        aliases=["av"],
        description="Show a user's global Discord avatar.",
    )
    @app_commands.describe(user="User whose avatar to view (defaults to yourself).")
    async def avatar_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        user: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        target = user or ctx.author
        asset = (target.avatar or target.default_avatar).with_size(1024)
        await send_info(
            ctx,
            f"Global Avatar — {target.display_name}",
            f"[Open High-Res (1024px)]({asset.url})",
            image_url=asset.url,
        )

    @commands.hybrid_command(
        name="banner",
        description="Show a user's global Discord profile banner.",
    )
    @app_commands.describe(user="User whose global banner to view (defaults to yourself).")
    async def banner_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        user: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        target = user or ctx.author
        try:
            fetched = await self.bot.fetch_user(target.id)
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                "Could Not Fetch User",
                f"Failed to fetch profile banner: {exc}",
            )
            return

        if fetched.banner is None:
            await send_info(
                ctx,
                f"Global Banner — {fetched.display_name}",
                f"{fetched.mention} does not have a global Discord profile banner set.",
            )
            return

        banner_url = fetched.banner.with_size(1024).url
        await send_info(
            ctx,
            f"Global Banner — {fetched.display_name}",
            f"[Open High-Res (1024px)]({banner_url})",
            image_url=banner_url,
        )

    @commands.hybrid_command(
        name="serveravatar",
        aliases=["sav"],
        description="Show a member's server-specific avatar.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member whose server avatar to view (defaults to yourself).")
    async def server_avatar_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        member: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        if ctx.guild is None:
            return
        target = member or ctx.author
        if not isinstance(target, discord.Member):
            return

        if target.guild_avatar is not None:
            url = target.guild_avatar.with_size(1024).url
            await send_info(
                ctx,
                f"Server Avatar — {target.display_name}",
                f"[Open High-Res (1024px)]({url})",
                image_url=url,
            )
            return

        global_asset = (target.avatar or target.default_avatar).with_size(1024)
        await send_info(
            ctx,
            f"Server Avatar — {target.display_name}",
            (
                f"{target.mention} has no server-specific avatar in **{ctx.guild.name}** "
                f"and is using their [default global avatar]({global_asset.url}) instead."
            ),
            image_url=global_asset.url,
        )

    @commands.hybrid_command(
        name="serverbanner",
        aliases=["sbanner"],
        description="Show a member's server-specific banner.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member whose server banner to view (defaults to yourself).")
    async def server_banner_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        member: StrictMember = None,  # type: ignore[assignment]
    ) -> None:
        if ctx.guild is None:
            return
        target = member or ctx.author
        if not isinstance(target, discord.Member):
            return

        banner_asset = target.guild_banner
        if banner_asset is None:
            try:
                fetched_member = await ctx.guild.fetch_member(target.id)
                banner_asset = fetched_member.guild_banner
            except discord.HTTPException:
                banner_asset = None

        if banner_asset is None:
            await send_info(
                ctx,
                f"Server Banner — {target.display_name}",
                f"{target.mention} does not have a server-specific banner set in **{ctx.guild.name}**.",
            )
            return

        url = banner_asset.with_size(1024).url
        await send_info(
            ctx,
            f"Server Banner — {target.display_name}",
            f"[Open High-Res (1024px)]({url})",
            image_url=url,
        )

    # ------------------------------------------------------------------
    # Lightweight Name History Listeners
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if before.nick != after.nick:
            try:
                await self.bot.db.record_user_name_change(
                    guild_id=after.guild.id,
                    user_id=after.id,
                    old_name=before.nick or before.name,
                    new_name=after.nick or after.name,
                    kind="nickname",
                )
            except Exception:
                logger.debug("Failed to record nickname history for %s.", after.id, exc_info=True)

    @commands.Cog.listener()
    async def on_user_update(
        self, before: discord.User, after: discord.User
    ) -> None:
        try:
            if before.name != after.name:
                await self.bot.db.record_user_name_change(
                    guild_id=0,
                    user_id=after.id,
                    old_name=before.name,
                    new_name=after.name,
                    kind="username",
                )
            if before.global_name != after.global_name:
                await self.bot.db.record_user_name_change(
                    guild_id=0,
                    user_id=after.id,
                    old_name=before.global_name or before.name,
                    new_name=after.global_name or after.name,
                    kind="display_name",
                )
        except Exception:
            logger.debug("Failed to record user name history for %s.", after.id, exc_info=True)

    # ------------------------------------------------------------------
    # Components V2 Info Commands (?userinfo / ?serverinfo)
    # ------------------------------------------------------------------

    async def _resolve_userinfo_target(
        self,
        ctx: commands.Context[DhwaniBot],
        member_arg: str | None,
    ) -> discord.Member | discord.User | None:
        if member_arg is None or not member_arg.strip():
            return ctx.author

        raw = member_arg.strip()
        explicit_id = extract_explicit_member_id(raw)
        if ctx.guild is not None:
            if explicit_id is not None:
                in_guild = await fetch_member_by_id(ctx.guild, explicit_id)
                if in_guild is not None:
                    return in_guild
                try:
                    return await self.bot.fetch_user(explicit_id)
                except (discord.NotFound, discord.HTTPException):
                    raise commands.MemberNotFound(raw) from None
            return await FlexibleMember.resolve(ctx.guild, raw)

        if explicit_id is not None:
            try:
                return await self.bot.fetch_user(explicit_id)
            except (discord.NotFound, discord.HTTPException):
                return None
        return None

    @commands.hybrid_command(
        name="userinfo",
        aliases=["ui", "whois"],
        description="Inspect detailed user profile, roles, permissions, and name history.",
    )
    @app_commands.describe(member="Mention, username, or Discord user ID (defaults to yourself).")
    async def userinfo_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        *,
        member: str | None = None,
    ) -> None:
        if ctx.interaction is not None:
            await ctx.defer()

        target = await self._resolve_userinfo_target(ctx, member)
        if target is None:
            await send_error(
                ctx,
                f"{e('dw_error')} User Not Found",
                "Could not find that user. Pass a valid `@mention`, username, or user ID.",
            )
            return

        view = UserInfoView(
            bot=self.bot,
            invoker_id=ctx.author.id,
            guild=ctx.guild,
            target=target,
        )
        msg = await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        view.message = msg

    @commands.hybrid_command(
        name="serverinfo",
        aliases=["si"],
        description="Inspect server stats, boosts, server tag, channels, and assets.",
    )
    @commands.guild_only()
    async def serverinfo_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.guild is None:
            await send_error(ctx, f"{e('dw_error')} Server Only", "Run this inside a server.")
            return
        if ctx.interaction is not None:
            await ctx.defer()

        guild = ctx.guild
        owner_name = "Unknown"
        if guild.owner is not None:
            owner_name = guild.owner.name
        elif guild.owner_id:
            cached_owner = self.bot.get_user(guild.owner_id)
            if cached_owner is not None:
                owner_name = cached_owner.name
            else:
                try:
                    fetched_owner = await self.bot.fetch_user(guild.owner_id)
                    owner_name = fetched_owner.name
                except discord.HTTPException:
                    owner_name = f"User {guild.owner_id}"

        view = ServerInfoView(
            guild=guild,
            shard_count=self.bot.shard_count or 1,
            owner_name=owner_name,
        )
        await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())

    @commands.hybrid_command(
        name="ping",
        description="Check Dhwani's WebSocket, API, and database latency.",
    )
    async def ping_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        raw_lat = self.bot.latency
        ws_ms = 0 if (raw_lat != raw_lat) else round(raw_lat * 1000)

        db_t0 = time.perf_counter()
        async with self.bot.db.conn.execute("SELECT 1") as cursor:
            await cursor.fetchone()
        db_ms = (time.perf_counter() - db_t0) * 1000.0

        api_t0 = time.perf_counter()
        msg = await ctx.send(
            "Measuring...",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        api_ms = round((time.perf_counter() - api_t0) * 1000)

        ping_icon = e("dw_ping", "🏓")
        await msg.edit(
            content=(
                f"{ping_icon} Pong! Websocket **{ws_ms}ms** | "
                f"API **{api_ms}ms** | Database **{db_ms:.2f}ms**"
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.hybrid_group(
        name="server",
        description="Inspect server assets like the server banner or icon.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def server_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.invoked_subcommand is not None:
            return
        await send_info(
            ctx,
            f"{e('dw_info')} Server Assets",
            "Use `?server banner` or `?server avatar` (`?server icon`).",
        )

    @server_group.command(
        name="banner",
        description="Show the server's banner in full resolution.",
    )
    @commands.guild_only()
    async def server_banner_asset_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.guild is None:
            return
        if ctx.guild.banner is None:
            await send_info(
                ctx,
                "Server Banner",
                "This server doesn't have a banner set (requires **Boost Level 2** to configure).",
            )
            return
        url = ctx.guild.banner.with_size(1024).url
        await ctx.send(
            view=ServerAssetView(
                title=f"{ctx.guild.name} — Server Banner",
                asset_url=url,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @server_group.command(
        name="avatar",
        aliases=["icon"],
        description="Show the server's icon/avatar in full resolution.",
    )
    @commands.guild_only()
    async def server_icon_asset_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.guild is None:
            return
        if ctx.guild.icon is None:
            await send_info(
                ctx,
                "Server Icon",
                "This server doesn't have an icon/avatar set.",
            )
            return
        url = ctx.guild.icon.with_size(1024).url
        await ctx.send(
            view=ServerAssetView(
                title=f"{ctx.guild.name} — Server Icon",
                asset_url=url,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(
        name="sync",
        description="Sync Dhwani's slash command tree globally and/or to this server (Bot Owner only).",
    )
    @commands.is_owner()
    async def sync_commands_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        scope: str = "both",
    ) -> None:
        """Manually sync slash commands so newly enabled modules appear immediately."""
        clean_scope = scope.strip().lower()
        if clean_scope not in {"both", "global", "guild"}:
            await send_error(
                ctx,
                f"{e('dw_error')} Invalid Sync Scope",
                "Use `?sync`, `?sync guild`, or `?sync global`.",
            )
            return

        global_count: int | None = None
        guild_count: int | None = None
        try:
            if clean_scope in {"both", "global"} or ctx.guild is None:
                global_cmds = await ctx.bot.tree.sync()
                global_count = len(global_cmds)
            if ctx.guild is not None and clean_scope in {"both", "guild"}:
                ctx.bot.tree.copy_global_to(guild=ctx.guild)
                guild_cmds = await ctx.bot.tree.sync(guild=ctx.guild)
                guild_count = len(guild_cmds)
        except discord.HTTPException:
            await send_error(
                ctx,
                f"{e('dw_error')} Slash Sync Failed",
                "Discord rejected the slash command tree sync. Check logs and retry shortly.",
            )
            return

        parts: list[str] = []
        if global_count is not None:
            parts.append(f"**{global_count}** global command(s)")
        if guild_count is not None and ctx.guild is not None:
            parts.append(f"**{guild_count}** command(s) in **{ctx.guild.name}**")
        await send_success(
            ctx,
            f"{e('dw_success')} Slash Commands Synced",
            f"Synced {' and '.join(parts)}.",
        )

    @commands.command(
        name="syncemojis",
        description="Re-sync Dhwani's dw_* Discord Application Emojis without restarting.",
    )
    @commands.is_owner()
    async def sync_emojis_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Reload all dw_* application emojis into the live cache (Bot Owner only)."""
        try:
            count = await sync_application_emojis(ctx.bot)
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                f"{e('dw_error')} Emoji Sync Failed",
                f"Could not fetch application emojis from Discord: {exc}",
            )
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Application Emojis Synced",
            f"Active `dw_*` application emojis cached: **{count}**.",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register UtilityCog with the bot."""
    await bot.add_cog(UtilityCog(bot))

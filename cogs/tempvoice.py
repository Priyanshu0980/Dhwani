"""Production-grade Temporary Voice Channel (TempVoice) system for Dhwani."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import discord
from PIL import Image, ImageDraw, ImageFont, ImageOps
from discord import app_commands
from discord.ext import commands

from utils.embeds import (
    error_embed,
    info_embed,
    neutral_embed,
    send_error,
    send_info,
    send_success,
    success_embed,
)
from utils.emojis import (
    e,
    get_synced_emoji_objects,
    has_synced_application_emojis,
    partial_emoji,
    register_emoji_sync_hook,
)
from utils.resolvers import extract_explicit_member_id

if TYPE_CHECKING:
    from database import ActiveTempVc, TempVcCreator
    from main import DhwaniBot

logger = logging.getLogger("dhwani.tempvoice")

HUB_JOIN_COOLDOWN_SECONDS = 6.0
MAX_CATEGORY_CHANNELS = 50
MAX_CREATORS_PER_GUILD = 3

RTC_REGIONS: tuple[tuple[str, str | None, str], ...] = (
    ("Automatic", None, "Let Discord pick the best voice server"),
    ("India", "india", "Mumbai / India"),
    ("Singapore", "singapore", "Singapore"),
    ("Japan", "japan", "Tokyo / Japan"),
    ("Hong Kong", "hongkong", "Hong Kong"),
    ("US East", "us-east", "US East"),
    ("US West", "us-west", "US West"),
    ("Europe", "rotterdam", "Rotterdam / Europe"),
    ("Sydney", "sydney", "Sydney / Australia"),
)

PRIVACY_OPTIONS: tuple[tuple[str, str, str, str], ...] = (
    ("Lock", "Lock", "Prevent new members from connecting (@everyone connect=False)", "dw_tempvoice_lock"),
    ("Unlock", "Unlock", "Allow members to connect (@everyone connect=Default)", "dw_tempvoice_unlock"),
    ("Hide", "Hide", "Hide channel from non-trusted members (@everyone view=False)", "dw_tempvoice_invisible"),
    ("Show", "Show", "Show channel to members (@everyone view=Default)", "dw_tempvoice_visible"),
)

# Fixed 3x5 layout matching persistent custom_ids -> (emoji_key, legend_label, fallback_badge)
TEMPVOICE_CONTROL_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("tempvc:name", "dw_tempvoice_name", "NAME", "N"),
    ("tempvc:limit", "dw_tempvoice_limit", "LIMIT", "#"),
    ("tempvc:privacy", "dw_tempvoice_privacy", "PRIVACY", "P"),
    ("tempvc:waiting", "dw_tempvoice_waiting", "WAITING\nROOM", "W"),
    ("tempvc:chat", "dw_tempvoice_chat", "CHAT", "C"),
    ("tempvc:trust", "dw_tempvoice_trust", "TRUST", "+"),
    ("tempvc:untrust", "dw_tempvoice_untrust", "UNTRUST", "-"),
    ("tempvc:invite", "dw_tempvoice_invite", "INVITE", "I"),
    ("tempvc:kick", "dw_tempvoice_kick", "KICK", "K"),
    ("tempvc:region", "dw_tempvoice_region", "REGION", "R"),
    ("tempvc:block", "dw_tempvoice_block", "BLOCK", "B"),
    ("tempvc:unblock", "dw_tempvoice_unblock", "UNBLOCK", "U"),
    ("tempvc:claim", "dw_tempvoice_claim", "CLAIM", "C"),
    ("tempvc:transfer", "dw_tempvoice_transfer", "TRANSFER", "T"),
    ("tempvc:delete", "dw_tempvoice_delete", "DELETE", "X"),
)
_BUTTON_EMOJI_KEYS: dict[str, str] = {
    custom_id: emoji_key for custom_id, emoji_key, _, _ in TEMPVOICE_CONTROL_SPECS
}

_LEGEND_CANVAS_W = 960
_LEGEND_CANVAS_H = 270
_LEGEND_BG = (43, 45, 49, 255)
_LEGEND_TILE_BG = (30, 31, 34, 255)
_LEGEND_TILE_BORDER = (56, 58, 64, 255)
_LEGEND_ICON_BOX = 28
_LEGEND_FONT_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "fonts" / "Inter-Bold.ttf"
)
_LEGEND_IMAGE_CACHE: bytes | None = None


def invalidate_tempvoice_legend_cache() -> None:
    """Clear the cached tempvoice_ui.png bytes so synced emoji updates take effect immediately."""
    global _LEGEND_IMAGE_CACHE
    _LEGEND_IMAGE_CACHE = None


register_emoji_sync_hook(invalidate_tempvoice_legend_cache)


def _no_mentions() -> discord.AllowedMentions:
    return discord.AllowedMentions.none()


async def _resolve_creator_channel_mention(
    bot: DhwaniBot, interaction: discord.Interaction
) -> str:
    """Resolve the TempVoice creator hub channel mention (<#id>), never a user mention."""
    guild = interaction.guild
    record: ActiveTempVc | None = None
    if interaction.channel_id is not None:
        record = await bot.db.get_active_tempvc(interaction.channel_id)
    if (
        record is None
        and isinstance(interaction.user, discord.Member)
        and interaction.user.voice is not None
        and interaction.user.voice.channel is not None
    ):
        record = await bot.db.get_active_tempvc(interaction.user.voice.channel.id)

    if record is not None and record.creator_channel_id is not None:
        cid = record.creator_channel_id
        ch = guild.get_channel(cid) if guild is not None else bot.get_channel(cid)
        if ch is not None:
            return f"<#{cid}>"
        return "the creator channel"

    if guild is not None:
        creators = await bot.db.get_tempvc_creators(guild.id)
        live = [c for c in creators if guild.get_channel(c.channel_id) is not None]
        if len(live) == 1:
            return f"<#{live[0].channel_id}>"
    return "the creator channel"


def _resolve_category(
    guild: discord.Guild,
    category_id: int | None,
    fallback: discord.CategoryChannel | None = None,
) -> discord.CategoryChannel | None:
    raw_cat = guild.get_channel(category_id) if category_id else None
    return raw_cat if isinstance(raw_cat, discord.CategoryChannel) else fallback


def format_tempvc_name(
    template: str,
    member: discord.Member,
    *,
    index: int,
    limit: int,
) -> str:
    """Format a TempVoice name supporting {user}, {display_name}, {username}, {index}, {limit}."""
    rendered = (
        template.replace("{user}", member.display_name)
        .replace("{display_name}", member.display_name)
        .replace("{username}", member.name)
        .replace("{index}", str(index))
        .replace("{count}", str(index))
        .replace("{limit}", str(limit))
        .strip()
    )
    if not rendered:
        rendered = f"{member.display_name}'s VC"
    return rendered[:100]


def _load_legend_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        if _LEGEND_FONT_PATH.is_file():
            return ImageFont.truetype(str(_LEGEND_FONT_PATH), size=size)
    except OSError:
        logger.warning("Could not load Inter-Bold.ttf at %s for TempVoice legend.", _LEGEND_FONT_PATH)
    return ImageFont.load_default(size=size)


def _render_legend_canvas_bytes(icon_bytes_map: dict[str, bytes]) -> bytes:
    """Render the 960x270 3x5 TempVoice control-legend PNG off the event loop."""
    canvas = Image.new("RGBA", (_LEGEND_CANVAS_W, _LEGEND_CANVAS_H), _LEGEND_BG)
    draw = ImageDraw.Draw(canvas)

    cols = 5
    rows = 3
    pad_x = 16
    pad_y = 15
    gap_x = 12
    gap_y = 12
    tile_w = (_LEGEND_CANVAS_W - (2 * pad_x) - ((cols - 1) * gap_x)) // cols
    tile_h = (_LEGEND_CANVAS_H - (2 * pad_y) - ((rows - 1) * gap_y)) // rows

    font_label = _load_legend_font(15)
    font_small = _load_legend_font(14)
    font_badge = _load_legend_font(14)

    for idx, (custom_id, emoji_key, label_text, fallback_char) in enumerate(
        TEMPVOICE_CONTROL_SPECS
    ):
        row = idx // cols
        col = idx % cols
        x0 = pad_x + col * (tile_w + gap_x)
        y0 = pad_y + row * (tile_h + gap_y)
        x1 = x0 + tile_w
        y1 = y0 + tile_h

        draw.rounded_rectangle(
            (x0, y0, x1, y1),
            radius=12,
            fill=_LEGEND_TILE_BG,
            outline=_LEGEND_TILE_BORDER,
            width=1,
        )

        icon_x = x0 + 14
        icon_y = y0 + (tile_h - _LEGEND_ICON_BOX) // 2
        icon_drawn = False
        raw_icon = icon_bytes_map.get(emoji_key)
        if raw_icon:
            try:
                with Image.open(io.BytesIO(raw_icon)) as opened:
                    icon_img = opened.convert("RGBA")
                    icon_img = ImageOps.contain(
                        icon_img,
                        (_LEGEND_ICON_BOX, _LEGEND_ICON_BOX),
                        method=Image.Resampling.LANCZOS,
                    )
                    paste_x = icon_x + (_LEGEND_ICON_BOX - icon_img.width) // 2
                    paste_y = icon_y + (_LEGEND_ICON_BOX - icon_img.height) // 2
                    canvas.paste(icon_img, (paste_x, paste_y), icon_img)
                    icon_drawn = True
            except Exception:
                icon_drawn = False

        if not icon_drawn:
            badge_border = (
                (237, 66, 69, 255)
                if custom_id == "tempvc:delete"
                else (88, 101, 242, 255)
            )
            draw.rounded_rectangle(
                (icon_x, icon_y, icon_x + _LEGEND_ICON_BOX, icon_y + _LEGEND_ICON_BOX),
                radius=7,
                fill=(43, 45, 49, 255),
                outline=badge_border,
                width=2,
            )
            bb = draw.textbbox((0, 0), fallback_char, font=font_badge)
            bw = bb[2] - bb[0]
            bh = bb[3] - bb[1]
            draw.text(
                (
                    icon_x + (_LEGEND_ICON_BOX - bw) / 2 - bb[0],
                    icon_y + (_LEGEND_ICON_BOX - bh) / 2 - bb[1],
                ),
                fallback_char,
                fill=(255, 255, 255, 255),
                font=font_badge,
            )

        text_x = x0 + 52
        max_text_w = tile_w - 52 - 10
        chosen_font = font_label
        if "\n" not in label_text:
            bbox = draw.textbbox((0, 0), label_text, font=chosen_font)
            if (bbox[2] - bbox[0]) > max_text_w:
                chosen_font = font_small
            bbox = draw.textbbox((0, 0), label_text, font=chosen_font)
            th = bbox[3] - bbox[1]
            ty = y0 + (tile_h - th) / 2 - bbox[1]
            draw.text((text_x, ty), label_text, fill=(255, 255, 255, 255), font=chosen_font)
        else:
            bbox = draw.multiline_textbbox((0, 0), label_text, font=chosen_font, spacing=2)
            th = bbox[3] - bbox[1]
            ty = y0 + (tile_h - th) / 2 - bbox[1]
            draw.multiline_text(
                (text_x, ty),
                label_text,
                fill=(255, 255, 255, 255),
                font=chosen_font,
                spacing=2,
            )

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


async def _build_tempvoice_legend_image(bot: DhwaniBot) -> io.BytesIO:
    """Fetch synced ``dw_tempvoice_*`` icon bytes and build cached ``tempvoice_ui.png``."""
    global _LEGEND_IMAGE_CACHE
    if _LEGEND_IMAGE_CACHE is not None:
        return io.BytesIO(_LEGEND_IMAGE_CACHE)

    emoji_objs = get_synced_emoji_objects()
    if not emoji_objs and not has_synced_application_emojis():
        try:
            fetched = await bot.fetch_application_emojis()
            emoji_objs = {em.name: em for em in fetched if em.name.startswith("dw_tempvoice_")}
        except Exception:
            emoji_objs = {}

    keys_to_fetch: list[str] = []
    coros: list[Awaitable[bytes]] = []
    for _, emoji_key, _, _ in TEMPVOICE_CONTROL_SPECS:
        emoji_obj = emoji_objs.get(emoji_key)
        if emoji_obj is not None:
            keys_to_fetch.append(emoji_key)
            coros.append(emoji_obj.read())

    icon_bytes_map: dict[str, bytes] = {}
    if coros:
        results = await asyncio.gather(*coros, return_exceptions=True)
        for key, res in zip(keys_to_fetch, results, strict=False):
            if isinstance(res, (bytes, bytearray)):
                icon_bytes_map[key] = bytes(res)

    rendered = await asyncio.to_thread(_render_legend_canvas_bytes, icon_bytes_map)
    _LEGEND_IMAGE_CACHE = rendered
    return io.BytesIO(rendered)


def _build_interface_description() -> str:
    return (
        "Join a creator channel to spawn your temporary voice room, then manage it here "
        "or with `/tempvc` slash commands.\n"
        "Use the grid below to adjust name, limit, privacy, access, and ownership.\n\n"
        "Press the buttons below to use the interface"
    )


async def apply_interface_channel_permissions(
    channel: discord.TextChannel,
    guild: discord.Guild,
    *,
    reason: str = "TempVoice interface channel lock",
) -> None:
    """Lock #interface so regular members can view and use buttons without chatting."""
    await channel.set_permissions(
        guild.default_role,
        view_channel=True,
        read_message_history=True,
        send_messages=False,
        add_reactions=False,
        create_public_threads=False,
        reason=reason,
    )
    await channel.set_permissions(
        guild.me,
        view_channel=True,
        send_messages=True,
        embed_links=True,
        attach_files=True,
        manage_messages=True,
        reason=reason,
    )


async def apply_log_channel_permissions(
    channel: discord.TextChannel,
    guild: discord.Guild,
    *,
    reason: str = "TempVoice hidden audit log channel",
) -> None:
    """Hide #tempvc-logs from @everyone while permitting Dhwani to post audit cards."""
    await channel.set_permissions(
        guild.default_role,
        view_channel=False,
        reason=reason,
    )
    await channel.set_permissions(
        guild.me,
        view_channel=True,
        send_messages=True,
        embed_links=True,
        read_message_history=True,
        reason=reason,
    )


async def post_or_refresh_interface_panel(
    bot: DhwaniBot,
    guild: discord.Guild,
    channel: discord.TextChannel,
) -> discord.Message:
    """Post or refresh the locked TempVoice Interface card + tempvoice_ui.png in *channel*."""
    cfg = await bot.db.get_tempvc_config(guild.id)
    if cfg and cfg.interface_message_id and cfg.interface_channel_id == channel.id:
        try:
            old_msg = await channel.fetch_message(cfg.interface_message_id)
            await old_msg.delete()
        except discord.HTTPException:
            pass

    embed = info_embed(
        "TempVoice Interface",
        _build_interface_description(),
        footer="Dhwani TempVoice",
        guild_id=guild.id,
    )
    embed.set_image(url="attachment://tempvoice_ui.png")
    buf = await _build_tempvoice_legend_image(bot)
    sent = await channel.send(
        embed=embed,
        file=discord.File(buf, filename="tempvoice_ui.png"),
        view=TempVoiceView(bot),
        allowed_mentions=_no_mentions(),
    )
    await bot.db.set_tempvc_config(
        guild.id,
        interface_channel_id=channel.id,
        interface_message_id=sent.id,
    )
    return sent


async def post_interface_in_voice_channel(
    bot: DhwaniBot,
    guild: discord.Guild,
    vc: discord.VoiceChannel,
    *,
    owner_name: str,
) -> discord.Message | None:
    """Post the TempVoice Interface panel + tempvoice_ui.png directly inside *vc*'s chat."""
    embed = info_embed(
        "TempVoice Interface",
        _build_interface_description(),
        footer=f"Owner: {owner_name}",
        guild_id=guild.id,
    )
    embed.set_image(url="attachment://tempvoice_ui.png")
    buf = await _build_tempvoice_legend_image(bot)
    try:
        sent = await vc.send(
            embed=embed,
            file=discord.File(buf, filename="tempvoice_ui.png"),
            view=TempVoiceView(bot),
            allowed_mentions=_no_mentions(),
        )
        return sent
    except discord.HTTPException:
        logger.debug("Could not post TempVoice interface in VC %s (guild %s).", vc.id, guild.id, exc_info=True)
        return None


async def log_tempvc_event(
    bot: DhwaniBot,
    guild: discord.Guild,
    line: str,
) -> None:
    """Send a single-line dark audit log embed to the hidden #tempvc-logs channel."""
    cfg = await bot.db.get_tempvc_config(guild.id)
    if cfg is None or cfg.log_channel_id is None:
        return
    log_ch = guild.get_channel(cfg.log_channel_id)
    if not isinstance(log_ch, discord.TextChannel):
        return

    embed = discord.Embed(description=line, color=0x2B2D31)
    try:
        await log_ch.send(embed=embed, allowed_mentions=_no_mentions())
    except discord.HTTPException:
        logger.debug("Failed sending TempVoice audit log in guild %s.", guild.id, exc_info=True)


async def run_idempotent_tempvc_setup(
    bot: DhwaniBot,
    guild: discord.Guild,
    *,
    actor: discord.abc.User,
) -> tuple[bool, str]:
    """Idempotently configure TempVoice category, #interface, hub, and uncategorized #tempvc-logs."""
    perms = guild.me.guild_permissions
    if not perms.manage_channels or not perms.move_members:
        return False, "Dhwani needs **Manage Channels** and **Move Members** permissions."

    live_ids = {ch.id for ch in guild.channels}
    await bot.db.prune_deleted_tempvc_creators(guild.id, live_ids)
    cfg = await bot.db.get_tempvc_config(guild.id)
    creators = await bot.db.get_tempvc_creators(guild.id)

    # 1. Category (reuse DB category -> named TempVoice -> create)
    category = _resolve_category(guild, cfg.category_id if cfg else None)
    if category is None:
        category = discord.utils.find(
            lambda c: c.name.strip().lower() in {"tempvoice", "temp voice"},
            guild.categories,
        )
    try:
        if category is None:
            category = await guild.create_category(
                name="TempVoice",
                reason=f"TempVoice setup by {actor} ({actor.id})",
            )

        # 2. Interface channel (#interface inside TempVoice)
        raw_iface = (
            guild.get_channel(cfg.interface_channel_id)
            if cfg and cfg.interface_channel_id
            else None
        )
        interface_ch = raw_iface if isinstance(raw_iface, discord.TextChannel) else None
        if interface_ch is None:
            interface_ch = discord.utils.find(
                lambda c: isinstance(c, discord.TextChannel) and c.name == "interface",
                category.text_channels,
            )
        if interface_ch is None:
            interface_ch = await guild.create_text_channel(
                name="interface",
                category=category,
                reason=f"TempVoice interface channel by {actor} ({actor.id})",
            )
        await apply_interface_channel_permissions(interface_ch, guild)

        # 3. Default Creator channel inside TempVoice (only if 0 creator hubs exist)
        live_hubs = [
            ch
            for c in creators
            if isinstance((ch := guild.get_channel(c.channel_id)), discord.VoiceChannel)
        ]
        if not live_hubs:
            hub = discord.utils.find(
                lambda c: isinstance(c, discord.VoiceChannel)
                and "join to create" in c.name.lower(),
                category.voice_channels,
            )
            if hub is None:
                hub = await guild.create_voice_channel(
                    name="➕ Join to Create",
                    category=category,
                    reason=f"TempVoice default creator hub by {actor} ({actor.id})",
                )
            max_kbps = max(8, int(guild.bitrate_limit // 1000))
            await bot.db.upsert_tempvc_creator(
                channel_id=hub.id,
                guild_id=guild.id,
                category_id=category.id,
                fallback_category_id=None,
                default_limit=0,
                default_name="{user}'s VC",
                bitrate_kbps=min(64, max_kbps),
            )
            primary_hub = hub
        else:
            primary_hub = live_hubs[0]

        # 4. Hidden uncategorized log channel (#tempvc-logs, category=None)
        raw_log = (
            guild.get_channel(cfg.log_channel_id)
            if cfg and cfg.log_channel_id
            else None
        )
        log_ch = raw_log if isinstance(raw_log, discord.TextChannel) else None
        if log_ch is None:
            log_ch = discord.utils.find(
                lambda c: isinstance(c, discord.TextChannel)
                and c.name == "tempvc-logs"
                and c.category is None,
                guild.text_channels,
            )
        if log_ch is None:
            log_ch = await guild.create_text_channel(
                name="tempvc-logs",
                category=None,
                reason=f"TempVoice audit logs by {actor} ({actor.id})",
            )
        await apply_log_channel_permissions(log_ch, guild)

        await bot.db.set_tempvc_config(
            guild.id,
            category_id=category.id,
            interface_channel_id=interface_ch.id,
            log_channel_id=log_ch.id,
        )
        await post_or_refresh_interface_panel(bot, guild, interface_ch)
    except discord.HTTPException as exc:
        return False, f"TempVoice setup failed: {exc}"

    return (
        True,
        f"**Category:** `{category.name}` • **Interface:** {interface_ch.mention}\n"
        f"**Creator Hub:** {primary_hub.mention} • **Logs:** {log_ch.mention}",
    )


class TempVoiceSetupView(discord.ui.View):
    """Owner-locked Auto Setup vs. Manual Setup prompt for ?setup tempvc (60s)."""

    def __init__(self, bot: DhwaniBot, *, owner_id: int) -> None:
        super().__init__(timeout=60)
        self.bot = bot
        self.owner_id = owner_id
        self.message: discord.Message | None = None
        self.auto_setup_btn.emoji = partial_emoji("dw_success")
        self.manual_setup_btn.emoji = partial_emoji("dw_module_setup")

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def _check_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                embed=error_embed(
                    f"{e('dw_error')} Permission Denied",
                    "You are not allowed to use this command.",
                ),
                ephemeral=True,
                allowed_mentions=_no_mentions(),
            )
            return False
        return True

    @discord.ui.button(
        label="Auto Setup",
        style=discord.ButtonStyle.success,
        emoji=partial_emoji("dw_success"),
    )
    async def auto_setup_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_owner(interaction):
            return
        guild = interaction.guild
        if guild is None:
            return
        await interaction.response.defer()
        ok, msg = await run_idempotent_tempvc_setup(
            self.bot, guild, actor=interaction.user
        )
        self._disable_all()
        self.stop()
        embed = (
            success_embed(f"{e('dw_success')} TempVoice Auto Setup Complete", msg, guild_id=guild.id)
            if ok
            else error_embed(f"{e('dw_error')} TempVoice Setup Failed", msg, guild_id=guild.id)
        )
        await interaction.edit_original_response(embed=embed, view=self)

    @discord.ui.button(
        label="Manual Setup",
        style=discord.ButtonStyle.secondary,
        emoji=partial_emoji("dw_module_setup"),
    )
    async def manual_setup_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_owner(interaction):
            return
        guild = interaction.guild
        if guild is None:
            return
        self._disable_all()
        self.stop()
        guide = (
            "`/config tempvc creator` *(required)* — Register a Join-to-Create VC\n"
            "`/config tempvc logs` *(optional)* — Set a hidden audit log channel\n"
            "`/config tempvc interface` *(optional)* — Shared panel (every VC gets its own)"
        )
        await interaction.response.edit_message(
            embed=info_embed(
                f"{e('dw_module_setup')} TempVoice Manual Setup",
                guide,
                guild_id=guild.id,
            ),
            view=self,
        )


async def _send_followup(
    interaction: discord.Interaction,
    *,
    embed: discord.Embed,
    view: discord.ui.View | None = None,
) -> None:
    kwargs: dict = {
        "embed": embed,
        "ephemeral": True,
        "allowed_mentions": _no_mentions(),
    }
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


async def _send_feature_disabled(
    bot: DhwaniBot, interaction: discord.Interaction
) -> None:
    creator_mention = await _resolve_creator_channel_mention(bot, interaction)
    await interaction.response.send_message(
        (
            "**Feature Disabled!**\n"
            f"The bot administrator has deactivated this feature for all temporary voice channels of {creator_mention}. Only they can turn it back on."
        ),
        ephemeral=True,
        allowed_mentions=_no_mentions(),
    )


async def _lookup_active_vc_dual(
    bot: DhwaniBot,
    guild: discord.Guild,
    member: discord.Member,
    interaction_channel_id: int | None,
    *,
    allow_non_owner_claim: bool = False,
) -> tuple[discord.VoiceChannel | None, ActiveTempVc | None, tuple[str, str] | None]:
    """Dual-context resolver: channel chat first, then member's connected voice channel."""
    vc: discord.VoiceChannel | None = None
    record: ActiveTempVc | None = None

    if interaction_channel_id is not None:
        direct_rec = await bot.db.get_active_tempvc(interaction_channel_id)
        if direct_rec is not None and direct_rec.guild_id == guild.id:
            ch = guild.get_channel(direct_rec.channel_id)
            if isinstance(ch, discord.VoiceChannel):
                vc = ch
                record = direct_rec

    if record is None or vc is None:
        voice_chan = member.voice.channel if member.voice else None
        if not isinstance(voice_chan, discord.VoiceChannel):
            return None, None, (
                f"{e('dw_error')} Join a TempVoice First",
                "Connect to your active Temporary Voice Channel first.",
            )
        voice_rec = await bot.db.get_active_tempvc(voice_chan.id)
        if voice_rec is None or voice_rec.guild_id != guild.id:
            return None, None, (
                f"{e('dw_error')} Not a TempVoice Channel",
                "You must be inside an active Temporary Voice Channel.",
            )
        vc = voice_chan
        record = voice_rec

    if allow_non_owner_claim:
        in_this_vc = (
            member.voice is not None
            and member.voice.channel is not None
            and member.voice.channel.id == vc.id
        )
        if not in_this_vc:
            return None, None, (
                f"{e('dw_error')} Join This VC First",
                f"Connect to {vc.mention} to claim ownership.",
            )
    elif member.id != record.owner_id:
        return None, None, (
            f"{e('dw_error')} Owner Only",
            f"Only <@{record.owner_id}> can control {vc.mention}.",
        )

    return vc, record, None


async def _resolve_active_for_interaction(
    bot: DhwaniBot,
    interaction: discord.Interaction,
    *,
    allow_non_owner_claim: bool = False,
) -> tuple[discord.VoiceChannel, ActiveTempVc, discord.Member] | None:
    """Resolve the active TempVoice via VC text chat first, falling back to user's VC."""
    guild = interaction.guild
    if guild is None or not isinstance(interaction.user, discord.Member):
        await _send_followup(
            interaction,
            embed=error_embed(
                f"{e('dw_error')} Server Only",
                "TempVoice controls only work inside a server.",
            ),
        )
        return None

    vc, record, err_pair = await _lookup_active_vc_dual(
        bot,
        guild,
        interaction.user,
        interaction.channel_id,
        allow_non_owner_claim=allow_non_owner_claim,
    )
    if err_pair is not None or vc is None or record is None:
        title, desc = err_pair or (f"{e('dw_error')} Unavailable", "Could not resolve TempVoice.")
        await _send_followup(interaction, embed=error_embed(title, desc, guild_id=guild.id))
        return None

    return vc, record, interaction.user


# ----------------------------------------------------------------------
# Core Action Helpers (Shared Across Buttons & /tempvc Slash Commands)
# ----------------------------------------------------------------------


async def _sync_privacy_overwrites(
    vc: discord.VoiceChannel,
    *,
    owner_id: int,
    trusted_users: tuple[int, ...],
    blocked_users: tuple[int, ...],
    is_locked: bool,
    is_hidden: bool,
    actor: discord.Member,
) -> None:
    """Apply strict lock/hide overwrites ensuring non-admin roles cannot bypass."""
    guild = vc.guild
    trusted_set = set(trusted_users)
    blocked_set = set(blocked_users)
    reason = f"TempVoice privacy update by {actor} ({actor.id})"

    everyone_ow = vc.overwrites_for(guild.default_role)
    everyone_ow.connect = False if is_locked else None
    everyone_ow.view_channel = False if is_hidden else None
    await vc.set_permissions(
        guild.default_role,
        overwrite=None if everyone_ow.is_empty() else everyone_ow,
        reason=reason,
    )

    # Strip/override non-admin role overwrites (including category-inherited allow overwrites).
    for target, raw_ow in list(vc.overwrites.items()):
        if not isinstance(target, discord.Role) or target == guild.default_role:
            continue
        if target.permissions.administrator:
            continue
        ow = discord.PermissionOverwrite.from_pair(*raw_ow.pair())
        ow.connect = False if is_locked else None
        ow.view_channel = False if is_hidden else None
        await vc.set_permissions(
            target,
            overwrite=None if ow.is_empty() else ow,
            reason=reason,
        )

    # Keep guild.me able to post interface / manage / delete while honoring connect block if blocked.
    await vc.set_permissions(
        guild.me,
        view_channel=True,
        connect=(guild.me.id not in blocked_set),
        speak=True,
        move_members=True,
        manage_channels=True,
        send_messages=True,
        embed_links=True,
        attach_files=True,
        read_message_history=True,
        reason=reason,
    )

    # Owner always has view+connect access.
    owner_member = guild.get_member(owner_id)
    if owner_member is not None:
        await vc.set_permissions(
            owner_member,
            view_channel=True,
            connect=True,
            speak=True,
            manage_channels=False,
            reason=reason,
        )

    # Trusted non-blocked members keep view+connect access even when locked/hidden.
    for uid in trusted_set:
        if uid == owner_id or uid in blocked_set:
            continue
        m = guild.get_member(uid)
        if m is not None:
            await vc.set_permissions(
                m,
                view_channel=True,
                connect=True,
                speak=True,
                reason=reason,
            )


async def _action_rename(
    bot: DhwaniBot,
    guild: discord.Guild,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    new_name: str,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    clean = new_name.strip()[:100]
    if not clean:
        return False, "Channel name cannot be empty."
    try:
        await vc.edit(name=clean, reason=f"TempVoice renamed by {actor} ({actor.id})")
    except discord.HTTPException as exc:
        return False, f"Could not rename {vc.mention}: {exc}"

    if record.waiting_channel_id is not None:
        waiting_vc = guild.get_channel(record.waiting_channel_id)
        if isinstance(waiting_vc, discord.VoiceChannel):
            try:
                await waiting_vc.edit(
                    name=f"⏳ {clean}"[:100],
                    reason=f"Waiting room synced by {actor} ({actor.id})",
                )
            except discord.HTTPException:
                pass

    return True, f"Renamed channel to **{clean}**."


async def _action_limit(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    limit: int,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    if limit < 0 or limit > 99:
        return False, "User limit must be between `0` and `99`."
    try:
        await vc.edit(
            user_limit=limit,
            reason=f"TempVoice limit changed by {actor} ({actor.id})",
        )
    except discord.HTTPException as exc:
        return False, f"Could not update user limit: {exc}"
    label = "Unlimited (`0`)" if limit == 0 else f"`{limit}`"
    return True, f"Set user limit of {vc.mention} to {label}."


async def _action_privacy(
    bot: DhwaniBot,
    guild: discord.Guild,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    mode: str,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    normalized = mode.strip().lower()
    mapping = {
        "lock": ("lock", True, None, f"Locked {vc.mention}."),
        "unlock": ("unlock", False, None, f"Unlocked {vc.mention}."),
        "hide": ("invisible", None, True, f"Hid {vc.mention}."),
        "invisible": ("invisible", None, True, f"Hid {vc.mention}."),
        "show": ("visible", None, False, f"Made {vc.mention} visible."),
        "visible": ("visible", None, False, f"Made {vc.mention} visible."),
    }
    if normalized not in mapping:
        return False, "Invalid privacy mode. Choose Lock, Unlock, Hide, or Show."

    privacy_label, lock_next, hide_next, summary = mapping[normalized]
    next_locked = record.is_locked if lock_next is None else lock_next
    next_hidden = record.is_hidden if hide_next is None else hide_next

    try:
        await _sync_privacy_overwrites(
            vc,
            owner_id=record.owner_id,
            trusted_users=record.trusted_users,
            blocked_users=record.blocked_users,
            is_locked=next_locked,
            is_hidden=next_hidden,
            actor=actor,
        )
    except discord.HTTPException as exc:
        return False, f"Could not update privacy: {exc}"

    await bot.db.update_active_tempvc(
        vc.id,
        privacy_mode=privacy_label,
        is_locked=next_locked,
        is_hidden=next_hidden,
    )
    action_word = {"lock": "Locked", "unlock": "Unlocked", "hide": "Hidden", "invisible": "Hidden", "show": "Shown", "visible": "Shown"}[normalized]
    ts = int(time.time())
    await log_tempvc_event(
        bot,
        guild,
        f"{e('dw_tempvoice_lock')} **{action_word}** {vc.mention} by {actor.mention} • <t:{ts}:t>",
    )
    return True, summary


async def _action_waiting_room(
    bot: DhwaniBot,
    guild: discord.Guild,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    if record.waiting_channel_id is not None:
        waiting_vc = guild.get_channel(record.waiting_channel_id)
        if isinstance(waiting_vc, discord.VoiceChannel):
            try:
                await waiting_vc.delete(
                    reason=f"TempVoice waiting room disabled by {actor} ({actor.id})"
                )
            except discord.HTTPException as exc:
                return False, f"Could not delete waiting room: {exc}"
        await bot.db.update_active_tempvc(vc.id, waiting_channel_id=None)
        return True, f"Disabled waiting room for {vc.mention}."

    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=False,
        ),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            move_members=True,
            manage_channels=True,
        ),
    }
    try:
        waiting_vc = await guild.create_voice_channel(
            name=f"⏳ {vc.name}"[:100],
            category=vc.category,
            overwrites=overwrites,
            position=vc.position + 1,
            reason=f"TempVoice waiting room enabled by {actor} ({actor.id})",
        )
    except discord.HTTPException as exc:
        return False, f"Could not create waiting room: {exc}"

    await bot.db.update_active_tempvc(vc.id, waiting_channel_id=waiting_vc.id)
    return True, f"Enabled waiting room {waiting_vc.mention}."


async def _action_chat_toggle(
    bot: DhwaniBot,
    guild: discord.Guild,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    everyone = guild.default_role
    ow = vc.overwrites_for(everyone)
    enable_next = not record.chat_enabled
    ow.send_messages = True if enable_next else False

    try:
        await vc.set_permissions(
            everyone,
            overwrite=ow,
            reason=f"TempVoice chat toggled by {actor} ({actor.id})",
        )
    except discord.HTTPException as exc:
        return False, f"Could not toggle VC text chat: {exc}"

    await bot.db.update_active_tempvc(vc.id, chat_enabled=enable_next)
    state_label = "enabled" if enable_next else "disabled"
    return True, f"Text chat in {vc.mention} is now **{state_label}**."


async def _action_region(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    region_value: str | None,
    region_label: str,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    try:
        await vc.edit(
            rtc_region=region_value,
            reason=f"TempVoice region '{region_label}' by {actor} ({actor.id})",
        )
    except discord.HTTPException as exc:
        return False, f"Could not update region to **{region_label}**: {exc}"
    return True, f"Set voice region of {vc.mention} to **{region_label}**."


async def _action_trust(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    trusted = set(record.trusted_users)
    blocked = set(record.blocked_users)
    applied: list[str] = []
    for target in members:
        if target.id == record.owner_id or target.bot:
            continue
        try:
            await vc.set_permissions(
                target,
                view_channel=True,
                connect=True,
                speak=True,
                reason=f"TempVoice trusted by {actor} ({actor.id})",
            )
            trusted.add(target.id)
            blocked.discard(target.id)
            applied.append(target.mention)
        except discord.HTTPException:
            continue

    if not applied:
        return False, "No eligible human members could be trusted."

    await bot.db.update_active_tempvc(
        vc.id,
        trusted_users=tuple(trusted),
        blocked_users=tuple(blocked),
    )
    return True, f"Trusted {', '.join(applied)} in {vc.mention}."


async def _resolve_user_label(
    bot: DhwaniBot, guild: discord.Guild, uid: int, *, allow_fetch: bool = True
) -> tuple[str, str]:
    """Resolve (display_label, description) for a user ID via member cache, user cache, or API fetch."""
    member = guild.get_member(uid)
    if member is not None:
        desc = "Dhwani Bot" if uid == guild.me.id else f"@{member.name}"
        return member.display_name[:100], desc[:100]
    user = bot.get_user(uid)
    if user is None and allow_fetch:
        try:
            user = await bot.fetch_user(uid)
        except (discord.NotFound, discord.HTTPException):
            user = None
    if user is not None:
        return user.display_name[:100], f"@{user.name}"[:100]
    return f"User {uid}", f"ID: {uid}"


async def _action_untrust_ids(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    user_ids: Sequence[int],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    trusted = set(record.trusted_users)
    applied_ids: list[int] = []
    for uid in user_ids:
        if uid == record.owner_id:
            continue
        target_obj: discord.abc.Snowflake = vc.guild.get_member(uid) or discord.Object(id=uid)
        try:
            if uid not in record.blocked_users:
                await vc.set_permissions(
                    target_obj,
                    overwrite=None,
                    reason=f"TempVoice untrusted by {actor} ({actor.id})",
                )
            trusted.discard(uid)
            applied_ids.append(uid)
        except discord.HTTPException:
            continue

    if not applied_ids:
        return False, "Could not untrust the selected user(s)."

    await bot.db.update_active_tempvc(vc.id, trusted_users=tuple(trusted))
    ts = int(time.time())
    for uid in applied_ids:
        await log_tempvc_event(
            bot,
            vc.guild,
            f"{e('dw_tempvoice_untrust')} **Untrusted** <@{uid}> in {vc.mention} by {actor.mention} • <t:{ts}:t>",
        )
    mentions = ", ".join(f"<@{uid}>" for uid in applied_ids)
    return True, f"Untrusted {mentions} in {vc.mention}."


async def _action_untrust(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    return await _action_untrust_ids(
        bot, vc, record, [m.id for m in members], actor=actor
    )


async def _action_invite(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    try:
        invite = await vc.create_invite(
            max_age=3600,
            max_uses=max(1, len(members)),
            unique=False,
            reason=f"TempVoice invite by {actor} ({actor.id})",
        )
        invite_url = invite.url
    except discord.HTTPException:
        invite_url = vc.jump_url

    trusted = set(record.trusted_users)
    blocked = set(record.blocked_users)
    invited: list[str] = []
    dm_closed: list[str] = []
    for target in members:
        if target.bot or target.id == record.owner_id:
            continue
        try:
            await vc.set_permissions(
                target,
                view_channel=True,
                connect=True,
                reason=f"TempVoice invite access by {actor} ({actor.id})",
            )
            trusted.add(target.id)
            blocked.discard(target.id)
        except discord.HTTPException:
            continue

        try:
            await target.send(
                embed=info_embed(
                    f"{e('dw_tempvoice_invite')} VC Invite — {vc.guild.name}",
                    f"**{actor.display_name}** invited you to **{vc.name}**: {invite_url}",
                    guild_id=vc.guild.id,
                ),
                allowed_mentions=_no_mentions(),
            )
            invited.append(target.mention)
        except discord.HTTPException:
            dm_closed.append(target.mention)

    all_targets = invited + dm_closed
    if not all_targets:
        return False, "Select another non-bot member to invite."

    await bot.db.update_active_tempvc(
        vc.id,
        trusted_users=tuple(trusted),
        blocked_users=tuple(blocked),
    )
    if dm_closed and not invited:
        return True, f"Granted access to {', '.join(dm_closed)} (DMs closed)."
    if dm_closed:
        return True, f"Invited {', '.join(invited)}; access granted to {', '.join(dm_closed)} (DMs closed)."
    return True, f"Sent DM invite and granted access to {', '.join(invited)}."


async def _action_kick(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    target: discord.Member,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    if target.id == record.owner_id:
        return False, "You cannot kick yourself."
    if target.guild_permissions.administrator:
        return False, "You cannot kick a server administrator."
    if target.voice is None or target.voice.channel is None or target.voice.channel.id != vc.id:
        return False, f"{target.mention} is not in {vc.mention}."
    try:
        await target.move_to(None, reason=f"Kicked from TempVoice by {actor} ({actor.id})")
    except discord.HTTPException as exc:
        return False, f"Could not kick {target.mention}: {exc}"

    ts = int(time.time())
    await log_tempvc_event(
        bot,
        vc.guild,
        f"{e('dw_tempvoice_block')} **Kicked** {target.mention} in {vc.mention} by {actor.mention} • <t:{ts}:t>",
    )
    return True, f"Kicked {target.mention} from {vc.mention}."


async def _action_block(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    blocked = set(record.blocked_users)
    trusted = set(record.trusted_users)
    applied_members: list[discord.Member] = []
    errors: list[str] = []
    tracked_ids = {vc.id}
    if record.waiting_channel_id is not None:
        tracked_ids.add(record.waiting_channel_id)

    for target in members:
        is_dhwani = target.id == vc.guild.me.id
        if target.id == record.owner_id:
            errors.append("Cannot block yourself.")
            continue
        if not is_dhwani and target.guild_permissions.administrator:
            errors.append(f"Cannot block admin {target.mention}.")
            continue
        try:
            if is_dhwani:
                await vc.set_permissions(
                    target,
                    view_channel=True,
                    connect=False,
                    send_messages=True,
                    embed_links=True,
                    attach_files=True,
                    read_message_history=True,
                    manage_channels=True,
                    move_members=True,
                    reason=f"Dhwani blocked in TempVoice by {actor} ({actor.id})",
                )
                voice_client = vc.guild.voice_client
                if (
                    isinstance(voice_client, discord.VoiceClient)
                    and voice_client.channel is not None
                    and voice_client.channel.id == vc.id
                ):
                    try:
                        await voice_client.disconnect(force=True)
                    except discord.HTTPException:
                        pass
            else:
                await vc.set_permissions(
                    target,
                    view_channel=False,
                    connect=False,
                    reason=f"TempVoice blocked by {actor} ({actor.id})",
                )

            if (
                target.voice is not None
                and target.voice.channel is not None
                and target.voice.channel.id in tracked_ids
            ):
                try:
                    await target.move_to(None, reason=f"Blocked from TempVoice by {actor} ({actor.id})")
                except discord.HTTPException:
                    pass

            blocked.add(target.id)
            trusted.discard(target.id)
            applied_members.append(target)
        except discord.HTTPException:
            errors.append(f"Could not block {target.mention}.")

    if not applied_members:
        return False, errors[0] if errors else "No eligible targets could be blocked."

    await bot.db.update_active_tempvc(
        vc.id,
        blocked_users=tuple(blocked),
        trusted_users=tuple(trusted),
    )
    ts = int(time.time())
    for t_member in applied_members:
        await log_tempvc_event(
            bot,
            vc.guild,
            f"{e('dw_tempvoice_block')} **Blocked** {t_member.mention} in {vc.mention} by {actor.mention} • <t:{ts}:t>",
        )
    return True, f"Blocked {', '.join(m.mention for m in applied_members)} from {vc.mention}."


async def _action_unblock_ids(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    user_ids: Sequence[int],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    blocked = set(record.blocked_users)
    applied_ids: list[int] = []
    for uid in user_ids:
        if uid == record.owner_id:
            continue
        is_dhwani = uid == vc.guild.me.id
        target_obj: discord.abc.Snowflake = vc.guild.get_member(uid) or discord.Object(id=uid)
        try:
            if is_dhwani:
                await vc.set_permissions(
                    vc.guild.me,
                    view_channel=True,
                    connect=True,
                    speak=True,
                    move_members=True,
                    manage_channels=True,
                    send_messages=True,
                    embed_links=True,
                    attach_files=True,
                    read_message_history=True,
                    reason=f"Dhwani unblocked in TempVoice by {actor} ({actor.id})",
                )
            else:
                await vc.set_permissions(
                    target_obj,
                    overwrite=None,
                    reason=f"TempVoice unblocked by {actor} ({actor.id})",
                )
            blocked.discard(uid)
            applied_ids.append(uid)
        except discord.HTTPException:
            continue

    if not applied_ids:
        return False, "Could not unblock the selected target(s)."

    await bot.db.update_active_tempvc(vc.id, blocked_users=tuple(blocked))
    ts = int(time.time())
    for uid in applied_ids:
        await log_tempvc_event(
            bot,
            vc.guild,
            f"{e('dw_tempvoice_block')} **Unblocked** <@{uid}> in {vc.mention} by {actor.mention} • <t:{ts}:t>",
        )
    mentions = ", ".join(f"<@{uid}>" for uid in applied_ids)
    return True, f"Unblocked {mentions} in {vc.mention}."


async def _action_unblock(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    return await _action_unblock_ids(
        bot, vc, record, [m.id for m in members], actor=actor
    )


async def _action_claim(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    claimer: discord.Member,
) -> tuple[bool, str]:
    if claimer.id == record.owner_id:
        return False, "You already own this voice channel."
    if any(m.id == record.owner_id for m in vc.members):
        return False, f"<@{record.owner_id}> is still inside {vc.mention}."

    old_owner_id = record.owner_id
    await bot.db.update_active_tempvc(vc.id, owner_id=claimer.id)
    try:
        old_owner = vc.guild.get_member(old_owner_id)
        if old_owner is not None:
            await vc.set_permissions(old_owner, overwrite=None, reason="TempVoice ownership claimed")
        await vc.set_permissions(
            claimer,
            view_channel=True,
            connect=True,
            speak=True,
            manage_channels=False,
            reason=f"TempVoice claimed by {claimer} ({claimer.id})",
        )
    except discord.HTTPException:
        pass

    ts = int(time.time())
    await log_tempvc_event(
        bot,
        vc.guild,
        f"{e('dw_tempvoice_transfer')} **Claimed** {vc.mention}: <@{old_owner_id}> → {claimer.mention} • <t:{ts}:t>",
    )
    return True, f"You are now the owner of {vc.mention}."


async def _action_transfer(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    new_owner: discord.Member,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    if new_owner.bot:
        return False, "Cannot transfer ownership to a bot."
    if new_owner.id == record.owner_id:
        return False, f"{new_owner.mention} already owns {vc.mention}."
    if new_owner.voice is None or new_owner.voice.channel is None or new_owner.voice.channel.id != vc.id:
        return False, f"{new_owner.mention} must be connected inside {vc.mention}."

    old_owner_id = record.owner_id
    await bot.db.update_active_tempvc(vc.id, owner_id=new_owner.id)
    try:
        old_owner = vc.guild.get_member(old_owner_id)
        if old_owner is not None:
            await vc.set_permissions(old_owner, overwrite=None, reason="TempVoice ownership transferred")
        await vc.set_permissions(
            new_owner,
            view_channel=True,
            connect=True,
            speak=True,
            manage_channels=False,
            reason=f"TempVoice transferred by {actor} ({actor.id})",
        )
    except discord.HTTPException:
        pass

    ts = int(time.time())
    await log_tempvc_event(
        bot,
        vc.guild,
        f"{e('dw_tempvoice_transfer')} **Transferred** {vc.mention}: <@{old_owner_id}> → {new_owner.mention} • <t:{ts}:t>",
    )
    return True, f"Transferred {vc.mention} ownership to {new_owner.mention}."


async def _delete_tempvc_pair(
    bot: DhwaniBot,
    guild: discord.Guild,
    vc: discord.VoiceChannel | None,
    record: ActiveTempVc,
    *,
    reason: str,
    log_reason: str,
) -> None:
    voice_client = guild.voice_client
    if (
        isinstance(voice_client, discord.VoiceClient)
        and voice_client.channel is not None
        and voice_client.channel.id == record.channel_id
    ):
        try:
            await voice_client.disconnect(force=True)
        except discord.HTTPException:
            pass

    if record.waiting_channel_id is not None:
        waiting_vc = guild.get_channel(record.waiting_channel_id)
        if isinstance(waiting_vc, discord.VoiceChannel):
            try:
                await waiting_vc.delete(reason=reason)
            except discord.HTTPException:
                pass

    ch_name = vc.name if vc is not None else str(record.channel_id)
    await bot.db.delete_active_tempvc(record.channel_id)
    if vc is not None:
        try:
            await vc.delete(reason=reason)
        except discord.HTTPException:
            pass

    ts = int(time.time())
    await log_tempvc_event(
        bot,
        guild,
        f"{e('dw_tempvoice_delete')} **Deleted** `#{ch_name}` *({log_reason})* • <t:{ts}:t>",
    )


# ----------------------------------------------------------------------
# Ephemeral Modals, Selects & Waiting Room Approval Views
# ----------------------------------------------------------------------


class TempVoiceNameModal(discord.ui.Modal, title="Rename Voice Channel"):
    name_input: discord.ui.TextInput = discord.ui.TextInput(
        label="New Channel Name",
        placeholder="Enter a name (1–100 chars)...",
        min_length=1,
        max_length=100,
    )

    def __init__(self, bot: DhwaniBot, current_name: str) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.name_input.default = current_name[:100]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_rename(
            self.bot, vc.guild, vc, record, self.name_input.value, actor=actor
        )
        embed = (
            success_embed(f"{e('dw_tempvoice_name')} Channel Renamed", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Rename Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)


class TempVoiceLimitModal(discord.ui.Modal, title="Set User Limit"):
    limit_input: discord.ui.TextInput = discord.ui.TextInput(
        label="User Limit (0 = Unlimited, max 99)",
        placeholder="0 - 99",
        min_length=1,
        max_length=2,
    )

    def __init__(self, bot: DhwaniBot, current_limit: int) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.limit_input.default = str(current_limit)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, _record, actor = resolved
        try:
            limit_val = int(self.limit_input.value.strip())
        except ValueError:
            await _send_followup(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} Invalid Limit",
                    "Enter a whole number between `0` and `99`.",
                    guild_id=vc.guild.id,
                ),
            )
            return

        ok, msg = await _action_limit(self.bot, vc, limit_val, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_limit')} Limit Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Limit Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)


class TempVoicePrivacySelect(discord.ui.Select):
    def __init__(self, bot: DhwaniBot) -> None:
        options = [
            discord.SelectOption(
                label=label,
                value=value,
                emoji=partial_emoji(emoji_key),
                description=desc[:100],
            )
            for value, label, desc, emoji_key in PRIVACY_OPTIONS
        ]
        super().__init__(
            placeholder="Select privacy mode...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.bot = bot

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_privacy(
            self.bot, vc.guild, vc, record, self.values[0], actor=actor
        )
        embed = (
            success_embed(f"{e('dw_tempvoice_privacy')} Privacy Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Privacy Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.edit_original_response(embed=embed, view=None)


class TempVoicePrivacyView(discord.ui.View):
    def __init__(self, bot: DhwaniBot) -> None:
        super().__init__(timeout=60)
        self.add_item(TempVoicePrivacySelect(bot))


class TempVoiceUserSelect(discord.ui.UserSelect):
    def __init__(
        self,
        *,
        bot: DhwaniBot,
        action_title: str,
        handler: Callable[[discord.VoiceChannel, ActiveTempVc, Sequence[discord.Member], discord.Member], Awaitable[tuple[bool, str]]],
        placeholder: str,
    ) -> None:
        super().__init__(placeholder=placeholder, min_values=1, max_values=5)
        self.bot = bot
        self.action_title = action_title
        self.handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        members = [u for u in self.values if isinstance(u, discord.Member)]
        if not members:
            await interaction.edit_original_response(
                embed=error_embed(
                    f"{e('dw_error')} Invalid Selection",
                    "Selected user(s) could not be resolved in this server.",
                    guild_id=vc.guild.id,
                ),
                view=None,
            )
            return

        ok, msg = await self.handler(vc, record, members, actor)
        embed = (
            success_embed(self.action_title, msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} {self.action_title}", msg, guild_id=vc.guild.id)
        )
        await interaction.edit_original_response(embed=embed, view=None)


class TempVoiceUserActionView(discord.ui.View):
    def __init__(
        self,
        *,
        bot: DhwaniBot,
        action_title: str,
        handler: Callable[[discord.VoiceChannel, ActiveTempVc, Sequence[discord.Member], discord.Member], Awaitable[tuple[bool, str]]],
        placeholder: str,
    ) -> None:
        super().__init__(timeout=60)
        self.add_item(
            TempVoiceUserSelect(
                bot=bot,
                action_title=action_title,
                handler=handler,
                placeholder=placeholder,
            )
        )


class TempVoiceFilteredUserSelect(discord.ui.Select):
    def __init__(
        self,
        *,
        bot: DhwaniBot,
        mode: Literal["untrust", "unblock"],
        options: list[discord.SelectOption],
        placeholder: str,
    ) -> None:
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=min(5, len(options)),
            options=options,
        )
        self.bot = bot
        self.mode = mode

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        target_ids = [int(v) for v in self.values if v.isdigit()]
        if self.mode == "untrust":
            title = f"{e('dw_tempvoice_untrust')} Untrusted"
            ok, msg = await _action_untrust_ids(self.bot, vc, record, target_ids, actor=actor)
        else:
            title = f"{e('dw_tempvoice_unblock')} Unblocked"
            ok, msg = await _action_unblock_ids(self.bot, vc, record, target_ids, actor=actor)
        embed = (
            success_embed(title, msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Action Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.edit_original_response(embed=embed, view=None)


class TempVoiceFilteredUserView(discord.ui.View):
    def __init__(
        self,
        *,
        bot: DhwaniBot,
        mode: Literal["untrust", "unblock"],
        options: list[discord.SelectOption],
        placeholder: str,
    ) -> None:
        super().__init__(timeout=60)
        self.add_item(
            TempVoiceFilteredUserSelect(
                bot=bot,
                mode=mode,
                options=options,
                placeholder=placeholder,
            )
        )


async def _build_filtered_user_options(
    bot: DhwaniBot, guild: discord.Guild, user_ids: Sequence[int]
) -> list[discord.SelectOption]:
    options: list[discord.SelectOption] = []
    for uid in list(user_ids)[:25]:
        label, desc = await _resolve_user_label(bot, guild, uid, allow_fetch=True)
        options.append(
            discord.SelectOption(
                label=label[:100],
                value=str(uid),
                description=desc[:100],
            )
        )
    return options


async def _resolve_target_id_from_vc_list(
    bot: DhwaniBot,
    guild: discord.Guild,
    candidate_ids: Sequence[int],
    raw_user: str,
) -> int | None:
    if not candidate_ids:
        return None
    explicit_id = extract_explicit_member_id(raw_user)
    if explicit_id is not None:
        return explicit_id if explicit_id in candidate_ids else None

    query = raw_user.strip().lstrip("@").lower()
    if not query:
        return None
    for uid in candidate_ids:
        label, desc = await _resolve_user_label(bot, guild, uid, allow_fetch=False)
        if query in label.lower() or query in desc.lower():
            return uid
    return None


class TempVoiceKickSelect(discord.ui.Select):
    def __init__(self, bot: DhwaniBot, targets: Sequence[discord.Member]) -> None:
        options = [
            discord.SelectOption(
                label=m.display_name[:100],
                value=str(m.id),
                description=f"@{m.name}"[:100],
            )
            for m in list(targets)[:25]
        ]
        super().__init__(
            placeholder="Select a member to kick...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.bot = bot

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        target = vc.guild.get_member(int(self.values[0]))
        if target is None:
            await interaction.edit_original_response(
                embed=error_embed(f"{e('dw_error')} Member Not Found", "Member is no longer in this server.", guild_id=vc.guild.id),
                view=None,
            )
            return
        ok, msg = await _action_kick(self.bot, vc, record, target, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_kick')} Member Kicked", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Kick Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.edit_original_response(embed=embed, view=None)


class TempVoiceKickView(discord.ui.View):
    def __init__(self, bot: DhwaniBot, targets: Sequence[discord.Member]) -> None:
        super().__init__(timeout=60)
        self.add_item(TempVoiceKickSelect(bot, targets))


class TempVoiceRegionSelect(discord.ui.Select):
    def __init__(self, bot: DhwaniBot, current_region: str | None) -> None:
        options = [
            discord.SelectOption(
                label=label,
                value="auto" if val is None else val,
                description=desc,
                default=(val == current_region),
            )
            for label, val, desc in RTC_REGIONS
        ]
        super().__init__(
            placeholder="Select voice region...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.bot = bot

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, _record, actor = resolved
        chosen = self.values[0]
        region_val: str | None = None if chosen == "auto" else chosen
        region_label = next(
            (label for label, val, _ in RTC_REGIONS if ("auto" if val is None else val) == chosen),
            chosen,
        )
        ok, msg = await _action_region(self.bot, vc, region_val, region_label, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_region')} Region Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Region Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.edit_original_response(embed=embed, view=None)


class TempVoiceRegionView(discord.ui.View):
    def __init__(self, bot: DhwaniBot, current_region: str | None) -> None:
        super().__init__(timeout=60)
        self.add_item(TempVoiceRegionSelect(bot, current_region))


class TempVoiceTransferSelect(discord.ui.Select):
    def __init__(self, bot: DhwaniBot, candidates: Sequence[discord.Member]) -> None:
        options = [
            discord.SelectOption(
                label=m.display_name[:100],
                value=str(m.id),
                description=f"@{m.name}"[:100],
            )
            for m in list(candidates)[:25]
        ]
        super().__init__(
            placeholder="Select new TempVoice owner...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.bot = bot

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        target = vc.guild.get_member(int(self.values[0]))
        if target is None:
            await interaction.edit_original_response(
                embed=error_embed(f"{e('dw_error')} Member Not Found", "Member is no longer in this server.", guild_id=vc.guild.id),
                view=None,
            )
            return
        ok, msg = await _action_transfer(self.bot, vc, record, target, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_transfer')} Ownership Transferred", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Transfer Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.edit_original_response(embed=embed, view=None)


class TempVoiceTransferView(discord.ui.View):
    def __init__(self, bot: DhwaniBot, candidates: Sequence[discord.Member]) -> None:
        super().__init__(timeout=60)
        self.add_item(TempVoiceTransferSelect(bot, candidates))


class WaitingRoomApprovalView(discord.ui.View):
    """Owner Approve / Deny buttons when Waiting Room flag is enabled."""

    def __init__(
        self,
        *,
        bot: DhwaniBot,
        guild_id: int,
        main_vc_id: int,
        waiting_vc_id: int,
        requester_id: int,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.main_vc_id = main_vc_id
        self.waiting_vc_id = waiting_vc_id
        self.requester_id = requester_id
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
                        "Waiting Request Expired",
                        f"<@{self.requester_id}>'s waiting request timed out.",
                        guild_id=self.guild_id,
                    ),
                    view=self,
                    allowed_mentions=_no_mentions(),
                )
            except discord.HTTPException:
                pass

    async def _verify_owner(
        self, interaction: discord.Interaction
    ) -> tuple[discord.VoiceChannel, discord.VoiceChannel, discord.Member] | None:
        guild = interaction.guild
        if guild is None:
            return None
        record = await self.bot.db.get_active_tempvc(self.main_vc_id)
        if record is None:
            self._disable_all()
            await interaction.edit_original_response(
                embed=error_embed(f"{e('dw_error')} Channel Closed", "TempVoice channel is no longer active.", guild_id=guild.id),
                view=self,
            )
            self.stop()
            return None
        if interaction.user.id != record.owner_id:
            await _send_followup(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} Owner Only",
                    f"Only <@{record.owner_id}> can approve or deny visitors.",
                    guild_id=guild.id,
                ),
            )
            return None

        main_vc = guild.get_channel(self.main_vc_id)
        waiting_vc = guild.get_channel(self.waiting_vc_id)
        requester = guild.get_member(self.requester_id)
        if not isinstance(main_vc, discord.VoiceChannel) or not isinstance(waiting_vc, discord.VoiceChannel):
            self._disable_all()
            await interaction.edit_original_response(
                embed=error_embed(f"{e('dw_error')} Unavailable", "Main or waiting VC no longer exists.", guild_id=guild.id),
                view=self,
            )
            self.stop()
            return None

        if (
            requester is None
            or requester.voice is None
            or requester.voice.channel is None
            or requester.voice.channel.id != waiting_vc.id
        ):
            self._disable_all()
            await interaction.edit_original_response(
                embed=neutral_embed(
                    "Visitor Left",
                    f"<@{self.requester_id}> left the waiting room.",
                    guild_id=guild.id,
                ),
                view=self,
            )
            self.stop()
            return None
        return main_vc, waiting_vc, requester

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success)
    async def approve_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=False)
        verified = await self._verify_owner(interaction)
        if verified is None:
            return
        main_vc, _waiting_vc, requester = verified
        try:
            await main_vc.set_permissions(
                requester,
                view_channel=True,
                connect=True,
                speak=True,
                reason=f"Waiting room approved by {interaction.user} ({interaction.user.id})",
            )
            await requester.move_to(
                main_vc,
                reason=f"Waiting room approved by {interaction.user} ({interaction.user.id})",
            )
        except discord.HTTPException as exc:
            self._disable_all()
            await interaction.edit_original_response(
                embed=error_embed(f"{e('dw_error')} Approve Failed", f"Could not admit {requester.mention}: {exc}", guild_id=main_vc.guild.id),
                view=self,
            )
            self.stop()
            return

        self._disable_all()
        await interaction.edit_original_response(
            embed=success_embed(
                f"{e('dw_success')} Visitor Approved",
                f"{requester.mention} moved into {main_vc.mention}.",
                guild_id=main_vc.guild.id,
            ),
            view=self,
        )
        self.stop()

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger)
    async def deny_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=False)
        verified = await self._verify_owner(interaction)
        if verified is None:
            return
        main_vc, _waiting_vc, requester = verified
        try:
            await requester.move_to(
                None,
                reason=f"Waiting room denied by {interaction.user} ({interaction.user.id})",
            )
        except discord.HTTPException as exc:
            self._disable_all()
            await interaction.edit_original_response(
                embed=error_embed(f"{e('dw_error')} Deny Failed", f"Could not disconnect {requester.mention}: {exc}", guild_id=main_vc.guild.id),
                view=self,
            )
            self.stop()
            return

        self._disable_all()
        await interaction.edit_original_response(
            embed=error_embed(
                f"{e('dw_error')} Visitor Denied",
                f"{requester.mention} removed from waiting room.",
                guild_id=main_vc.guild.id,
            ),
            view=self,
        )
        self.stop()


# ----------------------------------------------------------------------
# Persistent 3x5 Emoji-Only TempVoice Control Grid View
# ----------------------------------------------------------------------


class TempVoiceView(discord.ui.View):
    """Persistent 15-button TempVoice control panel registered across restarts."""

    def __init__(self, bot: DhwaniBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id in _BUTTON_EMOJI_KEYS:
                item.label = None
                item.emoji = partial_emoji(_BUTTON_EMOJI_KEYS[item.custom_id])

    async def _resolve_modal_vc(
        self, interaction: discord.Interaction
    ) -> discord.VoiceChannel | None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=error_embed(f"{e('dw_error')} Server Only", "TempVoice controls only work inside a server."),
                ephemeral=True,
                allowed_mentions=_no_mentions(),
            )
            return None
        vc, _rec, err_pair = await _lookup_active_vc_dual(
            self.bot,
            guild,
            interaction.user,
            interaction.channel_id,
        )
        if err_pair is not None or vc is None:
            title, desc = err_pair or (f"{e('dw_error')} Unavailable", "Could not resolve TempVoice.")
            await interaction.response.send_message(
                embed=error_embed(title, desc, guild_id=guild.id),
                ephemeral=True,
                allowed_mentions=_no_mentions(),
            )
            return None
        return vc

    # ---------------- Row 1 ----------------

    @discord.ui.button(label=None, emoji="✏️", style=discord.ButtonStyle.secondary, custom_id="tempvc:name", row=0)
    async def btn_name(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        vc = await self._resolve_modal_vc(interaction)
        if vc is None:
            return
        await interaction.response.send_modal(TempVoiceNameModal(self.bot, vc.name))

    @discord.ui.button(label=None, emoji="👥", style=discord.ButtonStyle.secondary, custom_id="tempvc:limit", row=0)
    async def btn_limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        vc = await self._resolve_modal_vc(interaction)
        if vc is None:
            return
        await interaction.response.send_modal(TempVoiceLimitModal(self.bot, vc.user_limit))

    @discord.ui.button(label=None, emoji="🔒", style=discord.ButtonStyle.secondary, custom_id="tempvc:privacy", row=0)
    async def btn_privacy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, _record, _actor = resolved
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_privacy')} Channel Privacy", "Choose Lock, Unlock, Hide, or Show.", guild_id=vc.guild.id),
            view=TempVoicePrivacyView(self.bot),
        )

    @discord.ui.button(label=None, emoji="⏳", style=discord.ButtonStyle.secondary, custom_id="tempvc:waiting", row=0)
    async def btn_waiting(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.bot.db.is_bot_feature_enabled("waiting_room"):
            await _send_feature_disabled(self.bot, interaction)
            return
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_waiting_room(self.bot, vc.guild, vc, record, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_waiting')} Waiting Room Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Waiting Room Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @discord.ui.button(label=None, emoji="💬", style=discord.ButtonStyle.secondary, custom_id="tempvc:chat", row=0)
    async def btn_chat(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.bot.db.is_bot_feature_enabled("chat"):
            await _send_feature_disabled(self.bot, interaction)
            return
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_chat_toggle(self.bot, vc.guild, vc, record, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_chat')} VC Chat Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Chat Toggle Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    # ---------------- Row 2 ----------------

    @discord.ui.button(label=None, emoji="✅", style=discord.ButtonStyle.secondary, custom_id="tempvc:trust", row=1)
    async def btn_trust(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, _record, _actor = resolved
        view = TempVoiceUserActionView(
            bot=self.bot,
            action_title=f"{e('dw_tempvoice_trust')} Trusted Members",
            handler=lambda v, r, m, a: _action_trust(self.bot, v, r, m, actor=a),
            placeholder="Select 1–5 members to trust...",
        )
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_trust')} Trust Members", "Select user(s) to grant VC access.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="❎", style=discord.ButtonStyle.secondary, custom_id="tempvc:untrust", row=1)
    async def btn_untrust(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, _actor = resolved
        if not record.trusted_users:
            await _send_followup(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} No Trusted Users",
                    "No users are currently trusted in this VC.",
                    guild_id=vc.guild.id,
                ),
            )
            return
        options = await _build_filtered_user_options(self.bot, vc.guild, record.trusted_users)
        view = TempVoiceFilteredUserView(
            bot=self.bot,
            mode="untrust",
            options=options,
            placeholder="Select trusted user(s) to remove...",
        )
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_untrust')} Untrust Members", "Select trusted user(s) to remove.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="📩", style=discord.ButtonStyle.secondary, custom_id="tempvc:invite", row=1)
    async def btn_invite(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, _record, _actor = resolved
        view = TempVoiceUserActionView(
            bot=self.bot,
            action_title=f"{e('dw_tempvoice_invite')} Members Invited",
            handler=lambda v, r, m, a: _action_invite(self.bot, v, r, m, actor=a),
            placeholder="Select 1–5 members to invite...",
        )
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_invite')} Invite Members", "Select user(s) to grant access & DM invite.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="🥾", style=discord.ButtonStyle.secondary, custom_id="tempvc:kick", row=1)
    async def btn_kick(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, _actor = resolved
        targets = [m for m in vc.members if m.id != record.owner_id and not m.guild_permissions.administrator]
        if not targets:
            await _send_followup(
                interaction,
                embed=error_embed(f"{e('dw_error')} No Kickable Members", "No kickable members are currently inside this VC.", guild_id=vc.guild.id),
            )
            return
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_kick')} Kick Member", "Choose a member to disconnect.", guild_id=vc.guild.id),
            view=TempVoiceKickView(self.bot, targets),
        )

    @discord.ui.button(label=None, emoji="🌐", style=discord.ButtonStyle.secondary, custom_id="tempvc:region", row=1)
    async def btn_region(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.bot.db.is_bot_feature_enabled("region"):
            await _send_feature_disabled(self.bot, interaction)
            return
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, _record, _actor = resolved
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_region')} Voice Region", "Select the voice server region.", guild_id=vc.guild.id),
            view=TempVoiceRegionView(self.bot, vc.rtc_region),
        )

    # ---------------- Row 3 ----------------

    @discord.ui.button(label=None, emoji="⛔", style=discord.ButtonStyle.secondary, custom_id="tempvc:block", row=2)
    async def btn_block(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, _record, _actor = resolved
        view = TempVoiceUserActionView(
            bot=self.bot,
            action_title=f"{e('dw_tempvoice_block')} Blocked",
            handler=lambda v, r, m, a: _action_block(self.bot, v, r, m, actor=a),
            placeholder="Select member(s) or Dhwani to block...",
        )
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_block')} Block User / Dhwani", "Select user(s) or Dhwani to block from this VC.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="🔓", style=discord.ButtonStyle.secondary, custom_id="tempvc:unblock", row=2)
    async def btn_unblock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, _actor = resolved
        if not record.blocked_users:
            await _send_followup(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} No Blocked Users",
                    "No users are currently blocked in this VC.",
                    guild_id=vc.guild.id,
                ),
            )
            return
        options = await _build_filtered_user_options(self.bot, vc.guild, record.blocked_users)
        view = TempVoiceFilteredUserView(
            bot=self.bot,
            mode="unblock",
            options=options,
            placeholder="Select blocked target(s) to unblock...",
        )
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_unblock')} Unblock User / Dhwani", "Select blocked target(s) to clear block.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="👑", style=discord.ButtonStyle.secondary, custom_id="tempvc:claim", row=2)
    async def btn_claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(
            self.bot,
            interaction,
            allow_non_owner_claim=True,
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_claim(self.bot, vc, record, actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_claim')} Channel Claimed", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Cannot Claim", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @discord.ui.button(label=None, emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="tempvc:transfer", row=2)
    async def btn_transfer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, _actor = resolved
        candidates = [m for m in vc.members if not m.bot and m.id != record.owner_id]
        if not candidates:
            await _send_followup(
                interaction,
                embed=error_embed(f"{e('dw_error')} No Eligible Members", "Another human must be in this VC to transfer ownership.", guild_id=vc.guild.id),
            )
            return
        await _send_followup(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_transfer')} Transfer Ownership", "Choose a connected member.", guild_id=vc.guild.id),
            view=TempVoiceTransferView(self.bot, candidates),
        )

    @discord.ui.button(label=None, emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="tempvc:delete", row=2)
    async def btn_delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        await _send_followup(
            interaction,
            embed=neutral_embed(
                f"{e('dw_tempvoice_delete')} Deleted TempVoice",
                f"Deleted **{vc.name}**.",
                guild_id=vc.guild.id,
            ),
        )
        await _delete_tempvc_pair(
            self.bot,
            vc.guild,
            vc,
            record,
            reason=f"TempVoice deleted by {actor} ({actor.id})",
            log_reason="Deleted by Owner",
        )


# ----------------------------------------------------------------------
# TempVoice Cog: /tempvc User Slash Group, ?botadmin, Gatekeeper & Logs
# ----------------------------------------------------------------------


class TempVoiceCog(commands.Cog, name="TempVoice"):
    """Production Join-to-Create Temporary Voice Channel cog."""

    tempvc_group = app_commands.Group(
        name="tempvc",
        description="Manage your active Temporary Voice Channel.",
        guild_only=True,
    )
    user_group = app_commands.Group(
        name="user",
        description="Manage user permissions inside your Temporary Voice Channel.",
        parent=tempvc_group,
    )

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        self._channel_locks: dict[int, asyncio.Lock] = {}
        self._hub_cooldowns: dict[tuple[int, int], float] = {}
        self._reconciled_ready = False

    def _get_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._channel_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._channel_locks[channel_id] = lock
        return lock

    async def cog_load(self) -> None:
        await self.bot.db.ensure_tempvc_tables()
        self.bot.add_view(TempVoiceView(self.bot))

    async def reconcile_active_tempvcs(self) -> None:
        """Delete orphaned empty TempVoice channels and prune stale DB rows."""
        records = await self.bot.db.get_all_active_tempvcs()
        for record in records:
            guild = self.bot.get_guild(record.guild_id)
            if guild is None:
                continue
            main_vc = guild.get_channel(record.channel_id)
            if not isinstance(main_vc, discord.VoiceChannel) or not any(
                not m.bot for m in main_vc.members
            ):
                await _delete_tempvc_pair(
                    self.bot,
                    guild,
                    main_vc if isinstance(main_vc, discord.VoiceChannel) else None,
                    record,
                    reason="TempVoice startup empty/orphan cleanup",
                    log_reason="Startup Cleanup",
                )

    @commands.Cog.listener("on_ready")
    async def _reconcile_on_ready(self) -> None:
        if self._reconciled_ready:
            return
        self._reconciled_ready = True
        await self.reconcile_active_tempvcs()

    # ------------------------------------------------------------------
    # Slash-Only /tempvc Member Commands (12 Total)
    # ------------------------------------------------------------------

    @tempvc_group.command(name="name", description="Rename your current Temporary Voice Channel.")
    @app_commands.describe(name="New channel name (1–100 characters).")
    async def slash_name(self, interaction: discord.Interaction, name: str) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_rename(self.bot, vc.guild, vc, record, name, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_name')} Channel Renamed", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Rename Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @tempvc_group.command(name="limit", description="Set user limit for your TempVoice (0 = unlimited).")
    @app_commands.describe(limit="Max users (0 to 99).")
    async def slash_limit(
        self, interaction: discord.Interaction, limit: app_commands.Range[int, 0, 99]
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, _record, actor = resolved
        ok, msg = await _action_limit(self.bot, vc, limit, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_limit')} Limit Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Limit Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @tempvc_group.command(name="privacy", description="Lock, unlock, hide, or show your TempVoice.")
    @app_commands.describe(mode="Privacy mode: Lock, Unlock, Hide, or Show.")
    async def slash_privacy(
        self,
        interaction: discord.Interaction,
        mode: Literal["Lock", "Unlock", "Hide", "Show"],
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_privacy(self.bot, vc.guild, vc, record, mode, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_privacy')} Privacy Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Privacy Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @tempvc_group.command(name="claim", description="Claim ownership if the current owner left.")
    async def slash_claim(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, allow_non_owner_claim=True
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_claim(self.bot, vc, record, actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_claim')} Channel Claimed", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Cannot Claim", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @tempvc_group.command(name="transfer", description="Transfer ownership to another human in the same VC.")
    @app_commands.describe(user="Member in the same VC to receive ownership.")
    async def slash_transfer(self, interaction: discord.Interaction, user: discord.Member) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_transfer(self.bot, vc, record, user, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_transfer')} Ownership Transferred", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Transfer Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @tempvc_group.command(name="delete", description="Delete your active Temporary Voice Channel.")
    async def slash_delete(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        await _send_followup(
            interaction,
            embed=neutral_embed(
                f"{e('dw_tempvoice_delete')} Deleted TempVoice",
                f"Deleted **{vc.name}**.",
                guild_id=vc.guild.id,
            ),
        )
        await _delete_tempvc_pair(
            self.bot,
            vc.guild,
            vc,
            record,
            reason=f"TempVoice deleted by {actor} ({actor.id})",
            log_reason="Deleted by Owner",
        )

    @user_group.command(name="block", description="Block a member or Dhwani from your TempVoice.")
    @app_commands.describe(user="Member (or Dhwani) to block.")
    async def slash_user_block(self, interaction: discord.Interaction, user: discord.Member) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_block(self.bot, vc, record, [user], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_block')} Blocked", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Block Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    async def _vc_list_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
        *,
        mode: Literal["untrust", "unblock"],
    ) -> list[app_commands.Choice[str]]:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return []
        vc, record, err_pair = await _lookup_active_vc_dual(
            self.bot,
            guild,
            interaction.user,
            interaction.channel_id,
        )
        if vc is None or record is None or err_pair is not None:
            return []

        ids = record.trusted_users if mode == "untrust" else record.blocked_users
        q = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        allow_fetch = len(ids) <= 10
        for uid in ids:
            label, desc = await _resolve_user_label(
                self.bot, guild, uid, allow_fetch=allow_fetch
            )
            if not q or q in label.lower() or q in desc.lower() or q in str(uid):
                choices.append(app_commands.Choice(name=label[:100], value=str(uid)))
            if len(choices) >= 25:
                break
        return choices

    @user_group.command(name="unblock", description="Unblock a previously blocked member or Dhwani.")
    @app_commands.describe(user="Select a blocked user from this VC (or enter ID / @mention).")
    async def slash_user_unblock(self, interaction: discord.Interaction, user: str) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        if not record.blocked_users:
            await _send_followup(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} No Blocked Users",
                    "No users are currently blocked in this VC.",
                    guild_id=vc.guild.id,
                ),
            )
            return
        target_id = await _resolve_target_id_from_vc_list(
            self.bot, vc.guild, record.blocked_users, user
        )
        if target_id is None:
            await _send_followup(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} Not Blocked",
                    "That user is not currently blocked in this VC.",
                    guild_id=vc.guild.id,
                ),
            )
            return
        ok, msg = await _action_unblock_ids(self.bot, vc, record, [target_id], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_unblock')} Unblocked", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Unblock Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @slash_user_unblock.autocomplete("user")
    async def _autocomplete_unblock(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._vc_list_autocomplete(interaction, current, mode="unblock")

    @user_group.command(name="trust", description="Trust a member so they can enter even when locked/hidden.")
    @app_commands.describe(user="Member to trust.")
    async def slash_user_trust(self, interaction: discord.Interaction, user: discord.Member) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_trust(self.bot, vc, record, [user], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_trust')} Trusted", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Trust Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @user_group.command(name="untrust", description="Remove trust permissions from a trusted user.")
    @app_commands.describe(user="Select a trusted user from this VC (or enter ID / @mention).")
    async def slash_user_untrust(self, interaction: discord.Interaction, user: str) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        if not record.trusted_users:
            await _send_followup(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} No Trusted Users",
                    "No users are currently trusted in this VC.",
                    guild_id=vc.guild.id,
                ),
            )
            return
        target_id = await _resolve_target_id_from_vc_list(
            self.bot, vc.guild, record.trusted_users, user
        )
        if target_id is None:
            await _send_followup(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} Not Trusted",
                    "That user is not currently trusted in this VC.",
                    guild_id=vc.guild.id,
                ),
            )
            return
        ok, msg = await _action_untrust_ids(self.bot, vc, record, [target_id], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_untrust')} Untrusted", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Untrust Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @slash_user_untrust.autocomplete("user")
    async def _autocomplete_untrust(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._vc_list_autocomplete(interaction, current, mode="untrust")

    @user_group.command(name="invite", description="Grant access and DM a VC invite link to a member.")
    @app_commands.describe(user="Member to invite.")
    async def slash_user_invite(self, interaction: discord.Interaction, user: discord.Member) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_invite(self.bot, vc, record, [user], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_invite')} Invited", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Invite Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    @user_group.command(name="kick", description="Disconnect a member from your Temporary Voice Channel.")
    @app_commands.describe(user="Member currently in your VC to kick.")
    async def slash_user_kick(self, interaction: discord.Interaction, user: discord.Member) -> None:
        await interaction.response.defer(ephemeral=True)
        resolved = await _resolve_active_for_interaction(self.bot, interaction)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_kick(self.bot, vc, record, user, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_kick')} Kicked", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Kick Failed", msg, guild_id=vc.guild.id)
        )
        await _send_followup(interaction, embed=embed)

    # ------------------------------------------------------------------
    # Hub Creation, Gatekeeper Enforcement & Auto-Cleanup Listeners
    # ------------------------------------------------------------------

    async def _handle_creator_join(
        self, member: discord.Member, creator_vc: discord.VoiceChannel, creator_cfg: TempVcCreator
    ) -> None:
        guild = member.guild
        perms = guild.me.guild_permissions
        if not perms.manage_channels or not perms.move_members:
            logger.warning("Skipping TempVoice spawn in guild %s: missing Manage Channels / Move Members.", guild.id)
            return

        # Anti-spam: if owner already owns a live TempVoice, move them back instead of duplicating.
        existing = await self.bot.db.get_owner_active_tempvc(guild.id, member.id)
        if existing is not None:
            live_existing = guild.get_channel(existing.channel_id)
            if isinstance(live_existing, discord.VoiceChannel):
                try:
                    await member.move_to(
                        live_existing,
                        reason="Redirected to existing owned TempVoice channel",
                    )
                except discord.HTTPException:
                    pass
                return
            await self.bot.db.delete_active_tempvc(existing.channel_id)

        # 6-second per-user hub cooldown.
        cd_key = (guild.id, member.id)
        now = time.monotonic()
        last_spawn = self._hub_cooldowns.get(cd_key, 0.0)
        if (now - last_spawn) < HUB_JOIN_COOLDOWN_SECONDS:
            return
        self._hub_cooldowns[cd_key] = now

        # Resolve primary category -> 50-channel cap -> fallback category.
        primary_cat = _resolve_category(guild, creator_cfg.category_id, fallback=creator_vc.category)
        used_fallback = False
        chosen_category: discord.CategoryChannel | None = None
        if primary_cat is not None and len(primary_cat.channels) < MAX_CATEGORY_CHANNELS:
            chosen_category = primary_cat
        elif primary_cat is None:
            chosen_category = None
        else:
            fallback_cat = _resolve_category(guild, creator_cfg.fallback_category_id)
            if fallback_cat is not None and len(fallback_cat.channels) < MAX_CATEGORY_CHANNELS:
                chosen_category = fallback_cat
                used_fallback = True
            else:
                logger.warning(
                    "TempVoice spawn aborted in guild %s: category %s at 50-channel cap and no available fallback.",
                    guild.id,
                    primary_cat.id,
                )
                return

        overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = (
            dict(chosen_category.overwrites) if chosen_category is not None else {}
        )
        overwrites[guild.me] = discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=True,
            move_members=True,
            manage_channels=True,
            send_messages=True,
            embed_links=True,
            attach_files=True,
            read_message_history=True,
        )
        overwrites[member] = discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=True,
            manage_channels=False,
        )

        active_list = await self.bot.db.get_guild_active_tempvcs(guild.id)
        user_limit = max(0, min(99, int(creator_cfg.default_limit or 0)))
        vc_name = format_tempvc_name(
            creator_cfg.default_name,
            member,
            index=len(active_list) + 1,
            limit=user_limit,
        )
        bitrate_bps = min(
            max(8000, int(creator_cfg.bitrate_kbps or 64) * 1000),
            int(guild.bitrate_limit),
        )

        try:
            temp_vc = await guild.create_voice_channel(
                name=vc_name,
                category=chosen_category,
                user_limit=user_limit,
                bitrate=bitrate_bps,
                overwrites=overwrites,
                reason=f"TempVoice created for {member} ({member.id})",
            )
        except discord.HTTPException:
            logger.exception("Failed to create TempVoice channel in guild %s.", guild.id)
            return

        await self.bot.db.upsert_active_tempvc(
            channel_id=temp_vc.id,
            guild_id=guild.id,
            owner_id=member.id,
            creator_channel_id=creator_vc.id,
            waiting_channel_id=None,
            chat_enabled=True,
            privacy_mode="unlock",
            is_locked=False,
            is_hidden=False,
            trusted_users=(),
            blocked_users=(),
        )

        try:
            await member.move_to(
                temp_vc, reason=f"Moved into new TempVoice channel ({temp_vc.id})"
            )
        except discord.HTTPException:
            await self.bot.db.delete_active_tempvc(temp_vc.id)
            try:
                await temp_vc.delete(reason="Creator left before move completed")
            except discord.HTTPException:
                pass
            return

        sent_iface = await post_interface_in_voice_channel(
            self.bot,
            guild,
            temp_vc,
            owner_name=member.display_name,
        )
        if sent_iface is not None:
            await self.bot.db.update_active_tempvc(
                temp_vc.id, interface_msg_id=sent_iface.id
            )

        ts = int(time.time())
        await log_tempvc_event(
            self.bot,
            guild,
            f"{e('dw_tempvoice_claim')} **Created** {temp_vc.mention} by {member.mention} *(via {creator_vc.mention})* • <t:{ts}:t>",
        )

    async def _enforce_tempvc_join(
        self, member: discord.Member, joined_vc: discord.VoiceChannel, record: ActiveTempVc
    ) -> None:
        """Real-time gatekeeper enforcing lock/hide/block/user_limit bypass protection."""
        guild = member.guild
        # Always allow server administrators.
        if not member.bot and member.guild_permissions.administrator:
            return

        # Dhwani check: allow unless guild.me.id is explicitly blocked.
        if member.id == guild.me.id:
            if guild.me.id in record.blocked_users:
                vc_client = guild.voice_client
                if isinstance(vc_client, discord.VoiceClient) and vc_client.channel and vc_client.channel.id == joined_vc.id:
                    try:
                        await vc_client.disconnect(force=True)
                    except discord.HTTPException:
                        pass
                try:
                    await member.move_to(None, reason="Dhwani is blocked from this TempVoice")
                except discord.HTTPException:
                    pass
                ts = int(time.time())
                await log_tempvc_event(
                    self.bot,
                    guild,
                    f"{e('dw_tempvoice_block')} **Denied Entry** {guild.me.mention} in {joined_vc.mention} by {guild.me.mention} • <t:{ts}:t>",
                )
            return

        # Allow owner and non-blocked trusted users.
        is_owner = member.id == record.owner_id
        is_trusted = member.id in record.trusted_users and member.id not in record.blocked_users
        if not (is_owner or is_trusted):
            if record.is_locked or record.is_hidden or member.id in record.blocked_users:
                try:
                    await member.move_to(None, reason="Unauthorized TempVoice join blocked")
                except discord.HTTPException:
                    pass
                ts = int(time.time())
                await log_tempvc_event(
                    self.bot,
                    guild,
                    f"{e('dw_tempvoice_block')} **Denied Entry** {member.mention} in {joined_vc.mention} by {guild.me.mention} • <t:{ts}:t>",
                )
                return

        # Enforce user_limit against Move Members or overwrite bypasses (non-admins).
        if joined_vc.user_limit > 0 and not is_owner:
            human_count = sum(1 for m in joined_vc.members if not m.bot)
            if human_count > joined_vc.user_limit:
                try:
                    await member.move_to(None, reason="TempVoice full VC overflow blocked")
                except discord.HTTPException:
                    pass
                ts = int(time.time())
                await log_tempvc_event(
                    self.bot,
                    guild,
                    f"{e('dw_tempvoice_block')} **Denied Entry** {member.mention} in {joined_vc.mention} by {guild.me.mention} • <t:{ts}:t>",
                )
                return

    async def _handle_waiting_room_join(
        self, member: discord.Member, waiting_vc: discord.VoiceChannel, record: ActiveTempVc
    ) -> None:
        guild = member.guild
        main_vc = guild.get_channel(record.channel_id)
        if not isinstance(main_vc, discord.VoiceChannel):
            return

        if member.id in record.blocked_users:
            try:
                await member.move_to(None, reason="Blocked from main TempVoice channel")
            except discord.HTTPException:
                pass
            return

        if member.id == record.owner_id or member.id in record.trusted_users:
            try:
                await member.move_to(main_vc, reason="Admitted from waiting room")
            except discord.HTTPException:
                pass
            return

        view = WaitingRoomApprovalView(
            bot=self.bot,
            guild_id=guild.id,
            main_vc_id=main_vc.id,
            waiting_vc_id=waiting_vc.id,
            requester_id=member.id,
        )
        owner_ping = discord.AllowedMentions(
            users=[discord.Object(id=record.owner_id)],
            roles=False,
            everyone=False,
        )
        try:
            msg = await main_vc.send(
                content=f"<@{record.owner_id}>",
                embed=neutral_embed(
                    f"{e('dw_tempvoice_waiting')} Waiting Room Request",
                    f"{member.mention} is waiting in {waiting_vc.mention}.",
                    guild_id=guild.id,
                ),
                view=view,
                allowed_mentions=owner_ping,
            )
            view.message = msg
        except discord.HTTPException:
            pass

    async def _maybe_cleanup_empty(
        self, guild: discord.Guild, left_vc: discord.VoiceChannel
    ) -> None:
        record = await self.bot.db.get_active_tempvc_by_channel_or_waiting(left_vc.id)
        if record is None:
            return

        lock = self._get_lock(record.channel_id)
        async with lock:
            latest = await self.bot.db.get_active_tempvc(record.channel_id)
            if latest is None:
                return
            main_vc = guild.get_channel(latest.channel_id)
            if not isinstance(main_vc, discord.VoiceChannel):
                await _delete_tempvc_pair(
                    self.bot,
                    guild,
                    None,
                    latest,
                    reason="Main TempVoice missing",
                    log_reason="Empty",
                )
                self._channel_locks.pop(latest.channel_id, None)
                return

            has_humans = any(not m.bot for m in main_vc.members)
            if has_humans:
                return

            await _delete_tempvc_pair(
                self.bot,
                guild,
                main_vc,
                latest,
                reason="TempVoice empty — automatic cleanup",
                log_reason="Empty",
            )
            self._channel_locks.pop(latest.channel_id, None)

    @commands.Cog.listener("on_voice_state_update")
    async def handle_tempvoice_state(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        left_vc = before.channel
        joined_vc = after.channel
        if left_vc == joined_vc:
            return

        guild = member.guild

        # Handle leaves first (automatic empty cleanup — do not spam member leave logs).
        if isinstance(left_vc, discord.VoiceChannel):
            await self._maybe_cleanup_empty(guild, left_vc)

        # Handle joins (creator hubs, active TempVoice gatekeeper, waiting rooms).
        if isinstance(joined_vc, discord.VoiceChannel):
            if not member.bot:
                creator_cfg = await self.bot.db.get_tempvc_creator(joined_vc.id)
                if creator_cfg is not None:
                    await self._handle_creator_join(member, joined_vc, creator_cfg)
                    return

            active_rec = await self.bot.db.get_active_tempvc(joined_vc.id)
            if active_rec is not None:
                await self._enforce_tempvc_join(member, joined_vc, active_rec)
                return

            if not member.bot:
                waiting_rec = await self.bot.db.get_active_tempvc_by_waiting(joined_vc.id)
                if waiting_rec is not None:
                    await self._handle_waiting_room_join(member, joined_vc, waiting_rec)

    @commands.Cog.listener("on_guild_channel_delete")
    async def handle_channel_deleted(self, channel: discord.abc.GuildChannel) -> None:
        if not isinstance(channel, discord.VoiceChannel):
            return
        guild = channel.guild
        await self.bot.db.delete_tempvc_creator(channel.id)

        rec = await self.bot.db.get_active_tempvc(channel.id)
        if rec is not None:
            if rec.waiting_channel_id is not None:
                wvc = guild.get_channel(rec.waiting_channel_id)
                if isinstance(wvc, discord.VoiceChannel):
                    try:
                        await wvc.delete(reason="Parent TempVoice channel deleted manually")
                    except discord.HTTPException:
                        pass
            await self.bot.db.delete_active_tempvc(rec.channel_id)
            self._channel_locks.pop(rec.channel_id, None)
            ts = int(time.time())
            await log_tempvc_event(
                self.bot,
                guild,
                f"{e('dw_tempvoice_delete')} **Deleted** `#{channel.name}` *(Manual)* • <t:{ts}:t>",
            )
            return

        waiting_rec = await self.bot.db.get_active_tempvc_by_waiting(channel.id)
        if waiting_rec is not None:
            await self.bot.db.update_active_tempvc(
                waiting_rec.channel_id, waiting_channel_id=None
            )


async def setup(bot: DhwaniBot) -> None:
    """Register TempVoiceCog with the bot."""
    await bot.add_cog(TempVoiceCog(bot))

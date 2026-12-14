"""Modular Temporary Voice Channel (TempVoice) system replacing Tempy."""

from __future__ import annotations

import asyncio
import io
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, Literal, Sequence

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
    send_neutral,
    send_success,
    success_embed,
)
from utils.emojis import (
    e,
    get_synced_emoji_objects,
    partial_emoji,
    register_emoji_sync_hook,
)
from utils.permissions import is_management_member

if TYPE_CHECKING:
    from database import ActiveTempVc, TempVcConfig
    from main import DhwaniBot

logger = logging.getLogger("dhwani.tempvoice")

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
    ("lock", "Lock", "Prevent new members from connecting (@everyone connect=False)", "dw_tempvoice_lock"),
    ("unlock", "Unlock", "Allow members to connect (@everyone connect=Default)", "dw_tempvoice_unlock"),
    ("visible", "Visible", "Show channel to everyone (@everyone view=Default)", "dw_tempvoice_visible"),
    ("invisible", "Invisible", "Hide channel from everyone (@everyone view=False)", "dw_tempvoice_invisible"),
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
    tile_w = (_LEGEND_CANVAS_W - (2 * pad_x) - ((cols - 1) * gap_x)) // cols  # 176px
    tile_h = (_LEGEND_CANVAS_H - (2 * pad_y) - ((rows - 1) * gap_y)) // rows  # 72px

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
            badge_border = (237, 66, 69, 255) if custom_id == "tempvc:delete" else (88, 101, 242, 255)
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
    if not emoji_objs:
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


def _no_mentions() -> discord.AllowedMentions:
    return discord.AllowedMentions.none()


def _resolve_category(
    guild: discord.Guild,
    category_id: int | None,
    fallback: discord.CategoryChannel | None = None,
) -> discord.CategoryChannel | None:
    raw_cat = guild.get_channel(category_id) if category_id else None
    return raw_cat if isinstance(raw_cat, discord.CategoryChannel) else fallback


def _format_tempvc_name(template: str, member: discord.Member, count: int) -> str:
    rendered = (
        template.replace("{user}", member.display_name)
        .replace("{count}", str(count))
        .strip()
    )
    if not rendered:
        rendered = f"{member.display_name}'s VC"
    return rendered[:100]


def _build_interface_description() -> str:
    return (
        "Manage your Temporary Voice Channel using the button grid below "
        "or `/voice` slash commands.\n"
        "Configure privacy, permissions, waiting room, text chat, and ownership effortlessly.\n\n"
        "Press the buttons below to use the interface"
    )


async def _post_tempvc_interface(
    target: discord.abc.Messageable,
    bot: DhwaniBot,
    *,
    guild: discord.Guild,
    footer: str | None = None,
) -> discord.Message:
    embed = info_embed(
        "TempVoice Interface",
        _build_interface_description(),
        footer=footer,
        guild_id=guild.id,
    )
    embed.set_image(url="attachment://tempvoice_ui.png")
    buf = await _build_tempvoice_legend_image(bot)
    return await target.send(
        embed=embed,
        file=discord.File(buf, filename="tempvoice_ui.png"),
        view=TempVoiceView(bot),
        allowed_mentions=_no_mentions(),
    )


async def _ephemeral_reply(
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


# ----------------------------------------------------------------------
# Core TempVoice Validation & Shared Action Logic
# ----------------------------------------------------------------------


async def _resolve_active_for_interaction(
    bot: DhwaniBot,
    interaction: discord.Interaction,
    *,
    channel_id: int | None,
    allow_non_owner_claim: bool = False,
) -> tuple[discord.VoiceChannel, ActiveTempVc, discord.Member] | None:
    guild = interaction.guild
    if guild is None or not isinstance(interaction.user, discord.Member):
        await _ephemeral_reply(
            interaction,
            embed=error_embed(f"{e('dw_error')} Server Only", "TempVoice controls only work inside a server."),
        )
        return None

    member = interaction.user
    if channel_id is None:
        await _ephemeral_reply(
            interaction,
            embed=error_embed(
                f"{e('dw_error')} Not in TempVoice",
                "Join your Temporary Voice Channel before running this command.",
                guild_id=guild.id,
            ),
        )
        return None

    record = await bot.db.get_active_tempvc(channel_id)
    if record is None or record.guild_id != guild.id:
        await _ephemeral_reply(
            interaction,
            embed=error_embed(
                f"{e('dw_error')} Not a TempVoice Channel",
                "This channel is not an active Temporary Voice Channel.",
                guild_id=guild.id,
            ),
        )
        return None

    vc = guild.get_channel(record.channel_id)
    if not isinstance(vc, discord.VoiceChannel):
        await bot.db.delete_active_tempvc(record.channel_id)
        await _ephemeral_reply(
            interaction,
            embed=error_embed(
                f"{e('dw_error')} Channel Missing",
                "That Temporary Voice Channel no longer exists.",
                guild_id=guild.id,
            ),
        )
        return None

    if member.voice is None or member.voice.channel is None or member.voice.channel.id != vc.id:
        await _ephemeral_reply(
            interaction,
            embed=error_embed(
                f"{e('dw_error')} Join This VC First",
                f"You must be connected to {vc.mention} to use its TempVoice controls.",
                guild_id=guild.id,
            ),
        )
        return None

    if not allow_non_owner_claim and member.id != record.owner_id:
        await _ephemeral_reply(
            interaction,
            embed=error_embed(
                f"{e('dw_error')} Owner Only",
                f"Only <@{record.owner_id}> can manage {vc.mention}. Use **Claim** if the owner left.",
                guild_id=guild.id,
            ),
        )
        return None

    return vc, record, member


async def _action_rename(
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
                    reason=f"TempVoice waiting room synced by {actor} ({actor.id})",
                )
            except discord.HTTPException:
                pass
    return True, f"Renamed channel to **{clean}**."


async def _action_limit(
    vc: discord.VoiceChannel,
    limit: int,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    if limit < 0 or limit > 99:
        return False, "User limit must be between `0` (unlimited) and `99`."
    try:
        await vc.edit(
            user_limit=limit,
            reason=f"TempVoice limit changed by {actor} ({actor.id})",
        )
    except discord.HTTPException as exc:
        return False, f"Could not update user limit: {exc}"
    label = "Unlimited (`0`)" if limit == 0 else f"`{limit}` user(s)"
    return True, f"Set user limit of {vc.mention} to {label}."


async def _action_privacy(
    bot: DhwaniBot,
    guild: discord.Guild,
    vc: discord.VoiceChannel,
    mode: Literal["lock", "unlock", "visible", "invisible"],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    everyone = guild.default_role
    ow = vc.overwrites_for(everyone)
    if mode == "lock":
        ow.connect = False
        summary = f"Locked {vc.mention} (`@everyone` cannot connect)."
    elif mode == "unlock":
        ow.connect = None
        summary = f"Unlocked {vc.mention} (`@everyone` can connect)."
    elif mode == "visible":
        ow.view_channel = None
        summary = f"Made {vc.mention} **Visible** to `@everyone`."
    else:
        ow.view_channel = False
        summary = f"Made {vc.mention} **Invisible** to `@everyone`."

    try:
        await vc.set_permissions(
            everyone,
            overwrite=None if ow.is_empty() else ow,
            reason=f"TempVoice privacy '{mode}' by {actor} ({actor.id})",
        )
    except discord.HTTPException as exc:
        return False, f"Could not update privacy: {exc}"

    await bot.db.update_active_tempvc(vc.id, privacy_mode=mode)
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
        return True, f"Disabled and removed the waiting room for {vc.mention}."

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
    return (
        True,
        f"Enabled waiting room {waiting_vc.mention}. Untrusted joiners will ask you for approval.",
    )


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
    state_label = "enabled (`send_messages=True`)" if enable_next else "disabled (`send_messages=False`)"
    return True, f"Text chat in {vc.mention} is now **{state_label}** for `@everyone`."


async def _action_trust(
    vc: discord.VoiceChannel,
    owner_id: int,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    applied: list[str] = []
    skipped: list[str] = []
    for target in members:
        if target.id == owner_id or target.bot:
            skipped.append(target.mention)
            continue
        try:
            await vc.set_permissions(
                target,
                view_channel=True,
                connect=True,
                speak=True,
                reason=f"TempVoice trusted by {actor} ({actor.id})",
            )
            applied.append(target.mention)
        except discord.HTTPException:
            skipped.append(target.mention)

    if not applied:
        return False, "No eligible members could be trusted."
    msg = f"Trusted {', '.join(applied)} in {vc.mention} (`view`, `connect`, `speak`)."
    if skipped:
        msg += f"\nSkipped: {', '.join(skipped)}"
    return True, msg


async def _action_untrust(
    vc: discord.VoiceChannel,
    owner_id: int,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    applied: list[str] = []
    skipped: list[str] = []
    for target in members:
        if target.id == owner_id:
            skipped.append(target.mention)
            continue
        try:
            await vc.set_permissions(
                target,
                overwrite=None,
                reason=f"TempVoice untrusted by {actor} ({actor.id})",
            )
            applied.append(target.mention)
        except discord.HTTPException:
            skipped.append(target.mention)

    if not applied:
        return False, "Could not untrust the selected member(s)."
    msg = f"Removed custom access overwrites for {', '.join(applied)} in {vc.mention}."
    if skipped:
        msg += f"\nSkipped owner: {', '.join(skipped)}"
    return True, msg


async def _action_invite(
    vc: discord.VoiceChannel,
    owner_id: int,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    invite_url: str | None = None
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

    dm_sent: list[str] = []
    dm_closed: list[str] = []
    for target in members:
        if target.bot or target.id == owner_id:
            continue
        ow = vc.overwrites_for(target)
        ow.view_channel = True
        ow.connect = True
        try:
            await vc.set_permissions(
                target,
                overwrite=ow,
                reason=f"TempVoice invite access by {actor} ({actor.id})",
            )
        except discord.HTTPException:
            continue

        try:
            await target.send(
                embed=info_embed(
                    f"Voice Channel Invite — {vc.guild.name}",
                    (
                        f"**{actor.display_name}** invited you to join **{vc.name}**.\n"
                        f"Click here to join: {invite_url}"
                    ),
                    guild_id=vc.guild.id,
                ),
                allowed_mentions=_no_mentions(),
            )
            dm_sent.append(target.mention)
        except discord.HTTPException:
            dm_closed.append(target.mention)

    if not dm_sent and not dm_closed:
        return False, "Select at least one non-bot member other than yourself."
    parts: list[str] = []
    if dm_sent:
        parts.append(f"Granted access and sent DM invite to {', '.join(dm_sent)}.")
    if dm_closed:
        parts.append(
            f"Granted {vc.mention} access to {', '.join(dm_closed)} (DMs closed — could not send DM)."
        )
    return True, "\n".join(parts)


async def _action_kick(
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    target: discord.Member,
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    if target.id == record.owner_id:
        return False, "You cannot kick the TempVoice owner."
    if target.voice is None or target.voice.channel is None or target.voice.channel.id != vc.id:
        return False, f"{target.mention} is no longer connected to {vc.mention}."
    try:
        await target.move_to(None, reason=f"Kicked from TempVoice by {actor} ({actor.id})")
    except discord.HTTPException as exc:
        return False, f"Could not disconnect {target.mention}: {exc}"
    return True, f"Disconnected {target.mention} from {vc.mention}."


async def _action_region(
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
        return False, f"Could not update voice region to **{region_label}**: {exc}"
    return True, f"Set voice region of {vc.mention} to **{region_label}**."


async def _action_block(
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    blocked: list[str] = []
    skipped: list[str] = []
    tracked_ids = {vc.id}
    if record.waiting_channel_id is not None:
        tracked_ids.add(record.waiting_channel_id)

    for target in members:
        if target.id == record.owner_id or target.bot:
            skipped.append(target.mention)
            continue
        try:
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
            blocked.append(target.mention)
        except discord.HTTPException:
            skipped.append(target.mention)

    if not blocked:
        return False, "No eligible members could be blocked."
    msg = f"Blocked {', '.join(blocked)} from viewing or connecting to {vc.mention}."
    if skipped:
        msg += f"\nSkipped: {', '.join(skipped)}"
    return True, msg


async def _action_unblock(
    vc: discord.VoiceChannel,
    owner_id: int,
    members: Sequence[discord.Member],
    *,
    actor: discord.Member,
) -> tuple[bool, str]:
    unblocked: list[str] = []
    skipped: list[str] = []
    for target in members:
        if target.id == owner_id:
            skipped.append(target.mention)
            continue
        try:
            await vc.set_permissions(
                target,
                overwrite=None,
                reason=f"TempVoice unblocked by {actor} ({actor.id})",
            )
            unblocked.append(target.mention)
        except discord.HTTPException:
            skipped.append(target.mention)

    if not unblocked:
        return False, "Could not unblock the selected member(s)."
    msg = f"Cleared block overwrites for {', '.join(unblocked)} in {vc.mention}."
    if skipped:
        msg += f"\nSkipped owner: {', '.join(skipped)}"
    return True, msg


async def _action_claim(
    bot: DhwaniBot,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    claimer: discord.Member,
) -> tuple[bool, str]:
    if claimer.id == record.owner_id:
        return False, "You are already the owner of this Temporary Voice Channel."
    if any(m.id == record.owner_id for m in vc.members):
        return False, f"The current owner (<@{record.owner_id}>) is still active in {vc.mention}."

    await bot.db.update_active_tempvc(vc.id, owner_id=claimer.id)
    try:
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

    try:
        await send_success(
            vc,
            f"{e('dw_tempvoice_claim')} Ownership Claimed",
            f"{claimer.mention} claimed ownership of {vc.mention}!",
        )
    except discord.HTTPException:
        pass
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
        return False, "You cannot transfer TempVoice ownership to a bot."
    if new_owner.id == record.owner_id:
        return False, f"{new_owner.mention} already owns {vc.mention}."
    if new_owner.voice is None or new_owner.voice.channel is None or new_owner.voice.channel.id != vc.id:
        return False, f"{new_owner.mention} must be connected inside {vc.mention} to receive ownership."

    await bot.db.update_active_tempvc(vc.id, owner_id=new_owner.id)
    try:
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

    try:
        await send_info(
            vc,
            f"{e('dw_tempvoice_transfer')} Ownership Transferred",
            f"{actor.mention} transferred ownership of {vc.mention} to {new_owner.mention}.",
        )
    except discord.HTTPException:
        pass
    return True, f"Transferred ownership of {vc.mention} to {new_owner.mention}."


async def _delete_tempvc_pair(
    bot: DhwaniBot,
    guild: discord.Guild,
    vc: discord.VoiceChannel,
    record: ActiveTempVc,
    *,
    reason: str,
) -> None:
    if record.waiting_channel_id is not None:
        waiting_vc = guild.get_channel(record.waiting_channel_id)
        if isinstance(waiting_vc, discord.VoiceChannel):
            try:
                await waiting_vc.delete(reason=reason)
            except discord.HTTPException:
                pass
    await bot.db.delete_active_tempvc(record.channel_id)
    try:
        await vc.delete(reason=reason)
    except discord.HTTPException:
        pass


# ----------------------------------------------------------------------
# Ephemeral Modals, Selects & Waiting Room Approval Views
# ----------------------------------------------------------------------


class TempVoiceNameModal(discord.ui.Modal, title="Rename Voice Channel"):
    name_input: discord.ui.TextInput = discord.ui.TextInput(
        label="New Channel Name",
        placeholder="Enter a name (max 100 characters)...",
        min_length=1,
        max_length=100,
    )

    def __init__(self, bot: DhwaniBot, channel_id: int, current_name: str) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.channel_id = channel_id
        self.name_input.default = current_name[:100]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=self.channel_id
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        assert interaction.guild is not None
        ok, msg = await _action_rename(
            interaction.guild, vc, record, self.name_input.value, actor=actor
        )
        embed = (
            success_embed(f"{e('dw_tempvoice_name')} Channel Renamed", msg, guild_id=interaction.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Rename Failed", msg, guild_id=interaction.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)


class TempVoiceLimitModal(discord.ui.Modal, title="Set User Limit"):
    limit_input: discord.ui.TextInput = discord.ui.TextInput(
        label="User Limit (0 = Unlimited, max 99)",
        placeholder="0 - 99",
        min_length=1,
        max_length=2,
    )

    def __init__(self, bot: DhwaniBot, channel_id: int, current_limit: int) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.channel_id = channel_id
        self.limit_input.default = str(current_limit)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=self.channel_id
        )
        if resolved is None:
            return
        vc, _record, actor = resolved
        raw = self.limit_input.value.strip()
        try:
            limit_val = int(raw)
        except ValueError:
            await _ephemeral_reply(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} Invalid Limit",
                    "Please enter a whole number between `0` and `99`.",
                    guild_id=vc.guild.id,
                ),
            )
            return

        ok, msg = await _action_limit(vc, limit_val, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_limit')} User Limit Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Limit Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)


class TempVoicePrivacySelect(discord.ui.Select):
    def __init__(self, bot: DhwaniBot, channel_id: int, current_mode: str) -> None:
        options = [
            discord.SelectOption(
                label=label,
                value=value,
                emoji=partial_emoji(emoji_key),
                description=desc[:100],
                default=(value == current_mode),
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
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=self.channel_id
        )
        if resolved is None:
            return
        vc, _record, actor = resolved
        mode = self.values[0]
        ok, msg = await _action_privacy(
            self.bot, vc.guild, vc, mode, actor=actor  # type: ignore[arg-type]
        )
        embed = (
            success_embed(f"{e('dw_tempvoice_privacy')} Privacy Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Privacy Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.response.edit_message(
            embed=embed, view=None, allowed_mentions=_no_mentions()
        )


class TempVoicePrivacyView(discord.ui.View):
    def __init__(self, bot: DhwaniBot, channel_id: int, current_mode: str) -> None:
        super().__init__(timeout=60)
        self.add_item(TempVoicePrivacySelect(bot, channel_id, current_mode))


class TempVoiceUserSelect(discord.ui.UserSelect):
    def __init__(
        self,
        *,
        bot: DhwaniBot,
        channel_id: int,
        action_title: str,
        handler: Callable[[discord.VoiceChannel, ActiveTempVc, Sequence[discord.Member], discord.Member], Awaitable[tuple[bool, str]]],
        placeholder: str,
    ) -> None:
        super().__init__(placeholder=placeholder, min_values=1, max_values=5)
        self.bot = bot
        self.channel_id = channel_id
        self.action_title = action_title
        self.handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=self.channel_id
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        members = [u for u in self.values if isinstance(u, discord.Member)]
        if not members:
            await interaction.response.edit_message(
                embed=error_embed(
                    f"{e('dw_error')} Invalid Selection",
                    "Selected user(s) could not be resolved in this server.",
                    guild_id=vc.guild.id,
                ),
                view=None,
                allowed_mentions=_no_mentions(),
            )
            return

        ok, msg = await self.handler(vc, record, members, actor)
        embed = (
            success_embed(self.action_title, msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} {self.action_title}", msg, guild_id=vc.guild.id)
        )
        await interaction.response.edit_message(
            embed=embed, view=None, allowed_mentions=_no_mentions()
        )


class TempVoiceUserActionView(discord.ui.View):
    def __init__(
        self,
        *,
        bot: DhwaniBot,
        channel_id: int,
        action_title: str,
        handler: Callable[[discord.VoiceChannel, ActiveTempVc, Sequence[discord.Member], discord.Member], Awaitable[tuple[bool, str]]],
        placeholder: str,
    ) -> None:
        super().__init__(timeout=60)
        self.add_item(
            TempVoiceUserSelect(
                bot=bot,
                channel_id=channel_id,
                action_title=action_title,
                handler=handler,
                placeholder=placeholder,
            )
        )


class TempVoiceKickSelect(discord.ui.Select):
    def __init__(
        self, bot: DhwaniBot, channel_id: int, targets: Sequence[discord.Member]
    ) -> None:
        options = [
            discord.SelectOption(
                label=m.display_name[:100],
                value=str(m.id),
                description=f"@{m.name}"[:100],
            )
            for m in list(targets)[:25]
        ]
        super().__init__(
            placeholder="Select a member to kick from VC...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.bot = bot
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=self.channel_id
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        target = vc.guild.get_member(int(self.values[0]))
        if target is None:
            await interaction.response.edit_message(
                embed=error_embed(f"{e('dw_error')} Member Not Found", "That member is no longer in the server.", guild_id=vc.guild.id),
                view=None,
                allowed_mentions=_no_mentions(),
            )
            return
        ok, msg = await _action_kick(vc, record, target, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_kick')} Member Kicked", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Kick Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.response.edit_message(
            embed=embed, view=None, allowed_mentions=_no_mentions()
        )


class TempVoiceKickView(discord.ui.View):
    def __init__(
        self, bot: DhwaniBot, channel_id: int, targets: Sequence[discord.Member]
    ) -> None:
        super().__init__(timeout=60)
        self.add_item(TempVoiceKickSelect(bot, channel_id, targets))


class TempVoiceRegionSelect(discord.ui.Select):
    def __init__(
        self, bot: DhwaniBot, channel_id: int, current_region: str | None
    ) -> None:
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
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=self.channel_id
        )
        if resolved is None:
            return
        vc, _record, actor = resolved
        chosen = self.values[0]
        region_val: str | None = None if chosen == "auto" else chosen
        region_label = next(
            (label for label, val, _ in RTC_REGIONS if ("auto" if val is None else val) == chosen),
            chosen,
        )
        ok, msg = await _action_region(vc, region_val, region_label, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_region')} Region Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Region Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.response.edit_message(
            embed=embed, view=None, allowed_mentions=_no_mentions()
        )


class TempVoiceRegionView(discord.ui.View):
    def __init__(
        self, bot: DhwaniBot, channel_id: int, current_region: str | None
    ) -> None:
        super().__init__(timeout=60)
        self.add_item(TempVoiceRegionSelect(bot, channel_id, current_region))


class TempVoiceTransferSelect(discord.ui.Select):
    def __init__(
        self, bot: DhwaniBot, channel_id: int, candidates: Sequence[discord.Member]
    ) -> None:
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
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=self.channel_id
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        target = vc.guild.get_member(int(self.values[0]))
        if target is None:
            await interaction.response.edit_message(
                embed=error_embed(f"{e('dw_error')} Member Not Found", "That member is no longer in the server.", guild_id=vc.guild.id),
                view=None,
                allowed_mentions=_no_mentions(),
            )
            return
        ok, msg = await _action_transfer(self.bot, vc, record, target, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_transfer')} Ownership Transferred", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Transfer Failed", msg, guild_id=vc.guild.id)
        )
        await interaction.response.edit_message(
            embed=embed, view=None, allowed_mentions=_no_mentions()
        )


class TempVoiceTransferView(discord.ui.View):
    def __init__(
        self, bot: DhwaniBot, channel_id: int, candidates: Sequence[discord.Member]
    ) -> None:
        super().__init__(timeout=60)
        self.add_item(TempVoiceTransferSelect(bot, channel_id, candidates))


class WaitingRoomApprovalView(discord.ui.View):
    """Owner Approve / Deny buttons sent when an untrusted user joins a waiting room."""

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
                        f"<@{self.requester_id}>'s waiting room request timed out.",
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
            await interaction.response.edit_message(
                embed=error_embed(f"{e('dw_error')} Channel Closed", "This TempVoice channel is no longer active.", guild_id=guild.id),
                view=self,
                allowed_mentions=_no_mentions(),
            )
            self.stop()
            return None
        if interaction.user.id != record.owner_id:
            await _ephemeral_reply(
                interaction,
                embed=error_embed(
                    f"{e('dw_error')} Owner Only",
                    f"Only <@{record.owner_id}> can approve or deny waiting room visitors.",
                    guild_id=guild.id,
                ),
            )
            return None

        main_vc = guild.get_channel(self.main_vc_id)
        waiting_vc = guild.get_channel(self.waiting_vc_id)
        requester = guild.get_member(self.requester_id)
        if not isinstance(main_vc, discord.VoiceChannel) or not isinstance(waiting_vc, discord.VoiceChannel):
            self._disable_all()
            await interaction.response.edit_message(
                embed=error_embed(f"{e('dw_error')} Channel Unavailable", "Main or waiting room VC no longer exists.", guild_id=guild.id),
                view=self,
                allowed_mentions=_no_mentions(),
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
            await interaction.response.edit_message(
                embed=neutral_embed(
                    "Visitor Left",
                    f"<@{self.requester_id}> is no longer in the waiting room.",
                    guild_id=guild.id,
                ),
                view=self,
                allowed_mentions=_no_mentions(),
            )
            self.stop()
            return None
        return main_vc, waiting_vc, requester

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success)
    async def approve_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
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
            await interaction.response.edit_message(
                embed=error_embed(f"{e('dw_error')} Approve Failed", f"Could not admit {requester.mention}: {exc}", guild_id=main_vc.guild.id),
                view=self,
                allowed_mentions=_no_mentions(),
            )
            self.stop()
            return

        self._disable_all()
        await interaction.response.edit_message(
            embed=success_embed(
                f"{e('dw_success')} Visitor Approved",
                f"{requester.mention} was trusted and moved into {main_vc.mention}.",
                guild_id=main_vc.guild.id,
            ),
            view=self,
            allowed_mentions=_no_mentions(),
        )
        self.stop()

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger)
    async def deny_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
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
            await interaction.response.edit_message(
                embed=error_embed(f"{e('dw_error')} Deny Failed", f"Could not disconnect {requester.mention}: {exc}", guild_id=main_vc.guild.id),
                view=self,
                allowed_mentions=_no_mentions(),
            )
            self.stop()
            return

        self._disable_all()
        await interaction.response.edit_message(
            embed=error_embed(
                f"{e('dw_error')} Visitor Denied",
                f"{requester.mention} was removed from the waiting room.",
                guild_id=main_vc.guild.id,
            ),
            view=self,
            allowed_mentions=_no_mentions(),
        )
        self.stop()


# ----------------------------------------------------------------------
# Persistent 3x5 TempVoice Interface Grid View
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

    # ---------------- Row 1 ----------------

    @discord.ui.button(label=None, emoji="✏️", style=discord.ButtonStyle.secondary, custom_id="tempvc:name", row=0)
    async def btn_name(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, _record, _actor = resolved
        await interaction.response.send_modal(TempVoiceNameModal(self.bot, vc.id, vc.name))

    @discord.ui.button(label=None, emoji="👥", style=discord.ButtonStyle.secondary, custom_id="tempvc:limit", row=0)
    async def btn_limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, _record, _actor = resolved
        await interaction.response.send_modal(TempVoiceLimitModal(self.bot, vc.id, vc.user_limit))

    @discord.ui.button(label=None, emoji="🔒", style=discord.ButtonStyle.secondary, custom_id="tempvc:privacy", row=0)
    async def btn_privacy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, record, _actor = resolved
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_privacy')} Channel Privacy", "Select the privacy state for this voice channel.", guild_id=vc.guild.id),
            view=TempVoicePrivacyView(self.bot, vc.id, record.privacy_mode),
        )

    @discord.ui.button(label=None, emoji="⏳", style=discord.ButtonStyle.secondary, custom_id="tempvc:waiting", row=0)
    async def btn_waiting(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_waiting_room(self.bot, vc.guild, vc, record, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_waiting')} Waiting Room Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Waiting Room Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @discord.ui.button(label=None, emoji="💬", style=discord.ButtonStyle.secondary, custom_id="tempvc:chat", row=0)
    async def btn_chat(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_chat_toggle(self.bot, vc.guild, vc, record, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_chat')} VC Chat Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Chat Toggle Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    # ---------------- Row 2 ----------------

    @discord.ui.button(label=None, emoji="✅", style=discord.ButtonStyle.secondary, custom_id="tempvc:trust", row=1)
    async def btn_trust(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, _record, _actor = resolved
        view = TempVoiceUserActionView(
            bot=self.bot,
            channel_id=vc.id,
            action_title=f"{e('dw_tempvoice_trust')} Trusted Members",
            handler=lambda v, r, m, a: _action_trust(v, r.owner_id, m, actor=a),
            placeholder="Select 1–5 members to trust...",
        )
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_trust')} Trust Members", "Select user(s) to grant view, connect, and speak access.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="❎", style=discord.ButtonStyle.secondary, custom_id="tempvc:untrust", row=1)
    async def btn_untrust(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, _record, _actor = resolved
        view = TempVoiceUserActionView(
            bot=self.bot,
            channel_id=vc.id,
            action_title=f"{e('dw_tempvoice_untrust')} Untrusted Members",
            handler=lambda v, r, m, a: _action_untrust(v, r.owner_id, m, actor=a),
            placeholder="Select 1–5 members to untrust...",
        )
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_untrust')} Untrust Members", "Select user(s) whose custom channel permissions should be reset.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="📩", style=discord.ButtonStyle.secondary, custom_id="tempvc:invite", row=1)
    async def btn_invite(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, _record, _actor = resolved
        view = TempVoiceUserActionView(
            bot=self.bot,
            channel_id=vc.id,
            action_title=f"{e('dw_tempvoice_invite')} Members Invited",
            handler=lambda v, r, m, a: _action_invite(v, r.owner_id, m, actor=a),
            placeholder="Select 1–5 members to invite...",
        )
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_invite')} Invite Members", "Select user(s) to grant access and DM an invite link.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="🥾", style=discord.ButtonStyle.secondary, custom_id="tempvc:kick", row=1)
    async def btn_kick(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, record, _actor = resolved
        targets = [m for m in vc.members if m.id != record.owner_id]
        if not targets:
            await _ephemeral_reply(
                interaction,
                embed=error_embed(f"{e('dw_error')} No Other Members", "Nobody else is currently inside this voice channel.", guild_id=vc.guild.id),
            )
            return
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_kick')} Kick Member", "Choose a member in this VC to disconnect.", guild_id=vc.guild.id),
            view=TempVoiceKickView(self.bot, vc.id, targets),
        )

    @discord.ui.button(label=None, emoji="🌐", style=discord.ButtonStyle.secondary, custom_id="tempvc:region", row=1)
    async def btn_region(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, _record, _actor = resolved
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_region')} Voice Region", "Select the RTC server region for this channel.", guild_id=vc.guild.id),
            view=TempVoiceRegionView(self.bot, vc.id, vc.rtc_region),
        )

    # ---------------- Row 3 ----------------

    @discord.ui.button(label=None, emoji="⛔", style=discord.ButtonStyle.secondary, custom_id="tempvc:block", row=2)
    async def btn_block(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, _record, _actor = resolved
        view = TempVoiceUserActionView(
            bot=self.bot,
            channel_id=vc.id,
            action_title=f"{e('dw_tempvoice_block')} Blocked Members",
            handler=lambda v, r, m, a: _action_block(v, r, m, actor=a),
            placeholder="Select 1–5 members to block...",
        )
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_block')} Block Members", "Select user(s) to hide/disconnect from this VC.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="🔓", style=discord.ButtonStyle.secondary, custom_id="tempvc:unblock", row=2)
    async def btn_unblock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, _record, _actor = resolved
        view = TempVoiceUserActionView(
            bot=self.bot,
            channel_id=vc.id,
            action_title=f"{e('dw_tempvoice_unblock')} Unblocked Members",
            handler=lambda v, r, m, a: _action_unblock(v, r.owner_id, m, actor=a),
            placeholder="Select 1–5 members to unblock...",
        )
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_unblock')} Unblock Members", "Select user(s) whose block overwrite should be cleared.", guild_id=vc.guild.id),
            view=view,
        )

    @discord.ui.button(label=None, emoji="👑", style=discord.ButtonStyle.secondary, custom_id="tempvc:claim", row=2)
    async def btn_claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot,
            interaction,
            channel_id=interaction.channel_id,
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
        await _ephemeral_reply(interaction, embed=embed)

    @discord.ui.button(label=None, emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="tempvc:transfer", row=2)
    async def btn_transfer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, record, _actor = resolved
        candidates = [m for m in vc.members if not m.bot and m.id != record.owner_id]
        if not candidates:
            await _ephemeral_reply(
                interaction,
                embed=error_embed(f"{e('dw_error')} No Eligible Members", "Another human member must be in this VC to transfer ownership.", guild_id=vc.guild.id),
            )
            return
        await _ephemeral_reply(
            interaction,
            embed=info_embed(f"{e('dw_tempvoice_transfer')} Transfer Ownership", "Choose a connected member to become the new owner.", guild_id=vc.guild.id),
            view=TempVoiceTransferView(self.bot, vc.id, candidates),
        )

    @discord.ui.button(label=None, emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="tempvc:delete", row=2)
    async def btn_delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=interaction.channel_id
        )
        if resolved is None:
            return
        vc, record, actor = resolved
        # Respond before deleting vc because the interaction channel IS the voice chat.
        await _ephemeral_reply(
            interaction,
            embed=neutral_embed(
                f"{e('dw_tempvoice_delete')} Deleting TempVoice",
                f"Deleting {vc.name}...",
                guild_id=vc.guild.id,
            ),
        )
        await _delete_tempvc_pair(
            self.bot,
            vc.guild,
            vc,
            record,
            reason=f"TempVoice deleted by {actor} ({actor.id})",
        )


# ----------------------------------------------------------------------
# TempVoice Cog: Setup Commands, /voice Group & Lifecycle Listeners
# ----------------------------------------------------------------------


class TempVoiceCog(commands.Cog, name="TempVoice"):
    """Modular Join-to-Create Temporary Voice Channel cog."""

    voice_group = app_commands.Group(
        name="voice",
        description="Manage your active Temporary Voice Channel.",
        guild_only=True,
    )

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        self._channel_locks: dict[int, asyncio.Lock] = {}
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

    @commands.Cog.listener("on_ready")
    async def _reconcile_on_ready(self) -> None:
        if self._reconciled_ready:
            return
        self._reconciled_ready = True
        records = await self.bot.db.get_all_active_tempvcs()
        for record in records:
            guild = self.bot.get_guild(record.guild_id)
            if guild is None:
                continue
            main_vc = guild.get_channel(record.channel_id)
            if not isinstance(main_vc, discord.VoiceChannel) or not any(
                not m.bot for m in main_vc.members
            ):
                if isinstance(main_vc, discord.VoiceChannel):
                    await _delete_tempvc_pair(
                        self.bot,
                        guild,
                        main_vc,
                        record,
                        reason="TempVoice startup empty cleanup",
                    )
                else:
                    if record.waiting_channel_id is not None:
                        wvc = guild.get_channel(record.waiting_channel_id)
                        if isinstance(wvc, discord.VoiceChannel):
                            try:
                                await wvc.delete(reason="TempVoice startup orphan cleanup")
                            except discord.HTTPException:
                                pass
                    await self.bot.db.delete_active_tempvc(record.channel_id)

    async def _require_admin_or_mgmt(
        self, ctx: commands.Context[DhwaniBot]
    ) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(
                ctx, f"{e('dw_error')} Server Only", "This command can only be used inside a server."
            )
            return False
        if not await is_management_member(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                f"{e('dw_error')} Permission Denied",
                "You are not allowed to use this command.",
            )
            return False
        return True

    # ------------------------------------------------------------------
    # Setup & Config Hybrid Commands (?tempvc ...)
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="tempvc",
        description="Configure Temporary Voice Channels for this server.",
        fallback="status",
    )
    @commands.guild_only()
    async def tempvc_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        """View current TempVoice configuration."""
        if not await self._require_admin_or_mgmt(ctx) or ctx.guild is None:
            return
        cfg = await self.bot.db.get_tempvc_config(ctx.guild.id)
        if cfg is None or cfg.creator_channel_id is None:
            await send_info(
                ctx,
                f"{e('dw_tempvoice_hub')} TempVoice Status — {ctx.guild.name}",
                "TempVoice is currently **Disabled**.\nRun `?tempvc setup` to auto-create a hub or `?config tempvc #voice-channel` to assign an existing VC.",
            )
            return

        hub = ctx.guild.get_channel(cfg.creator_channel_id)
        cat = _resolve_category(ctx.guild, cfg.category_id)
        active = await self.bot.db.get_guild_active_tempvcs(ctx.guild.id)
        await send_info(
            ctx,
            f"{e('dw_tempvoice_hub')} TempVoice Status — {ctx.guild.name}",
            (
                f"**Join-to-Create Hub:** {hub.mention if hub else f'`Deleted ({cfg.creator_channel_id})`'}\n"
                f"**Target Category:** {cat.name if cat else 'Default / None'}\n"
                f"**Name Template:** `{cfg.default_name}`\n"
                f"**Default Limit:** `{cfg.default_limit or 'Unlimited'}`\n"
                f"**Active TempVCs:** `{len(active)}`"
            ),
        )

    @tempvc_group.command(
        name="setup",
        description="Auto-create a 'Temp Voice' category with '➕ Join to Create' VC.",
    )
    async def tempvc_setup(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_admin_or_mgmt(ctx) or ctx.guild is None:
            return
        guild = ctx.guild
        perms = guild.me.guild_permissions
        if not perms.manage_channels or not perms.move_members:
            await send_error(
                ctx,
                f"{e('dw_error')} Bot Missing Permissions",
                "Dhwani needs **Manage Channels** and **Move Members** permissions to set up TempVoice.",
            )
            return

        category = discord.utils.find(
            lambda c: c.name.strip().lower() == "temp voice",
            guild.categories,
        )
        created_notes: list[str] = []
        try:
            if category is None:
                category = await guild.create_category(
                    name="Temp Voice",
                    reason=f"TempVoice auto-setup by {ctx.author} ({ctx.author.id})",
                )
                created_notes.append(f"Created category **{category.name}**")
            else:
                created_notes.append(f"Using category **{category.name}**")

            existing_cfg = await self.bot.db.get_tempvc_config(guild.id)
            hub = (
                guild.get_channel(existing_cfg.creator_channel_id)
                if existing_cfg and existing_cfg.creator_channel_id
                else None
            )
            if not isinstance(hub, discord.VoiceChannel):
                hub = await guild.create_voice_channel(
                    name="➕ Join to Create",
                    category=category,
                    reason=f"TempVoice creator hub setup by {ctx.author} ({ctx.author.id})",
                )
                created_notes.append(f"Created creator VC {hub.mention}")
            else:
                created_notes.append(f"Reusing creator VC {hub.mention}")
        except discord.HTTPException as exc:
            await send_error(
                ctx,
                f"{e('dw_error')} Setup Failed",
                f"Could not create TempVoice category/channel: {exc}",
            )
            return

        cfg = await self.bot.db.set_tempvc_config(
            guild.id,
            creator_channel_id=hub.id,
            category_id=category.id,
        )
        await send_success(
            ctx,
            f"{e('dw_success')} TempVoice Setup Complete",
            "\n".join(f"• {line}" for line in created_notes)
            + f"\n\n**Default Name:** `{cfg.default_name}`",
        )

    @tempvc_group.command(
        name="interface",
        aliases=["panel"],
        description="Post or refresh the TempVoice Interface panel in this channel.",
    )
    async def tempvc_interface(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_admin_or_mgmt(ctx) or ctx.guild is None:
            return
        await ctx.defer()
        await _post_tempvc_interface(
            ctx,
            self.bot,
            guild=ctx.guild,
            footer=f"Requested by {ctx.author.display_name}",
        )

    @tempvc_group.command(
        name="channel",
        description="Set an existing voice channel as the Join-to-Create hub.",
    )
    @app_commands.describe(channel="Existing voice channel users will join to create TempVCs.")
    async def tempvc_channel(
        self, ctx: commands.Context[DhwaniBot], channel: discord.VoiceChannel
    ) -> None:
        if not await self._require_admin_or_mgmt(ctx) or ctx.guild is None:
            return
        if channel.guild.id != ctx.guild.id:
            await send_error(ctx, f"{e('dw_error')} Invalid Channel", "Please pick a voice channel in this server.")
            return

        await self.bot.db.set_tempvc_config(
            ctx.guild.id,
            creator_channel_id=channel.id,
            category_id=channel.category_id,
        )
        cat_label = channel.category.name if channel.category else "No Category"
        await send_success(
            ctx,
            f"{e('dw_success')} TempVoice Hub Set",
            f"Set {channel.mention} as the **Join-to-Create** hub (Category: **{cat_label}**).",
        )

    @tempvc_group.command(
        name="name",
        description="Set the default TempVoice naming template (supports {user} and {count}).",
    )
    @app_commands.describe(template="Naming template, e.g. {user}'s Room or VC #{count}.")
    async def tempvc_name(
        self, ctx: commands.Context[DhwaniBot], *, template: str
    ) -> None:
        if not await self._require_admin_or_mgmt(ctx) or ctx.guild is None:
            return
        clean = template.strip()
        if not clean or len(clean) > 100:
            await send_error(
                ctx,
                f"{e('dw_error')} Invalid Template",
                "Template must be between 1 and 100 characters (supports `{user}` and `{count}`).",
            )
            return

        await self.bot.db.set_tempvc_config(ctx.guild.id, default_name=clean)
        await send_success(
            ctx,
            f"{e('dw_success')} TempVoice Name Template Updated",
            f"Default channel name template set to `{clean}`.",
        )

    @tempvc_group.command(
        name="disable",
        description="Disable the Join-to-Create TempVoice hub for this server.",
    )
    async def tempvc_disable(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_admin_or_mgmt(ctx) or ctx.guild is None:
            return
        disabled = await self.bot.db.disable_tempvc(ctx.guild.id)
        if not disabled:
            await send_neutral(
                ctx,
                "Already Disabled",
                "TempVoice Join-to-Create is not currently active in this server.",
            )
            return
        await send_neutral(
            ctx,
            f"{e('dw_tempvoice_hub')} TempVoice Disabled",
            "Disabled the Join-to-Create hub for this server.",
        )

    # ------------------------------------------------------------------
    # /voice Slash Command Group (Mirrors 13 Member Controls)
    # ------------------------------------------------------------------

    @voice_group.command(name="name", description="Rename your current Temporary Voice Channel.")
    @app_commands.describe(name="New channel name (1-100 characters).")
    async def voice_name(self, interaction: discord.Interaction, name: str) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_rename(vc.guild, vc, record, name, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_name')} Channel Renamed", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Rename Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="limit", description="Set user limit for your TempVoice (0 = unlimited).")
    @app_commands.describe(limit="Max users (0 to 99).")
    async def voice_limit(
        self, interaction: discord.Interaction, limit: app_commands.Range[int, 0, 99]
    ) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, _record, actor = resolved
        ok, msg = await _action_limit(vc, limit, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_limit')} User Limit Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Limit Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="privacy", description="Set privacy mode (lock, unlock, visible, invisible).")
    @app_commands.describe(mode="Privacy setting for @everyone.")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Lock", value="lock"),
            app_commands.Choice(name="Unlock", value="unlock"),
            app_commands.Choice(name="Visible", value="visible"),
            app_commands.Choice(name="Invisible", value="invisible"),
        ]
    )
    async def voice_privacy(
        self, interaction: discord.Interaction, mode: app_commands.Choice[str]
    ) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, _record, actor = resolved
        ok, msg = await _action_privacy(
            self.bot, vc.guild, vc, mode.value, actor=actor  # type: ignore[arg-type]
        )
        embed = (
            success_embed(f"{e('dw_tempvoice_privacy')} Privacy Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Privacy Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="trust", description="Allow a member to view, connect, and speak in your TempVoice.")
    @app_commands.describe(member="Member to trust.")
    async def voice_trust(self, interaction: discord.Interaction, member: discord.Member) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_trust(vc, record.owner_id, [member], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_trust')} Trusted Member", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Trust Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="untrust", description="Remove custom access overwrites for a member.")
    @app_commands.describe(member="Member to untrust.")
    async def voice_untrust(self, interaction: discord.Interaction, member: discord.Member) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_untrust(vc, record.owner_id, [member], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_untrust')} Untrusted Member", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Untrust Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="invite", description="Grant VC access and DM an invite link to a member.")
    @app_commands.describe(member="Member to invite.")
    async def voice_invite(self, interaction: discord.Interaction, member: discord.Member) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_invite(vc, record.owner_id, [member], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_invite')} Member Invited", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Invite Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="kick", description="Disconnect a member from your Temporary Voice Channel.")
    @app_commands.describe(member="Member to disconnect.")
    async def voice_kick(self, interaction: discord.Interaction, member: discord.Member) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_kick(vc, record, member, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_kick')} Member Kicked", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Kick Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="region", description="Change the RTC voice server region.")
    @app_commands.describe(region="Discord RTC voice region.")
    @app_commands.choices(
        region=[
            app_commands.Choice(name=label, value="auto" if val is None else val)
            for label, val, _ in RTC_REGIONS
        ]
    )
    async def voice_region(
        self, interaction: discord.Interaction, region: app_commands.Choice[str]
    ) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, _record, actor = resolved
        region_val = None if region.value == "auto" else region.value
        ok, msg = await _action_region(vc, region_val, region.name, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_region')} Region Updated", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Region Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="block", description="Block a member from viewing or joining your TempVoice.")
    @app_commands.describe(member="Member to block.")
    async def voice_block(self, interaction: discord.Interaction, member: discord.Member) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_block(vc, record, [member], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_block')} Member Blocked", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Block Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="unblock", description="Unblock a member and reset their channel overwrite.")
    @app_commands.describe(member="Member to unblock.")
    async def voice_unblock(self, interaction: discord.Interaction, member: discord.Member) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_unblock(vc, record.owner_id, [member], actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_unblock')} Member Unblocked", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Unblock Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="claim", description="Claim ownership if the current TempVoice owner left.")
    async def voice_claim(self, interaction: discord.Interaction) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(
            self.bot, interaction, channel_id=chan_id, allow_non_owner_claim=True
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
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="transfer", description="Transfer TempVoice ownership to another connected member.")
    @app_commands.describe(member="Connected member to become the new owner.")
    async def voice_transfer(self, interaction: discord.Interaction, member: discord.Member) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        ok, msg = await _action_transfer(self.bot, vc, record, member, actor=actor)
        embed = (
            success_embed(f"{e('dw_tempvoice_transfer')} Ownership Transferred", msg, guild_id=vc.guild.id)
            if ok
            else error_embed(f"{e('dw_error')} Transfer Failed", msg, guild_id=vc.guild.id)
        )
        await _ephemeral_reply(interaction, embed=embed)

    @voice_group.command(name="delete", description="Delete your active Temporary Voice Channel.")
    async def voice_delete(self, interaction: discord.Interaction) -> None:
        chan_id = interaction.user.voice.channel.id if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel else None
        resolved = await _resolve_active_for_interaction(self.bot, interaction, channel_id=chan_id)
        if resolved is None:
            return
        vc, record, actor = resolved
        await _ephemeral_reply(
            interaction,
            embed=neutral_embed(f"{e('dw_tempvoice_delete')} Deleting TempVoice", f"Deleting {vc.name}...", guild_id=vc.guild.id),
        )
        await _delete_tempvc_pair(
            self.bot,
            vc.guild,
            vc,
            record,
            reason=f"TempVoice deleted by {actor} ({actor.id})",
        )

    # ------------------------------------------------------------------
    # Voice Lifecycle & Deletion Listeners
    # ------------------------------------------------------------------

    async def _handle_creator_join(
        self, member: discord.Member, creator_vc: discord.VoiceChannel, cfg: TempVcConfig
    ) -> None:
        guild = member.guild
        perms = guild.me.guild_permissions
        if not perms.manage_channels or not perms.move_members:
            logger.warning(
                "Skipping TempVoice creation in guild %s: missing manage_channels/move_members.",
                guild.id,
            )
            return

        category = _resolve_category(guild, cfg.category_id, creator_vc.category)

        overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = (
            dict(category.overwrites)
            if category is not None
            else dict(creator_vc.overwrites)
        )
        overwrites[guild.me] = discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=True,
            move_members=True,
            manage_channels=True,
            send_messages=True,
            embed_links=True,
            read_message_history=True,
        )
        overwrites[member] = discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=True,
            manage_channels=False,
        )

        active_list = await self.bot.db.get_guild_active_tempvcs(guild.id)
        vc_name = _format_tempvc_name(cfg.default_name, member, len(active_list) + 1)
        user_limit = max(0, min(99, int(cfg.default_limit or 0)))

        try:
            temp_vc = await guild.create_voice_channel(
                name=vc_name,
                category=category,
                user_limit=user_limit,
                overwrites=overwrites,
                reason=f"TempVoice created for {member} ({member.id})",
            )
        except discord.HTTPException:
            logger.exception("Failed to create TempVoice channel in guild %s.", guild.id)
            return

        # Pre-register before moving to avoid premature cleanup if another leave fires.
        await self.bot.db.upsert_active_tempvc(
            channel_id=temp_vc.id,
            guild_id=guild.id,
            owner_id=member.id,
            waiting_channel_id=None,
            chat_enabled=True,
            privacy_mode="unlock",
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

        try:
            await _post_tempvc_interface(
                temp_vc,
                self.bot,
                guild=guild,
                footer=f"Owner: {member.display_name}",
            )
        except discord.HTTPException:
            logger.warning(
                "Could not send TempVoice Interface in channel %s (guild %s).",
                temp_vc.id,
                guild.id,
                exc_info=True,
            )

    async def _handle_waiting_room_join(
        self, member: discord.Member, waiting_vc: discord.VoiceChannel, record: ActiveTempVc
    ) -> None:
        guild = member.guild
        main_vc = guild.get_channel(record.channel_id)
        if not isinstance(main_vc, discord.VoiceChannel):
            return

        ow = main_vc.overwrites_for(member)
        if ow.connect is False and ow.view_channel is False:
            try:
                await member.move_to(None, reason="Blocked from main TempVoice channel")
            except discord.HTTPException:
                pass
            return

        if member.id == record.owner_id or ow.connect is True:
            try:
                await member.move_to(
                    main_vc, reason="Owner/trusted visitor admitted from waiting room"
                )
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
                    f"{member.mention} is waiting in {waiting_vc.mention} to join {main_vc.mention}.",
                    guild_id=guild.id,
                ),
                view=view,
                allowed_mentions=owner_ping,
            )
            view.message = msg
        except discord.HTTPException:
            logger.debug(
                "Failed sending waiting room approval prompt in %s.",
                main_vc.id,
                exc_info=True,
            )

    async def _maybe_cleanup_empty(
        self, guild: discord.Guild, left_channel_id: int
    ) -> None:
        record = await self.bot.db.get_active_tempvc_by_channel_or_waiting(left_channel_id)
        if record is None:
            return

        lock = self._get_lock(record.channel_id)
        async with lock:
            latest = await self.bot.db.get_active_tempvc(record.channel_id)
            if latest is None:
                return
            main_vc = guild.get_channel(latest.channel_id)
            if not isinstance(main_vc, discord.VoiceChannel):
                if latest.waiting_channel_id is not None:
                    wvc = guild.get_channel(latest.waiting_channel_id)
                    if isinstance(wvc, discord.VoiceChannel):
                        try:
                            await wvc.delete(reason="Main TempVoice no longer exists")
                        except discord.HTTPException:
                            pass
                await self.bot.db.delete_active_tempvc(latest.channel_id)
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
            )
            self._channel_locks.pop(latest.channel_id, None)

    @commands.Cog.listener("on_voice_state_update")
    async def handle_tempvoice_state(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return

        left_id = before.channel.id if before.channel else None
        joined_id = after.channel.id if after.channel else None
        if left_id == joined_id:
            return

        guild = member.guild

        # 1. Handle join to creator hub or waiting room.
        if isinstance(after.channel, discord.VoiceChannel):
            cfg = await self.bot.db.get_tempvc_config(guild.id)
            if cfg is not None and cfg.creator_channel_id == after.channel.id:
                await self._handle_creator_join(member, after.channel, cfg)
            else:
                waiting_rec = await self.bot.db.get_active_tempvc_by_waiting(after.channel.id)
                if waiting_rec is not None:
                    await self._handle_waiting_room_join(member, after.channel, waiting_rec)

        # 2. Handle departure cleanup if left channel was an active temp VC or waiting room.
        if left_id is not None:
            await self._maybe_cleanup_empty(guild, left_id)

    @commands.Cog.listener("on_guild_channel_delete")
    async def handle_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        cfg = await self.bot.db.get_tempvc_config(guild.id)
        if cfg is not None and cfg.creator_channel_id == channel.id:
            await self.bot.db.disable_tempvc(guild.id)

        rec = await self.bot.db.get_active_tempvc(channel.id)
        if rec is not None:
            if rec.waiting_channel_id is not None:
                waiting_vc = guild.get_channel(rec.waiting_channel_id)
                if isinstance(waiting_vc, discord.VoiceChannel):
                    try:
                        await waiting_vc.delete(reason="Linked main TempVoice deleted")
                    except discord.HTTPException:
                        pass
            await self.bot.db.delete_active_tempvc(rec.channel_id)
            self._channel_locks.pop(rec.channel_id, None)
            return

        waiting_rec = await self.bot.db.get_active_tempvc_by_waiting(channel.id)
        if waiting_rec is not None:
            await self.bot.db.update_active_tempvc(
                waiting_rec.channel_id, waiting_channel_id=None
            )


async def setup(bot: DhwaniBot) -> None:
    """Register TempVoiceCog with the bot."""
    await bot.add_cog(TempVoiceCog(bot))

"""Shared public Discord Components V2 card and embed helpers with per-guild branding."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Sequence

import discord
from discord.ext import commands

if TYPE_CHECKING:
    from database import Database

COLOR_SUCCESS = 0x2ECC71
COLOR_ERROR = 0xE74C3C
COLOR_INFO = 0x3498DB
COLOR_NEUTRAL = 0xF1C40F

DEFAULT_FOOTER = "Dhwani"

FieldSpec = tuple[str, str] | tuple[str, str, bool]


def _unpack_field(field: FieldSpec) -> tuple[str, str, bool]:
    if len(field) == 3:
        name, value, inline = field
        return name, value, bool(inline)
    name, value = field
    return name, value, False

HAS_COMPONENTS_V2: bool = all(
    hasattr(discord.ui, attr)
    for attr in ("LayoutView", "Container", "TextDisplay", "Separator")
)
HAS_MEDIA_GALLERY: bool = hasattr(discord.ui, "MediaGallery") and hasattr(
    discord, "MediaGalleryItem"
)

_branding_db: Database | None = None


def register_branding_db(db: Database | None) -> None:
    """Register the active Database instance for automatic per-guild branding."""
    global _branding_db
    _branding_db = db


def _extract_guild_id(target: Any) -> int | None:
    if isinstance(target, commands.Context):
        return target.guild.id if target.guild else None
    if isinstance(target, discord.Interaction):
        return target.guild_id
    if isinstance(target, discord.Message):
        return target.guild.id if target.guild else None
    guild = getattr(target, "guild", None)
    if isinstance(guild, discord.Guild):
        return guild.id
    return None


def _resolve_branding(
    guild_id: int | None, color: int, footer: str
) -> tuple[int, str]:
    if guild_id is None or _branding_db is None:
        return color, footer
    branding = _branding_db.get_branding_cached(guild_id)
    if branding is None:
        return color, footer

    resolved_color = (
        branding.accent_color
        if (branding.accent_color is not None and color in (COLOR_INFO, COLOR_NEUTRAL))
        else color
    )
    resolved_footer = footer
    if branding.footer_text:
        if not footer or footer == DEFAULT_FOOTER:
            resolved_footer = branding.footer_text
        elif footer.startswith(f"{DEFAULT_FOOTER} • "):
            suffix = footer[len(f"{DEFAULT_FOOTER} • ") :]
            resolved_footer = f"{branding.footer_text} • {suffix}"
        else:
            resolved_footer = branding.footer_text
    return resolved_color, resolved_footer


def _make_embed(
    title: str,
    description: str,
    color: int,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    guild_id: int | None = None,
) -> discord.Embed:
    resolved_color, resolved_footer = _resolve_branding(guild_id, color, footer)
    embed = discord.Embed(
        title=title,
        description=description or None,
        color=discord.Color(resolved_color),
    )
    if fields:
        for field in fields:
            name, value, inline = _unpack_field(field)
            embed.add_field(name=name, value=value, inline=inline)
    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    if image_url:
        embed.set_image(url=image_url)
    if resolved_footer:
        embed.set_footer(text=resolved_footer)
    return embed


def success_embed(
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    guild_id: int | None = None,
) -> discord.Embed:
    """Create a Green (0x2ECC71) embed for successful actions."""
    return _make_embed(
        title,
        description,
        COLOR_SUCCESS,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        guild_id=guild_id,
    )


def error_embed(
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    guild_id: int | None = None,
) -> discord.Embed:
    """Create a Red (0xE74C3C) embed for errors and critical alerts."""
    return _make_embed(
        title,
        description,
        COLOR_ERROR,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        guild_id=guild_id,
    )


def info_embed(
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    guild_id: int | None = None,
) -> discord.Embed:
    """Create a Blue (0x3498DB) embed (respecting guild branding color)."""
    return _make_embed(
        title,
        description,
        COLOR_INFO,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        guild_id=guild_id,
    )


def neutral_embed(
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    guild_id: int | None = None,
) -> discord.Embed:
    """Create a Yellow (0xF1C40F) embed (respecting guild branding color)."""
    return _make_embed(
        title,
        description,
        COLOR_NEUTRAL,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        guild_id=guild_id,
    )


def warning_embed(
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    guild_id: int | None = None,
) -> discord.Embed:
    """Create a Yellow (0xF1C40F) embed for warnings/neutral notices."""
    return _make_embed(
        title,
        description,
        COLOR_NEUTRAL,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        guild_id=guild_id,
    )


def build_card_view(
    title: str,
    description: str,
    color: int,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    guild_id: int | None = None,
) -> discord.ui.LayoutView | None:
    """Build a Discord Components V2 LayoutView card when supported by discord.py."""
    if not HAS_COMPONENTS_V2:
        return None

    resolved_color, resolved_footer = _resolve_branding(guild_id, color, footer)
    items: list[Any] = []
    header_md = f"### {title}" if title else ""
    body_md = description.strip() if description else ""

    if (
        thumbnail_url
        and hasattr(discord.ui, "Section")
        and hasattr(discord.ui, "Thumbnail")
    ):
        section_texts = [t for t in (header_md, body_md) if t]
        if not section_texts:
            section_texts = ["\u200b"]
        items.append(
            discord.ui.Section(
                *(discord.ui.TextDisplay(t) for t in section_texts),
                accessory=discord.ui.Thumbnail(thumbnail_url),
            )
        )
    else:
        if header_md:
            items.append(discord.ui.TextDisplay(header_md))
        if body_md:
            if header_md:
                items.append(
                    discord.ui.Separator(
                        visible=True, spacing=discord.SeparatorSpacing.small
                    )
                )
            items.append(discord.ui.TextDisplay(body_md))

    if fields:
        items.append(
            discord.ui.Separator(
                visible=True, spacing=discord.SeparatorSpacing.small
            )
        )
        for field in fields:
            name, value, _inline = _unpack_field(field)
            items.append(discord.ui.TextDisplay(f"**{name}**\n{value}"))

    if image_url:
        if HAS_MEDIA_GALLERY:
            items.append(
                discord.ui.MediaGallery(discord.MediaGalleryItem(image_url))
            )
        else:
            items.append(discord.ui.TextDisplay(f"[View Image]({image_url})"))

    if resolved_footer:
        items.append(
            discord.ui.Separator(
                visible=True, spacing=discord.SeparatorSpacing.small
            )
        )
        items.append(discord.ui.TextDisplay(f"-# {resolved_footer}"))

    container = discord.ui.Container(
        *items, accent_colour=discord.Color(resolved_color)
    )
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


async def _dispatch_to_target(
    target: Any,
    *,
    reply: bool = False,
    allowed_mentions: discord.AllowedMentions | None = None,
    **kwargs: Any,
) -> discord.Message | None:
    kwargs["allowed_mentions"] = (
        allowed_mentions
        if allowed_mentions is not None
        else discord.AllowedMentions.none()
    )
    if isinstance(target, commands.Context):
        return await target.send(**kwargs)
    if isinstance(target, discord.Interaction):
        if target.response.is_done():
            return await target.followup.send(**kwargs)
        await target.response.send_message(**kwargs)
        return None
    if isinstance(target, discord.Message) and reply:
        kwargs.setdefault("mention_author", False)
        return await target.reply(**kwargs)
    if isinstance(target, discord.abc.Messageable):
        return await target.send(**kwargs)
    raise TypeError(f"Unsupported send target: {type(target)!r}")


async def send_card(
    target: Any,
    *,
    title: str,
    description: str,
    color: int,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    view: discord.ui.View | None = None,
    reply: bool = False,
    allowed_mentions: discord.AllowedMentions | None = None,
) -> discord.Message | None:
    """Send a public Components V2 card (or Embed if an interactive View/fallback is needed)."""
    guild_id = _extract_guild_id(target)
    embed = _make_embed(
        title,
        description,
        color,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        guild_id=guild_id,
    )

    if view is not None:
        return await _dispatch_to_target(
            target,
            reply=reply,
            allowed_mentions=allowed_mentions,
            embed=embed,
            view=view,
        )

    card_view = build_card_view(
        title,
        description,
        color,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        guild_id=guild_id,
    )
    if card_view is not None:
        try:
            return await _dispatch_to_target(
                target,
                reply=reply,
                allowed_mentions=allowed_mentions,
                view=card_view,
            )
        except (discord.HTTPException, TypeError, ValueError):
            pass

    return await _dispatch_to_target(
        target,
        reply=reply,
        allowed_mentions=allowed_mentions,
        embed=embed,
    )


async def send_success(
    target: Any,
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    reply: bool = False,
) -> discord.Message | None:
    return await send_card(
        target,
        title=title,
        description=description,
        color=COLOR_SUCCESS,
        fields=fields,
        footer=footer,
        reply=reply,
    )


async def send_error(
    target: Any,
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    reply: bool = False,
) -> discord.Message | None:
    return await send_card(
        target,
        title=title,
        description=description,
        color=COLOR_ERROR,
        fields=fields,
        footer=footer,
        reply=reply,
    )


async def send_info(
    target: Any,
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    image_url: str | None = None,
    reply: bool = False,
) -> discord.Message | None:
    return await send_card(
        target,
        title=title,
        description=description,
        color=COLOR_INFO,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        reply=reply,
    )


async def send_neutral(
    target: Any,
    title: str,
    description: str,
    *,
    fields: Sequence[FieldSpec] | None = None,
    footer: str = DEFAULT_FOOTER,
    reply: bool = False,
) -> discord.Message | None:
    return await send_card(
        target,
        title=title,
        description=description,
        color=COLOR_NEUTRAL,
        fields=fields,
        footer=footer,
        reply=reply,
    )

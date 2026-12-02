"""Shared public Discord Components V2 card and embed helpers for Dhwani."""

from __future__ import annotations

from typing import Any, Sequence

import discord
from discord.ext import commands

COLOR_SUCCESS = 0x2ECC71
COLOR_ERROR = 0xE74C3C
COLOR_INFO = 0x3498DB
COLOR_NEUTRAL = 0xF1C40F

DEFAULT_FOOTER = "Dhwani"

HAS_COMPONENTS_V2: bool = all(
    hasattr(discord.ui, attr)
    for attr in ("LayoutView", "Container", "TextDisplay", "Separator")
)


def _make_embed(
    title: str,
    description: str,
    color: int,
    *,
    fields: Sequence[tuple[str, str]] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=description or None,
        color=discord.Color(color),
    )
    if fields:
        for name, value in fields:
            embed.add_field(name=name, value=value, inline=False)
    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    if footer:
        embed.set_footer(text=footer)
    return embed


def success_embed(
    title: str,
    description: str,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    """Create a Green (0x2ECC71) fallback embed for successful actions."""
    return _make_embed(title, description, COLOR_SUCCESS, footer=footer)


def error_embed(
    title: str,
    description: str,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    """Create a Red (0xE74C3C) fallback embed for errors and warnings."""
    return _make_embed(title, description, COLOR_ERROR, footer=footer)


def info_embed(
    title: str,
    description: str,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    """Create a Blue (0x3498DB) fallback embed for info/status responses."""
    return _make_embed(title, description, COLOR_INFO, footer=footer)


def neutral_embed(
    title: str,
    description: str,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    """Create a Yellow (0xF1C40F) fallback embed for toggles and neutral notices."""
    return _make_embed(title, description, COLOR_NEUTRAL, footer=footer)


def build_card_view(
    title: str,
    description: str,
    color: int,
    *,
    fields: Sequence[tuple[str, str]] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
) -> discord.ui.LayoutView | None:
    """Build a Discord Components V2 LayoutView card when supported by discord.py."""
    if not HAS_COMPONENTS_V2:
        return None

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
        for name, value in fields:
            items.append(discord.ui.TextDisplay(f"**{name}**\n{value}"))

    if footer:
        items.append(
            discord.ui.Separator(
                visible=True, spacing=discord.SeparatorSpacing.small
            )
        )
        items.append(discord.ui.TextDisplay(f"-# {footer}"))

    container = discord.ui.Container(*items, accent_colour=discord.Color(color))
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


async def _dispatch_to_target(
    target: Any, *, reply: bool = False, **kwargs: Any
) -> discord.Message | None:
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
    fields: Sequence[tuple[str, str]] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
    view: discord.ui.View | None = None,
    reply: bool = False,
) -> discord.Message | None:
    """Send a public Components V2 card (or Embed if an interactive View/fallback is needed)."""
    embed = _make_embed(
        title,
        description,
        color,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
    )

    if view is not None:
        return await _dispatch_to_target(target, reply=reply, embed=embed, view=view)

    card_view = build_card_view(
        title,
        description,
        color,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
    )
    if card_view is not None:
        try:
            return await _dispatch_to_target(target, reply=reply, view=card_view)
        except (discord.HTTPException, TypeError, ValueError):
            pass

    return await _dispatch_to_target(target, reply=reply, embed=embed)


async def send_success(
    target: Any,
    title: str,
    description: str,
    *,
    fields: Sequence[tuple[str, str]] | None = None,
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
    fields: Sequence[tuple[str, str]] | None = None,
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
    fields: Sequence[tuple[str, str]] | None = None,
    footer: str = DEFAULT_FOOTER,
    thumbnail_url: str | None = None,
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
        reply=reply,
    )


async def send_neutral(
    target: Any,
    title: str,
    description: str,
    *,
    fields: Sequence[tuple[str, str]] | None = None,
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

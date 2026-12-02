"""Shared public embed helpers with standardized color coding for Dhwani."""

from __future__ import annotations

import discord

COLOR_SUCCESS = 0x2ECC71
COLOR_ERROR = 0xE74C3C
COLOR_INFO = 0x3498DB
COLOR_NEUTRAL = 0xF1C40F

DEFAULT_FOOTER = "Dhwani"


def _make_embed(
    title: str,
    description: str,
    color: int,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color(color),
    )
    if footer:
        embed.set_footer(text=footer)
    return embed


def success_embed(
    title: str,
    description: str,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    """Create a Green (0x2ECC71) embed for successful actions."""
    return _make_embed(title, description, COLOR_SUCCESS, footer=footer)


def error_embed(
    title: str,
    description: str,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    """Create a Red (0xE74C3C) embed for errors and warnings."""
    return _make_embed(title, description, COLOR_ERROR, footer=footer)


def info_embed(
    title: str,
    description: str,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    """Create a Blue (0x3498DB) embed for informational/list/status responses."""
    return _make_embed(title, description, COLOR_INFO, footer=footer)


def neutral_embed(
    title: str,
    description: str,
    *,
    footer: str = DEFAULT_FOOTER,
) -> discord.Embed:
    """Create a Yellow (0xF1C40F) embed for neutral prompts, toggles, etc."""
    return _make_embed(title, description, COLOR_NEUTRAL, footer=footer)

"""Centralized emoji registry and lookup helpers for Dhwani."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import discord

EMOJI_FALLBACKS: dict[str, str] = {
    "fun_gay": "🏳️‍🌈",
    "fun_lesbian": "💞",
    "fun_pp": "🍆",
    "fun_ship": "💘",
    "fun_quote": "💬",
    "ruler": "📏",
    "mod_fun": "🎉",
    "mus_autoplay": "♾️",
    "mus_filter": "🎛️",
    "mus_clear": "🧹",
    "mus_loop_track": "🔂",
    "mus_loop_queue": "🔁",
    "mus_owner": "👑",
    "mus_vote": "🗳️",
    "mus_dc": "🔌",
}


def get_emoji(
    key: str,
    *,
    guild: discord.Guild | None = None,
    default: str = "",
) -> str:
    """Return a configured custom guild emoji if present, otherwise its Unicode fallback."""
    if guild is not None:
        custom = next(
            (e for e in guild.emojis if e.available and e.name.lower() == key.lower()),
            None,
        )
        if custom is not None:
            return str(custom)
    return EMOJI_FALLBACKS.get(key, default)

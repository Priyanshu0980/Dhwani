"""Centralized ``dw_*`` Application Emoji registry, sync, and lookup helpers for Dhwani."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from discord.ext import commands

logger = logging.getLogger("dhwani.emojis")

EMOJI_FALLBACKS: dict[str, str] = {
    # Core Dhwani branding & status icons
    "dw_logo": "🪔",
    "dw_success": "✅",
    "dw_error": "❌",
    "dw_warn": "⚠️",
    "dw_info": "ℹ️",
    "dw_shield": "🛡️",
    "dw_case": "📁",
    "dw_dot": "•",
    "dw_ping": "🏓",
    # Music module
    "dw_music_now_playing": "🎵",
    "dw_music_play": "▶️",
    "dw_music_pause": "⏸️",
    "dw_music_resume": "▶️",
    "dw_music_stop": "⏹️",
    "dw_music_skip": "⏭️",
    "dw_music_queue": "📜",
    "dw_music_loop_track": "🔂",
    "dw_music_loop_queue": "🔁",
    "dw_music_loop_reset": "🔁",
    "dw_music_shuffle": "🔀",
    "dw_music_autoplay": "♾️",
    "dw_music_filter": "🎛️",
    "dw_music_clear": "🧹",
    "dw_music_add": "➕",
    "dw_music_remove": "➖",
    "dw_music_join": "🔊",
    "dw_music_dc": "🔌",
    "dw_music_247": "🕒",
    "dw_music_owner": "👑",
    "dw_mus_vote_up": "👍",
    "dw_mus_vote_down": "👎",
    # TempVoice module
    "dw_tempvoice_hub": "🎙️",
    "dw_tempvoice_name": "✏️",
    "dw_tempvoice_limit": "👥",
    "dw_tempvoice_privacy": "🔒",
    "dw_tempvoice_lock": "🔒",
    "dw_tempvoice_unlock": "🔓",
    "dw_tempvoice_visible": "👁️",
    "dw_tempvoice_invisible": "👻",
    "dw_tempvoice_waiting": "⏳",
    "dw_tempvoice_chat": "💬",
    "dw_tempvoice_trust": "✅",
    "dw_tempvoice_untrust": "❎",
    "dw_tempvoice_invite": "📩",
    "dw_tempvoice_kick": "🥾",
    "dw_tempvoice_region": "🌐",
    "dw_tempvoice_block": "⛔",
    "dw_tempvoice_unblock": "🔓",
    "dw_tempvoice_claim": "👑",
    "dw_tempvoice_transfer": "🔁",
    "dw_tempvoice_delete": "🗑️",
    "dw_tempvoice_join": "📥",
    "dw_tempvoice_leave": "📤",
    # Help & module categories
    "dw_module_setup": "🛠️",
    "dw_module_config": "⚙️",
    "dw_module_roles": "🎭",
    "dw_module_chatmod": "🛡️",
    "dw_module_vc": "🔊",
    "dw_module_tempvoice": "🎙️",
    "dw_module_music": "🎵",
    "dw_module_ai": "🤖",
    "dw_module_branding": "🎨",
    "dw_module_fun": "🎉",
    "dw_module_utility": "🔧",
    # Chat moderation module
    "dw_mod_warn": "⚠️",
    "dw_mod_unwarn": "✅",
    "dw_mod_mute": "🔇",
    "dw_mod_unmute": "🔊",
    "dw_mod_jail": "🔒",
    "dw_mod_unjail": "🔓",
    "dw_mod_purge": "🧹",
    "dw_mod_cases": "📋",
    "dw_mod_lock": "🔐",
    "dw_mod_unlock": "🔓",
    # Voice moderation module
    "dw_voice_req": "🚪",
    "dw_voice_inv": "📩",
    "dw_voice_pull": "🧲",
    "dw_voice_drag": "➡️",
    "dw_voice_dc": "🔌",
    "dw_voice_mute": "🔇",
    "dw_voice_unmute": "🎙️",
    "dw_voice_deaf": "🙉",
    "dw_voice_undeaf": "👂",
    "dw_voice_ban": "⛔",
    "dw_voice_unban": "✅",
    "dw_voice_bomb": "💣",
    # Fun module
    "dw_fun_gay": "🏳️‍🌈",
    "dw_fun_lesbian": "💞",
    "dw_fun_pp": "🍆",
    "dw_fun_ruler": "📏",
    "dw_fun_ship": "💘",
    "dw_fun_quote": "💬",
}

# Maps legacy key names still referenced by older cogs onto standardized dw_* keys.
_KEY_ALIASES: dict[str, str] = {
    "fun_gay": "dw_fun_gay",
    "fun_lesbian": "dw_fun_lesbian",
    "fun_pp": "dw_fun_pp",
    "fun_ship": "dw_fun_ship",
    "fun_quote": "dw_fun_quote",
    "ruler": "dw_fun_ruler",
    "mod_fun": "dw_module_fun",
    "mus_autoplay": "dw_music_autoplay",
    "mus_filter": "dw_music_filter",
    "mus_clear": "dw_music_clear",
    "mus_loop_track": "dw_music_loop_track",
    "mus_loop_queue": "dw_music_loop_queue",
    "mus_owner": "dw_music_owner",
    "mus_dc": "dw_music_dc",
}

# Live cache of Application Emojis starting with "dw_" (name -> "<:name:id>" / "<a:name:id>").
APP_EMOJIS: dict[str, str] = {}
APP_EMOJI_OBJECTS: dict[str, discord.Emoji] = {}
_HAS_SYNCED_ONCE: bool = False
_SYNC_HOOKS: list[Callable[[], None]] = []


def has_synced_application_emojis() -> bool:
    """Return True once ``sync_application_emojis`` has completed at least once."""
    return _HAS_SYNCED_ONCE


def register_emoji_sync_hook(callback: Callable[[], None]) -> None:
    """Register a callback invoked whenever application emojis are re-synced."""
    if callback not in _SYNC_HOOKS:
        _SYNC_HOOKS.append(callback)


def get_synced_emoji_objects() -> dict[str, discord.Emoji]:
    """Return a shallow snapshot of synced ``dw_*`` Emoji objects."""
    return dict(APP_EMOJI_OBJECTS)


def _canonical_key(key: str) -> str:
    clean = key.strip()
    return _KEY_ALIASES.get(clean, clean)


async def sync_application_emojis(bot: commands.Bot) -> int:
    """Fetch Discord Application Emojis and cache every ``dw_*`` entry cleanly."""
    global _HAS_SYNCED_ONCE
    fetched = await bot.fetch_application_emojis()
    synced: dict[str, str] = {}
    synced_objects: dict[str, discord.Emoji] = {}
    for emoji in fetched:
        if emoji.name.startswith("dw_"):
            synced[emoji.name] = str(emoji)
            synced_objects[emoji.name] = emoji

    APP_EMOJIS.clear()
    APP_EMOJIS.update(synced)
    APP_EMOJI_OBJECTS.clear()
    APP_EMOJI_OBJECTS.update(synced_objects)
    _HAS_SYNCED_ONCE = True
    for hook in _SYNC_HOOKS:
        try:
            hook()
        except Exception:
            logger.debug("Emoji sync hook failed.", exc_info=True)
    logger.info("Synced %d dw_* application emoji(s).", len(APP_EMOJIS))
    return len(APP_EMOJIS)


def e(key: str, default: str = "") -> str:
    """Return synced custom ``dw_*`` Application Emoji if present, else Unicode fallback."""
    canonical = _canonical_key(key)
    synced = APP_EMOJIS.get(canonical)
    if synced is not None:
        return synced
    return EMOJI_FALLBACKS.get(canonical, default)


def partial_emoji(key: str) -> discord.PartialEmoji | str:
    """Return a ``discord.PartialEmoji`` for UI buttons/selects, or Unicode fallback string."""
    raw = e(key)
    match = re.fullmatch(r"<(a?):([A-Za-z0-9_~]+):(\d+)>", raw)
    if match:
        animated_flag, name, eid = match.groups()
        return discord.PartialEmoji(name=name, id=int(eid), animated=bool(animated_flag))
    if raw.startswith("<") and raw.endswith(">"):
        return discord.PartialEmoji.from_str(raw)
    return raw


def get_emoji(
    key: str,
    *,
    guild: discord.Guild | None = None,
    default: str = "",
) -> str:
    """Return synced Application Emoji, optional matching guild emoji, or Unicode fallback."""
    canonical = _canonical_key(key)
    synced = APP_EMOJIS.get(canonical)
    if synced is not None:
        return synced
    if guild is not None:
        target_names = {canonical.lower(), key.lower()}
        custom = next(
            (em for em in guild.emojis if em.available and em.name.lower() in target_names),
            None,
        )
        if custom is not None:
            return str(custom)
    return EMOJI_FALLBACKS.get(canonical, default)

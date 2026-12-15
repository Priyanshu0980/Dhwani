"""Compact audit logging hooks for Dhwani (#punishments and #modlogs)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Sequence

import discord

from utils.embeds import send_error, send_info, send_success

if TYPE_CHECKING:
    from database import Database

logger = logging.getLogger("dhwani.logging_hooks")

_logging_db: Database | None = None

_PUNISHMENT_LIFT_ACTIONS = frozenset(
    {
        "unwarn",
        "unmute",
        "unjail",
        "vcunmute",
        "vcundeaf",
        "vcunban",
        "auto-unmute",
        "auto-undeaf",
    }
)
_PUNISHMENT_ACTIONS = frozenset(
    {
        "warn",
        "unwarn",
        "mute",
        "unmute",
        "jail",
        "unjail",
        "auto-jail",
        "vcmute",
        "vcunmute",
        "vcdeaf",
        "vcundeaf",
        "vcban",
        "vcunban",
        "vcdc",
        "vcbomb",
        "auto-unmute",
        "auto-undeaf",
    }
)


def register_logging_db(db: Database | None) -> None:
    """Register the active Database instance for audit logging."""
    global _logging_db
    _logging_db = db


def _format_target(target: discord.abc.User | discord.abc.GuildChannel | None) -> str:
    if target is None:
        return "N/A"
    mention = getattr(target, "mention", None)
    tid = getattr(target, "id", None)
    if mention and tid:
        return f"{mention} (`{tid}`)"
    return f"`{tid}`" if tid else str(target)


async def _resolve_mod_log_channel(
    guild: discord.Guild, db: Database | None
) -> discord.abc.Messageable | None:
    active_db = db or _logging_db
    if active_db is None:
        return None
    channel_id = await active_db.get_mod_log_channel_id(guild.id)
    if channel_id is None:
        channel_id = await active_db.get_role_log_channel_id(guild.id)
    if channel_id is None:
        return None
    channel = guild.get_channel(channel_id)
    return channel if isinstance(channel, discord.abc.Messageable) else None


async def _resolve_punishment_log_channel(
    guild: discord.Guild, db: Database | None
) -> discord.abc.Messageable | None:
    active_db = db or _logging_db
    if active_db is None:
        return None
    channel_id = await active_db.get_punishment_log_channel_id(guild.id)
    if channel_id is None:
        return None
    channel = guild.get_channel(channel_id)
    return channel if isinstance(channel, discord.abc.Messageable) else None


async def log_role_action(
    guild: discord.Guild,
    actor: discord.Member,
    target: discord.Member,
    added_roles: Sequence[discord.Role],
    removed_roles: Sequence[discord.Role],
    source_command: str,
    *,
    db: Database | None = None,
) -> None:
    """Send a compact Blue card to mod_log_channel_id when roles change."""
    if not added_roles and not removed_roles:
        return

    channel = await _resolve_mod_log_channel(guild, db)
    if channel is None:
        return

    lines = [
        f"**Target:** {target.mention} (`{target.id}`)",
        f"**Moderator:** {actor.mention} (`{actor.id}`)",
    ]
    if added_roles:
        lines.append("**Added:** " + ", ".join(r.mention for r in added_roles))
    if removed_roles:
        lines.append("**Removed:** " + ", ".join(r.mention for r in removed_roles))

    try:
        await send_info(
            channel,
            f"Role Update • `{source_command}`",
            "\n".join(lines),
        )
    except discord.HTTPException:
        logger.debug(
            "Could not send role audit log in guild %s.",
            guild.id,
            exc_info=True,
        )


async def log_nick_action(
    guild: discord.Guild,
    actor: discord.Member,
    target: discord.Member,
    old_nick: str | None,
    new_nick: str | None,
    *,
    db: Database | None = None,
) -> None:
    """Send a compact nickname change log card to mod_log_channel_id."""
    channel = await _resolve_mod_log_channel(guild, db)
    if channel is None:
        return

    before_label = f"`{old_nick}`" if old_nick else f"`{target.name}`"
    after_label = f"`{new_nick}`" if new_nick else f"`{target.name}` *(reset)*"
    desc = "\n".join(
        [
            f"**Target:** {target.mention} (`{target.id}`)",
            f"**Moderator:** {actor.mention} (`{actor.id}`)",
            f"**Nickname:** {before_label} -> {after_label}",
        ]
    )
    try:
        await send_info(channel, "Nickname Updated", desc)
    except discord.HTTPException:
        logger.debug(
            "Could not send nickname log in guild %s.",
            guild.id,
            exc_info=True,
        )


async def _send_punishment_card(
    guild: discord.Guild,
    *,
    module: str,
    action: str,
    actor: discord.abc.User,
    target: discord.abc.User | discord.abc.GuildChannel | None,
    case_id: str | None = None,
    duration: str | None = None,
    details: str = "",
    db: Database | None = None,
) -> None:
    is_punishment = bool(case_id) or action.lower() in _PUNISHMENT_ACTIONS
    channel = (
        await _resolve_punishment_log_channel(guild, db)
        if is_punishment
        else await _resolve_mod_log_channel(guild, db)
    )
    if channel is None:
        return

    meta = [f"**Action:** `{action.upper()}`"]
    if duration:
        meta.append(f"**Duration:** `{duration}`")
    if case_id:
        meta.append(f"**Case:** `{case_id}`")

    lines = [
        f"**Target:** {_format_target(target)}",
        f"**Moderator:** {actor.mention} (`{actor.id}`)",
        " • ".join(meta),
    ]
    if details:
        lines.append(f"**Reason / Details:** {details[:250]}")

    sender = (
        send_success
        if action.lower() in _PUNISHMENT_LIFT_ACTIONS
        else (send_error if is_punishment else send_info)
    )
    title = (
        f"{module} • {action.upper()}"
        if is_punishment
        else f"Mod Log • {action.upper()}"
    )
    try:
        await sender(channel, title, "\n".join(lines))
    except discord.HTTPException:
        logger.debug(
            "Could not send %s log card for action %s in guild %s.",
            module,
            action,
            guild.id,
            exc_info=True,
        )


async def log_vc_action(
    guild: discord.Guild,
    action: str,
    actor: discord.Member | discord.ClientUser,
    target: discord.Member | discord.abc.GuildChannel | None = None,
    details: str = "",
    *,
    case_id: str | None = None,
    duration: str | None = None,
    db: Database | None = None,
) -> None:
    """Persist executed VC command to vc_command_logs and deliver to punishment_log_channel_id."""
    target_id = getattr(target, "id", None)
    active_db = db or _logging_db
    if active_db is not None:
        try:
            await active_db.add_vc_command_log(
                guild_id=guild.id,
                command_name=action,
                actor_id=actor.id,
                target_id=target_id,
                details=details,
            )
        except Exception:
            logger.debug(
                "Could not persist vc_command_logs entry for action %s in guild %s.",
                action,
                guild.id,
                exc_info=True,
            )

    logger.debug(
        "VC action hook | guild=%s case=%s action=%s actor=%s target=%s details=%s",
        guild.id,
        case_id,
        action,
        actor.id,
        target_id,
        details,
    )
    if case_id or action.lower() in _PUNISHMENT_ACTIONS:
        await _send_punishment_card(
            guild,
            module="VC Mod",
            action=action,
            actor=actor,
            target=target,
            case_id=case_id,
            duration=duration,
            details=details,
            db=active_db,
        )


async def log_chat_mod_action(
    guild: discord.Guild,
    action: str,
    actor: discord.Member | discord.ClientUser,
    target: discord.Member | discord.abc.GuildChannel | None = None,
    details: str = "",
    *,
    case_id: str | None = None,
    duration: str | None = None,
    db: Database | None = None,
) -> None:
    """Deliver compact chat moderation logs to #punishments (or #modlogs for purge/lock)."""
    target_id = getattr(target, "id", None)
    logger.debug(
        "Chat mod action hook | guild=%s case=%s action=%s actor=%s target=%s details=%s",
        guild.id,
        case_id,
        action,
        actor.id,
        target_id,
        details,
    )
    await _send_punishment_card(
        guild,
        module="Chat Mod",
        action=action,
        actor=actor,
        target=target,
        case_id=case_id,
        duration=duration,
        details=details,
        db=db,
    )


async def log_mod_notice(
    guild: discord.Guild,
    title: str,
    description: str,
    *,
    is_warning: bool = False,
    db: Database | None = None,
) -> None:
    """Send a compact notice/warning card to mod_log_channel_id (falling back to punishment log)."""
    channel = await _resolve_mod_log_channel(guild, db)
    if channel is None:
        channel = await _resolve_punishment_log_channel(guild, db)
    if channel is None:
        return
    try:
        if is_warning:
            await send_error(channel, title, description)
        else:
            await send_info(channel, title, description)
    except discord.HTTPException:
        logger.debug("Could not send mod notice in guild %s.", guild.id)

"""Future-proof role audit logging hook for Dhwani."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Sequence

import discord

from utils.embeds import send_info

if TYPE_CHECKING:
    from database import Database

logger = logging.getLogger("dhwani.logging_hooks")

_logging_db: Database | None = None


def register_logging_db(db: Database | None) -> None:
    """Register the active Database instance for role audit logging."""
    global _logging_db
    _logging_db = db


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
    """Send a Blue audit card to role_log_channel_id if configured; otherwise no-op."""
    if not added_roles and not removed_roles:
        return

    active_db = db or _logging_db
    if active_db is None:
        return

    channel_id = await active_db.get_role_log_channel_id(guild.id)
    if channel_id is None:
        return

    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.abc.Messageable):
        return

    fields: list[tuple[str, str]] = [
        ("Actor", f"{actor.mention} (`{actor.id}`)"),
        ("Target", f"{target.mention} (`{target.id}`)"),
        ("Command", f"`{source_command}`"),
    ]
    if added_roles:
        fields.append(("Added Roles", ", ".join(r.mention for r in added_roles)))
    if removed_roles:
        fields.append(("Removed Roles", ", ".join(r.mention for r in removed_roles)))

    try:
        await send_info(
            channel,
            "Role Action Logged",
            f"Updated roles for {target.mention} in **{guild.name}**.",
            fields=fields,
            footer="Dhwani • Role Audit Log",
        )
    except discord.HTTPException:
        logger.debug(
            "Could not send role audit log to channel %s in guild %s.",
            channel_id,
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
    db: Database | None = None,
) -> None:
    """Persist executed VC command to vc_command_logs and serve as future Discord log hook."""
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
        "VC action hook | guild=%s action=%s actor=%s target=%s details=%s",
        guild.id,
        action,
        actor.id,
        target_id,
        details,
    )


async def log_chat_mod_action(
    guild: discord.Guild,
    action: str,
    actor: discord.Member | discord.ClientUser,
    target: discord.Member | discord.abc.GuildChannel | None = None,
    details: str = "",
) -> None:
    """Future-proof logging hook called after every chat moderation action."""
    target_id = getattr(target, "id", None)
    logger.debug(
        "Chat mod action hook | guild=%s action=%s actor=%s target=%s details=%s",
        guild.id,
        action,
        actor.id,
        target_id,
        details,
    )

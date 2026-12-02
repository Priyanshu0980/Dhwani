"""Authorization and role-safety helpers for multi-server Dhwani commands."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from main import ShaantiNivasBot

DANGEROUS_PERMISSIONS: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "ban_members",
    "kick_members",
    "manage_webhooks",
)


async def is_server_or_bot_owner(
    bot: ShaantiNivasBot, guild: discord.Guild, user: discord.abc.User
) -> bool:
    """Return True if the user is the Discord server owner or the bot owner."""
    if guild.owner_id == user.id:
        return True
    return await bot.is_owner(user)


async def is_bot_admin(
    bot: ShaantiNivasBot, guild: discord.Guild, user: discord.abc.User
) -> bool:
    """Return True if the user is Server Owner, Bot Owner, or a configured Bot Admin."""
    if await is_server_or_bot_owner(bot, guild, user):
        return True
    return await bot.db.is_bot_admin(guild.id, user.id)


async def is_staff_member(
    bot: ShaantiNivasBot, guild: discord.Guild, member: discord.Member
) -> bool:
    """Return True if the member is Bot Admin/Owner or holds a configured staff role."""
    if await is_bot_admin(bot, guild, member):
        return True
    staff_role_ids = set(await bot.db.get_staff_roles(guild.id))
    if not staff_role_ids:
        return False
    return bool({r.id for r in member.roles} & staff_role_ids)


def check_perk_role_safety(
    guild: discord.Guild, role: discord.Role
) -> tuple[bool, str | None]:
    """Validate that a role is safe and within Dhwani's hierarchy to bind/assign."""
    if role.is_default() or role.managed:
        return False, "Managed or `@everyone` roles cannot be assigned."

    if guild.me.top_role <= role:
        return (
            False,
            f"{role.mention} is higher than or equal to Dhwani's highest role ({guild.me.top_role.mention}).",
        )

    flagged = [
        perm_name
        for perm_name in DANGEROUS_PERMISSIONS
        if getattr(role.permissions, perm_name, False)
    ]
    if flagged:
        formatted = ", ".join(p.replace("_", " ").title() for p in flagged)
        return (
            False,
            f"{role.mention} has dangerous permission(s): {formatted}.",
        )

    return True, None

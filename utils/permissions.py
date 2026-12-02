"""Tiered authorization and role-safety helpers for multi-server Dhwani commands."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from database import PerkRoleEntry
    from main import DhwaniBot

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
    bot: DhwaniBot, guild: discord.Guild, user: discord.abc.User
) -> bool:
    """Return True if the user is the Discord server owner or the bot owner."""
    if guild.owner_id == user.id:
        return True
    return await bot.is_owner(user)


def is_server_admin_or_owner(
    guild: discord.Guild, user: discord.abc.User
) -> bool:
    """Return True if the user is the Server Owner or has Discord Administrator permission."""
    if guild.owner_id == user.id:
        return True
    return isinstance(user, discord.Member) and user.guild_permissions.administrator


async def is_bot_admin(
    bot: DhwaniBot, guild: discord.Guild, user: discord.abc.User
) -> bool:
    """Return True if the user is Server Owner, Bot Owner, or a configured Bot Admin."""
    if await is_server_or_bot_owner(bot, guild, user):
        return True
    return await bot.db.is_bot_admin(guild.id, user.id)


async def is_management_member(
    bot: DhwaniBot, guild: discord.Guild, member: discord.Member
) -> bool:
    """Return True if member is Owner, Bot Admin, or holds a Management role."""
    if await is_bot_admin(bot, guild, member):
        return True
    mgmt_ids = set(await bot.db.get_management_roles(guild.id))
    if not mgmt_ids:
        return False
    return bool({r.id for r in member.roles} & mgmt_ids)


async def is_staff_member(
    bot: DhwaniBot, guild: discord.Guild, member: discord.Member
) -> bool:
    """Return True if member is Management+ or holds a configured Staff role."""
    if await is_management_member(bot, guild, member):
        return True
    staff_ids = set(await bot.db.get_staff_roles(guild.id))
    if not staff_ids:
        return False
    return bool({r.id for r in member.roles} & staff_ids)


async def can_assign_perk(
    bot: DhwaniBot,
    guild: discord.Guild,
    member: discord.Member,
    perk: PerkRoleEntry,
) -> bool:
    """Return True if member's tier/staff role allows assigning this bound perk."""
    if await is_management_member(bot, guild, member):
        return True

    member_role_ids = {r.id for r in member.roles}
    staff_ids = set(await bot.db.get_staff_roles(guild.id))
    held_staff = member_role_ids & staff_ids
    if not held_staff:
        return False

    if perk.staff_role_id is None:
        return True
    return perk.staff_role_id in held_staff


def check_perk_role_safety(
    guild: discord.Guild, role: discord.Role
) -> tuple[bool, str | None]:
    """Validate that a role is safe and within Dhwani's hierarchy to bind/assign."""
    if role.is_default() or role.managed:
        return False, "Managed or `@everyone` roles cannot be added."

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

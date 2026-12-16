"""Tiered authorization, hierarchy, and role-safety helpers for Dhwani."""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable

import discord

if TYPE_CHECKING:
    from database import BoundRoleEntry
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


async def is_owner_or_server_admin(
    bot: DhwaniBot, guild: discord.Guild, user: discord.abc.User
) -> bool:
    """Return True if user is Server Owner, Bot Owner, or Server Administrator."""
    if is_server_admin_or_owner(guild, user):
        return True
    return await bot.is_owner(user)


async def is_bot_admin(
    bot: DhwaniBot, guild: discord.Guild, user: discord.abc.User
) -> bool:
    """Return True if user is Owner, Server Administrator, or a configured Bot Admin."""
    if await is_owner_or_server_admin(bot, guild, user):
        return True
    return await bot.db.is_bot_admin(guild.id, user.id)


async def is_management_member(
    bot: DhwaniBot, guild: discord.Guild, member: discord.Member
) -> bool:
    """Return True if member is Owner, Server Admin, or holds a Management role."""
    if await is_owner_or_server_admin(bot, guild, member):
        return True
    mgmt_ids = set(await bot.db.get_management_roles(guild.id))
    if not mgmt_ids:
        return False
    return bool({r.id for r in member.roles} & mgmt_ids)


async def get_member_mod_role_ids(
    bot: DhwaniBot, guild: discord.Guild, member: discord.Member
) -> set[int]:
    """Return the subset of configured Mod role IDs held by member."""
    mod_entries = await bot.db.get_mod_roles(guild.id)
    mod_ids = {entry.role_id for entry in mod_entries}
    if not mod_ids:
        return set()
    return {r.id for r in member.roles} & mod_ids


async def is_staff_member(
    bot: DhwaniBot, guild: discord.Guild, member: discord.Member
) -> bool:
    """Return True if member is Management+ or holds a configured Mod role."""
    if await is_management_member(bot, guild, member):
        return True
    return bool(await get_member_mod_role_ids(bot, guild, member))


async def is_vc_mod_member(
    bot: DhwaniBot, guild: discord.Guild, member: discord.Member
) -> bool:
    """Return True if member is Owner, Admin, Management, or holds a VC Mod role."""
    if await is_management_member(bot, guild, member):
        return True
    vc_mod_ids = set(await bot.db.get_vc_mod_roles(guild.id))
    if not vc_mod_ids:
        return False
    return bool({r.id for r in member.roles} & vc_mod_ids)


async def is_chat_mod_member(
    bot: DhwaniBot, guild: discord.Guild, member: discord.Member
) -> bool:
    """Return True if member is Owner, Admin, Management, or holds a Chat Mod role."""
    if await is_management_member(bot, guild, member):
        return True
    chat_mod_ids = set(await bot.db.get_chat_mod_roles(guild.id))
    if not chat_mod_ids:
        return False
    return bool({r.id for r in member.roles} & chat_mod_ids)


async def is_any_mod_member(
    bot: DhwaniBot, guild: discord.Guild, member: discord.Member
) -> bool:
    """Return True if member is Owner, Admin, Management, or holds any configured Mod role."""
    if await is_management_member(bot, guild, member):
        return True
    member_role_ids = {r.id for r in member.roles}
    if await get_member_mod_role_ids(bot, guild, member):
        return True
    vc_mod_ids = set(await bot.db.get_vc_mod_roles(guild.id))
    if member_role_ids & vc_mod_ids:
        return True
    chat_mod_ids = set(await bot.db.get_chat_mod_roles(guild.id))
    return bool(member_role_ids & chat_mod_ids)


ROLE_HIERARCHY_FIX_MSG = (
    "I don't have permission to manage that role. "
    "Open **Server Settings → Roles** and drag **Dhwani** above the target role."
)
NOT_FOUND_FIX_MSG = (
    "That channel, role, or message no longer exists. "
    "Re-select a valid one or re-run `/config`."
)


def check_manageable_role(
    guild: discord.Guild, role: discord.Role
) -> tuple[bool, str]:
    """Validate that *role* is assignable by Dhwani and return an exact fix step on failure."""
    if role.is_default():
        return False, "The `@everyone` role cannot be assigned or managed."
    if role.managed:
        return (
            False,
            "Bot or booster integration roles (`managed` roles) cannot be assigned manually.",
        )
    bot_member = guild.me
    if bot_member is None or role >= bot_member.top_role:
        return False, ROLE_HIERARCHY_FIX_MSG
    return True, ""


def check_perk_role_safety(
    guild: discord.Guild, role: discord.Role
) -> tuple[bool, str | None]:
    """Validate that a role is safe and strictly below Dhwani's highest role."""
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


def validate_assignable_role(
    guild: discord.Guild, role: discord.Role
) -> tuple[bool, str]:
    """Ensure *role* is safe and below Dhwani's hierarchy (rejects @everyone, managed, and dangerous perms)."""
    ok_manage, manage_err = check_manageable_role(guild, role)
    if not ok_manage:
        return False, manage_err
    ok_safe, safe_err = check_perk_role_safety(guild, role)
    if not ok_safe:
        return False, safe_err or "This role has dangerous permissions and cannot be self-assigned."
    return True, ""


def validate_management_hierarchy(
    guild: discord.Guild,
    role: discord.Role,
    mod_entries: Iterable[BoundRoleEntry],
    binded_entries: Iterable[BoundRoleEntry],
) -> tuple[bool, str | None]:
    """Management roles must sit strictly above all Mod and Binded roles."""
    for entry in mod_entries:
        mod_role = guild.get_role(entry.role_id)
        if mod_role and role.position <= mod_role.position:
            return (
                False,
                f"Management role {role.mention} must be positioned strictly **above** Mod role {mod_role.mention}.",
            )
    for entry in binded_entries:
        binded_role = guild.get_role(entry.role_id)
        if binded_role and role.position <= binded_role.position:
            return (
                False,
                f"Management role {role.mention} must be positioned strictly **above** Binded role {binded_role.mention}.",
            )
    return True, None


def validate_assignable_role(
    guild: discord.Guild, role: discord.Role
) -> tuple[bool, str]:
    """Ensure *role* is safe and below Dhwani's hierarchy (rejects @everyone, managed, and dangerous perms)."""
    ok_manage, manage_err = check_manageable_role(guild, role)
    if not ok_manage:
        return False, manage_err
    ok_safe, safe_err = check_perk_role_safety(guild, role)
    if not ok_safe:
        return False, safe_err or "This role has dangerous permissions and cannot be self-assigned."
    return True, ""


def validate_mod_hierarchy(
    guild: discord.Guild,
    role: discord.Role,
    mgmt_role_ids: Iterable[int],
    binded_entries: Iterable[BoundRoleEntry],
) -> tuple[bool, str | None]:
    """Mod roles must sit strictly below Management roles and above Binded roles."""
    for rid in mgmt_role_ids:
        mgmt_role = guild.get_role(rid)
        if mgmt_role and role.position >= mgmt_role.position:
            return (
                False,
                f"Mod role {role.mention} must be positioned strictly **below** Management role {mgmt_role.mention}.",
            )
    for entry in binded_entries:
        binded_role = guild.get_role(entry.role_id)
        if binded_role and role.position <= binded_role.position:
            return (
                False,
                f"Mod role {role.mention} must be positioned strictly **above** Binded role {binded_role.mention}.",
            )
    return True, None


def validate_assignable_role(
    guild: discord.Guild, role: discord.Role
) -> tuple[bool, str]:
    """Ensure *role* is safe and below Dhwani's hierarchy (rejects @everyone, managed, and dangerous perms)."""
    ok_manage, manage_err = check_manageable_role(guild, role)
    if not ok_manage:
        return False, manage_err
    ok_safe, safe_err = check_perk_role_safety(guild, role)
    if not ok_safe:
        return False, safe_err or "This role has dangerous permissions and cannot be self-assigned."
    return True, ""


def validate_binded_hierarchy(
    guild: discord.Guild,
    role: discord.Role,
    mgmt_role_ids: Iterable[int],
    mod_entries: Iterable[BoundRoleEntry],
) -> tuple[bool, str | None]:
    """Binded roles must sit strictly below all Management and Mod roles."""
    for rid in mgmt_role_ids:
        mgmt_role = guild.get_role(rid)
        if mgmt_role and role.position >= mgmt_role.position:
            return (
                False,
                f"Binded role {role.mention} must be positioned strictly **below** Management role {mgmt_role.mention}.",
            )
    for entry in mod_entries:
        mod_role = guild.get_role(entry.role_id)
        if mod_role and role.position >= mod_role.position:
            return (
                False,
                f"Binded role {role.mention} must be positioned strictly **below** Mod role {mod_role.mention}.",
            )
    return True, None


def validate_assignable_role(
    guild: discord.Guild, role: discord.Role
) -> tuple[bool, str]:
    """Ensure *role* is safe and below Dhwani's hierarchy (rejects @everyone, managed, and dangerous perms)."""
    ok_manage, manage_err = check_manageable_role(guild, role)
    if not ok_manage:
        return False, manage_err
    ok_safe, safe_err = check_perk_role_safety(guild, role)
    if not ok_safe:
        return False, safe_err or "This role has dangerous permissions and cannot be self-assigned."
    return True, ""

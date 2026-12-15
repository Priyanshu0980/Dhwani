"""Two-tier server-member converters for optional and mandatory command targets.

- ``StrictMember``: Optional target parameters. Accepts ONLY ``@mention`` or numeric
  ``user_id`` (15–21 digits). Rejects plain text usernames by immediately raising
  ``commands.MemberNotFound`` so trailing optional parameters never fall back silently
  to ``ctx.author`` when the user intended another person.
- ``FlexibleMember``: Mandatory target parameters. Accepts ``@mention``, numeric
  ``user_id``, or a server ``username`` / ``display_name`` (case-insensitive exact,
  display/global-name exact, and prefix matching, with ``guild.query_members`` fallback).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from utils.permissions import check_manageable_role  # noqa: F401

logger = logging.getLogger("dhwani.resolvers")

_MENTION_RE = re.compile(r"^<@!?(\d{15,21})>$")
_NUMERIC_ID_RE = re.compile(r"^\d{15,21}$")


def extract_explicit_member_id(argument: str) -> int | None:
    """Return the numeric user ID if *argument* is a ``@mention`` or raw 15–21 digit ID."""
    text = argument.strip()
    if not text:
        return None
    mention_match = _MENTION_RE.fullmatch(text)
    if mention_match is not None:
        return int(mention_match.group(1))
    if _NUMERIC_ID_RE.fullmatch(text):
        return int(text)
    return None


async def fetch_member_by_id(
    guild: discord.Guild, member_id: int
) -> discord.Member | None:
    """Look up a member in *guild* cache, falling back to an API fetch."""
    member = guild.get_member(member_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(member_id)
    except (discord.NotFound, discord.HTTPException):
        return None


def match_member_in_list(
    members: Iterable[discord.Member], query_lower: str
) -> discord.Member | None:
    """Match a member case-insensitively by username, global/display name, or prefix."""
    member_list = list(members)
    for m in member_list:
        if m.name.lower() == query_lower:
            return m
    for m in member_list:
        global_name = (m.global_name or "").lower()
        if global_name == query_lower or m.display_name.lower() == query_lower:
            return m
    for m in member_list:
        if m.name.lower().startswith(query_lower) or m.display_name.lower().startswith(
            query_lower
        ):
            return m
    return None


class StrictMember(app_commands.Transformer, commands.Converter[discord.Member]):
    """Resolver accepting ONLY ``@mention`` or numeric ``user_id`` in the current server.

    Use as ``member: StrictMember = None`` on optional-target hybrid commands (instead of
    ``Optional[StrictMember]``), because ``discord.py`` catches ``CommandError`` inside
    ``Union[..., None]`` and would silently convert bad text to ``None``.
    """

    @property
    def type(self) -> discord.AppCommandOptionType:
        return discord.AppCommandOptionType.user

    @classmethod
    async def resolve(
        cls, guild: discord.Guild, argument: str
    ) -> discord.Member:
        """Resolve *argument* to a guild member via ``@mention`` or numeric ID only."""
        uid = extract_explicit_member_id(argument)
        if uid is None:
            raise commands.MemberNotFound(argument)
        member = await fetch_member_by_id(guild, uid)
        if member is None:
            raise commands.MemberNotFound(argument)
        return member

    async def transform(
        self,
        interaction: discord.Interaction,
        value: discord.Member | discord.User,
    ) -> discord.Member:
        if interaction.guild is None:
            raise app_commands.NoPrivateMessage()
        if isinstance(value, discord.Member):
            return value
        member = await fetch_member_by_id(interaction.guild, value.id)
        if member is None:
            raise commands.MemberNotFound(str(value.id))
        return member

    async def convert(
        self, ctx: commands.Context[Any], argument: str
    ) -> discord.Member:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return await self.resolve(ctx.guild, argument)


class FlexibleMember(StrictMember):
    """Resolver accepting ``@mention``, numeric ``user_id``, or server name/display name."""

    @classmethod
    async def resolve(
        cls, guild: discord.Guild, argument: str
    ) -> discord.Member:
        """Resolve *argument* via ID/mention first, then case-insensitive name lookup."""
        uid = extract_explicit_member_id(argument)
        if uid is not None:
            member = await fetch_member_by_id(guild, uid)
            if member is None:
                raise commands.MemberNotFound(argument)
            return member

        query = argument.strip().lstrip("@").strip()
        if not query:
            raise commands.MemberNotFound(argument)

        query_lower = query.lower()
        cached_match = match_member_in_list(guild.members, query_lower)
        if cached_match is not None:
            return cached_match

        try:
            queried = await guild.query_members(query=query, limit=5)
        except discord.HTTPException:
            logger.debug(
                "query_members failed in guild %s for query %r.",
                guild.id,
                query,
            )
            queried = []

        fetched_match = match_member_in_list(queried, query_lower)
        if fetched_match is not None:
            return fetched_match

        raise commands.MemberNotFound(argument)

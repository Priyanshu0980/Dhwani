"""Unified prefix management (?prefix add/set/remove/list)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from discord import app_commands
from discord.ext import commands

from utils.embeds import send_error, send_info, send_success
from utils.permissions import is_server_admin_or_owner

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.setup")

MAX_PREFIX_LENGTH = 10


def _validate_prefix(raw: str) -> tuple[str | None, str | None]:
    clean = raw.strip()
    if not clean:
        return None, "Prefix cannot be empty."
    if any(ch.isspace() for ch in clean):
        return None, "Prefix cannot contain spaces."
    if len(clean) > MAX_PREFIX_LENGTH:
        return None, f"Prefix cannot be longer than {MAX_PREFIX_LENGTH} characters."
    return clean, None


class SetupCog(commands.Cog, name="Setup"):
    """Unified ?prefix command group for Server Administrators."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def _require_server_admin(
        self, ctx: commands.Context[DhwaniBot]
    ) -> bool:
        if ctx.guild is None:
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return False
        if not is_server_admin_or_owner(ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only **Server Administrators** (or the **Server Owner**) can edit prefixes.",
            )
            return False
        return True

    @commands.hybrid_group(
        name="prefix",
        description="Manage custom command prefixes for this server.",
    )
    @commands.guild_only()
    async def prefix_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        """List active prefixes when invoked without a subcommand."""
        if ctx.invoked_subcommand is None:
            await self.prefix_list(ctx)

    @prefix_group.command(
        name="add",
        description="Add a custom prefix for this server (max 2 custom + '?' = 3 total).",
    )
    @app_commands.describe(prefix="Custom prefix to add (max 10 chars, no spaces).")
    async def prefix_add(
        self, ctx: commands.Context[DhwaniBot], prefix: str
    ) -> None:
        if not await self._require_server_admin(ctx) or ctx.guild is None:
            return
        clean, err = _validate_prefix(prefix)
        if err or clean is None:
            await send_error(ctx, "Invalid Prefix", err or "Invalid prefix.")
            return

        ok, msg = await self.bot.db.add_prefix(ctx.guild.id, clean)
        if ok:
            prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
            formatted = ", ".join(f"`{p}`" for p in prefixes)
            await send_success(
                ctx,
                "Prefix Added",
                f"{msg}\nActive prefixes ({len(prefixes)}/3): {formatted}",
            )
        else:
            await send_error(ctx, "Cannot Add Prefix", msg)

    @prefix_group.command(
        name="set",
        description="Replace custom prefixes with <prefix> while keeping '?' active.",
    )
    @app_commands.describe(prefix="Custom prefix to set alongside '?'.")
    async def prefix_set(
        self, ctx: commands.Context[DhwaniBot], prefix: str
    ) -> None:
        if not await self._require_server_admin(ctx) or ctx.guild is None:
            return
        clean, err = _validate_prefix(prefix)
        if err or clean is None:
            await send_error(ctx, "Invalid Prefix", err or "Invalid prefix.")
            return

        _, msg = await self.bot.db.set_custom_prefix(ctx.guild.id, clean)
        prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
        formatted = ", ".join(f"`{p}`" for p in prefixes)
        await send_success(
            ctx,
            "Prefix Updated",
            f"{msg}\nActive prefixes ({len(prefixes)}/3): {formatted}",
        )

    @prefix_group.command(
        name="remove",
        description="Remove a custom prefix (the default '?' prefix cannot be removed).",
    )
    @app_commands.describe(prefix="The custom prefix to remove.")
    async def prefix_remove(
        self, ctx: commands.Context[DhwaniBot], prefix: str
    ) -> None:
        if not await self._require_server_admin(ctx) or ctx.guild is None:
            return
        clean = prefix.strip()
        if not clean:
            await send_error(ctx, "Invalid Prefix", "Provide the prefix to remove.")
            return

        ok, msg = await self.bot.db.remove_prefix(ctx.guild.id, clean)
        if ok:
            prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
            formatted = ", ".join(f"`{p}`" for p in prefixes)
            await send_success(
                ctx,
                "Prefix Removed",
                f"{msg}\nActive prefixes ({len(prefixes)}/3): {formatted}",
            )
        else:
            await send_error(ctx, "Cannot Remove Prefix", msg)

    @prefix_group.command(
        name="list",
        description="List all active prefixes for this server.",
    )
    async def prefix_list(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_server_admin(ctx) or ctx.guild is None:
            return
        prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
        lines = [
            f"`{idx}.` `{pfx}`" + (" *(Permanent Default)*" if pfx == "?" else "")
            for idx, pfx in enumerate(prefixes, start=1)
        ]
        await send_info(
            ctx,
            f"Active Prefixes — {ctx.guild.name}",
            "\n".join(lines),
            footer=f"Dhwani • {len(prefixes)}/3 prefixes active",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register SetupCog with the bot."""
    await bot.add_cog(SetupCog(bot))

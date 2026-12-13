"""Playful server fun commands (?gay, ?lesbian, ?pp)."""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import COLOR_INFO, send_card
from utils.emojis import get_emoji

if TYPE_CHECKING:
    from main import DhwaniBot

_METER_TIERS: tuple[tuple[int, str], ...] = (
    (10, "Barely registering on the radar."),
    (35, "Just a subtle trace detected."),
    (65, "Solidly balanced energy right here."),
    (85, "Strong readings — vibes are undeniable."),
    (100, "Off the charts! Certified legend."),
)

_PP_TIERS: tuple[tuple[int, int, str], ...] = (
    (0, 0, "Scientists had to bring out an electron microscope."),
    (1, 3, "Compact, travel-sized, and aerodynamic."),
    (4, 6, "Respectable everyday carry — reliable performance."),
    (7, 9, "Serious heavyweight contender right there."),
    (10, 12, "Absolute unit — practically needs its own zip code."),
)


def _pick_tier_verdict(value: int, tiers: tuple[tuple[int, str], ...]) -> str:
    for upper_bound, verdict in tiers:
        if value <= upper_bound:
            return verdict
    return tiers[-1][1]


def _pick_pp_verdict(size: int) -> str:
    for low, high, verdict in _PP_TIERS:
        if low <= size <= high:
            return verdict
    return _PP_TIERS[-1][2]


def _render_progress_bar(pct: int, width: int = 10) -> str:
    filled = max(0, min(width, round(pct / (100 / width))))
    return ("▰" * filled) + ("▱" * (width - filled))


def _render_pp_scale(size: int) -> str:
    if size <= 0:
        return "`8D` *(microscopic)*"
    return f"`8{'=' * size}D`"


class FunCog(commands.Cog, name="Fun"):
    """Lighthearted meter and scale fun commands."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def _send_percent_meter(
        self,
        ctx: commands.Context[DhwaniBot],
        *,
        member: discord.Member | discord.User | None,
        title_label: str,
        emoji_key: str,
    ) -> None:
        target = member or ctx.author
        pct = random.randint(0, 100)
        icon = get_emoji(emoji_key, guild=ctx.guild)
        bar = _render_progress_bar(pct)
        verdict = _pick_tier_verdict(pct, _METER_TIERS)

        description = (
            f"**{target.display_name}** ({target.mention})\n"
            f"`{bar}` **{pct}%**\n"
            f"*{verdict}*"
        )
        await send_card(
            ctx,
            title=f"{icon} {title_label}",
            description=description,
            color=COLOR_INFO,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.hybrid_command(
        name="gay",
        description="Measure someone's gaydar percentage (0–100%).",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to check (defaults to yourself).")
    async def gay_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member | None = None,
    ) -> None:
        await self._send_percent_meter(
            ctx,
            member=member,
            title_label="Gay Rate",
            emoji_key="fun_gay",
        )

    @commands.hybrid_command(
        name="lesbian",
        description="Measure someone's lesbian percentage (0–100%).",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to check (defaults to yourself).")
    async def lesbian_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member | None = None,
    ) -> None:
        await self._send_percent_meter(
            ctx,
            member=member,
            title_label="Lesbian Rate",
            emoji_key="fun_lesbian",
        )

    @commands.hybrid_command(
        name="pp",
        description="Measure someone's pp size (0–12 inches).",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member to measure (defaults to yourself).")
    async def pp_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        member: discord.Member | None = None,
    ) -> None:
        target = member or ctx.author
        size = random.randint(0, 12)
        pp_icon = get_emoji("fun_pp", guild=ctx.guild)
        ruler_icon = get_emoji("ruler", guild=ctx.guild)
        unit = "inch" if size == 1 else "inches"
        scale = _render_pp_scale(size)
        verdict = _pick_pp_verdict(size)

        description = (
            f"**{target.display_name}** ({target.mention})\n"
            f"{ruler_icon} 📐 Size: **{size} {unit}**\n"
            f"{scale}\n"
            f"*{verdict}*"
        )
        await send_card(
            ctx,
            title=f"{pp_icon} PP Machine",
            description=description,
            color=COLOR_INFO,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: DhwaniBot) -> None:
    """Register FunCog with the bot."""
    await bot.add_cog(FunCog(bot))

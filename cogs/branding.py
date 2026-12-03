"""Admin-only per-server branding commands (?brand avatar/banner/bio/color/footer/reset)."""

from __future__ import annotations

import base64
import logging
import re
from typing import TYPE_CHECKING, Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from discord.http import Route

from utils.embeds import send_error, send_info, send_neutral, send_success
from utils.permissions import is_bot_admin

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.branding")

MAX_IMAGE_BYTES = 8 * 1024 * 1024
ALLOWED_IMAGE_MIMES: dict[str, str] = {
    "image/png": "image/png",
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/gif": "image/gif",
    "image/webp": "image/webp",
}
HEX_COLOR_RE = re.compile(r"^(?:#|0x)?([0-9A-Fa-f]{6})$")


class BrandingCog(commands.Cog, name="Branding"):
    """Per-guild bot profile and embed branding commands."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    async def _require_admin(self, ctx: commands.Context[DhwaniBot]) -> bool:
        if ctx.guild is None:
            await send_error(
                ctx, "Server Only", "Branding commands can only be used inside a server."
            )
            return False
        if not await is_bot_admin(self.bot, ctx.guild, ctx.author):
            await send_error(
                ctx,
                "Permission Denied",
                "Only the **Server Owner**, **Bot Admins**, or the **Bot Owner** can customize branding.",
                footer="Dhwani • Branding",
            )
            return False
        return True

    @staticmethod
    def _infer_mime(content_type: str | None, url: str) -> str | None:
        if content_type:
            base = content_type.split(";")[0].strip().lower()
            if base in ALLOWED_IMAGE_MIMES:
                return ALLOWED_IMAGE_MIMES[base]
        lower_url = url.split("?")[0].lower()
        for ext, mime in (
            (".png", "image/png"),
            (".jpg", "image/jpeg"),
            (".jpeg", "image/jpeg"),
            (".gif", "image/gif"),
            (".webp", "image/webp"),
        ):
            if lower_url.endswith(ext):
                return mime
        return None

    async def _download_as_data_uri(
        self, url: str
    ) -> tuple[str | None, str | None]:
        clean_url = url.strip()
        if not clean_url.startswith(("http://", "https://")):
            return None, "Provide a valid `http://` or `https://` image URL, or attach an image."

        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(clean_url) as resp:
                    if resp.status != 200:
                        return None, f"Failed to fetch image (HTTP {resp.status})."
                    mime = self._infer_mime(
                        resp.headers.get("Content-Type"), clean_url
                    )
                    if mime is None:
                        return (
                            None,
                            "Unsupported image format. Use PNG, JPEG, GIF, or WebP.",
                        )
                    raw = await resp.content.read(MAX_IMAGE_BYTES + 1)
                    if len(raw) > MAX_IMAGE_BYTES:
                        return None, "Image is too large (max 8 MB)."
                    if not raw:
                        return None, "Downloaded image was empty."
        except Exception as exc:
            logger.exception("Failed downloading branding image from %s", clean_url)
            return None, f"Could not download image: {exc}"

        encoded = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{encoded}", None

    async def _resolve_image_data_uri(
        self,
        ctx: commands.Context[DhwaniBot],
        image_url: str | None,
        attachment: discord.Attachment | None,
    ) -> tuple[str | None, str | None]:
        chosen_attachment = attachment or (
            ctx.message.attachments[0]
            if getattr(ctx, "message", None) and ctx.message.attachments
            else None
        )
        if chosen_attachment is not None:
            return await self._download_as_data_uri(chosen_attachment.url)
        if image_url:
            return await self._download_as_data_uri(image_url)
        return None, "Provide an image URL or attach an image file."

    async def _patch_guild_member_profile(
        self, guild_id: int, payload: dict[str, Any]
    ) -> str | None:
        """Send PATCH /guilds/{guild_id}/members/@me and return error text on failure."""
        try:
            await self.bot.http.request(
                Route("PATCH", "/guilds/{guild_id}/members/@me", guild_id=guild_id),
                json=payload,
            )
            return None
        except discord.HTTPException as exc:
            logger.exception(
                "Failed PATCH /guilds/%s/members/@me with keys %s",
                guild_id,
                list(payload.keys()),
            )
            if exc.status == 429:
                return "Discord rate-limited profile changes for this server. Wait a bit and try again."
            if exc.status == 403:
                return "Discord rejected the update (403 Forbidden). Ensure Dhwani has permission in this server."
            return f"Discord API rejected the update ({exc.status}): {exc.text or exc}"

    @commands.hybrid_group(
        name="brand",
        description="Customize Dhwani's per-server avatar, banner, bio, color, and footer.",
    )
    @commands.guild_only()
    async def brand_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.invoked_subcommand is not None or ctx.guild is None:
            return
        if not await self._require_admin(ctx):
            return

        branding = await self.bot.db.get_branding(ctx.guild.id)
        prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
        p = prefixes[0]
        color_disp = (
            f"`#{branding.accent_color:06X}`"
            if branding.accent_color is not None
            else "Default (`#3498DB` / `#F1C40F`)"
        )
        footer_disp = f"`{branding.footer_text}`" if branding.footer_text else "Default (`Dhwani`)"
        bio_disp = branding.bio or "Default"

        await send_info(
            ctx,
            f"Server Branding — {ctx.guild.name}",
            (
                f"`{p}brand avatar <url/attachment>` • `{p}brand banner <url/attachment>`\n"
                f"`{p}brand bio <text>` • `{p}brand color <hex>` • `{p}brand footer <text>`\n"
                f"`{p}brand reset`"
            ),
            fields=[
                ("Accent Color", color_disp),
                ("Footer Text", footer_disp),
                ("Server Bio", bio_disp),
            ],
            footer="Dhwani • Branding",
        )

    @brand_group.command(
        name="avatar",
        description="Set Dhwani's per-server avatar from an image URL or attachment.",
    )
    @app_commands.describe(
        url="Direct image URL (or attach an image).",
        attachment="Uploaded image file (for slash commands).",
    )
    async def brand_avatar(
        self,
        ctx: commands.Context[DhwaniBot],
        url: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        await ctx.defer()

        data_uri, err = await self._resolve_image_data_uri(ctx, url, attachment)
        if err or not data_uri:
            await send_error(
                ctx, "Invalid Avatar", err or "Invalid image.", footer="Dhwani • Branding"
            )
            return

        api_err = await self._patch_guild_member_profile(
            ctx.guild.id, {"avatar": data_uri}
        )
        if api_err:
            await send_error(ctx, "Avatar Update Failed", api_err, footer="Dhwani • Branding")
            return

        await send_success(
            ctx,
            "Server Avatar Updated",
            f"Dhwani's avatar in **{ctx.guild.name}** has been updated.",
            footer="Dhwani • Branding",
        )

    @brand_group.command(
        name="banner",
        description="Set Dhwani's per-server banner from an image URL or attachment.",
    )
    @app_commands.describe(
        url="Direct image URL (or attach an image).",
        attachment="Uploaded image file (for slash commands).",
    )
    async def brand_banner(
        self,
        ctx: commands.Context[DhwaniBot],
        url: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        await ctx.defer()

        data_uri, err = await self._resolve_image_data_uri(ctx, url, attachment)
        if err or not data_uri:
            await send_error(
                ctx, "Invalid Banner", err or "Invalid image.", footer="Dhwani • Branding"
            )
            return

        api_err = await self._patch_guild_member_profile(
            ctx.guild.id, {"banner": data_uri}
        )
        if api_err:
            await send_error(ctx, "Banner Update Failed", api_err, footer="Dhwani • Branding")
            return

        await send_success(
            ctx,
            "Server Banner Updated",
            f"Dhwani's banner in **{ctx.guild.name}** has been updated.",
            footer="Dhwani • Branding",
        )

    @brand_group.command(
        name="bio",
        description="Set Dhwani's per-server bio.",
    )
    @app_commands.describe(text="New server bio text (max 190 characters).")
    async def brand_bio(
        self, ctx: commands.Context[DhwaniBot], *, text: str
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        clean = text.strip()
        if not clean or len(clean) > 190:
            await send_error(
                ctx,
                "Invalid Bio",
                "Server bio must be between 1 and 190 characters.",
                footer="Dhwani • Branding",
            )
            return

        api_err = await self._patch_guild_member_profile(ctx.guild.id, {"bio": clean})
        if api_err:
            await send_error(ctx, "Bio Update Failed", api_err, footer="Dhwani • Branding")
            return

        await self.bot.db.set_branding_field(ctx.guild.id, bio=clean)
        await send_success(
            ctx,
            "Server Bio Updated",
            f"Updated Dhwani's bio in **{ctx.guild.name}** to:\n> {clean}",
            footer="Dhwani • Branding",
        )

    @brand_group.command(
        name="color",
        description="Set a custom hex accent color for Dhwani's info/neutral cards.",
    )
    @app_commands.describe(hex_code="6-digit hex color (e.g. #FF6B8B or FF6B8B).")
    async def brand_color(
        self, ctx: commands.Context[DhwaniBot], hex_code: str
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        match = HEX_COLOR_RE.match(hex_code.strip())
        if not match:
            await send_error(
                ctx,
                "Invalid Hex Color",
                "Provide a valid 6-digit hex color such as `#FF6B8B` or `3498DB`.",
                footer="Dhwani • Branding",
            )
            return

        color_int = int(match.group(1), 16)
        await self.bot.db.set_branding_field(ctx.guild.id, accent_color=color_int)
        await send_info(
            ctx,
            "Accent Color Updated",
            f"Info and neutral cards in **{ctx.guild.name}** now use `#{color_int:06X}`.",
            footer="Dhwani • Branding",
        )

    @brand_group.command(
        name="footer",
        description="Set a custom footer text for Dhwani's cards in this server.",
    )
    @app_commands.describe(text="Footer text (max 100 characters).")
    async def brand_footer(
        self, ctx: commands.Context[DhwaniBot], *, text: str
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        clean = text.strip()
        if not clean or len(clean) > 100:
            await send_error(
                ctx,
                "Invalid Footer",
                "Footer text must be between 1 and 100 characters.",
                footer="Dhwani • Branding",
            )
            return

        await self.bot.db.set_branding_field(ctx.guild.id, footer_text=clean)
        await send_success(
            ctx,
            "Footer Updated",
            f"Custom card footer for **{ctx.guild.name}** set to `{clean}`.",
            footer="Dhwani • Branding",
        )

    @brand_group.command(
        name="reset",
        description="Reset all per-server branding back to Dhwani's defaults.",
    )
    async def brand_reset(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        await ctx.defer()

        api_err = await self._patch_guild_member_profile(
            ctx.guild.id, {"avatar": None, "banner": None, "bio": None}
        )
        await self.bot.db.reset_branding(ctx.guild.id)

        if api_err:
            await send_neutral(
                ctx,
                "Partial Reset",
                f"Cleared local color/footer/bio settings, but Discord returned an error resetting profile media: {api_err}",
                footer="Dhwani • Branding",
            )
            return

        await send_success(
            ctx,
            "Branding Reset",
            f"Reset Dhwani's avatar, banner, bio, color, and footer in **{ctx.guild.name}** back to defaults.",
            footer="Dhwani • Branding",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register BrandingCog with the bot."""
    await bot.add_cog(BrandingCog(bot))

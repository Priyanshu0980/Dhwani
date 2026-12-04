"""Admin-only per-server branding commands (?brand avatar/banner/bio/color/font/reset)."""

from __future__ import annotations

import base64
import logging
import os
import re
from typing import TYPE_CHECKING, Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import send_error, send_info, send_neutral, send_success
from utils.permissions import is_bot_admin

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.branding")

DISCORD_API_BASE = "https://discord.com/api/v10"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) DhwaniBot/1.0"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
ALLOWED_IMAGE_MIMES: dict[str, str] = {
    "image/png": "image/png",
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/gif": "image/gif",
    "image/webp": "image/webp",
}
HEX_COLOR_RE = re.compile(r"^(?:#|0x)?([0-9A-Fa-f]{6})$")

FONT_IDS: dict[str, int] = {
    "default": 11,
    "ggsans": 11,
    "gg_sans": 11,
    "tempo": 12,
    "sakura": 3,
    "jellybean": 4,
    "modern": 6,
    "medieval": 7,
    "8bit": 8,
    "eightbit": 8,
    "vampyre": 10,
}

EFFECT_IDS: dict[str, int] = {
    "solid": 1,
    "gradient": 2,
    "neon": 3,
    "toon": 4,
    "pop": 5,
}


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
            )
            return False
        return True

    def _get_bot_token(self) -> str:
        token = getattr(self.bot.http, "token", None) or os.getenv("DISCORD_TOKEN", "")
        return str(token).strip()

    @staticmethod
    def _validate_content_type(content_type: str | None) -> str | None:
        if not content_type:
            return None
        base = content_type.split(";")[0].strip().lower()
        if not base.startswith("image/"):
            return None
        return ALLOWED_IMAGE_MIMES.get(base)

    async def _download_as_data_uri(
        self, url: str
    ) -> tuple[str | None, str | None]:
        clean_url = url.strip()
        if not clean_url.startswith(("http://", "https://")):
            return None, "Provide a valid `http://` or `https://` image URL, or attach an image."

        try:
            timeout = aiohttp.ClientTimeout(total=15)
            headers = {"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"}
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(clean_url, headers=headers) as resp:
                    if resp.status != 200:
                        return None, f"Failed to download image (HTTP {resp.status})."
                    ct_header = resp.headers.get("Content-Type")
                    mime_type = self._validate_content_type(ct_header)
                    if mime_type is None:
                        return (
                            None,
                            f"URL did not return a supported image (`Content-Type: {ct_header or 'missing'}`). Use PNG, JPEG, GIF, or WebP.",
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
        return f"data:{mime_type};base64,{encoded}", None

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

    async def _raw_discord_patch(
        self, endpoint: str, payload: dict[str, Any]
    ) -> tuple[int, dict[str, Any] | None, str | None]:
        """Send raw PATCH to Discord REST API v10 and return (status, json_body, error_text)."""
        token = self._get_bot_token()
        if not token:
            return 0, None, "Bot token is unavailable."

        url = f"{DISCORD_API_BASE}{endpoint}"
        headers = {
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.patch(url, headers=headers, json=payload) as resp:
                    body_text = await resp.text()
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        data = None
                    if resp.status == 200:
                        return 200, data if isinstance(data, dict) else {}, None
                    if isinstance(data, dict) and data.get("message"):
                        err_msg = f"HTTP {resp.status}: {data['message']}"
                        if data.get("errors"):
                            err_msg += f" ({data['errors']})"
                    else:
                        err_msg = f"HTTP {resp.status}: {body_text[:250] or 'Unknown error'}"
                    return resp.status, data if isinstance(data, dict) else None, err_msg
        except Exception as exc:
            logger.exception("Failed PATCH %s", endpoint)
            return 0, None, f"Network error calling Discord API: {exc}"

    async def _patch_guild_member_profile(
        self,
        guild_id: int,
        payload: dict[str, Any],
        *,
        verify_hash_key: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Patch /guilds/{guild_id}/members/@me and verify 200 OK (+ hash when requested)."""
        status, data, err = await self._raw_discord_patch(
            f"/guilds/{guild_id}/members/@me", payload
        )
        if status != 200 or err:
            if status == 429:
                return None, "Discord rate-limited profile changes for this server. Wait a bit and try again."
            if status == 403:
                return None, f"Discord rejected the update (403 Forbidden): {err}"
            return None, err or "Discord API rejected the update."

        if verify_hash_key is not None:
            hash_val = (data or {}).get(verify_hash_key)
            if not hash_val:
                return (
                    None,
                    f"Discord returned `200 OK` without an updated `{verify_hash_key}` hash.",
                )
        return data, None

    @commands.hybrid_group(
        name="brand",
        description="Customize Dhwani's per-server avatar, banner, bio, color, and font.",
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
        bio_disp = branding.bio or "Default"

        await send_info(
            ctx,
            f"Server Branding — {ctx.guild.name}",
            (
                f"`{p}brand avatar <url/attachment>` • `{p}brand banner <url/attachment>`\n"
                f"`{p}brand bio <text>` • `{p}brand color <hex>`\n"
                f"`{p}brand font <font> [effect] [hex]` • `{p}brand reset`"
            ),
            fields=[
                ("Accent Color", color_disp),
                ("Server Bio", bio_disp),
            ],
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
            await send_error(ctx, "Invalid Avatar", err or "Invalid image.")
            return

        data, api_err = await self._patch_guild_member_profile(
            ctx.guild.id, {"avatar": data_uri}, verify_hash_key="avatar"
        )
        if api_err or data is None:
            await send_error(ctx, "Avatar Update Failed", api_err or "Failed to verify avatar update.")
            return

        avatar_hash = data.get("avatar")
        await send_success(
            ctx,
            "Server Avatar Updated",
            f"Dhwani's avatar in **{ctx.guild.name}** has been updated (`{avatar_hash}`).",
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
            await send_error(ctx, "Invalid Banner", err or "Invalid image.")
            return

        data, api_err = await self._patch_guild_member_profile(
            ctx.guild.id, {"banner": data_uri}, verify_hash_key="banner"
        )
        if api_err or data is None:
            await send_error(ctx, "Banner Update Failed", api_err or "Failed to verify banner update.")
            return

        banner_hash = data.get("banner")
        await send_success(
            ctx,
            "Server Banner Updated",
            f"Dhwani's banner in **{ctx.guild.name}** has been updated (`{banner_hash}`).",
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
            )
            return

        _, api_err = await self._patch_guild_member_profile(ctx.guild.id, {"bio": clean})
        if api_err:
            await send_error(ctx, "Bio Update Failed", api_err)
            return

        await self.bot.db.set_branding_field(ctx.guild.id, bio=clean)
        await send_success(
            ctx,
            "Server Bio Updated",
            f"Updated Dhwani's bio in **{ctx.guild.name}** to:\n> {clean}",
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
            )
            return

        color_int = int(match.group(1), 16)
        await self.bot.db.set_branding_field(ctx.guild.id, accent_color=color_int)
        await send_info(
            ctx,
            "Accent Color Updated",
            f"Info and neutral cards in **{ctx.guild.name}** now use `#{color_int:06X}`.",
        )

    @brand_group.command(
        name="font",
        description="Set or reset Dhwani's Discord display name style.",
    )
    @app_commands.describe(
        font_name="Font name (default, ggsans, tempo, sakura, jellybean, modern, medieval, 8bit, vampyre, or reset).",
        effect="Optional effect (solid, gradient, neon, toon, pop).",
        hex_color="Optional 6-digit hex color (e.g. #FF6B8B).",
    )
    async def brand_font(
        self,
        ctx: commands.Context[DhwaniBot],
        font_name: str,
        effect: str = "solid",
        hex_color: str | None = None,
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        await ctx.defer()

        clean_font = font_name.strip().lower().replace("-", "")
        if clean_font == "reset":
            payload: dict[str, Any] = {"display_name_styles": None}
            desc_ok = f"Reset Dhwani's display name style in **{ctx.guild.name}**."
        else:
            font_id = FONT_IDS.get(clean_font)
            if font_id is None:
                available = "`default`, `ggsans`, `tempo`, `sakura`, `jellybean`, `modern`, `medieval`, `8bit`, `vampyre`"
                await send_error(
                    ctx,
                    "Unknown Font",
                    f"Available fonts: {available} (or `reset`).",
                )
                return

            clean_effect = effect.strip().lower()
            resolved_hex = hex_color
            if resolved_hex is None and HEX_COLOR_RE.match(effect.strip()):
                resolved_hex = effect.strip()
                clean_effect = "solid"

            effect_id = EFFECT_IDS.get(clean_effect)
            if effect_id is None:
                await send_error(
                    ctx,
                    "Unknown Effect",
                    "Available effects: `solid`, `gradient`, `neon`, `toon`, `pop`.",
                )
                return

            if resolved_hex is not None:
                match = HEX_COLOR_RE.match(resolved_hex.strip())
                if not match:
                    await send_error(
                        ctx,
                        "Invalid Hex Color",
                        "Provide a valid 6-digit hex color such as `#FF6B8B` or `3498DB`.",
                    )
                    return
                color_int = int(match.group(1), 16)
            else:
                branding = await self.bot.db.get_branding(ctx.guild.id)
                color_int = (
                    branding.accent_color
                    if branding.accent_color is not None
                    else 0x3498DB
                )

            colors = (
                [color_int, 0xFFFFFF if color_int != 0xFFFFFF else 0x3498DB]
                if clean_effect == "gradient"
                else [color_int]
            )
            payload = {
                "display_name_styles": {
                    "font_id": font_id,
                    "effect_id": effect_id,
                    "colors": colors,
                }
            }
            desc_ok = (
                f"Applied display name style: font `{clean_font}`, "
                f"effect `{clean_effect}`, color `#{color_int:06X}`."
            )

        status, _, err = await self._raw_discord_patch(
            f"/guilds/{ctx.guild.id}/members/@me", payload
        )
        if status != 200:
            fallback_status, _, fallback_err = await self._raw_discord_patch(
                "/users/@me", payload
            )
            if fallback_status != 200:
                await send_error(
                    ctx,
                    "Display Name Style Rejected",
                    f"Discord API rejected `display_name_styles`:\n{fallback_err or err}",
                )
                return

        await send_success(ctx, "Display Name Style Updated", desc_ok)

    @brand_group.command(
        name="reset",
        description="Reset all per-server branding back to Dhwani's defaults.",
    )
    async def brand_reset(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        await ctx.defer()

        _, api_err = await self._patch_guild_member_profile(
            ctx.guild.id, {"avatar": None, "banner": None, "bio": None}
        )
        await self.bot.db.reset_branding(ctx.guild.id)

        if api_err:
            await send_neutral(
                ctx,
                "Partial Reset",
                f"Cleared local color/bio settings, but Discord returned an error resetting profile media: {api_err}",
            )
            return

        await send_success(
            ctx,
            "Branding Reset",
            f"Reset Dhwani's avatar, banner, bio, and accent color in **{ctx.guild.name}** back to defaults.",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register BrandingCog with the bot."""
    await bot.add_cog(BrandingCog(bot))

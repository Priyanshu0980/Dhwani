"""Admin-only per-server branding commands (?brand / /brand) with 5 MB image processing."""

from __future__ import annotations

import asyncio
import io
import logging
import re
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
import discord
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError
from discord import app_commands
from discord.ext import commands
from discord.http import Route

from utils.embeds import send_error, send_info, send_neutral, send_success
from utils.emojis import e
from utils.permissions import ROLE_HIERARCHY_FIX_MSG, is_bot_admin

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.branding")

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) DhwaniBot/1.0"
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB upload/download limit
ANIMATED_BUDGET_BYTES = int(2.5 * 1024 * 1024)  # 2.5 MB animated GIF budget
STATIC_BUDGET_BYTES = int(1.5 * 1024 * 1024)  # 1.5 MB static payload budget

TARGET_DIMENSIONS: dict[str, tuple[int, int]] = {
    "avatar": (512, 512),
    "banner": (960, 540),
}
ANIMATED_START_DIMENSIONS: dict[str, tuple[int, int]] = {
    "avatar": (256, 256),
    "banner": (680, 382),
}
STATIC_STEPDOWN_DIMENSIONS: dict[str, tuple[int, int]] = {
    "avatar": (384, 384),
    "banner": (768, 432),
}
ALLOWED_PIL_FORMATS = frozenset({"PNG", "JPEG", "GIF", "WEBP"})
ALLOWED_DOWNLOAD_CONTENT_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
        "application/octet-stream",
        "binary/octet-stream",
    }
)
HEX_COLOR_RE = re.compile(r"^(?:#|0x)?([0-9A-Fa-f]{6})$")
RATE_LIMIT_MEDIA_MSG = (
    "Discord rate-limited profile media updates for this server. Wait 10–15 minutes before retrying."
)
RATE_LIMIT_GENERAL_MSG = (
    "Discord rate-limited this profile update. Wait a few moments before retrying."
)

# ----------------------------------------------------------------------
# Safe Single-Codepoint Unicode Font Mappings
# ----------------------------------------------------------------------

FONT_STYLES: tuple[str, ...] = ("Default", "Bold", "Italic", "Small Caps", "Monospace")

_BOLD_UPPER = {chr(65 + i): chr(0x1D5D4 + i) for i in range(26)}
_BOLD_LOWER = {chr(97 + i): chr(0x1D5EE + i) for i in range(26)}
_BOLD_DIGITS = {chr(48 + i): chr(0x1D7EC + i) for i in range(10)}
_BOLD_MAP = {**_BOLD_UPPER, **_BOLD_LOWER, **_BOLD_DIGITS}

_ITALIC_UPPER = {chr(65 + i): chr(0x1D608 + i) for i in range(26)}
_ITALIC_LOWER = {chr(97 + i): chr(0x1D622 + i) for i in range(26)}
_ITALIC_MAP = {**_ITALIC_UPPER, **_ITALIC_LOWER}

_MONO_UPPER = {chr(65 + i): chr(0x1D670 + i) for i in range(26)}
_MONO_LOWER = {chr(97 + i): chr(0x1D68A + i) for i in range(26)}
_MONO_DIGITS = {chr(48 + i): chr(0x1D7F6 + i) for i in range(10)}
_MONO_MAP = {**_MONO_UPPER, **_MONO_LOWER, **_MONO_DIGITS}

_SMALL_CAPS_LOWER = {
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ",
    "f": "ꜰ", "g": "ɢ", "h": "ʜ", "i": "ɪ", "j": "ᴊ",
    "k": "ᴋ", "l": "ʟ", "m": "ᴍ", "n": "ɴ", "o": "ᴏ",
    "p": "ᴘ", "q": "ǫ", "r": "ʀ", "s": "ꜱ", "t": "ᴛ",
    "u": "ᴜ", "v": "ᴠ", "w": "ᴡ", "x": "x", "y": "ʏ",
    "z": "ᴢ",
}

_REVERSE_UNICODE_MAP: dict[str, str] = {}
for _src_map in (_BOLD_MAP, _ITALIC_MAP, _MONO_MAP, _SMALL_CAPS_LOWER):
    for _plain, _fancy in _src_map.items():
        if _fancy != _plain:
            _REVERSE_UNICODE_MAP[_fancy] = _plain

_STYLE_ALIASES: dict[str, str] = {
    "default": "Default",
    "normal": "Default",
    "plain": "Default",
    "reset": "Default",
    "bold": "Bold",
    "italic": "Italic",
    "italics": "Italic",
    "smallcaps": "Small Caps",
    "small_caps": "Small Caps",
    "small caps": "Small Caps",
    "sc": "Small Caps",
    "mono": "Monospace",
    "monospace": "Monospace",
}


def normalize_unicode_plain(text: str) -> str:
    """Revert previously applied branding Unicode styles back to plain ASCII."""
    return "".join(_REVERSE_UNICODE_MAP.get(ch, ch) for ch in text)


def apply_unicode_font(text: str, style: str) -> str:
    """Apply a safe single-codepoint Unicode font style to *text*."""
    canonical = _STYLE_ALIASES.get(style.strip().lower(), style)
    plain = normalize_unicode_plain(text)
    if canonical == "Default":
        return plain
    if canonical == "Bold":
        return "".join(_BOLD_MAP.get(ch, ch) for ch in plain)
    if canonical == "Italic":
        return "".join(_ITALIC_MAP.get(ch, ch) for ch in plain)
    if canonical == "Monospace":
        return "".join(_MONO_MAP.get(ch, ch) for ch in plain)
    if canonical == "Small Caps":
        return "".join(_SMALL_CAPS_LOWER.get(ch.lower(), ch) for ch in plain)
    return plain


class FontStyleConverter(app_commands.Transformer, commands.Converter[str]):
    """Accepts the 5 branding Unicode font styles in both slash and prefix modes."""

    @property
    def type(self) -> discord.AppCommandOptionType:
        return discord.AppCommandOptionType.string

    @property
    def choices(self) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=s, value=s) for s in FONT_STYLES]

    @staticmethod
    def _parse(value: str) -> str:
        resolved = _STYLE_ALIASES.get(value.strip().lower())
        if resolved is None:
            raise commands.BadArgument(
                f"Unknown font style `{value}`. Choose one of: {', '.join(FONT_STYLES)}."
            )
        return resolved

    async def transform(
        self, interaction: discord.Interaction, value: str
    ) -> str:
        return self._parse(value)

    async def convert(self, ctx: commands.Context[Any], argument: str) -> str:
        return self._parse(argument)


# ----------------------------------------------------------------------
# 5 MB Multi-Format Image Processor (Pillow)
# ----------------------------------------------------------------------


def _encode_gif_bytes(
    frames: list[Image.Image],
    durations: list[int],
    target_size: tuple[int, int],
) -> bytes:
    fitted: list[Image.Image] = []
    for raw_frame in frames:
        rgba = ImageOps.fit(
            raw_frame,
            target_size,
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
        fitted.append(rgba.convert("P", palette=Image.Palette.ADAPTIVE, colors=256))

    buf = io.BytesIO()
    fitted[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=fitted[1:],
        duration=durations,
        loop=0,
        optimize=True,
        disposal=2,
    )
    return buf.getvalue()


def _has_real_transparency(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        alpha = rgba.getchannel("A")
        return alpha.getextrema()[0] < 255
    return False


def _process_branding_image_sync(
    raw_bytes: bytes, kind: Literal["avatar", "banner"]
) -> bytes:
    """Validate magic bytes via Pillow, auto-crop/upscale, and compress within Discord limits."""
    if not raw_bytes:
        raise ValueError("Image data is empty.")
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        raise ValueError("Image is too large (max **5 MB**).")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_PIL_FORMATS:
                raise ValueError(
                    "Unsupported image format. Please use PNG, JPEG, GIF, or WebP."
                )

            if getattr(img, "is_animated", False):
                raw_frames: list[Image.Image] = []
                durations: list[int] = []
                for frame in ImageSequence.Iterator(img):
                    dur = int(
                        frame.info.get("duration")
                        or img.info.get("duration")
                        or 100
                    )
                    durations.append(max(20, dur))
                    oriented = ImageOps.exif_transpose(frame).convert("RGBA")
                    raw_frames.append(oriented)

                cur_w, cur_h = ANIMATED_START_DIMENSIONS[kind]
                cur_frames = raw_frames
                cur_durations = durations

                out_bytes = _encode_gif_bytes(cur_frames, cur_durations, (cur_w, cur_h))
                for _ in range(4):
                    if len(out_bytes) <= ANIMATED_BUDGET_BYTES:
                        return out_bytes
                    next_w = max(64, int(cur_w * 0.8))
                    next_h = max(64, int(cur_h * 0.8))
                    if (next_w, next_h) != (cur_w, cur_h):
                        cur_w, cur_h = next_w, next_h
                        out_bytes = _encode_gif_bytes(
                            cur_frames, cur_durations, (cur_w, cur_h)
                        )
                    if len(out_bytes) > ANIMATED_BUDGET_BYTES and len(cur_frames) > 2:
                        cur_frames = cur_frames[::2]
                        cur_durations = [
                            min(65535, d * 2) for d in cur_durations[::2]
                        ]
                        out_bytes = _encode_gif_bytes(
                            cur_frames, cur_durations, (cur_w, cur_h)
                        )
                return out_bytes

            # Static image path (PNG / JPEG / WebP / non-animated GIF)
            oriented = ImageOps.exif_transpose(img)
            transparent = _has_real_transparency(oriented)
            target_size = TARGET_DIMENSIONS[kind]
            step_size = STATIC_STEPDOWN_DIMENSIONS[kind]

            if transparent:
                rgba = oriented.convert("RGBA")
                for size in (target_size, step_size, (max(128, int(step_size[0] * 0.75)), max(128, int(step_size[1] * 0.75)))):
                    fitted = ImageOps.fit(
                        rgba,
                        size,
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.5),
                    )
                    buf = io.BytesIO()
                    fitted.save(buf, format="PNG", optimize=True)
                    out = buf.getvalue()
                    if len(out) <= STATIC_BUDGET_BYTES:
                        return out
                return out

            rgb = oriented.convert("RGB")
            fitted = ImageOps.fit(
                rgb,
                target_size,
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            for q in (92, 82, 75):
                buf = io.BytesIO()
                fitted.save(buf, format="JPEG", quality=q, optimize=True)
                out = buf.getvalue()
                if len(out) <= STATIC_BUDGET_BYTES:
                    return out

            smaller = ImageOps.fit(
                rgb,
                step_size,
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            buf = io.BytesIO()
            smaller.save(buf, format="JPEG", quality=75, optimize=True)
            return buf.getvalue()
    except UnidentifiedImageError as exc:
        raise ValueError(
            "Could not decode that image. Please use a valid PNG, JPEG, GIF, or WebP file."
        ) from exc
    except OSError as exc:
        raise ValueError("Corrupted or unreadable image file.") from exc


async def _prepare_branding_image(
    raw_bytes: bytes, kind: Literal["avatar", "banner"]
) -> bytes:
    """Process uploaded/downloaded branding media off the event loop via asyncio.to_thread."""
    return await asyncio.to_thread(_process_branding_image_sync, raw_bytes, kind)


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
        if isinstance(ctx.author, discord.Member) and (
            ctx.author.guild_permissions.manage_guild
            or ctx.author.guild_permissions.administrator
            or await self.bot.is_owner(ctx.author)
            or await is_bot_admin(self.bot, ctx.guild, ctx.author)
        ):
            return True
        await send_error(
            ctx,
            "Permission Denied",
            "You are not allowed to use this command.",
        )
        return False

    @staticmethod
    def _friendly_http_error(exc: discord.HTTPException) -> tuple[bool, str]:
        combined = f"{exc.text or ''} {exc}".lower()
        if "too fast" in combined or exc.status == 429:
            retry_after = getattr(exc, "retry_after", None)
            if "avatar" in combined or "banner" in combined or "too fast" in combined:
                return True, RATE_LIMIT_MEDIA_MSG
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                secs = max(1, round(retry_after))
                return (
                    True,
                    f"Discord rate-limited this profile update. Retry in about **{secs}s**.",
                )
            return True, RATE_LIMIT_GENERAL_MSG
        if exc.status == 403 or getattr(exc, "code", None) == 50013:
            return False, ROLE_HIERARCHY_FIX_MSG
        if exc.status == 400 and "bio" in combined:
            return False, "Discord rejected this server bio update for this bot."
        return False, "Discord could not apply that profile update right now. Try again shortly."

    async def _patch_guild_bio(self, guild_id: int, bio_text: str) -> tuple[bool, bool, str | None]:
        route = Route("PATCH", "/guilds/{guild_id}/members/@me", guild_id=guild_id)
        try:
            await self.bot.http.request(route, json={"bio": bio_text})
            return True, False, None
        except discord.HTTPException as exc:
            logger.warning("Guild bio PATCH failed in guild %s: status=%s", guild_id, exc.status)
            is_rl, msg = self._friendly_http_error(exc)
            return False, is_rl, msg

    async def _download_image_bytes(
        self, url: str
    ) -> tuple[bytes | None, str | None]:
        clean_url = url.strip()
        if not clean_url.startswith(("http://", "https://")):
            return None, "Provide a valid `http://` or `https://` image URL, or attach an image."

        try:
            timeout = aiohttp.ClientTimeout(total=15)
            headers = {"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"}
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(clean_url, headers=headers) as resp:
                    if resp.status != 200:
                        return None, "Could not download image from that URL."
                    ct_header = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    if ct_header and ct_header not in ALLOWED_DOWNLOAD_CONTENT_TYPES and not ct_header.startswith("image/"):
                        return None, "URL did not return a supported image (PNG, JPEG, GIF, or WebP)."
                    raw = await resp.content.read(MAX_IMAGE_BYTES + 1)
                    if len(raw) > MAX_IMAGE_BYTES:
                        return None, "Image is too large (max **5 MB**)."
                    if not raw:
                        return None, "Downloaded image was empty."
                    return raw, None
        except Exception:
            logger.exception("Failed downloading branding image from %s", clean_url)
            return None, "Could not download image from that URL."

    async def _resolve_processed_media(
        self,
        ctx: commands.Context[DhwaniBot],
        kind: Literal["avatar", "banner"],
        image_url: str | None,
        attachment: discord.Attachment | None,
    ) -> tuple[bytes | None, str | None]:
        chosen_attachment = attachment or (
            ctx.message.attachments[0]
            if getattr(ctx, "message", None) and ctx.message.attachments
            else None
        )
        if chosen_attachment is not None:
            if getattr(chosen_attachment, "size", 0) > MAX_IMAGE_BYTES:
                return None, "Image is too large (max **5 MB**)."
            try:
                raw = await chosen_attachment.read()
            except discord.HTTPException:
                raw, dl_err = await self._download_image_bytes(chosen_attachment.url)
                if dl_err or raw is None:
                    return None, dl_err or "Could not read attachment."
        elif image_url:
            raw, dl_err = await self._download_image_bytes(image_url)
            if dl_err or raw is None:
                return None, dl_err or "Could not download image."
        else:
            return None, "Attach an image file or provide an image URL (max **5 MB**)."

        if len(raw) > MAX_IMAGE_BYTES:
            return None, "Image is too large (max **5 MB**)."
        try:
            processed = await _prepare_branding_image(raw, kind)
            return processed, None
        except ValueError as exc:
            return None, str(exc)

    # ------------------------------------------------------------------
    # Hybrid Group: ?branding / ?brand / /branding
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="branding",
        aliases=["brand"],
        description="Customize Dhwani's per-server name, avatar, banner, bio, font, and color.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def brand_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.invoked_subcommand is not None or ctx.guild is None:
            return
        if not await self._require_admin(ctx):
            return

        branding = await self.bot.db.get_branding(ctx.guild.id)
        p = (await self.bot.db.get_prefixes_ordered(ctx.guild.id))[0]
        color_disp = (
            f"`#{branding.accent_color:06X}`"
            if branding.accent_color is not None
            else "Default (`#3498DB`)"
        )
        bio_disp = branding.bio or "Default"

        await send_info(
            ctx,
            f"{e('dw_info')} Server Branding — {ctx.guild.name}",
            (
                f"`{p}branding name <text>` • `{p}branding avatar [url/file]` • `{p}branding banner [url/file]`\n"
                f"`{p}branding bio <text>` • `{p}branding font <style>` • `{p}branding color <hex>` • `{p}branding reset`"
            ),
            fields=[
                ("Nickname", ctx.guild.me.display_name),
                ("Accent Color", color_disp),
                ("Server Bio", bio_disp),
            ],
        )

    @brand_group.command(
        name="name",
        aliases=["nick"],
        description="Set Dhwani's per-server nickname (1–32 characters).",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(name="New server nickname (1–32 characters).")
    async def brand_name(
        self, ctx: commands.Context[DhwaniBot], *, name: str
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        clean = name.strip()
        if not (1 <= len(clean) <= 32):
            await send_error(
                ctx, "Invalid Name", "Server name must be between **1** and **32** characters."
            )
            return
        if not ctx.guild.me.guild_permissions.change_nickname and not ctx.guild.me.guild_permissions.manage_nicknames:
            await send_error(
                ctx,
                "Missing Permission",
                "Dhwani needs the **Change Nickname** permission to update her server name.",
            )
            return

        try:
            await ctx.guild.me.edit(
                nick=clean, reason=f"Per-server branding name by {ctx.author}"
            )
        except discord.HTTPException as exc:
            is_rl, msg = self._friendly_http_error(exc)
            if is_rl:
                await send_neutral(ctx, "Rate Limited", msg)
            else:
                await send_error(ctx, "Name Update Failed", msg)
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Server Name Updated",
            f"Updated Dhwani's name in **{ctx.guild.name}** to **{clean}**.",
        )

    @brand_group.command(
        name="avatar",
        aliases=["pfp"],
        description="Set Dhwani's per-server avatar (PNG, JPEG, GIF, WebP up to 5 MB).",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(
        url="Direct image URL (optional if attaching a file).",
        attachment="Uploaded image file (PNG, JPEG, GIF, or WebP up to 5 MB).",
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

        processed, err = await self._resolve_processed_media(ctx, "avatar", url, attachment)
        if err or processed is None:
            await send_error(ctx, "Invalid Avatar", err or "Invalid image.")
            return

        try:
            await ctx.guild.me.edit(
                avatar=processed, reason=f"Per-server avatar by {ctx.author}"
            )
        except discord.HTTPException as exc:
            is_rl, msg = self._friendly_http_error(exc)
            if is_rl:
                await send_neutral(ctx, "Rate Limited", msg)
            else:
                await send_error(ctx, "Avatar Update Failed", msg)
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Server Avatar Updated",
            f"Updated Dhwani's per-server avatar in **{ctx.guild.name}**.",
        )

    @brand_group.command(
        name="banner",
        description="Set Dhwani's per-server banner (PNG, JPEG, GIF, WebP up to 5 MB).",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(
        url="Direct image URL (optional if attaching a file).",
        attachment="Uploaded image file (PNG, JPEG, GIF, or WebP up to 5 MB).",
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

        processed, err = await self._resolve_processed_media(ctx, "banner", url, attachment)
        if err or processed is None:
            await send_error(ctx, "Invalid Banner", err or "Invalid image.")
            return

        try:
            await ctx.guild.me.edit(
                banner=processed, reason=f"Per-server banner by {ctx.author}"
            )
        except discord.HTTPException as exc:
            is_rl, msg = self._friendly_http_error(exc)
            if is_rl:
                await send_neutral(ctx, "Rate Limited", msg)
            else:
                await send_error(ctx, "Banner Update Failed", msg)
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Server Banner Updated",
            f"Updated Dhwani's per-server banner in **{ctx.guild.name}**.",
        )

    @brand_group.command(
        name="bio",
        description="Set Dhwani's per-server bio (max 190 characters).",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(text="New server bio text (1–190 characters).")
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
                "Server bio must be between **1** and **190** characters.",
            )
            return

        ok, is_rl, api_err = await self._patch_guild_bio(ctx.guild.id, clean)
        if not ok:
            if is_rl:
                await send_neutral(ctx, "Rate Limited", api_err or RATE_LIMIT_GENERAL_MSG)
            else:
                await send_error(ctx, "Bio Update Failed", api_err or "Could not update server bio.")
            return

        await self.bot.db.set_branding_field(ctx.guild.id, bio=clean)
        await send_success(
            ctx,
            f"{e('dw_success')} Server Bio Updated",
            f"Updated Dhwani's per-server bio in **{ctx.guild.name}**.",
        )

    @brand_group.command(
        name="font",
        description="Apply a clean Unicode font style to Dhwani's server nickname or bio.",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(
        style="Font style to apply (Default, Bold, Italic, Small Caps, Monospace).",
        target="Whether to stylize Dhwani's server nickname or bio (default: nick).",
    )
    async def brand_font(
        self,
        ctx: commands.Context[DhwaniBot],
        style: FontStyleConverter,
        target: Literal["nick", "bio"] = "nick",
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        if target == "bio":
            branding = await self.bot.db.get_branding(ctx.guild.id)
            if not branding.bio:
                await send_error(
                    ctx, "No Bio Set", "Set a server bio first with `/branding bio <text>`."
                )
                return
            styled = apply_unicode_font(branding.bio, style)[:190]
            ok, is_rl, api_err = await self._patch_guild_bio(ctx.guild.id, styled)
            if not ok:
                if is_rl:
                    await send_neutral(ctx, "Rate Limited", api_err or RATE_LIMIT_GENERAL_MSG)
                else:
                    await send_error(ctx, "Font Update Failed", api_err or "Could not update bio font.")
                return
            await self.bot.db.set_branding_field(ctx.guild.id, bio=styled)
            await send_success(
                ctx,
                f"{e('dw_success')} Bio Font Updated",
                f"Applied **{style}** font to Dhwani's bio in **{ctx.guild.name}**.",
            )
            return

        if not ctx.guild.me.guild_permissions.change_nickname and not ctx.guild.me.guild_permissions.manage_nicknames:
            await send_error(
                ctx,
                "Missing Permission",
                "Dhwani needs **Change Nickname** permission to update her server name font.",
            )
            return

        current_name = ctx.guild.me.display_name
        styled_nick = apply_unicode_font(current_name, style)[:32]
        try:
            await ctx.guild.me.edit(
                nick=styled_nick, reason=f"Per-server font ({style}) by {ctx.author}"
            )
        except discord.HTTPException as exc:
            is_rl, msg = self._friendly_http_error(exc)
            if is_rl:
                await send_neutral(ctx, "Rate Limited", msg)
            else:
                await send_error(ctx, "Font Update Failed", msg)
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Name Font Updated",
            f"Styled Dhwani's nickname as **{styled_nick}** (`{style}`).",
        )

    @brand_group.command(
        name="color",
        description="Set a custom hex accent color for Dhwani's info/neutral cards.",
    )
    @commands.has_permissions(manage_guild=True)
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
        name="reset",
        description="Clear per-server name, avatar, banner, bio, and color back to defaults.",
    )
    @commands.has_permissions(manage_guild=True)
    async def brand_reset(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        await ctx.defer()

        rate_limit_msg: str | None = None
        err_msg: str | None = None

        try:
            await ctx.guild.me.edit(
                nick=None,
                avatar=None,
                banner=None,
                reason=f"Per-server branding reset by {ctx.author}",
            )
        except discord.HTTPException as exc:
            is_rl, msg = self._friendly_http_error(exc)
            if is_rl:
                rate_limit_msg = msg
            else:
                err_msg = msg

        ok_bio, is_rl_bio, bio_err = await self._patch_guild_bio(ctx.guild.id, "")
        if not ok_bio and err_msg is None and rate_limit_msg is None:
            if is_rl_bio:
                rate_limit_msg = bio_err
            # Ignore harmless 400 when guild bio isn't supported for this bot account.

        await self.bot.db.reset_branding(ctx.guild.id)

        if rate_limit_msg:
            await send_neutral(ctx, "Partial Reset", rate_limit_msg)
            return
        if err_msg:
            await send_neutral(ctx, "Partial Reset", err_msg)
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Branding Reset",
            f"Restored Dhwani's default cyber-ethereal branding in **{ctx.guild.name}**.",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register BrandingCog with the bot."""
    await bot.add_cog(BrandingCog(bot))

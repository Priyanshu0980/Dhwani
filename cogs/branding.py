"""Admin-only per-server branding commands (?branding / /branding)."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
import discord
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError
from discord import app_commands
from discord.ext import commands
from discord.http import Route

try:
    import imageio_ffmpeg
except ImportError:  # pragma: no cover
    imageio_ffmpeg = None  # type: ignore[assignment]

from utils.embeds import send_error, send_info, send_neutral, send_success
from utils.emojis import e
from utils.permissions import ROLE_HIERARCHY_FIX_MSG, is_bot_admin

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.branding")


def _resolve_ffmpeg_bin() -> str | None:
    path = shutil.which("ffmpeg")
    if path:
        return path
    if imageio_ffmpeg is not None:
        try:
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            logger.debug("imageio_ffmpeg failed to locate an ffmpeg executable.", exc_info=True)
    return None


FFMPEG_BIN: str | None = _resolve_ffmpeg_bin()

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_AVATAR_BYTES = 8 * 1024 * 1024  # 8 MB upload/download cap
MAX_BANNER_BYTES = 10 * 1024 * 1024  # 10 MB upload/download cap
ANIMATED_AVATAR_BUDGET_BYTES = 7_500_000  # 7.5 MB zero-reencode fast-path threshold
ANIMATED_BANNER_BUDGET_BYTES = 9_500_000  # 9.5 MB zero-reencode fast-path threshold
STATIC_BUDGET_BYTES = 1_500_000  # 1.5 MB static payload budget

TARGET_DIMENSIONS: dict[str, tuple[int, int]] = {
    "avatar": (512, 512),
    "banner": (960, 540),
}
FFMPEG_GIF_PASS1: dict[str, tuple[int, int, int]] = {
    "avatar": (512, 512, 18),
    "banner": (680, 240, 18),
}
FFMPEG_GIF_PASS2: dict[str, tuple[int, int, int]] = {
    "avatar": (384, 384, 15),
    "banner": (480, 270, 15),
}
STATIC_STEPDOWN_DIMENSIONS: dict[str, tuple[int, int]] = {
    "avatar": (384, 384),
    "banner": (768, 432),
}
ALLOWED_PIL_FORMATS = frozenset({"PNG", "JPEG", "GIF", "WEBP"})
HEX_COLOR_RE = re.compile(r"^(?:#|0x)?([0-9A-Fa-f]{6})$")
DEFAULT_INDIGO_RGB = 0x312E81

RATE_LIMIT_MEDIA_MSG = (
    "Discord rate-limited profile media updates for this server. Wait 10–15 minutes before retrying."
)
RATE_LIMIT_GENERAL_MSG = (
    "Discord rate-limited this profile update. Wait a few moments before retrying."
)
NITRO_STYLE_BLOCKED_MSG = (
    "Discord's Bot API blocked Nitro Display Name Styles for bot accounts."
)

# ----------------------------------------------------------------------
# Discord Nitro Display Name Styles (Flat PATCH Field Mappings)
# ----------------------------------------------------------------------

DISPLAY_NAME_FONTS: dict[str, int] = {
    "Default": 11,
    "Sakura": 3,
    "Jellybean": 4,
    "Modern": 6,
    "Medieval": 7,
    "8Bit": 8,
    "Vampyre": 10,
    "Tempo": 12,
    "Monkey Bars": 13,
    "Mainframe": 14,
    "Headbang": 15,
    "Journal": 16,
}

_FONT_ALIASES: dict[str, str] = {
    **{k.lower(): k for k in DISPLAY_NAME_FONTS},
    "8-bit": "8Bit",
    "monkey": "Monkey Bars",
    "monkeybars": "Monkey Bars",
    "reset": "Default",
}

DISPLAY_NAME_EFFECTS: dict[str, int] = {
    "Solid": 1,
    "Gradient": 2,
    "Neon": 3,
    "Toon": 4,
    "Pop": 5,
    "Glow": 6,
    "Prism": 7,
    "Gummy": 8,
}
_EFFECT_ALIASES: dict[str, str] = {k.lower(): k for k in DISPLAY_NAME_EFFECTS}
_FONT_NAMES_BY_ID: dict[int, str] = {v: k for k, v in DISPLAY_NAME_FONTS.items()}
_EFFECT_NAMES_BY_ID: dict[int, str] = {v: k for k, v in DISPLAY_NAME_EFFECTS.items()}

_RESET_TARGETS: dict[str, str] = {
    "all": "all",
    "name": "name",
    "nick": "name",
    "bio": "bio",
    "avatar": "avatar",
    "pfp": "avatar",
    "banner": "banner",
    "font": "font",
    "fcolor": "fcolor",
    "gcolor": "gcolor",
    "color": "color",
}


class NitroFontConverter(app_commands.Transformer, commands.Converter[str]):
    """Accept Discord Nitro Display Name Font names in slash and prefix modes."""

    @property
    def type(self) -> discord.AppCommandOptionType:
        return discord.AppCommandOptionType.string

    @property
    def choices(self) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=name, value=name) for name in DISPLAY_NAME_FONTS]

    @staticmethod
    def _parse(value: str) -> str:
        resolved = _FONT_ALIASES.get(value.strip().lower())
        if resolved is None:
            raise commands.BadArgument(
                f"Unknown font `{value}`. Choose one of: {', '.join(DISPLAY_NAME_FONTS)}."
            )
        return resolved

    async def transform(self, interaction: discord.Interaction, value: str) -> str:
        return self._parse(value)

    async def convert(self, ctx: commands.Context[Any], argument: str) -> str:
        return self._parse(argument)


class NitroEffectConverter(app_commands.Transformer, commands.Converter[str]):
    """Accept Discord Nitro Display Name Effect names in slash and prefix modes."""

    @property
    def type(self) -> discord.AppCommandOptionType:
        return discord.AppCommandOptionType.string

    @property
    def choices(self) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=name, value=name) for name in DISPLAY_NAME_EFFECTS]

    @staticmethod
    def _parse(value: str) -> str:
        resolved = _EFFECT_ALIASES.get(value.strip().lower())
        if resolved is None:
            raise commands.BadArgument(
                f"Unknown effect `{value}`. Choose one of: {', '.join(DISPLAY_NAME_EFFECTS)}."
            )
        return resolved

    async def transform(self, interaction: discord.Interaction, value: str) -> str:
        return self._parse(value)

    async def convert(self, ctx: commands.Context[Any], argument: str) -> str:
        return self._parse(argument)


# ----------------------------------------------------------------------
# Streaming Remote Downloader, Zero-Reencode GIF Fast Path & FFmpeg
# ----------------------------------------------------------------------


def _max_bytes_for_kind(kind: Literal["avatar", "banner"]) -> int:
    return MAX_BANNER_BYTES if kind == "banner" else MAX_AVATAR_BYTES


def _gif_budget_for_kind(kind: Literal["avatar", "banner"]) -> int:
    return ANIMATED_BANNER_BUDGET_BYTES if kind == "banner" else ANIMATED_AVATAR_BUDGET_BYTES


async def _fetch_image_bytes(url: str, max_bytes: int = MAX_AVATAR_BYTES) -> bytes:
    """Download an image URL safely via chunked streaming capped at *max_bytes*."""
    clean_url = url.strip()
    if not clean_url.startswith(("http://", "https://")):
        raise ValueError("Provide a valid `http://` or `https://` image URL.")

    limit_mb = max_bytes // (1024 * 1024)
    timeout = aiohttp.ClientTimeout(total=15)
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(clean_url, headers=headers, allow_redirects=True) as resp:
                if resp.status != 200:
                    raise ValueError(f"Failed to download image (HTTP {resp.status}).")
                cl_raw = resp.headers.get("Content-Length")
                if cl_raw and cl_raw.isdigit() and int(cl_raw) > max_bytes:
                    raise ValueError(f"Image exceeds the **{limit_mb} MB** size limit.")

                buf = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise ValueError(f"Image exceeds the **{limit_mb} MB** size limit.")
                raw = bytes(buf)
    except ValueError:
        raise
    except Exception as exc:
        logger.warning("Could not download branding URL %s: %s", clean_url, exc)
        raise ValueError("Could not download image from that URL.") from exc

    if not raw:
        raise ValueError("Downloaded image was empty.")
    return raw


async def _compress_gif_ffmpeg(
    raw_bytes: bytes,
    kind: Literal["avatar", "banner"],
    src_ext: str,
) -> bytes | None:
    """Compress an oversized animated GIF (or animated WebP) cleanly using FFmpeg."""
    if not FFMPEG_BIN:
        return None
    budget = _gif_budget_for_kind(kind)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        tmp_path = Path(tmpdir)
        in_path = tmp_path / f"input.{src_ext.lower()}"
        out_path = tmp_path / "output.gif"
        in_path.write_bytes(raw_bytes)

        for width, height, fps in (FFMPEG_GIF_PASS1[kind], FFMPEG_GIF_PASS2[kind]):
            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},fps={fps},split[s0][s1];"
                f"[s0]palettegen=stats_mode=diff[p];"
                f"[s1][p]paletteuse=dither=bayer:bayer_scale=3"
            )
            proc = await asyncio.create_subprocess_exec(
                FFMPEG_BIN,
                "-y",
                "-i",
                str(in_path),
                "-vf",
                vf,
                "-loop",
                "0",
                str(out_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr_bytes = await proc.communicate()
            if proc.returncode != 0 or not out_path.exists():
                logger.warning(
                    "FFmpeg GIF compression failed (rc=%s): %s",
                    proc.returncode,
                    stderr_bytes.decode("utf-8", errors="replace")[:300],
                )
                return None
            out_bytes = out_path.read_bytes()
            if len(out_bytes) <= budget:
                return out_bytes
        return out_path.read_bytes() if out_path.exists() else None


def _pillow_fallback_gif_sync(
    raw_bytes: bytes, kind: Literal["avatar", "banner"]
) -> bytes:
    """Lightweight Pillow BILINEAR resize fallback used only when FFmpeg is unavailable."""
    budget = _gif_budget_for_kind(kind)
    with Image.open(io.BytesIO(raw_bytes)) as img:
        default_dur = int(img.info.get("duration") or 80)
        frames: list[Image.Image] = []
        durations: list[int] = []
        for frame in ImageSequence.Iterator(img):
            durations.append(max(20, int(frame.info.get("duration") or default_dur or 80)))
            frames.append(frame.convert("RGBA"))

    for width, height, _ in (FFMPEG_GIF_PASS1[kind], FFMPEG_GIF_PASS2[kind]):
        fitted = [
            ImageOps.fit(
                f,
                (width, height),
                method=Image.Resampling.BILINEAR,
                centering=(0.5, 0.5),
            ).convert("P", palette=Image.Palette.ADAPTIVE)
            for f in frames
        ]
        buf = io.BytesIO()
        fitted[0].save(
            buf,
            format="GIF",
            save_all=True,
            append_images=fitted[1:],
            duration=durations,
            loop=0,
            disposal=2,
        )
        out = buf.getvalue()
        if len(out) <= budget or len(frames) <= 2:
            return out
        frames = frames[::2]
        durations = [min(65535, d * 2) for d in durations[::2]]

    return out


def _has_real_transparency(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        return rgba.getchannel("A").getextrema()[0] < 255
    return False


def _inspect_and_process_static_sync(
    raw_bytes: bytes, kind: Literal["avatar", "banner"]
) -> tuple[bool, str, bytes | None, str | None]:
    """Inspect magic bytes; fast-path return static bytes or report multi-frame animation.

    Returns ``(is_animated, src_format, static_bytes, static_mime)``.
    """
    max_bytes = _max_bytes_for_kind(kind)
    limit_mb = max_bytes // (1024 * 1024)
    if not raw_bytes:
        raise ValueError("Image data is empty.")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"Image exceeds the **{limit_mb} MB** size limit.")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_PIL_FORMATS:
                raise ValueError("Unsupported image format. Use PNG, JPEG, GIF, or WebP.")

            is_multi_frame = bool(
                getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1
            )
            if is_multi_frame:
                return True, fmt, None, None

            # Static PNG / JPEG / WebP / single-frame GIF
            oriented = ImageOps.exif_transpose(img)
            transparent = _has_real_transparency(oriented)
            target_size = TARGET_DIMENSIONS[kind]
            step_size = STATIC_STEPDOWN_DIMENSIONS[kind]

            if transparent:
                rgba = oriented.convert("RGBA")
                out = b""
                for size in (target_size, step_size):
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
                        return False, fmt, out, "image/png"
                return False, fmt, out, "image/png"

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
                    return False, fmt, out, "image/jpeg"

            smaller = ImageOps.fit(
                rgb,
                step_size,
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            buf = io.BytesIO()
            smaller.save(buf, format="JPEG", quality=75, optimize=True)
            return False, fmt, buf.getvalue(), "image/jpeg"
    except ValueError:
        raise
    except UnidentifiedImageError as exc:
        raise ValueError("Unsupported or invalid image. Use PNG, JPEG, GIF, or WebP.") from exc
    except OSError as exc:
        raise ValueError("Corrupted or unreadable image file.") from exc


async def _prepare_branding_image(
    raw_bytes: bytes, kind: Literal["avatar", "banner"]
) -> tuple[bytes, str]:
    """Validate/process branding media with zero-reencode GIF fast path & FFmpeg compression."""
    is_animated, fmt, static_bytes, static_mime = await asyncio.to_thread(
        _inspect_and_process_static_sync, raw_bytes, kind
    )
    if not is_animated:
        assert static_bytes is not None and static_mime is not None
        return static_bytes, static_mime

    budget = _gif_budget_for_kind(kind)
    if fmt == "GIF" and len(raw_bytes) <= budget:
        # Zero-reencode fast path: preserve 100% of original GIF frames & speed.
        return raw_bytes, "image/gif"

    compressed = await _compress_gif_ffmpeg(raw_bytes, kind, fmt)
    if compressed is not None and len(compressed) <= budget:
        return compressed, "image/gif"

    fallback = await asyncio.to_thread(_pillow_fallback_gif_sync, raw_bytes, kind)
    if compressed is not None and len(compressed) < len(fallback):
        return compressed, "image/gif"
    return fallback, "image/gif"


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
                    f"Discord rate-limited this update. Retry in about **{secs}s**.",
                )
            return True, RATE_LIMIT_GENERAL_MSG
        if exc.status == 403 or getattr(exc, "code", None) == 50013:
            return False, ROLE_HIERARCHY_FIX_MSG
        return False, "Discord could not apply that profile update right now."

    async def _patch_guild_member_me(
        self,
        guild_id: int,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, int | None, bool, str | None]:
        """Send PATCH /guilds/{guild_id}/members/@me via bot.http."""
        route = Route("PATCH", "/guilds/{guild_id}/members/@me", guild_id=guild_id)
        try:
            raw = await self.bot.http.request(route, json=payload)
            return (raw if isinstance(raw, dict) else {}), None, False, None
        except discord.HTTPException as exc:
            logger.warning(
                "PATCH /guilds/%s/members/@me failed: status=%s code=%s text=%s",
                guild_id,
                exc.status,
                getattr(exc, "code", None),
                exc.text or str(exc),
            )
            is_rl, msg = self._friendly_http_error(exc)
            return None, exc.status, is_rl, msg

    async def _apply_display_name_style(
        self,
        guild_id: int,
        font_id: int,
        effect_id: int,
        fcolor: str,
        gcolor: str | None,
    ) -> tuple[dict[str, Any] | None, int | None, bool, str | None, int]:
        """Push flat Nitro Display Name Style fields via PATCH /guilds/{guild_id}/members/@me."""
        f_match = HEX_COLOR_RE.match((fcolor or "#FFFFFF").strip())
        f_norm = f"#{f_match.group(1).upper()}" if f_match else "#FFFFFF"
        f_int = int(f_norm[1:], 16)

        g_norm: str | None = None
        if gcolor is not None and gcolor.strip():
            g_match = HEX_COLOR_RE.match(gcolor.strip())
            if g_match:
                g_norm = f"#{g_match.group(1).upper()}"

        if g_norm is not None and g_norm != f_norm:
            applied_effect = 2
            colors = [f_int, int(g_norm[1:], 16)]
        else:
            applied_effect = 1 if effect_id == 2 else effect_id
            colors = [f_int]

        payload = {
            "display_name_font_id": font_id,
            "display_name_effect_id": applied_effect,
            "display_name_colors": colors,
        }
        data, status, is_rl, api_err = await self._patch_guild_member_me(guild_id, payload)
        return data, status, is_rl, api_err, applied_effect

    async def _verify_style_patch(
        self,
        ctx: commands.Context[DhwaniBot],
        data: dict[str, Any] | None,
        status: int | None,
        is_rl: bool,
        api_err: str | None,
    ) -> bool:
        if is_rl:
            await send_neutral(ctx, "Rate Limited", api_err or RATE_LIMIT_GENERAL_MSG)
            return False
        if data is None:
            if status in (400, 403):
                await send_error(ctx, "Display Name Style Blocked", NITRO_STYLE_BLOCKED_MSG)
            else:
                await send_error(ctx, "Style Update Failed", api_err or NITRO_STYLE_BLOCKED_MSG)
            return False
        if data.get("display_name_styles") is None:
            await send_error(ctx, "Display Name Style Blocked", NITRO_STYLE_BLOCKED_MSG)
            return False
        return True

    async def _resolve_processed_media(
        self,
        ctx: commands.Context[DhwaniBot],
        kind: Literal["avatar", "banner"],
        image_url: str | None,
        attachment: discord.Attachment | None,
    ) -> tuple[tuple[bytes, str] | None, str | None]:
        max_bytes = _max_bytes_for_kind(kind)
        limit_mb = max_bytes // (1024 * 1024)
        chosen_attachment = attachment or (
            ctx.message.attachments[0]
            if getattr(ctx, "message", None) and ctx.message.attachments
            else None
        )
        try:
            if chosen_attachment is not None:
                if getattr(chosen_attachment, "size", 0) > max_bytes:
                    return None, f"Image exceeds the **{limit_mb} MB** size limit."
                try:
                    raw = await chosen_attachment.read()
                except discord.HTTPException:
                    raw = await _fetch_image_bytes(chosen_attachment.url, max_bytes=max_bytes)
            elif image_url:
                raw = await _fetch_image_bytes(image_url, max_bytes=max_bytes)
            else:
                return None, f"Attach an image file or provide an image URL (max **{limit_mb} MB**)."

            if len(raw) > max_bytes:
                return None, f"Image exceeds the **{limit_mb} MB** size limit."
            return await _prepare_branding_image(raw, kind), None
        except ValueError as exc:
            return None, str(exc)

    async def _update_guild_media(
        self,
        ctx: commands.Context[DhwaniBot],
        *,
        kind: Literal["avatar", "banner"],
        url: str | None,
        attachment: discord.Attachment | None,
    ) -> None:
        assert ctx.guild is not None
        label = "Avatar" if kind == "avatar" else "Banner"
        await ctx.defer()

        media, err = await self._resolve_processed_media(ctx, kind, url, attachment)
        if err or media is None:
            await send_error(ctx, f"Invalid {label}", err or "Invalid image.")
            return

        processed_bytes, mime_type = media
        prev_asset = (
            ctx.guild.me.guild_avatar if kind == "avatar" else ctx.guild.me.guild_banner
        )
        prev_hash = getattr(prev_asset, "key", None)

        b64 = base64.b64encode(processed_bytes).decode("ascii")
        data_uri = f"data:{mime_type};base64,{b64}"
        data, _status, is_rl, api_err = await self._patch_guild_member_me(
            ctx.guild.id, {kind: data_uri}
        )
        if is_rl:
            await send_neutral(ctx, "Rate Limited", api_err or RATE_LIMIT_MEDIA_MSG)
            return
        if api_err or data is None:
            await send_error(ctx, f"{label} Update Failed", api_err or f"Failed to update {kind}.")
            return

        new_hash = data.get(kind)
        if not new_hash:
            await send_error(
                ctx,
                f"{label} Not Saved",
                f"Discord returned OK without saving the server {kind} hash (check server boost tier or limits).",
            )
            return
        if prev_hash is not None and new_hash == prev_hash:
            await send_neutral(
                ctx,
                f"{label} Unchanged",
                f"Discord returned the same {kind} hash (`{new_hash}`) without applying a new update.",
            )
            return
        if mime_type == "image/gif" and not str(new_hash).startswith("a_"):
            await send_neutral(
                ctx,
                f"Animated {label} Rejected",
                f"Discord flattened the GIF into static hash `{new_hash}` (server boost tier or frame limit).",
            )
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Server {label} Updated",
            f"Server {'avatar' if kind == 'avatar' else 'banner'} updated.",
            footer="",
        )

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
        style = await self.bot.db.get_branding_style(ctx.guild.id)
        p = (await self.bot.db.get_prefixes_ordered(ctx.guild.id))[0]
        color_disp = (
            f"`#{branding.accent_color:06X}`"
            if branding.accent_color is not None
            else "Default (`#3498DB`)"
        )
        bio_disp = branding.bio or "Default"
        font_name = _FONT_NAMES_BY_ID.get(style.font_id, "Default")
        effect_name = _EFFECT_NAMES_BY_ID.get(style.effect_id, "Solid")
        style_disp = (
            f"{font_name} ({effect_name}) • `{style.fcolor}` → `{style.gcolor}`"
            if style.gcolor
            else f"{font_name} ({effect_name}) • `{style.fcolor}`"
        )

        await send_info(
            ctx,
            f"{e('dw_info')} Server Branding — {ctx.guild.name}",
            (
                f"`{p}branding name <text>` • `{p}branding avatar [url/file]` • `{p}branding banner [url/file]`\n"
                f"`{p}branding bio <text>` • `{p}branding font <style> [effect] [color]` • `{p}branding color <hex>`\n"
                f"`{p}branding fcolor <#hex>` • `{p}branding gcolor <#hex>` • `{p}branding reset [target]`"
            ),
            fields=[
                ("Nickname", ctx.guild.me.display_name),
                ("Display Style", style_disp),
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
        if (
            not ctx.guild.me.guild_permissions.change_nickname
            and not ctx.guild.me.guild_permissions.manage_nicknames
        ):
            await send_error(
                ctx,
                "Missing Permission",
                "Dhwani needs **Change Nickname** permission to update her server name.",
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
        description="Set Dhwani's per-server avatar (PNG, JPEG, GIF, WebP up to 8 MB).",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(
        url="Direct image URL (optional if attaching a file).",
        attachment="Uploaded image file (PNG, JPEG, GIF, or WebP up to 8 MB).",
    )
    async def brand_avatar(
        self,
        ctx: commands.Context[DhwaniBot],
        url: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        await self._update_guild_media(ctx, kind="avatar", url=url, attachment=attachment)

    @brand_group.command(
        name="banner",
        description="Set Dhwani's per-server banner (PNG, JPEG, GIF, WebP up to 10 MB).",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(
        url="Direct image URL (optional if attaching a file).",
        attachment="Uploaded image file (PNG, JPEG, GIF, or WebP up to 10 MB).",
    )
    async def brand_banner(
        self,
        ctx: commands.Context[DhwaniBot],
        url: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return
        await self._update_guild_media(ctx, kind="banner", url=url, attachment=attachment)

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

        data, status, is_rl, api_err = await self._patch_guild_member_me(
            ctx.guild.id, {"bio": clean}
        )
        if data is None:
            if is_rl:
                await send_neutral(ctx, "Rate Limited", api_err or RATE_LIMIT_GENERAL_MSG)
            elif status == 400:
                await send_error(ctx, "Bio Update Failed", "Discord rejected this server bio update.")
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
        description="Set Dhwani's Nitro Display Name Style font, effect, and color.",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(
        font="Display Name Font choice.",
        effect="Optional effect style (preserves saved style or defaults to Solid).",
        color="Optional #RRGGBB hex primary color (preserves saved color if omitted).",
    )
    async def brand_font(
        self,
        ctx: commands.Context[DhwaniBot],
        font: NitroFontConverter,
        effect: NitroEffectConverter | None = None,
        color: str | None = None,
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        style = await self.bot.db.get_branding_style(ctx.guild.id)
        font_id = DISPLAY_NAME_FONTS[font]
        effect_id = DISPLAY_NAME_EFFECTS[effect] if effect is not None else style.effect_id
        fcolor = style.fcolor

        if color is not None:
            m1 = HEX_COLOR_RE.match(color.strip())
            if not m1:
                await send_error(
                    ctx,
                    "Invalid Hex Color",
                    "Provide a valid `#RRGGBB` hex color (e.g. `#FFFFFF`).",
                )
                return
            fcolor = f"#{m1.group(1).upper()}"

        data, status, is_rl, api_err, applied_effect = await self._apply_display_name_style(
            ctx.guild.id, font_id, effect_id, fcolor, style.gcolor
        )
        if not await self._verify_style_patch(ctx, data, status, is_rl, api_err):
            return

        await self.bot.db.upsert_branding_style(
            ctx.guild.id,
            font_id=font_id,
            effect_id=applied_effect,
            fcolor=fcolor,
            gcolor=style.gcolor,
        )
        applied_name = _EFFECT_NAMES_BY_ID.get(applied_effect, "Solid")
        await send_success(
            ctx,
            f"{e('dw_success')} Display Name Style Updated",
            f"Applied **{font}** (`{applied_name}`, `{fcolor}`) in **{ctx.guild.name}**.",
        )

    @brand_group.command(
        name="fcolor",
        description="Set Dhwani's primary display name color (#RRGGBB).",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(hex_code="Primary #RRGGBB hex color (e.g. #FF5733 or FF5733).")
    async def brand_fcolor(
        self, ctx: commands.Context[DhwaniBot], hex_code: str
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        m1 = HEX_COLOR_RE.match(hex_code.strip())
        if not m1:
            await send_error(
                ctx,
                "Invalid Hex Color",
                "Provide a valid `#RRGGBB` hex color (e.g. `#FF5733` or `FF5733`).",
            )
            return

        new_fcolor = f"#{m1.group(1).upper()}"
        style = await self.bot.db.get_branding_style(ctx.guild.id)
        data, status, is_rl, api_err, applied_effect = await self._apply_display_name_style(
            ctx.guild.id, style.font_id, style.effect_id, new_fcolor, style.gcolor
        )
        if not await self._verify_style_patch(ctx, data, status, is_rl, api_err):
            return

        await self.bot.db.upsert_branding_style(
            ctx.guild.id,
            effect_id=applied_effect,
            fcolor=new_fcolor,
        )
        note = (
            f"Primary font color set to `{new_fcolor}` (gradient with `{style.gcolor}`)."
            if (style.gcolor and style.gcolor != new_fcolor)
            else f"Primary font color set to `{new_fcolor}`."
        )
        await send_success(ctx, f"{e('dw_success')} Font Color Updated", note)

    @brand_group.command(
        name="gcolor",
        description="Set Dhwani's secondary gradient display name color (#RRGGBB).",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(hex_code="Secondary gradient #RRGGBB hex color (e.g. #33C1FF or 33C1FF).")
    async def brand_gcolor(
        self, ctx: commands.Context[DhwaniBot], hex_code: str
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        m1 = HEX_COLOR_RE.match(hex_code.strip())
        if not m1:
            await send_error(
                ctx,
                "Invalid Hex Color",
                "Provide a valid `#RRGGBB` hex color (e.g. `#33C1FF` or `33C1FF`).",
            )
            return

        new_gcolor = f"#{m1.group(1).upper()}"
        style = await self.bot.db.get_branding_style(ctx.guild.id)
        data, status, is_rl, api_err, applied_effect = await self._apply_display_name_style(
            ctx.guild.id, style.font_id, 2, style.fcolor, new_gcolor
        )
        if not await self._verify_style_patch(ctx, data, status, is_rl, api_err):
            return

        await self.bot.db.upsert_branding_style(
            ctx.guild.id,
            effect_id=applied_effect,
            gcolor=new_gcolor,
        )
        await send_success(
            ctx,
            f"{e('dw_success')} Gradient Color Updated",
            f"Gradient set to `{style.fcolor}` → `{new_gcolor}`.",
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
        description="Reset a specific branding setting (name, bio, avatar, banner, font, fcolor, gcolor, color) or all.",
    )
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(target="What to reset (defaults to all).")
    @app_commands.choices(
        target=[
            app_commands.Choice(name="All", value="all"),
            app_commands.Choice(name="Name", value="name"),
            app_commands.Choice(name="Bio", value="bio"),
            app_commands.Choice(name="Avatar", value="avatar"),
            app_commands.Choice(name="Banner", value="banner"),
            app_commands.Choice(name="Font", value="font"),
            app_commands.Choice(name="Primary Font Color (fcolor)", value="fcolor"),
            app_commands.Choice(name="Gradient Color (gcolor)", value="gcolor"),
            app_commands.Choice(name="Both Font Colors (color)", value="color"),
        ]
    )
    async def brand_reset(
        self, ctx: commands.Context[DhwaniBot], target: str = "all"
    ) -> None:
        if not await self._require_admin(ctx) or ctx.guild is None:
            return

        canonical = _RESET_TARGETS.get(target.strip().lower())
        if canonical is None:
            await send_error(
                ctx,
                "Invalid Reset Target",
                "Choose one of: `all`, `name`, `bio`, `avatar` (`pfp`), `banner`, `font`, `fcolor`, `gcolor`, `color`.",
            )
            return

        await ctx.defer()
        guild_id = ctx.guild.id

        if canonical == "name":
            try:
                await ctx.guild.me.edit(
                    nick=None,
                    reason=f"Per-server nickname reset by {ctx.author}",
                )
            except discord.HTTPException as exc:
                is_rl, msg = self._friendly_http_error(exc)
                await send_neutral(ctx, "Reset Failed", msg)
                return
            await send_success(ctx, f"{e('dw_success')} Branding Reset", "Reset server nickname.")
            return

        if canonical in {"avatar", "banner"}:
            kwargs = {"avatar": None} if canonical == "avatar" else {"banner": None}
            try:
                await ctx.guild.me.edit(
                    **kwargs,  # type: ignore[arg-type]
                    reason=f"Per-server {canonical} reset by {ctx.author}",
                )
            except discord.HTTPException as exc:
                _, msg = self._friendly_http_error(exc)
                await send_neutral(ctx, "Reset Failed", msg)
                return
            await send_success(
                ctx, f"{e('dw_success')} Branding Reset", f"Reset server {canonical}."
            )
            return

        if canonical == "bio":
            data, _, is_rl, api_err = await self._patch_guild_member_me(guild_id, {"bio": ""})
            if is_rl or data is None:
                await send_neutral(ctx, "Reset Failed", api_err or "Could not reset server bio.")
                return
            await self.bot.db.set_branding_field(guild_id, bio=None)
            await send_success(ctx, f"{e('dw_success')} Branding Reset", "Reset server bio.")
            return

        if canonical in {"font", "fcolor", "gcolor", "color"}:
            style = await self.bot.db.get_branding_style(guild_id)
            new_font = 11 if canonical == "font" else style.font_id
            new_fcolor = "#FFFFFF" if canonical in {"fcolor", "color"} else style.fcolor
            new_gcolor = None if canonical in {"gcolor", "color"} else style.gcolor
            new_effect = (
                1
                if (canonical in {"gcolor", "color"} and style.effect_id == 2)
                else style.effect_id
            )

            data, status, is_rl, api_err, applied_effect = await self._apply_display_name_style(
                guild_id, new_font, new_effect, new_fcolor, new_gcolor
            )
            if not await self._verify_style_patch(ctx, data, status, is_rl, api_err):
                return

            await self.bot.db.upsert_branding_style(
                guild_id,
                font_id=new_font,
                effect_id=applied_effect,
                fcolor=new_fcolor,
                gcolor=new_gcolor,
            )
            summary_map = {
                "font": "Reset display name font to **Default**.",
                "fcolor": "Reset primary font color to `#FFFFFF`.",
                "gcolor": "Cleared secondary gradient color (reverted to primary color).",
                "color": "Reset font colors to single-color `#FFFFFF`.",
            }
            await send_success(
                ctx, f"{e('dw_success')} Branding Reset", summary_map[canonical]
            )
            return

        # canonical == "all"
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

        for extra_payload in (
            {"bio": ""},
            {
                "display_name_font_id": None,
                "display_name_effect_id": None,
                "display_name_colors": None,
            },
        ):
            _d, _st, is_rl_x, x_err = await self._patch_guild_member_me(
                guild_id, extra_payload
            )
            if is_rl_x and rate_limit_msg is None:
                rate_limit_msg = x_err

        await self.bot.db.reset_branding(guild_id)
        await self.bot.db.reset_branding_style(guild_id)

        if rate_limit_msg:
            await send_neutral(ctx, "Partial Reset", rate_limit_msg)
            return
        if err_msg:
            await send_neutral(ctx, "Partial Reset", err_msg)
            return

        await send_success(
            ctx,
            f"{e('dw_success')} Branding Reset",
            f"Restored all branding defaults in **{ctx.guild.name}**.",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register BrandingCog with the bot."""
    await bot.add_cog(BrandingCog(bot))

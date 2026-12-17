"""Playful server fun commands (?gay, ?lesbian, ?pp, ?ship, ?quote)."""

from __future__ import annotations

import asyncio
import io
import logging
import math
import random
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import discord
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps
from discord import app_commands
from discord.ext import commands

from utils.embeds import COLOR_INFO, error_embed, send_card, send_error, send_info
from utils.emojis import get_emoji
from utils.resolvers import FlexibleMember, StrictMember

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.fun")

CANVAS_WIDTH = 1280
CANVAS_HEIGHT = 720
SHIP_PINK = (255, 77, 141)
SHIP_BG = (11, 11, 13)
SHIP_TRACK = (35, 32, 36)
SHIP_PILL_BG = (33, 18, 24)
SHIP_PILL_BORDER = (82, 35, 54)
QUOTE_BG = (5, 5, 7)

FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
FONT_FILES: dict[str, str] = {
    "Inter": "Inter-Regular.ttf",
    "PolySans": "PolySans.ttf",
    "JetBrains Mono": "JetBrainsMono-Regular.ttf",
    "Times New Roman": "TimesNewRoman.ttf",
}
BOLD_FONT_FILE = "Inter-Bold.ttf"

ColorMode = Literal["bw", "colored"]
QuoteFontName = Literal["Inter", "PolySans", "JetBrains Mono", "Times New Roman"]

_FONT_MATCHERS: dict[str, tuple[str, ...]] = {
    "Inter": ("inter-regular", "inter"),
    "InterBold": ("inter-bold", "bold"),
    "PolySans": ("polysans", "plusjakarta", "dmsans"),
    "JetBrains Mono": ("jetbrains",),
    "Times New Roman": ("times", "tinos"),
}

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

_SHIP_VERDICTS: tuple[tuple[int, str], ...] = (
    (25, "not even the stars can save this..."),
    (50, "these two might work something out..."),
    (75, "there's definitely a spark here..."),
    (100, "soulmates locked in, zero doubts..."),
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


def _build_ship_name(first_name: str, second_name: str) -> str:
    a = first_name.strip() or "User"
    b = second_name.strip() or "Match"
    a_cut = max(1, math.ceil(len(a) / 2))
    b_cut = len(b) // 2
    combined = (a[:a_cut] + b[b_cut:]).strip()
    return combined or f"{a[:2]}{b[-2:]}"


@lru_cache(maxsize=8)
def _discover_font_files() -> dict[str, Path]:
    """Scan assets/fonts for valid .ttf/.otf font files mapped case-insensitively."""
    discovered: dict[str, Path] = {}
    if not FONTS_DIR.is_dir():
        logger.warning("Fonts directory does not exist: %s", FONTS_DIR)
        return discovered

    font_paths = sorted(
        p
        for p in FONTS_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in {".ttf", ".otf"}
    )
    if not font_paths:
        logger.warning("No .ttf or .otf font files found in %s.", FONTS_DIR)
        return discovered

    for style, tokens in _FONT_MATCHERS.items():
        for token in tokens:
            match = next(
                (p for p in font_paths if token in p.name.lower()),
                None,
            )
            if match is not None:
                discovered[style] = match
                break

    if "fallback" not in discovered:
        discovered["fallback"] = discovered.get("Inter") or font_paths[0]
    return discovered


@lru_cache(maxsize=64)
def _get_font(
    style: str = "Inter",
    size: int = 32,
    *,
    bold: bool = False,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a TrueType/OpenType font for the given style, falling back only if no fonts exist."""
    font_map = _discover_font_files()
    preferred_key = "InterBold" if bold and "InterBold" in font_map else style
    candidates: list[Path] = []
    for key in (preferred_key, "Inter", "fallback"):
        candidate = font_map.get(key)
        if candidate is not None and candidate not in candidates:
            candidates.append(candidate)

    for path in candidates:
        try:
            return ImageFont.truetype(str(path), size=size)
        except OSError as exc:
            logger.warning("Failed to open font file '%s': %s", path, exc)

    logger.warning(
        "Falling back to Pillow default font because no usable .ttf/.otf files were found in %s.",
        FONTS_DIR,
    )
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _load_font(
    font_key: str = "Inter",
    size: int = 32,
    *,
    bold: bool = False,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return _get_font(font_key, size, bold=bold)


@lru_cache(maxsize=8)
def _missing_glyph_bitmap(font_key: str, bold: bool) -> bytes:
    font = _load_font(font_key, 32, bold=bold)
    return bytes(font.getmask("\U0010FFFF"))


@lru_cache(maxsize=2048)
def _is_glyph_supported(font_key: str, bold: bool, ch: str) -> bool:
    if ch in {"\n", " "}:
        return True
    cat = unicodedata.category(ch)
    if cat in {"Cc", "Cf", "Cs", "Co", "Cn", "Mn", "Me"}:
        return False
    font = _load_font(font_key, 32, bold=bold)
    missing = _missing_glyph_bitmap(font_key, bold)
    try:
        return bytes(font.getmask(ch)) != missing
    except Exception:
        return False


def _sanitize_text(
    text: str,
    *,
    fallback: str = "",
    font_key: str = "Inter",
    bold: bool = False,
    preserve_newlines: bool = False,
) -> str:
    """Normalize text and strip characters missing from the .ttf font so no missing-glyph boxes appear."""

    def _clean(raw: str) -> str:
        normalized = unicodedata.normalize("NFKC", raw)
        normalized = normalized.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
        out_chars: list[str] = []
        for ch in normalized:
            if ch == "\n":
                out_chars.append("\n" if preserve_newlines else " ")
            elif _is_glyph_supported(font_key, bold, ch):
                out_chars.append(ch)
        joined = "".join(out_chars)
        if preserve_newlines:
            lines = [re.sub(r" {2,}", " ", ln).strip() for ln in joined.split("\n")]
            return "\n".join(ln for ln in lines if ln).strip()
        return re.sub(r"\s+", " ", joined).strip()

    cleaned = _clean(text)
    if not cleaned and fallback:
        cleaned = _clean(fallback)
    return cleaned


def _decode_avatar_image(avatar_bytes: bytes | None) -> Image.Image:
    if avatar_bytes:
        try:
            with Image.open(io.BytesIO(avatar_bytes)) as img:
                return img.convert("RGBA")
        except Exception:
            pass
    return Image.new("RGBA", (512, 512), (48, 48, 56, 255))


def _make_circular_avatar_with_ring(
    avatar_bytes: bytes | None,
    *,
    diameter: int = 260,
    ring_width: int = 6,
    ring_color: tuple[int, int, int] = SHIP_PINK,
) -> Image.Image:
    """Create a supersampled anti-aliased circular avatar framed by a crisp colored ring."""
    scale = 4
    total = diameter + (ring_width * 2)
    ss_total = total * scale
    ss_avatar = diameter * scale
    ss_pad = ring_width * scale

    avatar_rgba = ImageOps.fit(
        _decode_avatar_image(avatar_bytes),
        (ss_avatar, ss_avatar),
        method=Image.Resampling.LANCZOS,
    )
    mask = Image.new("L", (ss_avatar, ss_avatar), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, ss_avatar - 1, ss_avatar - 1), fill=255)

    canvas = Image.new("RGBA", (ss_total, ss_total), (0, 0, 0, 0))
    ImageDraw.Draw(canvas).ellipse(
        (0, 0, ss_total - 1, ss_total - 1),
        fill=(*ring_color, 255),
    )
    canvas.paste(avatar_rgba, (ss_pad, ss_pad), mask)
    return canvas.resize((total, total), Image.Resampling.LANCZOS)


def _draw_vector_heart(width: int = 216, height: int = 198) -> Image.Image:
    """Render a smooth anti-aliased vector heart via parametric supersampling."""
    scale = 4
    ss_w, ss_h = width * scale, height * scale
    raw_pts: list[tuple[float, float]] = []
    steps = 360
    for i in range(steps):
        t = (2.0 * math.pi * i) / steps
        x = 16.0 * (math.sin(t) ** 3)
        y = -(
            13.0 * math.cos(t)
            - 5.0 * math.cos(2.0 * t)
            - 2.0 * math.cos(3.0 * t)
            - math.cos(4.0 * t)
        )
        raw_pts.append((x, y))

    min_x = min(p[0] for p in raw_pts)
    max_x = max(p[0] for p in raw_pts)
    min_y = min(p[1] for p in raw_pts)
    max_y = max(p[1] for p in raw_pts)
    span_x = max_x - min_x
    span_y = max_y - min_y

    margin = 6.0 * scale
    usable_w = ss_w - (2.0 * margin)
    usable_h = ss_h - (2.0 * margin)
    scaled_pts = [
        (
            margin + ((px - min_x) / span_x) * usable_w,
            margin + ((py - min_y) / span_y) * usable_h,
        )
        for px, py in raw_pts
    ]

    heart = Image.new("RGBA", (ss_w, ss_h), (0, 0, 0, 0))
    ImageDraw.Draw(heart).polygon(scaled_pts, fill=(*SHIP_PINK, 255))
    return heart.resize((width, height), Image.Resampling.LANCZOS)


def _fit_font_for_width(
    text: str,
    *,
    max_width: int,
    start_size: int,
    min_size: int,
    font_key: str = "Inter",
    bold: bool = False,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for sz in range(start_size, min_size - 1, -2):
        font = _get_font(font_key, sz, bold=bold)
        if font.getlength(text) <= max_width:
            return font
    return _get_font(font_key, min_size, bold=bold)


def _render_ship_image(
    *,
    author_name: str,
    author_fallback: str,
    target_name: str,
    target_fallback: str,
    author_avatar_bytes: bytes | None,
    target_avatar_bytes: bytes | None,
    pct: int,
) -> io.BytesIO:
    """Render the 1280x720 16:9 compatibility ship card in PNG format."""
    clean_author = _sanitize_text(author_name, fallback=author_fallback, bold=True) or "User"
    clean_target = _sanitize_text(target_name, fallback=target_fallback, bold=True) or "User"
    verdict = _pick_tier_verdict(pct, _SHIP_VERDICTS)
    ship_name = _build_ship_name(clean_author, clean_target)

    base = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (*SHIP_BG, 255))

    # Subtle radial rose-pink glow behind center heart
    glow = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse((350, 110, 930, 560), fill=(*SHIP_PINK, 64))
    gdraw.ellipse((460, 185, 820, 485), fill=(*SHIP_PINK, 52))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=110))
    base = Image.alpha_composite(base, glow)

    draw = ImageDraw.Draw(base)

    # Top centered header: "{Author} + {Target}" with pink "+"
    header_full = f"{clean_author} + {clean_target}"
    header_font = _fit_font_for_width(
        header_full, max_width=1140, start_size=40, min_size=22, bold=True
    )
    w_author = header_font.getlength(clean_author)
    w_plus = header_font.getlength(" + ")
    w_target = header_font.getlength(clean_target)
    total_w = w_author + w_plus + w_target
    start_x = (CANVAS_WIDTH - total_w) / 2.0
    header_y = 58
    draw.text((start_x, header_y), clean_author, font=header_font, fill=(255, 255, 255, 255), anchor="lm")
    draw.text((start_x + w_author, header_y), " + ", font=header_font, fill=(*SHIP_PINK, 255), anchor="lm")
    draw.text((start_x + w_author + w_plus, header_y), clean_target, font=header_font, fill=(255, 255, 255, 255), anchor="lm")

    # Left & Right circular avatars (260x260 inner + 6px pink ring)
    left_ring = _make_circular_avatar_with_ring(
        author_avatar_bytes, diameter=260, ring_width=6, ring_color=SHIP_PINK
    )
    right_ring = _make_circular_avatar_with_ring(
        target_avatar_bytes, diameter=260, ring_width=6, ring_color=SHIP_PINK
    )
    center_y = 320
    base.paste(left_ring, (280 - (left_ring.width // 2), center_y - (left_ring.height // 2)), left_ring)
    base.paste(right_ring, (1000 - (right_ring.width // 2), center_y - (right_ring.height // 2)), right_ring)

    # Center solid pink vector heart + bold white percentage
    heart_img = _draw_vector_heart(214, 196)
    base.paste(heart_img, (640 - (heart_img.width // 2), center_y - (heart_img.height // 2)), heart_img)
    pct_font = _load_font("Inter", 48 if pct < 100 else 44, bold=True)
    draw.text((640, center_y - 6), f"{pct}%", font=pct_font, fill=(255, 255, 255, 255), anchor="mm")

    # Supersampled horizontal rounded progress bar (460 x 24 px)
    bar_w, bar_h = 460, 24
    bar_x = (CANVAS_WIDTH - bar_w) // 2
    bar_y = 490
    ss = 4
    bar_layer = Image.new("RGBA", (bar_w * ss, bar_h * ss), (0, 0, 0, 0))
    track_mask = Image.new("L", (bar_w * ss, bar_h * ss), 0)
    ImageDraw.Draw(track_mask).rounded_rectangle(
        (0, 0, (bar_w * ss) - 1, (bar_h * ss) - 1), radius=12 * ss, fill=255
    )
    bar_content = Image.new("RGBA", (bar_w * ss, bar_h * ss), (*SHIP_TRACK, 255))
    if pct > 0:
        fill_w = max(24 * ss, int((bar_w * ss) * (min(100, pct) / 100.0)))
        ImageDraw.Draw(bar_content).rounded_rectangle(
            (0, 0, fill_w - 1, (bar_h * ss) - 1), radius=12 * ss, fill=(*SHIP_PINK, 255)
        )
    bar_layer.paste(bar_content, (0, 0), track_mask)
    bar_small = bar_layer.resize((bar_w, bar_h), Image.Resampling.LANCZOS)
    base.paste(bar_small, (bar_x, bar_y), bar_small)

    # Verdict string below progress bar
    verdict_font = _load_font("Inter", 26, bold=False)
    draw.text((640, 558), verdict, font=verdict_font, fill=(210, 208, 218, 255), anchor="mm")

    # Dark rounded pill badge with combined ship name
    pill_font = _fit_font_for_width(
        ship_name, max_width=520, start_size=28, min_size=18, bold=True
    )
    pill_text_w = pill_font.getlength(ship_name)
    pill_w = max(180, int(pill_text_w + 64))
    pill_h = 52
    pill_x0 = (CANVAS_WIDTH - pill_w) // 2
    pill_y0 = 602
    draw.rounded_rectangle(
        (pill_x0, pill_y0, pill_x0 + pill_w, pill_y0 + pill_h),
        radius=26,
        fill=(*SHIP_PILL_BG, 255),
        outline=(*SHIP_PILL_BORDER, 255),
        width=2,
    )
    draw.text(
        (640, pill_y0 + (pill_h // 2)),
        ship_name,
        font=pill_font,
        fill=(*SHIP_PINK, 255),
        anchor="mm",
    )

    out = io.BytesIO()
    base.convert("RGB").save(out, format="PNG", optimize=True)
    out.seek(0)
    return out


def _wrap_text_to_width(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    """Wrap multi-paragraph text strictly by rendered pixel width."""
    wrapped: list[str] = []
    paragraphs = text.split("\n")
    for para in paragraphs:
        words = para.split(" ")
        if not words or para == "":
            wrapped.append("")
            continue
        current_line = ""
        for word in words:
            candidate = word if not current_line else f"{current_line} {word}"
            if font.getlength(candidate) <= max_width:
                current_line = candidate
            else:
                if current_line:
                    wrapped.append(current_line)
                    current_line = ""
                if font.getlength(word) <= max_width:
                    current_line = word
                else:
                    # Hard-break an oversized single token so nothing clips horizontally.
                    chunk = ""
                    for ch in word:
                        if font.getlength(chunk + ch) <= max_width:
                            chunk += ch
                        else:
                            if chunk:
                                wrapped.append(chunk)
                            chunk = ch
                    current_line = chunk
        if current_line:
            wrapped.append(current_line)
    return wrapped or [""]


def _render_quote_image(
    *,
    avatar_bytes: bytes | None,
    quote_text: str,
    display_name: str,
    username: str,
    color_mode: str = "bw",
    font_style: str = "Inter",
    font_name: str | None = None,
) -> io.BytesIO:
    """Render the 1280x720 16:9 quote graphic with blended left avatar and right typography."""
    resolved_font = font_name or font_style or "Inter"
    normalized_color = color_mode.strip().lower()
    is_bw = normalized_color in {"bw", "b&w"}

    clean_quote = _sanitize_text(
        quote_text,
        fallback="...",
        font_key=resolved_font,
        preserve_newlines=True,
    ) or "..."
    clean_display = (
        _sanitize_text(display_name, fallback=username, bold=True) or "User"
    )
    clean_username = _sanitize_text(username, fallback="user") or "user"

    canvas = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), QUOTE_BG)

    # Left 50% (0..640 x 0..720): scaled avatar blended smoothly into pure black across x=440..640
    left_w = 640
    avatar = ImageOps.fit(
        _decode_avatar_image(avatar_bytes).convert("RGB"),
        (left_w, CANVAS_HEIGHT),
        method=Image.Resampling.LANCZOS,
    )
    if is_bw:
        avatar = ImageEnhance.Contrast(ImageOps.grayscale(avatar)).enhance(1.12).convert("RGB")

    fade_start = 440
    fade_row = Image.new("L", (left_w, 1), 255)
    for x in range(fade_start, left_w):
        progress = (x - fade_start) / max(1, (left_w - 1) - fade_start)
        alpha = int(round(255 * 0.5 * (1.0 + math.cos(math.pi * progress))))
        fade_row.putpixel((x, 0), max(0, min(255, alpha)))
    fade_mask = fade_row.resize((left_w, CANVAS_HEIGHT), Image.Resampling.NEAREST)
    canvas.paste(avatar, (0, 0), fade_mask)

    draw = ImageDraw.Draw(canvas)

    # Right 50% (640..1280): quote mark, wrapped quote body, attribution
    text_x = 676
    max_text_w = 548
    max_body_h = 370

    chosen_font = _get_font(resolved_font, 22, bold=False)
    chosen_lines: list[str] = [clean_quote]
    line_step = 30
    for size in (44, 38, 32, 26, 22):
        candidate_font = _get_font(resolved_font, size, bold=False)
        lines = _wrap_text_to_width(clean_quote, candidate_font, max_text_w)
        step = int(size * 1.32)
        total_h = len(lines) * step
        if total_h <= max_body_h or size == 22:
            chosen_font = candidate_font
            chosen_lines = lines
            line_step = step
            if total_h > max_body_h and size == 22:
                max_lines = max(1, max_body_h // step)
                chosen_lines = lines[:max_lines]
                last = chosen_lines[-1]
                while last and candidate_font.getlength(f"{last}...") > max_text_w:
                    last = last[:-1]
                chosen_lines[-1] = f"{last.rstrip()}..."
            break

    quote_mark_font = _get_font(resolved_font, 96, bold=False)
    body_h = len(chosen_lines) * line_step
    attr_block_h = 74
    mark_h = 56
    total_block_h = mark_h + body_h + 28 + attr_block_h
    top_y = max(48, (CANVAS_HEIGHT - total_block_h) // 2)

    # Opening quote mark
    draw.text((text_x - 4, top_y - 12), "“", font=quote_mark_font, fill=(74, 74, 80))

    # Quote lines
    cursor_y = top_y + mark_h
    for ln in chosen_lines:
        if ln:
            draw.text((text_x, cursor_y), ln, font=chosen_font, fill=(255, 255, 255))
        cursor_y += line_step

    # Attribution
    attr_y = cursor_y + 24
    author_font = _fit_font_for_width(
        f"— {clean_display}", max_width=max_text_w, start_size=28, min_size=18, bold=True
    )
    user_font = _fit_font_for_width(
        f"@{clean_username}", max_width=max_text_w, start_size=22, min_size=16, font_key="Inter", bold=False
    )
    draw.text((text_x, attr_y), f"— {clean_display}", font=author_font, fill=(255, 255, 255))
    draw.text((text_x, attr_y + 38), f"@{clean_username}", font=user_font, fill=(122, 122, 130))

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    out.seek(0)
    return out


async def _read_avatar_bytes(user: discord.abc.User, *, size: int = 1024) -> bytes | None:
    try:
        return await user.display_avatar.replace(format="png", size=size).read()
    except Exception:
        try:
            return await user.default_avatar.replace(format="png", size=size).read()
        except Exception:
            return None


def _resolve_clean_prefix_text(message: discord.Message | None, raw_text: str) -> str:
    """Resolve user/channel/role mentions in prefix command args cleanly into readable text."""
    text = raw_text.strip()
    if message is None or not text:
        return text
    for member in message.mentions:
        name = f"@{member.display_name}"
        text = text.replace(f"<@{member.id}>", name).replace(f"<@!{member.id}>", name)
    for role in message.role_mentions:
        text = text.replace(f"<@&{role.id}>", f"@{role.name}")
    for ch in getattr(message, "channel_mentions", ()):
        text = text.replace(f"<#{ch.id}>", f"#{ch.name}")
    return text


# ----------------------------------------------------------------------
# Interactive 60s Customization View for ?quote
# ----------------------------------------------------------------------


class QuoteColorSelect(discord.ui.Select):
    def __init__(self, current_mode: ColorMode = "bw") -> None:
        options = [
            discord.SelectOption(
                label="B&W",
                value="bw",
                description="Classic black & white avatar fade",
                default=(current_mode == "bw"),
            ),
            discord.SelectOption(
                label="Colored",
                value="colored",
                description="Keep full-color avatar",
                default=(current_mode == "colored"),
            ),
        ]
        super().__init__(
            placeholder="Color Style...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, QuoteView):
            return
        if interaction.user.id != view.author_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not For You",
                    f"Only <@{view.author_id}> can customize this quote.",
                    guild_id=view.guild_id,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer()
        await view._handle_update(interaction, color_mode=self.values[0])  # type: ignore[arg-type]


class QuoteFontSelect(discord.ui.Select):
    def __init__(self, current_font: QuoteFontName = "Inter") -> None:
        options = [
            discord.SelectOption(
                label=name,
                value=name,
                default=(current_font == name),
            )
            for name in ("Inter", "PolySans", "JetBrains Mono", "Times New Roman")
        ]
        super().__init__(
            placeholder="Font Family...",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, QuoteView):
            return
        if interaction.user.id != view.author_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not For You",
                    f"Only <@{view.author_id}> can customize this quote.",
                    guild_id=view.guild_id,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer()
        await view._handle_update(interaction, font_style=self.values[0])  # type: ignore[arg-type]


class QuoteView(discord.ui.View):
    """60-second interactive color and font customizer for ?quote."""

    def __init__(
        self,
        *,
        invoker_id: int,
        guild_id: int | None,
        avatar_bytes: bytes | None,
        quote_text: str,
        display_name: str,
        username: str,
    ) -> None:
        super().__init__(timeout=60)
        self.author_id = invoker_id
        self.invoker_id = invoker_id
        self.guild_id = guild_id
        self.avatar_bytes = avatar_bytes
        self.quote_text = quote_text
        self.display_name = display_name
        self.username = username
        self.color_mode: ColorMode = "bw"
        self.font_style: QuoteFontName = "Inter"
        self.message: discord.Message | None = None

        self.color_select = QuoteColorSelect(self.color_mode)
        self.font_select = QuoteFontSelect(self.font_style)
        self.add_item(self.color_select)
        self.add_item(self.font_select)

    async def _handle_update(
        self,
        interaction: discord.Interaction,
        *,
        color_mode: ColorMode | None = None,
        font_style: QuoteFontName | None = None,
    ) -> None:
        if color_mode is not None:
            self.color_mode = color_mode
            for opt in self.color_select.options:
                opt.default = opt.value == color_mode
        if font_style is not None:
            self.font_style = font_style
            for opt in self.font_select.options:
                opt.default = opt.value == font_style

        try:
            buf = await asyncio.to_thread(
                _render_quote_image,
                avatar_bytes=self.avatar_bytes,
                quote_text=self.quote_text,
                display_name=self.display_name,
                username=self.username,
                color_mode=self.color_mode,
                font_style=self.font_style,
            )
            await interaction.edit_original_response(
                attachments=[discord.File(buf, filename="Dhwani_Quote.png")],
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as exc:
            logger.exception("Failed updating quote image via dropdown interaction.")
            try:
                await interaction.followup.send(
                    embed=error_embed(
                        "Quote Update Failed",
                        f"Could not update quote image: {exc}",
                        guild_id=self.guild_id,
                    ),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass

    async def on_timeout(self) -> None:
        if self.message is not None:
            try:
                await self.message.edit(
                    view=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass


# ----------------------------------------------------------------------
# FunCog Commands
# ----------------------------------------------------------------------


class FunCog(commands.Cog, name="Fun"):
    """Lighthearted meters, compatibility cards, and quote graphics."""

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
        member: StrictMember = None,  # type: ignore[assignment]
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
        member: StrictMember = None,  # type: ignore[assignment]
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
        member: StrictMember = None,  # type: ignore[assignment]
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

    @commands.hybrid_command(
        name="ship",
        description="Generate a 16:9 compatibility card between two members.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 3.0, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.describe(
        user1="First member (ships with you if second member is omitted).",
        user2="Optional second member to ship with the first member.",
    )
    async def ship_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        user1: FlexibleMember = None,  # type: ignore[assignment]
        user2: FlexibleMember = None,  # type: ignore[assignment]
    ) -> None:
        if ctx.guild is None:
            return
        ship_icon = get_emoji("fun_ship", guild=ctx.guild)

        if user1 is None:
            if ctx.command is not None:
                ctx.command.reset_cooldown(ctx)
            await send_error(
                ctx,
                f"{ship_icon} Invalid Usage",
                "Usage: `?ship <@user1> [@user2]`",
            )
            return

        if user2 is None:
            target1 = ctx.author
            target2 = user1
        else:
            target1 = user1
            target2 = user2

        if target1.id == target2.id:
            if ctx.command is not None:
                ctx.command.reset_cooldown(ctx)
            msg = (
                "You cannot ship yourself!"
                if target1.id == ctx.author.id
                else "You cannot ship someone with themselves!"
            )
            await send_error(ctx, f"{ship_icon} Self-Ship Blocked", msg)
            return

        await ctx.defer()
        pair = (min(target1.id, target2.id), max(target1.id, target2.id))
        pct = random.Random(f"dhwani-ship:{pair[0]}:{pair[1]}").randint(0, 100)
        av1, av2 = await asyncio.gather(
            _read_avatar_bytes(target1),
            _read_avatar_bytes(target2),
        )

        buf = await asyncio.to_thread(
            _render_ship_image,
            author_name=target1.display_name,
            author_fallback=target1.name,
            target_name=target2.display_name,
            target_fallback=target2.name,
            author_avatar_bytes=av1,
            target_avatar_bytes=av2,
            pct=pct,
        )
        await ctx.send(
            file=discord.File(buf, filename="Dhwani_Ship.png"),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.hybrid_command(
        name="quote",
        description="Turn a message (or reply) into a customizable 16:9 quote graphic.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 3.0, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.describe(message="Text to quote (or omit and reply to another message).")
    async def quote_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        *,
        message: str | None = None,
    ) -> None:
        if ctx.guild is None:
            return
        quote_icon = get_emoji("fun_quote", guild=ctx.guild)
        quote_author: discord.abc.User = ctx.author
        quote_text = _resolve_clean_prefix_text(ctx.message, message) if message else ""

        if not quote_text and ctx.message is not None and ctx.message.reference is not None:
            ref = ctx.message.reference
            replied_msg: discord.Message | None = (
                ref.resolved if isinstance(ref.resolved, discord.Message) else None
            )
            if replied_msg is None and ref.message_id is not None:
                try:
                    replied_msg = await ctx.channel.fetch_message(ref.message_id)
                except discord.HTTPException:
                    replied_msg = None
            if replied_msg is not None:
                replied_content = (replied_msg.clean_content or replied_msg.content or "").strip()
                if replied_content:
                    quote_text = replied_content
                    quote_author = replied_msg.author

        if not quote_text:
            if ctx.command is not None:
                ctx.command.reset_cooldown(ctx)
            await send_info(
                ctx,
                f"{quote_icon} Quote Usage",
                "Run `?quote <message>` or reply to another user's message with `?quote`.",
            )
            return

        await ctx.defer()
        avatar_bytes = await _read_avatar_bytes(quote_author, size=1024)
        buf = await asyncio.to_thread(
            _render_quote_image,
            avatar_bytes=avatar_bytes,
            quote_text=quote_text,
            display_name=quote_author.display_name,
            username=quote_author.name,
            color_mode="bw",
            font_style="Inter",
        )
        view = QuoteView(
            invoker_id=ctx.author.id,
            guild_id=ctx.guild.id,
            avatar_bytes=avatar_bytes,
            quote_text=quote_text,
            display_name=quote_author.display_name,
            username=quote_author.name,
        )
        sent = await ctx.send(
            file=discord.File(buf, filename="Dhwani_Quote.png"),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent


async def setup(bot: DhwaniBot) -> None:
    """Register FunCog with the bot."""
    await bot.add_cog(FunCog(bot))

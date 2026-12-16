"""Multi-server voice-channel music player cog with YouTube, Spotify, ?join, and ?247."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, quote, urlparse

import aiohttp
import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands

try:
    import imageio_ffmpeg
except ImportError:  # pragma: no cover - fallback only needed when system ffmpeg is missing
    imageio_ffmpeg = None  # type: ignore[assignment]

from utils.embeds import (
    COLOR_INFO,
    error_embed,
    info_embed,
    send_card,
    send_error,
    send_info,
    send_neutral,
    send_success,
    success_embed,
)
from utils.emojis import e, partial_emoji
from utils.permissions import is_management_member
from utils.resolvers import FlexibleMember

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.music")


def _positive_env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


INACTIVITY_TIMEOUT_SECONDS = _positive_env_int("MUSIC_INACTIVITY_TIMEOUT", 300)
MAX_QUEUE_SIZE = _positive_env_int("MUSIC_MAX_QUEUE_SIZE", 100)

SPOTIFY_URL_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z-]+/)?(track|playlist|album)/([A-Za-z0-9]+)|spotify:(track|playlist|album):([A-Za-z0-9]+))",
    re.IGNORECASE,
)
SPOTIFY_SHORT_URL_RE = re.compile(
    r"https?://(?:spotify\.link|spoti\.fi)/[A-Za-z0-9]+",
    re.IGNORECASE,
)
NEXT_DATA_RE = re.compile(
    r'<script\b[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
SPOTIFY_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
URL_RE = re.compile(r"^https?://", re.IGNORECASE)
YOUTUBE_URL_RE = re.compile(
    r"^https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/",
    re.IGNORECASE,
)
SPOTIFY_ACCESS_TOKEN_RE = re.compile(r'"accessToken"\s*:\s*"([^"]+)"')

FFMPEG_OPTIONS = "-vn"
FILTER_OPTIONS: dict[str, str] = {
    "8d": '-af "apulsator=hz=0.125"',
    "lofi": '-af "asetrate=44100*0.92,aresample=44100,lowpass=f=3200,highpass=f=120"',
    "slowmo": '-af "atempo=0.75"',
}
PLAYED_HISTORY_MAX = 30


def _resolve_ffmpeg_bin() -> str | None:
    """Resolve the ffmpeg binary from system PATH or imageio-ffmpeg."""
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

YDL_OPTIONS: dict[str, Any] = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "ignoreerrors": False,
    "ignore_no_formats_error": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "extract_flat": "in_playlist",
    "skip_download": True,
    "nocheckcertificate": True,
}


def _drain_stream_to_buffer(stream: IO[bytes] | None, buf: io.BytesIO) -> None:
    """Continuously drain a subprocess byte stream into a BytesIO buffer until EOF."""
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            buf.write(chunk)
    except Exception:
        pass

YDL_PLAYLIST_FLAT_OPTIONS: dict[str, Any] = {
    "quiet": True,
    "no_warnings": True,
    "ignoreerrors": False,
    "extract_flat": "in_playlist",
    "skip_download": True,
    "playlistend": MAX_QUEUE_SIZE,
    "nocheckcertificate": True,
}


class MusicError(RuntimeError):
    """Domain error for music resolution or playback issues."""


class OutOfIndex(MusicError):
    """Raised when a 1-based queue operation index is out of bounds."""


@dataclass(slots=True)
class Track:
    """Represents a single queued or playing audio track."""

    title: str
    search_query: str
    requester_id: int
    requester_name: str
    source: Literal["YouTube", "Spotify"]
    webpage_url: str | None = None
    artist: str | None = None
    duration: int | None = None
    thumbnail: str | None = None
    is_autoplay: bool = False


@dataclass(slots=True)
class GuildMusicState:
    """Per-guild playback queue and lifecycle state."""

    queue: deque[Track] = field(default_factory=deque)
    current: Track | None = None
    text_channel_id: int | None = None
    inactivity_task: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stopping: bool = False
    skipping: bool = False
    loop_mode: Literal["track", "queue"] | None = None
    ytdlp_proc: subprocess.Popen[bytes] | None = None
    session_owner_id: int | None = None
    skip_votes: set[int] = field(default_factory=set)
    prefetch_task: asyncio.Task[None] | None = None
    is_247: bool = False
    autoplay: bool = False
    active_filter: Literal["8d", "lofi", "slowmo"] | None = None
    restarting_filter: bool = False
    played_history: deque[str] = field(
        default_factory=lambda: deque(maxlen=PLAYED_HISTORY_MAX)
    )
    playback_started_at: float | None = None
    paused_at: float | None = None
    paused_accumulated: float = 0.0
    seek_offset_seconds: float = 0.0
    current_speed: float = 1.0
    play_generation: int = 0
    consecutive_autoplay_errors: int = 0


def _reset_session_flags(state: GuildMusicState) -> None:
    """Reset session-only 24/7, autoplay, filter, ownership, votes, and timers on disconnect."""
    if state.prefetch_task is not None and not state.prefetch_task.done():
        state.prefetch_task.cancel()
    state.prefetch_task = None
    state.session_owner_id = None
    state.skip_votes.clear()
    state.loop_mode = None
    state.is_247 = False
    state.autoplay = False
    state.active_filter = None
    state.restarting_filter = False
    state.played_history.clear()
    state.playback_started_at = None
    state.paused_at = None
    state.paused_accumulated = 0.0
    state.seek_offset_seconds = 0.0
    state.current_speed = 1.0
    state.consecutive_autoplay_errors = 0


def _select_bitrate(guild: discord.Guild, vc: discord.VoiceClient) -> int:
    """Select adaptive Opus bitrate (kbps) from guild boost tier and voice latency."""
    tier = int(getattr(guild, "premium_tier", 0) or 0)
    if tier == 0:
        return 64
    latency = getattr(vc, "latency", None)
    strong_conn = latency is not None and latency < 0.15
    if tier >= 3 and strong_conn:
        return 384
    if tier == 2 and strong_conn:
        return 256
    return 128


def _get_elapsed_seconds(state: GuildMusicState) -> float:
    """Compute current track playback position accounting for pauses and slowmo speed."""
    if state.playback_started_at is None:
        return max(0.0, state.seek_offset_seconds)
    now = time.monotonic()
    paused_extra = (now - state.paused_at) if state.paused_at is not None else 0.0
    wall_played = max(
        0.0,
        (now - state.playback_started_at) - state.paused_accumulated - paused_extra,
    )
    elapsed = state.seek_offset_seconds + (wall_played * state.current_speed)
    if state.current and state.current.duration and state.current.duration > 0:
        elapsed = min(float(state.current.duration), elapsed)
    return max(0.0, elapsed)


def _extract_youtube_video_id(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if "youtu.be" in host:
        vid = parsed.path.strip("/").split("/")[0]
        return vid or None
    if "youtube.com" in host:
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            return qs["v"][0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in {"shorts", "embed", "live"}:
            return parts[1]
    return None


def _normalize_track_title(title: str) -> str:
    return re.sub(r"\s+", " ", title.strip().lower())


def _record_played_history(state: GuildMusicState, track: Track) -> None:
    vid = _extract_youtube_video_id(track.webpage_url)
    key = vid if vid else _normalize_track_title(track.title)
    if key and (not state.played_history or state.played_history[-1] != key):
        state.played_history.append(key)


def _insert_at_queue_index(
    queue: deque[Track], index: int, tracks: list[Track]
) -> None:
    """Insert track(s) at 1-based queue position, raising OutOfIndex on bounds error."""
    if not queue:
        raise OutOfIndex("The queue is empty. Use `?play` to add tracks first.")
    if index < 1 or index > len(queue):
        raise OutOfIndex(
            f"Index `{index}` is out of bounds. Choose a position between `1` and `{len(queue)}`."
        )
    try:
        for offset, item in enumerate(tracks):
            queue.insert((index - 1) + offset, item)
    except IndexError as exc:
        raise OutOfIndex(
            f"Index `{index}` is out of bounds for queue size `{len(queue)}`."
        ) from exc


def _remove_from_queue_index(queue: deque[Track], index: int) -> Track:
    """Remove and return a track at 1-based queue position, raising OutOfIndex on bounds error."""
    if not queue:
        raise OutOfIndex("The queue is empty — there are no tracks to remove.")
    if index < 1 or index > len(queue):
        raise OutOfIndex(
            f"Index `{index}` is out of bounds. Choose a position between `1` and `{len(queue)}`."
        )
    try:
        target = queue[index - 1]
        del queue[index - 1]
        return target
    except IndexError as exc:
        raise OutOfIndex(
            f"Index `{index}` is out of bounds for queue size `{len(queue)}`."
        ) from exc


def _format_loop_label(loop_mode: Literal["track", "queue"] | None) -> str:
    if loop_mode == "track":
        return "Track"
    if loop_mode == "queue":
        return "Queue"
    return "Off"


def _format_duration(seconds: int | None) -> str:
    if seconds is None or seconds <= 0:
        return "Live / Unknown"
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_track_link(
    title: str,
    url: str | None = None,
    max_len: int = 80,
) -> str:
    """Sanitize a track title and format a safe clickable Discord Markdown link."""
    clean = " ".join(
        (title or "Unknown Track").replace("\r", " ").replace("\n", " ").split()
    )
    clean = clean.replace("[", "(").replace("]", ")")
    if max_len > 3 and len(clean) > max_len:
        clean = clean[: max_len - 3].rstrip() + "..."
    elif max_len > 0 and len(clean) > max_len:
        clean = clean[:max_len]

    for ch in ("*", "_", "~", "`"):
        clean = clean.replace(ch, f"\\{ch}")

    if url and url.strip():
        safe_url = (
            url.strip()
            .replace("(", "%28")
            .replace(")", "%29")
            .replace(" ", "%20")
        )
        return f"[{clean}]({safe_url})"
    return clean


def _format_track_card_content(
    track: Track,
    *,
    loop_mode: Literal["track", "queue"] | None = None,
) -> tuple[str, str]:
    """Format compact clickable title/artist body and duration footer for a music card."""
    title_line = format_track_link(track.title, track.webpage_url)
    body_lines = [title_line]
    if track.artist:
        body_lines.append(f"**Artist:** {track.artist}")

    footer_parts = (
        [f"Autoplay • {_format_duration(track.duration)}"]
        if track.is_autoplay
        else [f"Duration: {_format_duration(track.duration)}"]
    )
    if loop_mode is not None:
        footer_parts.append(f"Loop: {_format_loop_label(loop_mode)}")

    return "\n".join(body_lines), " • ".join(footer_parts)


async def _send_now_playing_card(
    channel: discord.abc.Messageable,
    track: Track,
    loop_mode: Literal["track", "queue"] | None = None,
) -> None:
    description, footer = _format_track_card_content(track, loop_mode=loop_mode)

    await send_card(
        channel,
        title=f"{e('dw_music_now_playing')} Now Playing",
        description=description,
        color=COLOR_INFO,
        footer=footer,
        thumbnail_url=track.thumbnail,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def _build_skip_vote_description(
    track_title: str,
    cast: int,
    needed: int,
    *,
    track_url: str | None = None,
) -> str:
    """Format the two-emoji vote-skip status summary and progress bar."""
    up = e("dw_mus_vote_up")
    down = e("dw_mus_vote_down")
    clamped_cast = min(max(0, cast), needed)
    remaining = max(0, needed - clamped_cast)
    if needed <= 15:
        bar = (up * clamped_cast) + (down * remaining)
    else:
        slots = 10
        filled = round((clamped_cast / needed) * slots)
        bar = (up * filled) + (down * (slots - filled))
    safe_track = format_track_link(track_title, track_url)
    return (
        f"Voting to skip {safe_track}\n"
        f"{up} **{clamped_cast}** Skip  •  {down} **{remaining}** Needed  (`{clamped_cast}/{needed}`)\n"
        f"{bar}"
    )


class SkipVoteView(discord.ui.View):
    """Interactive two-button vote-skip panel (Vote Skip / Keep Track)."""

    def __init__(
        self,
        *,
        cog: MusicCog,
        guild_id: int,
        track: Track,
        vc_channel_id: int,
    ) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.guild_id = guild_id
        self.track = track
        self.vc_channel_id = vc_channel_id
        self.message: discord.Message | None = None

        vote_btn = discord.ui.Button(
            label="Vote Skip",
            style=discord.ButtonStyle.primary,
            emoji=partial_emoji("dw_mus_vote_up"),
        )
        vote_btn.callback = self._on_vote_skip  # type: ignore[method-assign]

        keep_btn = discord.ui.Button(
            label="Keep Track",
            style=discord.ButtonStyle.secondary,
            emoji=partial_emoji("dw_mus_vote_down"),
        )
        keep_btn.callback = self._on_keep_track  # type: ignore[method-assign]

        self.add_item(vote_btn)
        self.add_item(keep_btn)

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def _validate_interaction(
        self, interaction: discord.Interaction
    ) -> tuple[discord.Guild, discord.VoiceClient, GuildMusicState, int] | None:
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if (
            guild is None
            or guild.id != self.guild_id
            or not isinstance(vc, discord.VoiceClient)
            or not vc.is_connected()
            or vc.channel is None
        ):
            self._disable_all()
            self.stop()
            await interaction.response.edit_message(view=self)
            return None

        state = self.cog._get_state(guild.id)
        if state.current is not self.track or (not vc.is_playing() and not vc.is_paused()):
            self._disable_all()
            self.stop()
            await interaction.response.edit_message(view=self)
            return None

        member = interaction.user
        if (
            not isinstance(member, discord.Member)
            or member.bot
            or member.voice is None
            or member.voice.channel is None
            or member.voice.channel.id != vc.channel.id
        ):
            await interaction.response.send_message(
                embed=error_embed(
                    f"{e('dw_error')} Not in Same VC",
                    f"Join {vc.channel.mention} to vote on skipping tracks.",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None

        humans = [m for m in vc.channel.members if not m.bot]
        needed = max(1, (len(humans) // 2) + 1)
        return guild, vc, state, needed

    async def _on_vote_skip(self, interaction: discord.Interaction) -> None:
        validated = await self._validate_interaction(interaction)
        if validated is None:
            return
        guild, vc, state, needed = validated
        user_id = interaction.user.id

        if user_id in state.skip_votes:
            await interaction.response.send_message(
                embed=info_embed(
                    f"{e('dw_mus_vote_up')} Already Voted",
                    f"You already voted to skip (`{len(state.skip_votes)}/{needed}` votes).",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        state.skip_votes.add(user_id)
        if len(state.skip_votes) >= needed:
            state.skipping = True
            state.skip_votes.clear()
            vc.stop()
            self.cog._terminate_ytdlp_process(
                state.ytdlp_proc, state=state, close_stdout=False
            )
            self._disable_all()
            self.stop()
            await interaction.response.edit_message(
                embed=success_embed(
                    f"{e('dw_mus_vote_up')} Vote Skip Passed",
                    f"Reached **{needed}/{needed}** votes — skipped {format_track_link(self.track.title, self.track.webpage_url)}.",
                ),
                view=self,
            )
            return

        await interaction.response.edit_message(
            embed=info_embed(
                f"{e('dw_mus_vote_up')} Vote to Skip",
                _build_skip_vote_description(
                    self.track.title,
                    len(state.skip_votes),
                    needed,
                    track_url=self.track.webpage_url,
                ),
            ),
            view=self,
        )

    async def _on_keep_track(self, interaction: discord.Interaction) -> None:
        validated = await self._validate_interaction(interaction)
        if validated is None:
            return
        _, _, state, needed = validated
        user_id = interaction.user.id

        if user_id not in state.skip_votes:
            await interaction.response.send_message(
                embed=info_embed(
                    f"{e('dw_mus_vote_down')} Keeping Track",
                    f"No skip vote recorded from you (**{len(state.skip_votes)}/{needed}** to skip).",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        state.skip_votes.discard(user_id)
        await interaction.response.edit_message(
            embed=info_embed(
                f"{e('dw_mus_vote_up')} Vote to Skip",
                _build_skip_vote_description(
                    self.track.title,
                    len(state.skip_votes),
                    needed,
                    track_url=self.track.webpage_url,
                ),
            ),
            view=self,
        )


class MusicCog(commands.Cog, name="Music"):
    """Multi-server voice-channel music player with YouTube, Spotify priority, filters, and autoplay."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        self.states: dict[int, GuildMusicState] = {}
        self._spotify_token: str | None = None
        self._spotify_token_expires_at: float = 0.0

        self._check_ffmpeg_startup()

    async def cog_load(self) -> None:
        self._check_ffmpeg_startup()

    @staticmethod
    def _check_ffmpeg_startup() -> str | None:
        ffmpeg_path = FFMPEG_BIN
        logger.info("Dhwani MusicCog initialized — ffmpeg path: %s", ffmpeg_path)
        print(f"[Dhwani Music] ffmpeg path: {ffmpeg_path}", flush=True)
        if ffmpeg_path is None:
            logger.error(
                "FFmpeg executable was not found in PATH or imageio-ffmpeg. Voice audio playback will fail until FFmpeg is available."
            )
        return ffmpeg_path

    def _get_state(self, guild_id: int) -> GuildMusicState:
        state = self.states.get(guild_id)
        if state is None:
            state = GuildMusicState()
            self.states[guild_id] = state
        return state

    def _cancel_inactivity_timer(self, state: GuildMusicState) -> None:
        if state.inactivity_task and not state.inactivity_task.done():
            state.inactivity_task.cancel()
        state.inactivity_task = None

    @staticmethod
    def _cancel_prefetch(state: GuildMusicState) -> None:
        if state.prefetch_task is not None and not state.prefetch_task.done():
            state.prefetch_task.cancel()
        state.prefetch_task = None

    async def _prefetch_next(self, guild_id: int, target_track: Track) -> None:
        """Resolve the upcoming track's metadata in background to eliminate inter-track lag."""
        try:
            resolved = await self._resolve_playback_track(target_track)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Background prefetch failed for '%s' in guild %s.", target_track.title, guild_id, exc_info=True)
            return

        target_track.webpage_url = resolved.webpage_url
        target_track.title = resolved.title
        target_track.artist = resolved.artist or target_track.artist
        target_track.duration = resolved.duration or target_track.duration
        target_track.thumbnail = resolved.thumbnail or target_track.thumbnail

    def _schedule_prefetch(self, guild_id: int) -> None:
        state = self._get_state(guild_id)
        self._cancel_prefetch(state)
        if not state.queue:
            return
        next_track = state.queue[0]
        if next_track.webpage_url:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        state.prefetch_task = asyncio.create_task(
            self._prefetch_next(guild_id, next_track)
        )

    async def _disconnect_and_reset(
        self,
        guild: discord.Guild,
        vc: discord.VoiceClient,
        state: GuildMusicState,
    ) -> None:
        """Stop audio, terminate/reap subprocesses, reset session state, and disconnect VC."""
        async with state.lock:
            state.stopping = True
            state.skipping = False
            self._cancel_inactivity_timer(state)
            self._cancel_prefetch(state)
            state.queue.clear()
            state.current = None
            _reset_session_flags(state)
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            self._terminate_ytdlp_process(state.ytdlp_proc, state=state)
            await vc.disconnect(force=False)
            state.stopping = False
        await self._sync_presence(None)

    async def _sync_presence(self, track: Track | None = None) -> None:
        """Update Dhwani's status to the active track or revert to default."""
        try:
            if track is not None:
                await self.bot.set_music_presence(track.title, track.artist)
                return

            for guild in self.bot.guilds:
                vc = guild.voice_client
                state = self.states.get(guild.id)
                if (
                    isinstance(vc, discord.VoiceClient)
                    and vc.is_playing()
                    and state
                    and state.current
                ):
                    await self.bot.set_music_presence(
                        state.current.title, state.current.artist
                    )
                    return

            await self.bot.set_default_presence()
        except discord.HTTPException:
            logger.debug("Dhwani could not update presence.", exc_info=True)

    async def _schedule_inactivity_disconnect(self, guild_id: int) -> None:
        state = self._get_state(guild_id)
        self._cancel_inactivity_timer(state)

        if state.is_247:
            return

        timeout = INACTIVITY_TIMEOUT_SECONDS

        async def _disconnect_after_idle() -> None:
            try:
                await asyncio.sleep(timeout)
            except asyncio.CancelledError:
                return

            if state.is_247:
                return

            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.voice_client is None:
                return

            vc = guild.voice_client
            if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                return
            if vc.is_playing():
                return

            await self._disconnect_and_reset(guild, vc, state)

            if state.text_channel_id:
                channel = guild.get_channel(state.text_channel_id)
                if isinstance(channel, discord.abc.Messageable):
                    try:
                        await send_neutral(
                            channel,
                            f"{e('dw_music_dc')} Disconnected",
                            f"Dhwani left the voice channel after {timeout // 60} minutes of inactivity.",
                        )
                    except discord.HTTPException:
                        pass

        state.inactivity_task = asyncio.create_task(_disconnect_after_idle())

    async def _extract_yt_info(
        self, target: str, *, flat_playlist: bool = False
    ) -> dict[str, Any]:
        opts = YDL_PLAYLIST_FLAT_OPTIONS if flat_playlist else YDL_OPTIONS

        def _run(ydl_opts: dict[str, Any]) -> dict[str, Any]:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target, download=False)
                if not info:
                    raise MusicError("No results found on YouTube.")
                return info

        try:
            return await asyncio.wait_for(asyncio.to_thread(_run, opts), timeout=25.0)
        except asyncio.TimeoutError as exc:
            logger.exception("YouTube lookup timed out for target: %s", target)
            raise MusicError("YouTube lookup timed out. Please try again.") from exc
        except yt_dlp.utils.DownloadError as exc:
            if not flat_playlist and "requested format is not available" in str(exc).lower():
                logger.warning(
                    "yt-dlp requested format unavailable for %s; retrying with format='best'.",
                    target,
                )
                fallback_opts = {**YDL_OPTIONS, "format": "best"}
                try:
                    return await asyncio.wait_for(
                        asyncio.to_thread(_run, fallback_opts), timeout=25.0
                    )
                except asyncio.TimeoutError as timeout_exc:
                    logger.exception("YouTube fallback lookup timed out for target: %s", target)
                    raise MusicError("YouTube lookup timed out. Please try again.") from timeout_exc
                except yt_dlp.utils.DownloadError as retry_exc:
                    logger.exception("yt-dlp fallback DownloadError for target: %s", target)
                    raise MusicError(f"Could not extract audio from YouTube: {retry_exc}") from retry_exc

            logger.exception("yt-dlp DownloadError for target: %s", target)
            raise MusicError(f"Could not extract audio from YouTube: {exc}") from exc

    @staticmethod
    def _extract_entry_webpage_url(
        info: dict[str, Any], fallback_url: str | None = None
    ) -> str | None:
        webpage_url = info.get("webpage_url")
        if isinstance(webpage_url, str) and webpage_url.startswith(("http://", "https://")):
            return webpage_url
        entry_url = info.get("url")
        if isinstance(entry_url, str) and entry_url.startswith(("http://", "https://")):
            return entry_url
        entry_id = info.get("id")
        if entry_id:
            return f"https://www.youtube.com/watch?v={entry_id}"
        return fallback_url

    @staticmethod
    def _extract_entry_thumbnail(info: dict[str, Any]) -> str | None:
        thumb = info.get("thumbnail")
        if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
            return thumb
        thumbnails = info.get("thumbnails") or []
        if isinstance(thumbnails, list):
            for item in reversed(thumbnails):
                if isinstance(item, dict):
                    url = item.get("url")
                    if isinstance(url, str) and url.startswith(("http://", "https://")):
                        return url
        return None

    async def _resolve_playback_track(self, track: Track) -> Track:
        """Ensure a queued track has a playable webpage_url before spawning yt-dlp."""
        if track.webpage_url:
            return track

        target = f"ytsearch1:{track.search_query}"
        info = await self._extract_yt_info(target, flat_playlist=False)
        if "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise MusicError(f"No YouTube match found for **{track.title}**.")
            info = entries[0]

        webpage_url = self._extract_entry_webpage_url(info)
        if not webpage_url:
            raise MusicError(f"No playable YouTube URL found for **{track.title}**.")

        return Track(
            title=track.title if track.source == "Spotify" else (info.get("title") or track.title),
            search_query=track.search_query,
            requester_id=track.requester_id,
            requester_name=track.requester_name,
            source=track.source,
            webpage_url=webpage_url,
            artist=track.artist or info.get("uploader") or info.get("channel"),
            duration=track.duration or info.get("duration"),
            thumbnail=track.thumbnail or self._extract_entry_thumbnail(info),
            is_autoplay=track.is_autoplay,
        )

    @staticmethod
    def _spawn_ytdlp_stream(
        webpage_url: str,
    ) -> tuple[subprocess.Popen[bytes], io.BytesIO, threading.Thread]:
        """Spawn yt-dlp streaming best audio bytes directly to stdout."""
        ytdlp_cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "-f",
            "bestaudio/best",
            "-o",
            "-",
            "--quiet",
            "--no-warnings",
            "--no-playlist",
            webpage_url,
        ]
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        ytdlp_proc = subprocess.Popen(ytdlp_cmd, **popen_kwargs)
        ytdlp_stderr_buf = io.BytesIO()
        ytdlp_stderr_thread = threading.Thread(
            target=_drain_stream_to_buffer,
            args=(ytdlp_proc.stderr, ytdlp_stderr_buf),
            daemon=True,
            name=f"ytdlp-stderr-reader:pid-{ytdlp_proc.pid}",
        )
        ytdlp_stderr_thread.start()
        return ytdlp_proc, ytdlp_stderr_buf, ytdlp_stderr_thread

    @staticmethod
    def _terminate_ytdlp_process(
        proc: subprocess.Popen[bytes] | None,
        *,
        state: GuildMusicState | None = None,
        stderr_thread: threading.Thread | None = None,
        stderr_buf: io.BytesIO | None = None,
        ffmpeg_source: discord.FFmpegPCMAudio | None = None,
        close_stdout: bool = True,
    ) -> tuple[int | None, str]:
        """Terminate/reap yt-dlp cleanly, capture stderr, and close pipes without zombie processes."""
        if proc is None:
            return None, ""

        returncode: int | None = None
        try:
            returncode = proc.poll()
            if returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    returncode = proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        returncode = proc.wait(timeout=0.5)
                    except Exception:
                        returncode = proc.poll()
        except Exception:
            logger.exception("Error while terminating yt-dlp process.")

        if stderr_thread is not None and stderr_thread.is_alive():
            try:
                stderr_thread.join(timeout=0.2)
            except Exception:
                pass

        extra_stderr = b""
        if (
            proc.stderr is not None
            and returncode is not None
            and (stderr_buf is None or not stderr_buf.tell())
        ):
            try:
                extra_stderr = proc.stderr.read() or b""
            except Exception:
                pass

        raw_stderr = (stderr_buf.getvalue() if stderr_buf is not None else b"") or extra_stderr
        stderr_text = raw_stderr.decode("utf-8", errors="replace").strip()

        if close_stdout:
            # Wait briefly for discord.py's _pipe_writer thread to observe EOF before closing stdout.
            if ffmpeg_source is not None:
                writer_thread = getattr(ffmpeg_source, "_pipe_writer_thread", None)
                if writer_thread is not None and writer_thread.is_alive():
                    try:
                        writer_thread.join(timeout=0.2)
                    except Exception:
                        pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except Exception:
                    pass

        if state is not None and state.ytdlp_proc is proc:
            state.ytdlp_proc = None

        return returncode, stderr_text

    @staticmethod
    def _parse_spotify_next_data(
        html: str, kind: str
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Extract track dicts {title, artist, duration, query} from Spotify embed __NEXT_DATA__."""
        match = NEXT_DATA_RE.search(html)
        if not match:
            return [], None

        try:
            payload = json.loads(match.group(1))
        except (ValueError, TypeError):
            return [], None

        entity = (
            payload.get("props", {})
            .get("pageProps", {})
            .get("state", {})
            .get("data", {})
            .get("entity", {})
        )
        if not isinstance(entity, dict) or not entity:
            return [], None

        cover_sources = (
            (entity.get("coverArt") or {}).get("sources")
            or (entity.get("visualIdentity") or {}).get("image")
            or entity.get("images")
            or []
        )
        cover_url = (
            str(cover_sources[0].get("url"))
            if cover_sources and isinstance(cover_sources[0], dict) and cover_sources[0].get("url")
            else None
        )

        kind_lower = kind.lower()
        items: list[dict[str, Any]] = []

        if kind_lower == "track":
            title = str(entity.get("name") or entity.get("title") or "").strip()
            if not title:
                return [], cover_url
            artists_raw = entity.get("artists") or []
            artist_names = [
                str(a.get("name")).strip()
                for a in artists_raw
                if isinstance(a, dict) and a.get("name")
            ]
            artists = ", ".join(artist_names) or str(entity.get("subtitle") or "").strip()
            artists = ", ".join(
                p.strip() for p in artists.replace("\xa0", " ").split("·") if p.strip()
            )
            dur_ms = entity.get("duration") or entity.get("duration_ms") or 0
            items.append(
                {
                    "title": title,
                    "artist": artists or None,
                    "duration": int(dur_ms // 1000) if isinstance(dur_ms, (int, float)) and dur_ms > 0 else None,
                    "query": f"{title} {artists}".strip(),
                }
            )
            return items, cover_url

        for entry in (entity.get("trackList") or [])[:MAX_QUEUE_SIZE]:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or entry.get("name") or "").strip()
            if not title:
                continue
            artists_raw = entry.get("artists") or []
            artist_names = [
                str(a.get("name")).strip()
                for a in artists_raw
                if isinstance(a, dict) and a.get("name")
            ]
            artist = ", ".join(artist_names) or str(entry.get("subtitle") or "").strip()
            artist = ", ".join(
                p.strip() for p in artist.replace("\xa0", " ").split("·") if p.strip()
            )
            dur_ms = entry.get("duration") or entry.get("duration_ms") or 0
            items.append(
                {
                    "title": title,
                    "artist": artist or None,
                    "duration": int(dur_ms // 1000) if isinstance(dur_ms, (int, float)) and dur_ms > 0 else None,
                    "query": f"{title} {artist}".strip(),
                }
            )
        return items, cover_url

    async def _follow_spotify_short_link(
        self, session: aiohttp.ClientSession, short_url: str
    ) -> tuple[str, str]:
        headers = {"User-Agent": SPOTIFY_USER_AGENT}
        async with session.get(short_url, headers=headers, allow_redirects=True) as resp:
            final_url = str(resp.url)
        match = SPOTIFY_URL_RE.search(final_url)
        if not match:
            raise MusicError("Could not resolve that Spotify short link to a track, album, or playlist.")
        kind = (match.group(1) or match.group(3)).lower()
        item_id = match.group(2) or match.group(4)
        return kind, item_id

    async def _fetch_spotify_oembed(
        self, session: aiohttp.ClientSession, kind: str, item_id: str
    ) -> tuple[str | None, str | None]:
        canonical = f"https://open.spotify.com/{kind.lower()}/{item_id}"
        oembed_url = f"https://open.spotify.com/oembed?url={quote(canonical, safe='')}"
        headers = {"User-Agent": SPOTIFY_USER_AGENT}
        async with session.get(oembed_url, headers=headers) as resp:
            if resp.status != 200:
                return None, None
            data = await resp.json(content_type=None)
        if not isinstance(data, dict):
            return None, None
        title = str(data.get("title") or "").strip() or None
        thumb = str(data.get("thumbnail_url") or "").strip() or None
        return title, thumb

    async def _resolve_spotify_tracks(
        self,
        kind: str | None,
        item_id: str | None,
        requester: discord.abc.User,
        *,
        short_url: str | None = None,
    ) -> list[Track]:
        timeout = aiohttp.ClientTimeout(total=15)
        headers = {
            "User-Agent": SPOTIFY_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        }
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                if short_url and (not kind or not item_id):
                    kind, item_id = await self._follow_spotify_short_link(session, short_url)
                assert kind is not None and item_id is not None
                kind_lower = kind.lower()

                embed_url = f"https://open.spotify.com/embed/{kind_lower}/{item_id}"
                parsed_items: list[dict[str, Any]] = []
                cover_url: str | None = None

                async with session.get(embed_url, headers=headers) as resp:
                    if resp.status == 200:
                        html = await resp.text()
                        parsed_items, cover_url = self._parse_spotify_next_data(
                            html, kind_lower
                        )

                if not parsed_items and kind_lower == "track":
                    oembed_title, oembed_thumb = await self._fetch_spotify_oembed(
                        session, kind_lower, item_id
                    )
                    if oembed_title:
                        parsed_items = [
                            {
                                "title": oembed_title,
                                "artist": None,
                                "duration": None,
                                "query": oembed_title,
                            }
                        ]
                        cover_url = cover_url or oembed_thumb
        except MusicError:
            raise
        except asyncio.TimeoutError as exc:
            logger.exception("Spotify embed lookup timed out.")
            raise MusicError("Spotify lookup timed out. Please try again.") from exc
        except Exception as exc:
            logger.exception("Spotify embed lookup failed.")
            raise MusicError(f"Could not read Spotify link: {exc}") from exc

        if not parsed_items:
            raise MusicError("No playable tracks were found in that Spotify link.")

        return [
            Track(
                title=item["title"],
                artist=item["artist"],
                search_query=item["query"],
                requester_id=requester.id,
                requester_name=requester.display_name,
                source="Spotify",
                duration=item["duration"],
                thumbnail=cover_url,
            )
            for item in parsed_items[:MAX_QUEUE_SIZE]
        ]

    async def _resolve_youtube_tracks(
        self, query_or_url: str, requester: discord.abc.User
    ) -> list[Track]:
        is_url = bool(URL_RE.match(query_or_url))
        max_items = MAX_QUEUE_SIZE

        if is_url and ("list=" in query_or_url or "/playlist" in query_or_url):
            info = await self._extract_yt_info(query_or_url, flat_playlist=True)
            entries = [e for e in (info.get("entries") or []) if e][:max_items]
            if not entries:
                raise MusicError("That YouTube playlist is empty or unavailable.")
            tracks: list[Track] = []
            for entry in entries:
                entry_id = entry.get("id")
                entry_url = entry.get("url")
                if entry_url and not entry_url.startswith("http") and entry_id:
                    entry_url = f"https://www.youtube.com/watch?v={entry_id}"
                elif not entry_url and entry_id:
                    entry_url = f"https://www.youtube.com/watch?v={entry_id}"
                title = entry.get("title") or "YouTube Track"
                tracks.append(
                    Track(
                        title=title,
                        search_query=title,
                        requester_id=requester.id,
                        requester_name=requester.display_name,
                        source="YouTube",
                        webpage_url=entry_url,
                        artist=entry.get("uploader") or entry.get("channel"),
                        duration=entry.get("duration"),
                    )
                )
            return tracks

        target = query_or_url if is_url else f"ytsearch1:{query_or_url}"
        info = await self._extract_yt_info(target, flat_playlist=False)
        if "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise MusicError("No matching YouTube tracks found.")
            info = entries[0]

        webpage_url = self._extract_entry_webpage_url(
            info, fallback_url=query_or_url if is_url else None
        )
        title = info.get("title") or query_or_url
        return [
            Track(
                title=title,
                search_query=query_or_url,
                requester_id=requester.id,
                requester_name=requester.display_name,
                source="YouTube",
                webpage_url=webpage_url,
                artist=info.get("uploader") or info.get("channel"),
                duration=info.get("duration"),
                thumbnail=self._extract_entry_thumbnail(info),
            )
        ]

    @staticmethod
    def _parse_spotify_search_payload(
        data: dict[str, Any], requester: discord.abc.User
    ) -> Track | None:
        items = (data.get("tracks") or {}).get("items") or []
        if not items or not isinstance(items[0], dict):
            return None
        top = items[0]
        title = str(top.get("name") or "").strip()
        if not title:
            return None
        artists_raw = top.get("artists") or []
        artist_names = [
            str(a.get("name")).strip()
            for a in artists_raw
            if isinstance(a, dict) and a.get("name")
        ]
        primary_artist = artist_names[0] if artist_names else ""
        artist_display = ", ".join(artist_names) or None
        dur_ms = top.get("duration_ms") or 0
        duration = (
            int(dur_ms // 1000)
            if isinstance(dur_ms, (int, float)) and dur_ms > 0
            else None
        )
        album_images = (top.get("album") or {}).get("images") or []
        thumbnail = (
            str(album_images[0].get("url"))
            if album_images
            and isinstance(album_images[0], dict)
            and album_images[0].get("url")
            else None
        )
        yt_query = f"{title} {primary_artist} audio".strip()
        return Track(
            title=title,
            search_query=yt_query,
            requester_id=requester.id,
            requester_name=requester.display_name,
            source="Spotify",
            artist=artist_display,
            duration=duration,
            thumbnail=thumbnail,
        )

    async def _get_spotify_anon_token(
        self, session: aiohttp.ClientSession
    ) -> str | None:
        now = time.time()
        if self._spotify_token and now < (self._spotify_token_expires_at - 30):
            return self._spotify_token

        embed_url = "https://open.spotify.com/embed/track/4cOdK2wGLETKBW3PvgPWqT"
        headers = {
            "User-Agent": SPOTIFY_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        }
        try:
            async with session.get(embed_url, headers=headers) as resp:
                if resp.status != 200:
                    return None
                html = await resp.text()
        except Exception:
            return None

        token: str | None = None
        expires_at = now + 1800.0
        nd_match = NEXT_DATA_RE.search(html)
        if nd_match:
            try:
                payload = json.loads(nd_match.group(1))
                sess = (
                    payload.get("props", {})
                    .get("pageProps", {})
                    .get("state", {})
                    .get("settings", {})
                    .get("session", {})
                )
                if isinstance(sess, dict) and sess.get("accessToken"):
                    token = str(sess["accessToken"])
                    exp_ms = sess.get("accessTokenExpirationTimestampMs")
                    if isinstance(exp_ms, (int, float)) and exp_ms > 0:
                        expires_at = float(exp_ms) / 1000.0
            except (ValueError, TypeError):
                token = None

        if not token:
            tok_match = SPOTIFY_ACCESS_TOKEN_RE.search(html)
            if tok_match:
                token = tok_match.group(1)

        if token:
            self._spotify_token = token
            self._spotify_token_expires_at = expires_at
        return token

    async def _search_spotify_plain(
        self, query: str, requester: discord.abc.User
    ) -> Track | None:
        """Attempt Spotify search first for plain text queries using anonymous embed token."""
        timeout = aiohttp.ClientTimeout(total=6)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for attempt in range(2):
                    token = await self._get_spotify_anon_token(session)
                    if not token:
                        return None
                    search_url = (
                        f"https://api.spotify.com/v1/search?q={quote(query)}&type=track&limit=1"
                    )
                    headers = {
                        "User-Agent": SPOTIFY_USER_AGENT,
                        "Authorization": f"Bearer {token}",
                    }
                    async with session.get(search_url, headers=headers) as resp:
                        if resp.status == 401 and attempt == 0:
                            self._spotify_token = None
                            self._spotify_token_expires_at = 0.0
                            continue
                        if resp.status != 200:
                            return None
                        data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        return self._parse_spotify_search_payload(data, requester)
                    return None
        except Exception:
            logger.debug("Spotify plain-text priority lookup failed; falling back to YouTube.", exc_info=True)
        return None

    async def _resolve_unified_tracks(
        self, query: str, requester: discord.abc.User
    ) -> list[Track]:
        """Auto-detect Spotify URL, YouTube URL, or plain text (Spotify priority -> YouTube fallback)."""
        clean_query = query.strip()
        if not clean_query:
            raise MusicError("Provide a song name or URL.")

        spotify_match = SPOTIFY_URL_RE.search(clean_query)
        short_match = SPOTIFY_SHORT_URL_RE.search(clean_query)
        if spotify_match:
            kind = spotify_match.group(1) or spotify_match.group(3)
            item_id = spotify_match.group(2) or spotify_match.group(4)
            return await self._resolve_spotify_tracks(kind, item_id, requester)
        if short_match:
            return await self._resolve_spotify_tracks(
                None, None, requester, short_url=short_match.group(0)
            )

        if YOUTUBE_URL_RE.match(clean_query) or URL_RE.match(clean_query):
            return await self._resolve_youtube_tracks(clean_query, requester)

        sp_track = await self._search_spotify_plain(clean_query, requester)
        if sp_track is not None:
            return [sp_track]

        return await self._resolve_youtube_tracks(clean_query, requester)

    async def _ensure_voice(
        self, ctx: commands.Context[DhwaniBot]
    ) -> discord.VoiceClient | None:
        guild = ctx.guild
        if guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(
                ctx, "Server Only", "This command can only be used inside a server."
            )
            return None

        voice_state = ctx.author.voice
        if voice_state is None or voice_state.channel is None:
            await send_error(
                ctx,
                "Not in Voice Channel",
                "Join a voice channel first so Dhwani knows where to connect.",
            )
            return None

        target_channel = voice_state.channel
        existing_vc = guild.voice_client

        if isinstance(existing_vc, discord.VoiceClient) and existing_vc.is_connected():
            if existing_vc.channel != target_channel:
                await send_error(
                    ctx,
                    "Already Connected",
                    f"Dhwani is already in {existing_vc.channel.mention}. Join her there or run `/stop` first.",
                )
                return None
            return existing_vc

        if await self.bot.db.is_bot_blocked_in_tempvc(target_channel.id, guild.me.id):
            await send_error(
                ctx,
                f"{e('dw_error')} Blocked in TempVoice",
                f"Dhwani is blocked from joining {target_channel.mention}.",
            )
            return None

        perms = target_channel.permissions_for(guild.me)
        if not perms.connect or not perms.speak:
            await send_error(
                ctx,
                "Missing Voice Permissions",
                f"Dhwani needs **Connect** and **Speak** permissions in {target_channel.mention}.",
            )
            return None

        try:
            return await target_channel.connect(self_deaf=True)
        except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError) as exc:
            logger.exception("Failed to connect to voice channel %s.", target_channel.id)
            await send_error(
                ctx,
                "Voice Connection Failed",
                f"Could not connect to {target_channel.mention}: {exc}",
            )
            return None

    async def _notify_text_channel_error(
        self, guild: discord.Guild, state: GuildMusicState, title: str, message: str
    ) -> None:
        if not state.text_channel_id:
            return
        channel = guild.get_channel(state.text_channel_id)
        if isinstance(channel, discord.abc.Messageable):
            try:
                await send_error(channel, title, message)
            except discord.HTTPException:
                pass

    @classmethod
    def _log_ffmpeg_after(
        cls,
        *,
        source: discord.FFmpegPCMAudio,
        stderr_buf: io.BytesIO,
        error: Exception | None,
        started_at: float,
        context_label: str,
        ytdlp_proc: subprocess.Popen[bytes] | None = None,
        ytdlp_stderr_buf: io.BytesIO | None = None,
        ytdlp_stderr_thread: threading.Thread | None = None,
        state: GuildMusicState | None = None,
        intentional_override: bool = False,
    ) -> float:
        elapsed = time.monotonic() - started_at
        intentional_stop = intentional_override or bool(
            state and (state.skipping or state.stopping or state.restarting_filter)
        )
        proc = getattr(source, "_process", None)
        returncode: int | None = None
        extra_stderr = b""
        try:
            reader_thread = getattr(source, "_pipe_reader_thread", None)
            if reader_thread is not None and reader_thread.is_alive():
                reader_thread.join(timeout=0.1)
            if proc is not None and hasattr(proc, "poll"):
                returncode = proc.poll()
                if returncode is None and (
                    reader_thread is None or not reader_thread.is_alive()
                ):
                    try:
                        returncode = proc.wait(timeout=0.05)
                    except Exception:
                        returncode = proc.poll()
            if (
                proc is not None
                and returncode is not None
                and getattr(proc, "stderr", None) is not None
                and not stderr_buf.tell()
            ):
                extra_stderr = proc.stderr.read() or b""
        except Exception:
            logger.exception("Failed reading FFmpeg process/stderr during after callback (%s).", context_label)

        raw_stderr = stderr_buf.getvalue() or extra_stderr
        stderr_text = raw_stderr.decode("utf-8", errors="replace").strip()

        ytdlp_returncode: int | None = None
        ytdlp_stderr_text = ""
        if ytdlp_proc is not None:
            ytdlp_returncode, ytdlp_stderr_text = cls._terminate_ytdlp_process(
                ytdlp_proc,
                state=state,
                stderr_thread=ytdlp_stderr_thread,
                stderr_buf=ytdlp_stderr_buf,
                ffmpeg_source=source,
                close_stdout=True,
            )

        ended_early = elapsed < 1.0
        early_tag = " [EARLY EXIT <1s]" if (ended_early and not intentional_stop) else ""
        if ytdlp_proc is not None:
            summary = (
                f"[Dhwani Music] {context_label} ended after {elapsed:.2f}s{early_tag} | "
                f"after_error={error!r} | ffmpeg_rc={returncode!r} | ytdlp_rc={ytdlp_returncode!r}"
            )
        else:
            summary = (
                f"[Dhwani Music] {context_label} ended after {elapsed:.2f}s{early_tag} | "
                f"after_error={error!r} | returncode={returncode!r}"
            )

        if stderr_text or (ended_early and not intentional_stop):
            summary += f"\n[Dhwani FFmpeg stderr]\n{stderr_text or '<empty>'}"
        if ytdlp_proc is not None and (
            ytdlp_stderr_text or (ended_early and not intentional_stop)
        ):
            summary += f"\n[Dhwani yt-dlp stderr]\n{ytdlp_stderr_text or '<empty>'}"

        has_failure = (
            error is not None
            or (
                not intentional_stop
                and (
                    ended_early
                    or returncode not in (None, 0)
                    or ytdlp_returncode not in (None, 0)
                )
            )
        )
        if has_failure:
            logger.error(
                summary,
                exc_info=error if isinstance(error, BaseException) else False,
            )
        else:
            logger.info(summary)
        print(summary, file=sys.stderr, flush=True)
        return elapsed

    def _build_autoplay_candidate(
        self,
        entry: dict[str, Any],
        *,
        state: GuildMusicState,
        seed_track: Track,
    ) -> Track | None:
        title = str(entry.get("title") or "").strip()
        if not title:
            return None
        entry_url = self._extract_entry_webpage_url(entry)
        if not entry_url:
            return None
        vid = _extract_youtube_video_id(entry_url) or (
            str(entry.get("id")).strip() if entry.get("id") else None
        )
        norm_title = _normalize_track_title(title)
        seed_vid = _extract_youtube_video_id(seed_track.webpage_url)
        if (vid and vid == seed_vid) or norm_title == _normalize_track_title(seed_track.title):
            return None
        if (vid and vid in state.played_history) or norm_title in state.played_history:
            return None
        bot_uid = self.bot.user.id if self.bot.user else seed_track.requester_id
        return Track(
            title=title,
            search_query=title,
            requester_id=bot_uid,
            requester_name="Autoplay",
            source="YouTube",
            webpage_url=entry_url,
            artist=entry.get("uploader") or entry.get("channel"),
            duration=entry.get("duration"),
            thumbnail=self._extract_entry_thumbnail(entry),
            is_autoplay=True,
        )

    async def _fetch_autoplay_track(
        self, state: GuildMusicState, seed_track: Track
    ) -> Track | None:
        seed_vid = _extract_youtube_video_id(seed_track.webpage_url)
        targets: list[str] = []
        if seed_vid:
            targets.append(f"https://www.youtube.com/watch?v={seed_vid}&list=RD{seed_vid}")
        fallback_q = f"{seed_track.artist or ''} {seed_track.title} similar songs".strip()
        targets.append(f"ytsearch6:{fallback_q}")

        flat_opts = {
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": True,
            "extract_flat": True,
            "skip_download": True,
            "playlistend": 15,
            "nocheckcertificate": True,
        }

        def _fetch(target_url: str) -> dict[str, Any] | None:
            with yt_dlp.YoutubeDL(flat_opts) as ydl:
                return ydl.extract_info(target_url, download=False)

        for target in targets:
            try:
                info = await asyncio.wait_for(asyncio.to_thread(_fetch, target), timeout=15.0)
            except Exception:
                logger.debug("Autoplay candidate lookup failed for %s.", target, exc_info=True)
                continue
            if not isinstance(info, dict):
                continue
            entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
            for entry in entries:
                candidate = self._build_autoplay_candidate(
                    entry, state=state, seed_track=seed_track
                )
                if candidate is not None:
                    return candidate
        return None

    async def _start_track_playback(
        self,
        guild: discord.Guild,
        vc: discord.VoiceClient,
        state: GuildMusicState,
        track: Track,
        *,
        seek_seconds: float = 0.0,
        send_now_playing: bool = True,
    ) -> bool:
        """Spawn yt-dlp -> FFmpeg pipe (with optional seek + active filter) and start vc.play()."""
        if not track.webpage_url:
            await self._notify_text_channel_error(
                guild,
                state,
                "Skipped Unplayable Track",
                f"Could not play **{track.title}**: missing track URL.",
            )
            return False

        if state.ytdlp_proc is not None:
            self._terminate_ytdlp_process(state.ytdlp_proc, state=state)

        before_opts = f"-ss {seek_seconds:.2f}" if seek_seconds > 0.05 else None
        filter_flag = (
            FILTER_OPTIONS.get(state.active_filter)
            if state.active_filter is not None
            else None
        )
        ff_opts = f"{FFMPEG_OPTIONS} {filter_flag}" if filter_flag else FFMPEG_OPTIONS

        ytdlp_proc: subprocess.Popen[bytes] | None = None
        ytdlp_stderr_buf: io.BytesIO | None = None
        ytdlp_stderr_thread: threading.Thread | None = None
        stderr_buf = io.BytesIO()
        try:
            (
                ytdlp_proc,
                ytdlp_stderr_buf,
                ytdlp_stderr_thread,
            ) = self._spawn_ytdlp_stream(track.webpage_url)
            if ytdlp_proc.stdout is None:
                raise MusicError("yt-dlp subprocess failed to open stdout pipe.")
            audio_source = discord.FFmpegPCMAudio(
                ytdlp_proc.stdout,
                executable=FFMPEG_BIN,
                pipe=True,
                before_options=before_opts,
                options=ff_opts,
                stderr=stderr_buf,
            )
        except Exception as exc:
            logger.exception(
                "Dhwani yt-dlp/FFmpeg initialization failed for '%s' in guild %s.",
                track.title,
                guild.id,
            )
            self._terminate_ytdlp_process(
                ytdlp_proc,
                state=state,
                stderr_thread=ytdlp_stderr_thread,
                stderr_buf=ytdlp_stderr_buf,
            )
            state.current = None
            await self._notify_text_channel_error(
                guild,
                state,
                "Audio Playback Error",
                f"FFmpeg could not start playback for **{track.title}**: {exc}",
            )
            return False

        if not vc.is_connected():
            logger.warning(
                "VoiceClient disconnected right before vc.play() in guild %s.",
                guild.id,
            )
            try:
                audio_source.cleanup()
            except Exception:
                pass
            self._terminate_ytdlp_process(
                ytdlp_proc,
                state=state,
                stderr_thread=ytdlp_stderr_thread,
                stderr_buf=ytdlp_stderr_buf,
                ffmpeg_source=audio_source,
            )
            state.current = None
            return False

        self._cancel_inactivity_timer(state)
        state.current = track
        state.skipping = False
        if seek_seconds <= 0.05:
            state.skip_votes.clear()
        state.ytdlp_proc = ytdlp_proc
        state.seek_offset_seconds = seek_seconds
        state.playback_started_at = time.monotonic()
        state.paused_at = None
        state.paused_accumulated = 0.0
        state.current_speed = 0.75 if state.active_filter == "slowmo" else 1.0
        state.play_generation += 1
        play_gen = state.play_generation
        _record_played_history(state, track)

        def _after_playback(
            error: Exception | None,
            src: discord.FFmpegPCMAudio = audio_source,
            err_buf: io.BytesIO = stderr_buf,
            yt_proc: subprocess.Popen[bytes] = ytdlp_proc,
            yt_err_buf: io.BytesIO = ytdlp_stderr_buf,
            yt_err_thread: threading.Thread = ytdlp_stderr_thread,
            guild_state: GuildMusicState = state,
            track_title: str = track.title,
            play_start: float = state.playback_started_at,
            generation: int = play_gen,
        ) -> None:
            try:
                is_restarting = (
                    guild_state.restarting_filter
                    or generation != guild_state.play_generation
                )
                self._log_ffmpeg_after(
                    source=src,
                    stderr_buf=err_buf,
                    error=error,
                    started_at=play_start,
                    context_label=f"guild={guild.id} track='{track_title}'",
                    ytdlp_proc=yt_proc,
                    ytdlp_stderr_buf=yt_err_buf,
                    ytdlp_stderr_thread=yt_err_thread,
                    state=guild_state,
                    intentional_override=is_restarting,
                )
                if is_restarting:
                    return
                fut = asyncio.run_coroutine_threadsafe(
                    self._on_track_finished(
                        guild.id,
                        had_error=error is not None,
                        generation=generation,
                    ),
                    self.bot.loop,
                )
                fut.add_done_callback(self._log_future_exception)
            except Exception:
                logger.exception(
                    "Unhandled exception inside _after_playback callback for guild %s.",
                    guild.id,
                )

        try:
            bitrate = _select_bitrate(guild, vc)
            logger.info(
                "Dhwani starting piped playback in guild %s: '%s' (filter=%s, seek=%.2fs, bitrate=%dkbps)",
                guild.id,
                track.title,
                state.active_filter or "none",
                seek_seconds,
                bitrate,
            )
            vc.play(
                audio_source,
                bitrate=bitrate,
                signal_type="music",
                after=_after_playback,
            )
        except Exception as exc:
            logger.exception(
                "vc.play() failed for '%s' in guild %s.",
                track.title,
                guild.id,
            )
            state.current = None
            state.skipping = False
            state.playback_started_at = None
            try:
                audio_source.cleanup()
            except Exception:
                pass
            self._terminate_ytdlp_process(
                ytdlp_proc,
                state=state,
                stderr_thread=ytdlp_stderr_thread,
                stderr_buf=ytdlp_stderr_buf,
                ffmpeg_source=audio_source,
            )
            await self._notify_text_channel_error(
                guild,
                state,
                "Audio Playback Error",
                f"Failed to play **{track.title}**: {exc}",
            )
            return False

        state.consecutive_autoplay_errors = 0
        self._schedule_prefetch(guild.id)
        await self._sync_presence(track)
        if send_now_playing and state.text_channel_id:
            channel = guild.get_channel(state.text_channel_id)
            if isinstance(channel, discord.abc.Messageable):
                try:
                    await _send_now_playing_card(channel, track, state.loop_mode)
                except discord.HTTPException:
                    pass
        return True

    async def _play_next(
        self, guild_id: int, *, immediate_track: Track | None = None
    ) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return

        state = self._get_state(guild_id)
        if not FFMPEG_BIN:
            logger.error(
                "Cannot play audio in guild %s: ffmpeg executable not found in PATH or imageio-ffmpeg.",
                guild_id,
            )
            state.current = None
            await self._notify_text_channel_error(
                guild,
                state,
                "FFmpeg Not Installed",
                "FFmpeg was not found on the host system, so audio cannot play.",
            )
            return

        pending_immediate = immediate_track
        try:
            async with state.lock:
                vc = guild.voice_client
                if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                    state.current = None
                    return

                if (
                    state.stopping
                    or state.restarting_filter
                    or vc.is_playing()
                    or vc.is_paused()
                ):
                    return

                while state.queue or pending_immediate is not None:
                    vc = guild.voice_client
                    if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                        logger.warning(
                            "VoiceClient disconnected before starting next track in guild %s.",
                            guild_id,
                        )
                        state.current = None
                        return

                    if state.queue:
                        next_track = state.queue.popleft()
                        pending_immediate = None
                    else:
                        next_track = pending_immediate
                        pending_immediate = None
                    assert next_track is not None

                    try:
                        resolved_track = await self._resolve_playback_track(next_track)
                    except Exception as exc:
                        logger.exception(
                            "Failed to resolve track '%s' in guild %s",
                            next_track.title,
                            guild_id,
                        )
                        state.current = None
                        await self._notify_text_channel_error(
                            guild,
                            state,
                            "Skipped Unplayable Track",
                            f"Could not play **{next_track.title}**: {exc}",
                        )
                        continue

                    started = await self._start_track_playback(
                        guild, vc, state, resolved_track
                    )
                    if started:
                        return

                state.current = None
                state.playback_started_at = None
                await self._sync_presence(None)
                await self._schedule_inactivity_disconnect(guild_id)
        except Exception:
            logger.exception("Unhandled exception in _play_next for guild %s.", guild_id)
            state.current = None
            state.skipping = False
            state.playback_started_at = None
            await self._sync_presence(None)

    async def _on_track_finished(
        self,
        guild_id: int,
        *,
        had_error: bool = False,
        generation: int | None = None,
    ) -> None:
        state = self._get_state(guild_id)
        autoplay_seed: Track | None = None
        async with state.lock:
            if (
                state.stopping
                or state.restarting_filter
                or (generation is not None and generation != state.play_generation)
            ):
                return
            finished_track = state.current
            was_skipped = state.skipping
            state.skipping = False
            state.skip_votes.clear()
            state.current = None
            state.playback_started_at = None
            state.paused_at = None
            state.paused_accumulated = 0.0
            state.seek_offset_seconds = 0.0

            if finished_track is not None and not had_error:
                if state.loop_mode == "track" and not was_skipped:
                    state.queue.appendleft(finished_track)
                elif state.loop_mode == "queue":
                    state.queue.append(finished_track)

            if (
                finished_track is not None
                and had_error
                and finished_track.is_autoplay
            ):
                state.consecutive_autoplay_errors += 1

            if (
                not state.queue
                and state.loop_mode is None
                and state.autoplay
                and finished_track is not None
                and state.consecutive_autoplay_errors < 2
            ):
                autoplay_seed = finished_track

        immediate_track: Track | None = None
        if autoplay_seed is not None:
            immediate_track = await self._fetch_autoplay_track(state, autoplay_seed)

        await self._play_next(guild_id, immediate_track=immediate_track)

    @staticmethod
    def _log_future_exception(fut: Any) -> None:
        try:
            fut.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Unhandled exception in voice playback callback")

    @staticmethod
    async def _send_to_text_channel(
        guild: discord.Guild, state: GuildMusicState, embed: discord.Embed
    ) -> None:
        if not state.text_channel_id:
            return
        channel = guild.get_channel(state.text_channel_id)
        if isinstance(channel, discord.abc.Messageable):
            try:
                await channel.send(embed=embed)
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Clean up state on disconnect and start idle timer if bot is alone."""
        guild = member.guild
        state = self.states.get(guild.id)
        if state is None:
            return

        if self.bot.user and member.id == self.bot.user.id and before.channel and after.channel is None:
            self._cancel_inactivity_timer(state)
            state.queue.clear()
            state.current = None
            _reset_session_flags(state)
            self._terminate_ytdlp_process(state.ytdlp_proc, state=state)
            await self._sync_presence(None)
            return

        vc = guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel:
            left_bot_vc = (
                before.channel is not None
                and before.channel.id == vc.channel.id
                and (after.channel is None or after.channel.id != vc.channel.id)
            )
            if left_bot_vc:
                state.skip_votes.discard(member.id)
                if state.session_owner_id is not None and member.id == state.session_owner_id:
                    state.session_owner_id = None

            humans = [m for m in vc.channel.members if not m.bot]
            if not humans:
                await self._schedule_inactivity_disconnect(guild.id)
            elif vc.is_playing():
                self._cancel_inactivity_timer(state)

    async def cog_unload(self) -> None:
        """Disconnect voice clients and cancel timers when the cog unloads."""
        for guild_id, state in list(self.states.items()):
            self._cancel_inactivity_timer(state)
            state.stopping = True
            state.queue.clear()
            _reset_session_flags(state)
            self._terminate_ytdlp_process(state.ytdlp_proc, state=state)
            guild = self.bot.get_guild(guild_id)
            if guild and guild.voice_client:
                try:
                    await guild.voice_client.disconnect(force=True)
                except discord.HTTPException:
                    pass

    # ------------------------------------------------------------------
    # Hybrid Music & VC Commands (Prefix + Slash)
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="join",
        description="Join your current voice channel.",
    )
    @commands.guild_only()
    async def join(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Join the user's voice channel and set session ownership."""
        if ctx.guild is None:
            return
        existing_vc = ctx.guild.voice_client
        was_connected = isinstance(existing_vc, discord.VoiceClient) and existing_vc.is_connected()
        vc = await self._ensure_voice(ctx)
        if vc is None or vc.channel is None:
            return

        state = self._get_state(ctx.guild.id)
        if ctx.channel:
            state.text_channel_id = ctx.channel.id
        if not was_connected or state.session_owner_id is None:
            state.session_owner_id = ctx.author.id

        if not vc.is_playing() and not vc.is_paused():
            await self._schedule_inactivity_disconnect(ctx.guild.id)

        suffix = (
            "24/7 mode is **ON** for this session, so Dhwani will stay connected."
            if state.is_247
            else f"Dhwani will disconnect after **{INACTIVITY_TIMEOUT_SECONDS // 60} minutes** of inactivity."
        )
        owner_icon = e("dw_music_owner")
        join_icon = e("dw_music_join")
        await send_success(
            ctx,
            f"{join_icon} Joined Voice Channel",
            f"Connected to {vc.channel.mention}.\n{owner_icon} Session Owner: <@{state.session_owner_id}>\n{suffix}",
        )

    @commands.hybrid_command(
        name="to",
        description="Transfer VC session ownership to another member in the same voice channel.",
    )
    @commands.guild_only()
    @app_commands.describe(member="Member in Dhwani's voice channel to receive ownership.")
    async def transfer_owner_cmd(
        self, ctx: commands.Context[DhwaniBot], member: FlexibleMember
    ) -> None:
        """Transfer Dhwani VC session ownership to another listener in the same VC."""
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return
        vc = ctx.guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected() or vc.channel is None:
            await send_error(
                ctx,
                "Not Connected",
                "Dhwani is not connected to a voice channel.",
            )
            return

        state = self._get_state(ctx.guild.id)
        if state.session_owner_id is not None:
            is_allowed = ctx.author.id == state.session_owner_id
        else:
            is_allowed = await is_management_member(self.bot, ctx.guild, ctx.author)

        if not is_allowed:
            await send_error(
                ctx,
                "Permission Denied",
                "Only the current session owner (or Admin / Management if no owner is active) can transfer ownership.",
            )
            return

        if member.bot:
            await send_error(
                ctx,
                "Invalid Target",
                "Session ownership cannot be transferred to a bot.",
            )
            return

        if (
            member.voice is None
            or member.voice.channel is None
            or member.voice.channel.id != vc.channel.id
        ):
            await send_error(
                ctx,
                "Not in Same VC",
                f"{member.mention} must be connected inside {vc.channel.mention}.",
            )
            return

        state.session_owner_id = member.id
        owner_icon = e("dw_music_owner")
        await send_success(
            ctx,
            f"{owner_icon} Session Ownership Transferred",
            f"{member.mention} is now the **Session Owner** in {vc.channel.mention}.",
        )

    @commands.hybrid_command(
        name="disconnect",
        aliases=["dc"],
        description="Disconnect from VC, clear the queue, and reset session settings.",
    )
    @commands.guild_only()
    async def disconnect_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Cleanly disconnect Dhwani and reset all session state."""
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if guild is None or not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            await send_error(
                ctx,
                "Not Connected",
                "Dhwani is not connected to a voice channel.",
            )
            return

        state = self._get_state(guild.id)
        await self._disconnect_and_reset(guild, vc, state)
        dc_icon = e("dw_music_dc")
        await send_success(
            ctx,
            f"{dc_icon} Disconnected",
            "Left the voice channel, cleared the queue, and reset session settings.",
        )

    @commands.hybrid_command(
        name="247",
        description="Toggle session 24/7 mode so Dhwani stays in voice until disconnected.",
    )
    @commands.guild_only()
    async def toggle_247_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Toggle session-only 24/7 stay-in-VC mode (open to everyone)."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)
        if ctx.channel:
            state.text_channel_id = ctx.channel.id

        vc = ctx.guild.voice_client
        if (
            (not isinstance(vc, discord.VoiceClient) or not vc.is_connected())
            and isinstance(ctx.author, discord.Member)
            and ctx.author.voice is not None
            and ctx.author.voice.channel is not None
        ):
            vc = await self._ensure_voice(ctx)
            if vc is None:
                return

        state.is_247 = not state.is_247
        icon_247 = e("dw_music_247")
        if state.is_247:
            self._cancel_inactivity_timer(state)
            await send_neutral(
                ctx,
                f"{icon_247} 24/7 Mode Enabled",
                "Session **24/7 mode** is **ON** — Dhwani will stay connected until disconnected or stopped.",
            )
        else:
            if isinstance(vc, discord.VoiceClient) and vc.is_connected() and not vc.is_playing():
                await self._schedule_inactivity_disconnect(ctx.guild.id)
            await send_neutral(
                ctx,
                f"{icon_247} 24/7 Mode Disabled",
                f"Session **24/7 mode** is **OFF** — 5-minute inactivity auto-disconnect is active for **{ctx.guild.name}**.",
            )

    @commands.hybrid_command(
        name="play",
        aliases=["p"],
        description="Play a track or playlist from Spotify or YouTube (Spotify search priority).",
    )
    @commands.guild_only()
    @app_commands.describe(query="Song name, Spotify URL, or YouTube URL.")
    async def play(
        self, ctx: commands.Context[DhwaniBot], *, query: str
    ) -> None:
        """Queue and play audio using Spotify priority for text searches."""
        if ctx.guild is None:
            return
        await ctx.defer()
        existing_vc = ctx.guild.voice_client
        was_connected = isinstance(existing_vc, discord.VoiceClient) and existing_vc.is_connected()
        vc = await self._ensure_voice(ctx)
        if vc is None:
            return

        state = self._get_state(ctx.guild.id)
        if ctx.channel:
            state.text_channel_id = ctx.channel.id
        if not was_connected:
            state.session_owner_id = ctx.author.id

        remaining_slots = MAX_QUEUE_SIZE - len(state.queue)
        if remaining_slots <= 0:
            await send_error(
                ctx,
                "Queue Full",
                f"The queue is full (max {MAX_QUEUE_SIZE} tracks).",
            )
            return

        try:
            tracks = await self._resolve_unified_tracks(query, ctx.author)
        except MusicError as exc:
            await send_error(
                ctx,
                "Could Not Load Track",
                str(exc),
            )
            return

        added = tracks[:remaining_slots]
        state.queue.extend(added)
        self._cancel_inactivity_timer(state)

        is_idle = not vc.is_playing() and not vc.is_paused()
        if is_idle and state.current is not None:
            # Clear stale current track if playback died without clearing state.
            state.current = None
            state.skipping = False

        footer: str | None = None
        if len(added) == 1:
            msg, footer = _format_track_card_content(added[0])
        else:
            msg = f"Added **{len(added)}** tracks to the queue."

        title_icon = e("dw_music_play") if is_idle else e("dw_music_add")
        title_label = "Starting Playback" if is_idle else "Added to Queue"
        await send_success(
            ctx,
            f"{title_icon} {title_label}",
            msg,
            footer=footer,
        )

        if is_idle:
            await self._play_next(ctx.guild.id)
        else:
            self._schedule_prefetch(ctx.guild.id)

    async def ai_play_for_member(
        self,
        guild: discord.Guild,
        member: discord.Member,
        text_channel: discord.abc.Messageable | None,
        query: str,
    ) -> tuple[bool, str]:
        """Queue and start playback on behalf of *member* from the AI chat tool."""
        voice_state = member.voice
        if voice_state is None or voice_state.channel is None:
            return False, "Join a voice channel first so I know where to join."

        target_channel = voice_state.channel
        existing_vc = guild.voice_client
        was_connected = isinstance(existing_vc, discord.VoiceClient) and existing_vc.is_connected()

        if was_connected and isinstance(existing_vc, discord.VoiceClient):
            if existing_vc.channel != target_channel:
                return False, f"I'm already in {existing_vc.channel.mention} right now."
            vc = existing_vc
        else:
            if await self.bot.db.is_bot_blocked_in_tempvc(target_channel.id, guild.me.id):
                return False, f"I'm blocked from joining {target_channel.mention}."
            perms = target_channel.permissions_for(guild.me)
            if not perms.connect or not perms.speak:
                return False, f"I need Connect and Speak permissions in {target_channel.mention}."
            try:
                vc = await target_channel.connect(self_deaf=True)
            except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError):
                return False, f"Could not connect to {target_channel.mention}."

        state = self._get_state(guild.id)
        ch_id = getattr(text_channel, "id", None)
        if ch_id is not None:
            state.text_channel_id = int(ch_id)
        if not was_connected:
            state.session_owner_id = member.id

        remaining_slots = MAX_QUEUE_SIZE - len(state.queue)
        if remaining_slots <= 0:
            return False, f"The music queue is full ({MAX_QUEUE_SIZE} tracks)."

        try:
            tracks = await self._resolve_unified_tracks(query, member)
        except MusicError as exc:
            return False, str(exc)

        added = tracks[:remaining_slots]
        state.queue.extend(added)
        self._cancel_inactivity_timer(state)

        is_idle = not vc.is_playing() and not vc.is_paused()
        if is_idle and state.current is not None:
            state.current = None
            state.skipping = False

        if is_idle:
            await self._play_next(guild.id)
        else:
            self._schedule_prefetch(guild.id)

        if len(added) == 1:
            return True, f"{added[0].title} ({added[0].artist or added[0].source})"
        return True, f"Queued {len(added)} tracks"

    @commands.hybrid_command(name="pause", description="Pause the current track.")
    @commands.guild_only()
    async def pause(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Pause voice playback."""
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if guild is None or not isinstance(vc, discord.VoiceClient) or not vc.is_playing():
            await send_error(
                ctx, "Not Playing", "Nothing is currently playing."
            )
            return

        vc.pause()
        state = self._get_state(guild.id)
        if state.paused_at is None:
            state.paused_at = time.monotonic()
        await self._schedule_inactivity_disconnect(guild.id)
        await self._sync_presence(None)
        await send_neutral(ctx, f"{e('dw_music_pause')} Paused", "Paused playback.")

    @commands.hybrid_command(name="resume", description="Resume the paused track.")
    @commands.guild_only()
    async def resume(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Resume paused voice playback."""
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if guild is None or not isinstance(vc, discord.VoiceClient) or not vc.is_paused():
            await send_error(
                ctx, "Not Paused", "Playback is not paused."
            )
            return

        state = self._get_state(guild.id)
        if state.paused_at is not None:
            state.paused_accumulated += max(0.0, time.monotonic() - state.paused_at)
            state.paused_at = None
        self._cancel_inactivity_timer(state)
        vc.resume()
        await self._sync_presence(state.current)
        await send_success(ctx, f"{e('dw_music_resume')} Resumed", "Resumed playback.")

    @commands.hybrid_command(
        name="skip",
        aliases=["s"],
        description="Skip the current track (owner bypass or >50% listener vote).",
    )
    @commands.guild_only()
    async def skip(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Skip the currently playing track via session owner bypass or majority vote."""
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if guild is None or not isinstance(vc, discord.VoiceClient) or (
            not vc.is_playing() and not vc.is_paused()
        ):
            await send_error(
                ctx,
                "Nothing Playing",
                "Nothing is currently playing to skip.",
            )
            return

        if (
            not isinstance(ctx.author, discord.Member)
            or ctx.author.voice is None
            or ctx.author.voice.channel is None
            or vc.channel is None
            or ctx.author.voice.channel.id != vc.channel.id
        ):
            await send_error(
                ctx,
                "Not in Same VC",
                f"Join {vc.channel.mention if vc.channel else 'Dhwani'}'s voice channel to skip tracks.",
            )
            return

        state = self._get_state(guild.id)
        skipped_title = state.current.title if state.current else "Current track"
        skipped_url = state.current.webpage_url if state.current else None
        skipped_link = (
            format_track_link(skipped_title, skipped_url)
            if state.current is not None
            else "Current track"
        )

        def _trigger_skip() -> None:
            state.skipping = True
            state.skip_votes.clear()
            vc.stop()
            self._terminate_ytdlp_process(state.ytdlp_proc, state=state, close_stdout=False)

        if state.session_owner_id is not None and ctx.author.id == state.session_owner_id:
            _trigger_skip()
            await send_neutral(
                ctx,
                f"{e('dw_music_skip')} Track Skipped",
                f"{e('dw_music_owner')} Skipped {skipped_link}.",
            )
            return

        humans = [m for m in vc.channel.members if not m.bot]
        needed = max(1, (len(humans) // 2) + 1)
        up_icon = e("dw_mus_vote_up")

        if ctx.author.id in state.skip_votes:
            await send_neutral(
                ctx,
                f"{up_icon} Already Voted",
                f"You already voted to skip (**{len(state.skip_votes)}/{needed}** votes).",
            )
            return

        state.skip_votes.add(ctx.author.id)
        if len(state.skip_votes) >= needed:
            _trigger_skip()
            await send_success(
                ctx,
                f"{up_icon} Vote Skip Passed",
                f"Reached **{needed}/{needed}** votes — skipped {skipped_link}.",
            )
            return

        assert state.current is not None and vc.channel is not None
        vote_view = SkipVoteView(
            cog=self,
            guild_id=guild.id,
            track=state.current,
            vc_channel_id=vc.channel.id,
        )
        sent = await send_card(
            ctx,
            title=f"{up_icon} Vote to Skip",
            description=_build_skip_vote_description(
                skipped_title,
                len(state.skip_votes),
                needed,
                track_url=skipped_url,
            ),
            color=COLOR_INFO,
            view=vote_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        vote_view.message = sent

    @commands.hybrid_command(
        name="loop",
        description="Set track, queue, or reset looping (?loop t|q|r).",
    )
    @commands.guild_only()
    @app_commands.describe(mode="Loop mode: track (t), queue (q), or reset (r).")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Track (t)", value="track"),
            app_commands.Choice(name="Queue (q)", value="queue"),
            app_commands.Choice(name="Reset (r)", value="reset"),
        ]
    )
    async def loop_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        mode: str | None = None,
    ) -> None:
        """Set or reset track/queue loop mode for this session."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)
        clean = (mode or "").strip().lower()
        mode_map: dict[str, Literal["track", "queue"] | None] = {
            "track": "track",
            "t": "track",
            "queue": "queue",
            "q": "queue",
            "reset": None,
            "r": None,
        }
        if clean not in mode_map:
            await send_info(
                ctx,
                f"{e('dw_music_loop_queue')} Loop Modes",
                (
                    "Choose a valid loop mode:\n"
                    "• `track` (`t`) — Loop the current track\n"
                    "• `queue` (`q`) — Loop the entire queue\n"
                    "• `reset` (`r`) — Disable looping"
                ),
                footer=f"Current Loop: {_format_loop_label(state.loop_mode)}",
            )
            return

        chosen = mode_map[clean]
        state.loop_mode = chosen
        if chosen is None:
            await send_neutral(
                ctx,
                f"{e('dw_music_loop_reset')} Loop Reset",
                "Looping is now **OFF**.",
            )
        elif chosen == "track":
            await send_success(
                ctx,
                f"{e('dw_music_loop_track')} Loop Enabled (Track)",
                "Current track will repeat until reset or skipped.",
            )
        else:
            await send_success(
                ctx,
                f"{e('dw_music_loop_queue')} Loop Enabled (Queue)",
                "Finished tracks will be re-added to the end of the queue.",
            )

    @commands.hybrid_command(
        name="shuffle",
        description="Shuffle all upcoming tracks in the queue.",
    )
    @commands.guild_only()
    async def shuffle_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Shuffle the upcoming queue without interrupting the active track."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)
        async with state.lock:
            if len(state.queue) < 2:
                await send_error(
                    ctx,
                    "Not Enough Tracks",
                    "Need at least **2** queued tracks to shuffle.",
                )
                return
            items = list(state.queue)
            random.shuffle(items)
            state.queue = deque(items)
            count = len(state.queue)

        self._schedule_prefetch(ctx.guild.id)

        await send_success(
            ctx,
            f"{e('dw_music_shuffle')} Queue Shuffled",
            f"Shuffled **{count}** upcoming track(s) in **{ctx.guild.name}**.",
        )

    @commands.hybrid_command(name="queue", description="Show the current music queue.")
    @commands.guild_only()
    async def queue_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Display the active track and upcoming queue."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)

        queue_icon = e("dw_music_queue")
        if state.current is None and not state.queue:
            await send_info(
                ctx,
                f"{queue_icon} Queue Empty",
                f"The queue is currently empty.\n**Loop:** {_format_loop_label(state.loop_mode)}",
            )
            return

        fields: list[tuple[str, str]] = []
        if state.current:
            fields.append(
                (
                    "Now Playing",
                    f"{format_track_link(state.current.title, state.current.webpage_url)} (`{_format_duration(state.current.duration)}`)",
                )
            )

        if state.queue:
            preview_lines = [
                f"`{idx}.` {format_track_link(t.title, t.webpage_url)}"
                + (f" — *{t.artist}*" if t.artist else "")
                + f" (`{_format_duration(t.duration)}`)"
                for idx, t in enumerate(list(state.queue)[:10], start=1)
            ]
            if len(state.queue) > 10:
                preview_lines.append(f"...and **{len(state.queue) - 10}** more.")
            fields.append((f"Up Next ({len(state.queue)})", "\n".join(preview_lines)))
        else:
            fields.append(("Up Next", "No tracks queued."))

        fields.append(("Loop Mode", _format_loop_label(state.loop_mode)))

        await send_info(
            ctx,
            f"{queue_icon} {ctx.guild.name} Music Queue",
            "",
            fields=fields,
        )

    @commands.hybrid_command(
        name="stop", description="Stop playback, clear the queue, and disconnect."
    )
    @commands.guild_only()
    async def stop(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Stop playback, clear queue, and leave voice channel."""
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if guild is None or not isinstance(vc, discord.VoiceClient):
            await send_error(
                ctx,
                "Not Connected",
                "Dhwani is not connected to a voice channel.",
            )
            return

        state = self._get_state(guild.id)
        await self._disconnect_and_reset(guild, vc, state)
        await send_success(
            ctx,
            f"{e('dw_music_stop')} Stopped",
            "Stopped playback, cleared the queue, and disconnected.",
        )

    @commands.hybrid_command(
        name="add",
        description="Insert a song at a specific 1-based queue index (e.g. ?add Tum Hi Ho 2).",
    )
    @commands.guild_only()
    @app_commands.describe(
        song_and_index="Song query/URL followed by queue position (e.g. Tum Hi Ho 2)."
    )
    async def add_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        *,
        song_and_index: str | None = None,
    ) -> None:
        """Resolve a track and insert it at a specific 1-based queue position."""
        if ctx.guild is None:
            return
        if not song_and_index or not song_and_index.strip():
            await send_error(
                ctx,
                "Invalid Usage",
                "Provide a song and queue index, e.g. `?add Tum Hi Ho 2`.",
            )
            return

        parts = song_and_index.strip().rsplit(None, 1)
        if len(parts) != 2:
            await send_error(
                ctx,
                "Invalid Usage",
                "Provide both a song query and a trailing queue index, e.g. `?add Tum Hi Ho 2`.",
            )
            return

        song_query = parts[0].strip()
        try:
            index = int(parts[1])
        except ValueError:
            await send_error(
                ctx,
                "Invalid Index",
                f"`{parts[1]}` is not a valid queue index number.",
            )
            return

        state = self._get_state(ctx.guild.id)
        try:
            if not state.queue:
                raise OutOfIndex("The queue is empty. Use `?play` to add tracks first.")
            if index < 1 or index > len(state.queue):
                raise OutOfIndex(
                    f"Index `{index}` is out of bounds. Valid range: `1` to `{len(state.queue)}`."
                )
        except OutOfIndex as exc:
            await send_error(ctx, "OutOfIndex", str(exc))
            return

        remaining_slots = MAX_QUEUE_SIZE - len(state.queue)
        if remaining_slots <= 0:
            await send_error(
                ctx,
                "Queue Full",
                f"The queue is full (max {MAX_QUEUE_SIZE} tracks).",
            )
            return

        await ctx.defer()
        try:
            tracks = await self._resolve_unified_tracks(song_query, ctx.author)
        except MusicError as exc:
            await send_error(ctx, "Could Not Load Track", str(exc))
            return

        added = tracks[:remaining_slots]
        try:
            async with state.lock:
                _insert_at_queue_index(state.queue, index, added)
        except OutOfIndex as exc:
            await send_error(ctx, "OutOfIndex", str(exc))
            return

        if index == 1:
            self._schedule_prefetch(ctx.guild.id)

        add_icon = e("dw_music_add")
        if len(added) == 1:
            msg, footer = _format_track_card_content(added[0])
            await send_success(
                ctx,
                f"{add_icon} Inserted at Position #{index}",
                msg,
                footer=footer,
            )
        else:
            await send_success(
                ctx,
                f"{add_icon} Inserted at Position #{index}",
                f"Inserted **{len(added)}** tracks starting at position `#{index}`.",
            )

    @commands.hybrid_command(
        name="remove",
        description="Remove the track at a 1-based queue index.",
    )
    @commands.guild_only()
    @app_commands.describe(index="1-based position of the track to remove.")
    async def remove_cmd(
        self, ctx: commands.Context[DhwaniBot], index: int
    ) -> None:
        """Remove a queued track by its 1-based index."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)
        try:
            async with state.lock:
                removed = _remove_from_queue_index(state.queue, index)
        except OutOfIndex as exc:
            await send_error(ctx, "OutOfIndex", str(exc))
            return

        if index == 1:
            self._schedule_prefetch(ctx.guild.id)

        msg, footer = _format_track_card_content(removed)
        await send_success(
            ctx,
            f"{e('dw_music_remove')} Removed Track (#{index})",
            msg,
            footer=footer,
        )

    @commands.hybrid_command(
        name="clear",
        description="Clear all upcoming tracks in the queue without stopping the current song.",
    )
    @commands.guild_only()
    async def clear_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Clear all upcoming tracks from the queue."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)
        async with state.lock:
            cleared = len(state.queue)
            state.queue.clear()
            self._cancel_prefetch(state)

        icon = e("dw_music_clear")
        if cleared == 0:
            await send_neutral(
                ctx,
                f"{icon} Queue Already Empty",
                "There are no upcoming tracks to clear.",
            )
            return
        await send_success(
            ctx,
            f"{icon} Queue Cleared",
            f"Cleared **{cleared}** upcoming track(s) from the queue.",
        )

    @commands.hybrid_command(
        name="autoplay",
        description="Toggle session autoplay to queue similar songs automatically.",
    )
    @commands.guild_only()
    async def autoplay_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Toggle session autoplay for this guild."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)
        state.autoplay = not state.autoplay
        icon = e("dw_music_autoplay")
        if state.autoplay:
            await send_success(
                ctx,
                f"{icon} Autoplay Enabled",
                "Dhwani will automatically play similar tracks once the queue finishes.",
            )
        else:
            await send_neutral(
                ctx,
                f"{icon} Autoplay Disabled",
                "Autoplay is now **OFF** for this session.",
            )

    @commands.hybrid_command(
        name="filter",
        description="Apply an audio filter (8d, lofi, slowmo, or reset).",
    )
    @commands.guild_only()
    @app_commands.describe(mode="Filter mode: 8d, lofi, slowmo, or reset.")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="8D Audio", value="8d"),
            app_commands.Choice(name="Lofi", value="lofi"),
            app_commands.Choice(name="Slowmo", value="slowmo"),
            app_commands.Choice(name="Reset (Off)", value="reset"),
        ]
    )
    async def filter_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        mode: str | None = None,
    ) -> None:
        """Set or reset real-time FFmpeg audio filters mid-song and across upcoming tracks."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)
        icon = e("dw_music_filter")
        clean_mode = (mode or "").strip().lower()
        valid_modes = {"8d", "lofi", "slowmo", "reset"}
        if clean_mode not in valid_modes:
            current_label = state.active_filter or "None (normal)"
            await send_info(
                ctx,
                f"{icon} Audio Filters",
                (
                    "Choose one of the available filter modes:\n"
                    "• `8d` — Rotating 8D spatial audio\n"
                    "• `lofi` — Warm low-pass lo-fi tone\n"
                    "• `slowmo` — Relaxed 0.75x tempo\n"
                    "• `reset` — Clear active filter"
                ),
                footer=f"Current Filter: {current_label}",
            )
            return

        new_filter: Literal["8d", "lofi", "slowmo"] | None = (
            None if clean_mode == "reset" else clean_mode  # type: ignore[assignment]
        )

        async with state.lock:
            state.active_filter = new_filter
            vc = ctx.guild.voice_client
            if (
                state.current is not None
                and isinstance(vc, discord.VoiceClient)
                and vc.is_connected()
                and (vc.is_playing() or vc.is_paused())
            ):
                elapsed = _get_elapsed_seconds(state)
                current_track = state.current
                state.restarting_filter = True
                try:
                    vc.stop()
                    self._terminate_ytdlp_process(
                        state.ytdlp_proc, state=state, close_stdout=False
                    )
                    restarted = await self._start_track_playback(
                        ctx.guild,
                        vc,
                        state,
                        current_track,
                        seek_seconds=elapsed,
                        send_now_playing=False,
                    )
                finally:
                    state.restarting_filter = False

                if not restarted:
                    await send_error(
                        ctx,
                        f"{icon} Filter Error",
                        "Could not restart the active track with the new filter.",
                    )
                    return

        if new_filter is None:
            await send_neutral(
                ctx,
                f"{icon} Filter Reset",
                "Cleared audio filter — playback is back to normal.",
            )
        else:
            await send_success(
                ctx,
                f"{icon} Filter Applied ({new_filter})",
                f"Active audio filter set to **{new_filter}** for current and upcoming tracks.",
            )


async def setup(bot: DhwaniBot) -> None:
    """Register the MusicCog with the bot."""
    await bot.add_cog(MusicCog(bot))

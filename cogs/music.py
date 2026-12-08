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
from urllib.parse import quote

import aiohttp
import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands

from utils.embeds import (
    COLOR_INFO,
    send_card,
    send_error,
    send_info,
    send_neutral,
    send_success,
)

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

FFMPEG_OPTIONS = "-vn"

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
    loop_mode: Literal["off", "track", "queue"] = "off"
    ytdlp_proc: subprocess.Popen[bytes] | None = None


def _format_loop_label(loop_mode: Literal["off", "track", "queue"]) -> str:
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


async def _send_now_playing_card(
    channel: discord.abc.Messageable,
    track: Track,
    loop_mode: Literal["off", "track", "queue"] = "off",
) -> None:
    title_line = (
        f"[{track.title}]({track.webpage_url})"
        if track.webpage_url
        else f"**{track.title}**"
    )
    source_label = (
        "Spotify (via YouTube)" if track.source == "Spotify" else "YouTube"
    )
    fields: list[tuple[str, str]] = []
    if track.artist:
        fields.append(("Artist", track.artist))
    fields.append(("Duration", _format_duration(track.duration)))
    fields.append(("Source", source_label))
    if loop_mode != "off":
        fields.append(("Loop", _format_loop_label(loop_mode)))

    await send_card(
        channel,
        title="Now Playing",
        description=title_line,
        color=COLOR_INFO,
        fields=fields,
        thumbnail_url=track.thumbnail,
    )


class MusicCog(commands.Cog, name="Music"):
    """Multi-server voice-channel music player supporting YouTube, Spotify, ?join, and ?247."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        self.states: dict[int, GuildMusicState] = {}

        logging.getLogger("discord.player").setLevel(logging.DEBUG)
        logging.getLogger("discord.voice_client").setLevel(logging.DEBUG)
        logging.getLogger("discord.voice_state").setLevel(logging.DEBUG)
        self._check_ffmpeg_startup()

    async def cog_load(self) -> None:
        self._check_ffmpeg_startup()

    @staticmethod
    def _check_ffmpeg_startup() -> str | None:
        ffmpeg_path = shutil.which("ffmpeg")
        logger.info("Dhwani MusicCog initialized — ffmpeg path: %s", ffmpeg_path)
        print(f"[Dhwani Music] ffmpeg path: {ffmpeg_path}", flush=True)
        if ffmpeg_path is None:
            logger.error(
                "FFmpeg executable was not found in PATH. Voice audio playback will fail until FFmpeg is installed."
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

        if await self.bot.db.is_247_enabled(guild_id):
            return

        timeout = INACTIVITY_TIMEOUT_SECONDS

        async def _disconnect_after_idle() -> None:
            try:
                await asyncio.sleep(timeout)
            except asyncio.CancelledError:
                return

            if await self.bot.db.is_247_enabled(guild_id):
                return

            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.voice_client is None:
                return

            vc = guild.voice_client
            if isinstance(vc, discord.VoiceClient) and vc.is_playing():
                return

            async with state.lock:
                state.stopping = True
                state.queue.clear()
                state.current = None
                if isinstance(vc, discord.VoiceClient) and (vc.is_playing() or vc.is_paused()):
                    vc.stop()
                self._terminate_ytdlp_process(state.ytdlp_proc, state=state)
                await vc.disconnect(force=False)
                state.stopping = False

            await self._sync_presence(None)

            if state.text_channel_id:
                channel = guild.get_channel(state.text_channel_id)
                if isinstance(channel, discord.abc.Messageable):
                    try:
                        await send_neutral(
                            channel,
                            "Disconnected",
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
    ) -> float:
        elapsed = time.monotonic() - started_at
        intentional_stop = bool(state and (state.skipping or state.stopping))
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

    async def _play_next(self, guild_id: int) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return

        state = self._get_state(guild_id)
        if shutil.which("ffmpeg") is None:
            logger.error(
                "Cannot play audio in guild %s: ffmpeg executable not found in PATH.",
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

        try:
            async with state.lock:
                vc = guild.voice_client
                if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                    state.current = None
                    return

                if state.stopping or vc.is_playing() or vc.is_paused():
                    return

                while state.queue:
                    vc = guild.voice_client
                    if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                        logger.warning(
                            "VoiceClient disconnected before starting next track in guild %s.",
                            guild_id,
                        )
                        state.current = None
                        return

                    next_track = state.queue.popleft()
                    if state.ytdlp_proc is not None:
                        self._terminate_ytdlp_process(state.ytdlp_proc, state=state)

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

                    if not resolved_track.webpage_url:
                        state.current = None
                        await self._notify_text_channel_error(
                            guild,
                            state,
                            "Skipped Unplayable Track",
                            f"Could not play **{resolved_track.title}**: missing track URL.",
                        )
                        continue

                    ytdlp_proc: subprocess.Popen[bytes] | None = None
                    ytdlp_stderr_buf: io.BytesIO | None = None
                    ytdlp_stderr_thread: threading.Thread | None = None
                    stderr_buf = io.BytesIO()
                    try:
                        (
                            ytdlp_proc,
                            ytdlp_stderr_buf,
                            ytdlp_stderr_thread,
                        ) = self._spawn_ytdlp_stream(resolved_track.webpage_url)
                        if ytdlp_proc.stdout is None:
                            raise MusicError("yt-dlp subprocess failed to open stdout pipe.")
                        audio_source = discord.FFmpegPCMAudio(
                            ytdlp_proc.stdout,
                            pipe=True,
                            options=FFMPEG_OPTIONS,
                            stderr=stderr_buf,
                        )
                    except Exception as exc:
                        logger.exception(
                            "Dhwani yt-dlp/FFmpeg initialization failed for '%s' in guild %s.",
                            resolved_track.title,
                            guild_id,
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
                            f"FFmpeg could not start playback for **{resolved_track.title}**: {exc}",
                        )
                        continue

                    vc = guild.voice_client
                    if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                        logger.warning(
                            "VoiceClient disconnected right before vc.play() in guild %s.",
                            guild_id,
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
                        return

                    self._cancel_inactivity_timer(state)
                    state.current = resolved_track
                    state.skipping = False
                    state.ytdlp_proc = ytdlp_proc
                    started_at = time.monotonic()

                    def _after_playback(
                        error: Exception | None,
                        src: discord.FFmpegPCMAudio = audio_source,
                        err_buf: io.BytesIO = stderr_buf,
                        yt_proc: subprocess.Popen[bytes] = ytdlp_proc,
                        yt_err_buf: io.BytesIO = ytdlp_stderr_buf,
                        yt_err_thread: threading.Thread = ytdlp_stderr_thread,
                        guild_state: GuildMusicState = state,
                        track_title: str = resolved_track.title,
                        play_start: float = started_at,
                    ) -> None:
                        try:
                            self._log_ffmpeg_after(
                                source=src,
                                stderr_buf=err_buf,
                                error=error,
                                started_at=play_start,
                                context_label=f"guild={guild_id} track='{track_title}'",
                                ytdlp_proc=yt_proc,
                                ytdlp_stderr_buf=yt_err_buf,
                                ytdlp_stderr_thread=yt_err_thread,
                                state=guild_state,
                            )
                            fut = asyncio.run_coroutine_threadsafe(
                                self._on_track_finished(guild_id, had_error=error is not None),
                                self.bot.loop,
                            )
                            fut.add_done_callback(self._log_future_exception)
                        except Exception:
                            logger.exception(
                                "Unhandled exception inside _after_playback callback for guild %s.",
                                guild_id,
                            )

                    try:
                        logger.info(
                            "Dhwani starting piped playback in guild %s: '%s' (source=%s)",
                            guild_id,
                            resolved_track.title,
                            resolved_track.source,
                        )
                        vc.play(audio_source, after=_after_playback)
                    except Exception as exc:
                        logger.exception(
                            "vc.play() failed for '%s' in guild %s.",
                            resolved_track.title,
                            guild_id,
                        )
                        state.current = None
                        state.skipping = False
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
                            f"Failed to play **{resolved_track.title}**: {exc}",
                        )
                        continue

                    await self._sync_presence(resolved_track)
                    if state.text_channel_id:
                        channel = guild.get_channel(state.text_channel_id)
                        if isinstance(channel, discord.abc.Messageable):
                            try:
                                await _send_now_playing_card(
                                    channel, resolved_track, state.loop_mode
                                )
                            except discord.HTTPException:
                                pass
                    return

                state.current = None
                await self._sync_presence(None)
                await self._schedule_inactivity_disconnect(guild_id)
        except Exception:
            logger.exception("Unhandled exception in _play_next for guild %s.", guild_id)
            state.current = None
            state.skipping = False
            await self._sync_presence(None)

    async def _on_track_finished(
        self, guild_id: int, *, had_error: bool = False
    ) -> None:
        state = self._get_state(guild_id)
        async with state.lock:
            if state.stopping:
                state.skipping = False
                state.current = None
                return
            finished_track = state.current
            was_skipped = state.skipping
            state.skipping = False
            state.current = None

            if finished_track is not None and not had_error:
                if state.loop_mode == "track" and not was_skipped:
                    state.queue.appendleft(finished_track)
                elif state.loop_mode == "queue":
                    state.queue.append(finished_track)

        await self._play_next(guild_id)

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
            self._terminate_ytdlp_process(state.ytdlp_proc, state=state)
            await self._sync_presence(None)
            return

        vc = guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel:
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
        """Join the user's voice channel and start idle timer unless 24/7 mode is enabled."""
        if ctx.guild is None:
            return
        vc = await self._ensure_voice(ctx)
        if vc is None or vc.channel is None:
            return

        state = self._get_state(ctx.guild.id)
        if ctx.channel:
            state.text_channel_id = ctx.channel.id

        is_247 = await self.bot.db.is_247_enabled(ctx.guild.id)
        if not vc.is_playing() and not vc.is_paused():
            await self._schedule_inactivity_disconnect(ctx.guild.id)

        suffix = (
            "24/7 mode is **ON**, so Dhwani will stay connected."
            if is_247
            else f"Dhwani will disconnect after **{INACTIVITY_TIMEOUT_SECONDS // 60} minutes** of inactivity."
        )
        await send_success(
            ctx,
            "Joined Voice Channel",
            f"Connected to {vc.channel.mention}.\n{suffix}",
        )

    @commands.hybrid_command(
        name="247",
        description="Toggle 24/7 mode so Dhwani stays in voice indefinitely.",
    )
    @commands.guild_only()
    async def toggle_247_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Toggle 24/7 stay-in-VC mode for this server."""
        if ctx.guild is None:
            return
        enabled = await self.bot.db.toggle_247(ctx.guild.id)
        state = self._get_state(ctx.guild.id)

        if enabled:
            self._cancel_inactivity_timer(state)
            await send_neutral(
                ctx,
                "24/7 Mode Enabled",
                "Dhwani will now stay in the voice channel indefinitely (5-minute auto-disconnect disabled).",
            )
        else:
            vc = ctx.guild.voice_client
            if isinstance(vc, discord.VoiceClient) and vc.is_connected() and not vc.is_playing():
                await self._schedule_inactivity_disconnect(ctx.guild.id)
            await send_neutral(
                ctx,
                "24/7 Mode Disabled",
                f"5-minute inactivity auto-disconnect is back on for **{ctx.guild.name}**.",
            )

    @commands.hybrid_command(
        name="play",
        description="Play from YouTube or Spotify (supports URLs, 'sp <query>', 'yt <query>').",
    )
    @commands.guild_only()
    @app_commands.describe(
        query="URL, search query, 'sp <query>' for Spotify search, or 'yt <query>' for YouTube."
    )
    async def play(
        self, ctx: commands.Context[DhwaniBot], *, query: str
    ) -> None:
        """Queue and play audio from YouTube or Spotify."""
        await ctx.defer()
        vc = await self._ensure_voice(ctx)
        if vc is None or ctx.guild is None:
            return

        state = self._get_state(ctx.guild.id)
        if ctx.channel:
            state.text_channel_id = ctx.channel.id

        remaining_slots = MAX_QUEUE_SIZE - len(state.queue)
        if remaining_slots <= 0:
            await send_error(
                ctx,
                "Queue Full",
                f"The queue is full (max {MAX_QUEUE_SIZE} tracks).",
            )
            return

        clean_query = query.strip()
        lower_query = clean_query.lower()

        try:
            spotify_match = SPOTIFY_URL_RE.search(clean_query)
            short_match = SPOTIFY_SHORT_URL_RE.search(clean_query)
            if spotify_match:
                kind = spotify_match.group(1) or spotify_match.group(3)
                item_id = spotify_match.group(2) or spotify_match.group(4)
                tracks = await self._resolve_spotify_tracks(
                    kind, item_id, ctx.author
                )
            elif short_match:
                tracks = await self._resolve_spotify_tracks(
                    None, None, ctx.author, short_url=short_match.group(0)
                )
            elif lower_query.startswith("sp "):
                sp_query = clean_query[3:].strip()
                if not sp_query:
                    raise MusicError("Provide a Spotify link or song name after `sp `. ")
                sp_url_match = SPOTIFY_URL_RE.search(sp_query)
                sp_short_match = SPOTIFY_SHORT_URL_RE.search(sp_query)
                if sp_url_match:
                    kind = sp_url_match.group(1) or sp_url_match.group(3)
                    item_id = sp_url_match.group(2) or sp_url_match.group(4)
                    tracks = await self._resolve_spotify_tracks(
                        kind, item_id, ctx.author
                    )
                elif sp_short_match:
                    tracks = await self._resolve_spotify_tracks(
                        None, None, ctx.author, short_url=sp_short_match.group(0)
                    )
                else:
                    tracks = await self._resolve_youtube_tracks(sp_query, ctx.author)
            elif lower_query.startswith("yt "):
                yt_query = clean_query[3:].strip()
                if not yt_query:
                    raise MusicError("Provide a song name or URL after `yt `.")
                tracks = await self._resolve_youtube_tracks(yt_query, ctx.author)
            else:
                tracks = await self._resolve_youtube_tracks(clean_query, ctx.author)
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

        if len(added) == 1:
            t = added[0]
            msg = (
                f"Queued **{t.title}**"
                + (f" by *{t.artist}*" if t.artist else "")
                + f" ({t.source})."
            )
        else:
            msg = f"Added **{len(added)}** tracks to the queue."

        await send_success(
            ctx,
            "Starting Playback" if is_idle else "Added to Queue",
            msg,
        )

        if is_idle:
            await self._play_next(ctx.guild.id)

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
        await self._schedule_inactivity_disconnect(guild.id)
        await self._sync_presence(None)
        await send_neutral(ctx, "Paused", "Paused playback.")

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
        self._cancel_inactivity_timer(state)
        vc.resume()
        await self._sync_presence(state.current)
        await send_success(ctx, "Resumed", "Resumed playback.")

    @commands.hybrid_command(name="skip", description="Skip the current track.")
    @commands.guild_only()
    async def skip(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Skip the currently playing track."""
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

        state = self._get_state(guild.id)
        skipped_title = state.current.title if state.current else "Current track"
        state.skipping = True
        vc.stop()
        self._terminate_ytdlp_process(state.ytdlp_proc, state=state, close_stdout=False)
        await send_neutral(
            ctx, "Skipped", f"Skipped **{skipped_title}**."
        )

    @commands.hybrid_command(
        name="loop",
        description="Toggle track or queue looping (?loop, ?loop track, ?loop queue).",
    )
    @commands.guild_only()
    @app_commands.describe(mode="Choose 'track' or 'queue' (defaults to 'track').")
    async def loop_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        mode: Literal["track", "queue"] | None = None,
    ) -> None:
        """Toggle track or queue loop mode for this server."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)
        target_mode: Literal["track", "queue"] = mode or "track"

        if state.loop_mode == target_mode:
            state.loop_mode = "off"
            await send_neutral(
                ctx,
                "Loop Disabled",
                f"{_format_loop_label(target_mode)} loop is now **OFF**.",
            )
        else:
            state.loop_mode = target_mode
            desc = (
                "Current track will repeat until turned off or skipped."
                if target_mode == "track"
                else "Finished tracks will be re-added to the end of the queue."
            )
            await send_neutral(
                ctx,
                f"Loop Enabled ({_format_loop_label(target_mode)})",
                desc,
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

        await send_success(
            ctx,
            "Queue Shuffled",
            f"Shuffled **{count}** upcoming track(s) in **{ctx.guild.name}**.",
        )

    @commands.hybrid_command(name="queue", description="Show the current music queue.")
    @commands.guild_only()
    async def queue_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Display the active track and upcoming queue."""
        if ctx.guild is None:
            return
        state = self._get_state(ctx.guild.id)

        if state.current is None and not state.queue:
            await send_info(
                ctx,
                "Queue Empty",
                f"The queue is currently empty.\n**Loop:** {_format_loop_label(state.loop_mode)}",
            )
            return

        fields: list[tuple[str, str]] = []
        if state.current:
            fields.append(
                (
                    "Now Playing",
                    f"**{state.current.title}** (`{_format_duration(state.current.duration)}`)",
                )
            )

        if state.queue:
            preview_lines = [
                f"`{idx}.` **{t.title}**"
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
            f"{ctx.guild.name} Music Queue",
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
        async with state.lock:
            state.stopping = True
            state.skipping = False
            state.loop_mode = "off"
            self._cancel_inactivity_timer(state)
            state.queue.clear()
            state.current = None
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            self._terminate_ytdlp_process(state.ytdlp_proc, state=state)
            await vc.disconnect(force=False)
            state.stopping = False

        await self._sync_presence(None)
        await send_success(
            ctx,
            "Stopped",
            "Stopped playback, cleared the queue, and disconnected.",
        )

    @commands.command(
        name="vctest",
        description="Temporary Bot-Owner diagnostic: log VC state and play a 3s 440Hz beep.",
    )
    @commands.is_owner()
    @commands.guild_only()
    async def vctest(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Temporary owner-only voice diagnostic command."""
        vc = await self._ensure_voice(ctx)
        if vc is None or ctx.guild is None:
            return

        logging.getLogger("discord.voice_state").setLevel(logging.DEBUG)
        opus_loaded = discord.opus.is_loaded()
        vc_connected = vc.is_connected()
        ffmpeg_path = shutil.which("ffmpeg")
        diag_line = (
            f"[Dhwani vctest] guild={ctx.guild.id} | "
            f"discord.py={discord.__version__} | "
            f"opus_loaded={opus_loaded} | "
            f"vc_connected={vc_connected} | "
            f"ffmpeg={ffmpeg_path}"
        )
        logger.info(diag_line)
        print(diag_line, flush=True)

        if ffmpeg_path is None:
            await send_error(
                ctx,
                "FFmpeg Not Found",
                "Cannot run `?vctest` because `ffmpeg` was not found in `PATH`.",
            )
            return

        if vc.is_playing() or vc.is_paused():
            await send_error(
                ctx,
                "Already Playing",
                "Stop current playback (`?stop`) before running `?vctest`.",
            )
            return

        stderr_buf = io.BytesIO()
        try:
            source = discord.FFmpegPCMAudio(
                "sine=frequency=440:duration=3",
                before_options="-f lavfi",
                options="-vn",
                stderr=stderr_buf,
            )
        except Exception as exc:
            logger.exception("vctest FFmpegPCMAudio initialization failed.")
            await send_error(
                ctx,
                "VC Test Failed",
                f"Could not initialize FFmpeg sine source: {exc}",
            )
            return

        guild_id = ctx.guild.id
        started_at = time.monotonic()

        def _after_beep(error: Exception | None) -> None:
            try:
                self._log_ffmpeg_after(
                    source=source,
                    stderr_buf=stderr_buf,
                    error=error,
                    started_at=started_at,
                    context_label=f"vctest guild={guild_id}",
                )
            except Exception:
                logger.exception("Unhandled error inside vctest after callback.")

        try:
            vc.play(source, after=_after_beep)
        except Exception as exc:
            logger.exception("vctest vc.play() failed in guild %s.", guild_id)
            try:
                source.cleanup()
            except Exception:
                pass
            await send_error(
                ctx,
                "VC Test Play Failed",
                f"`vc.play()` raised an error: {exc}",
            )
            return

        playing_immediate = vc.is_playing()
        immediate_line = (
            f"[Dhwani vctest] immediate vc.is_playing()={playing_immediate} | "
            f"discord.py={discord.__version__} | opus_loaded={opus_loaded} | ffmpeg={ffmpeg_path}"
        )
        logger.info(immediate_line)
        print(immediate_line, flush=True)

        await asyncio.sleep(0.5)
        playing_after_0_5s = vc.is_playing()
        opus_loaded_after_play = discord.opus.is_loaded()
        speak_perm = (
            vc.channel.permissions_for(ctx.guild.me).speak
            if vc.channel is not None
            else None
        )
        me_voice = ctx.guild.me.voice
        server_muted = me_voice.mute if me_voice is not None else None
        server_suppressed = me_voice.suppress if me_voice is not None else None
        vc_conn = getattr(vc, "_connection", None)
        dave_protocol_version = getattr(vc_conn, "dave_protocol_version", None)
        voice_endpoint = getattr(vc_conn, "endpoint", None)
        voice_port = getattr(vc_conn, "voice_port", None)

        handshake_line = (
            f"[Dhwani vctest] after 0.5s vc.is_playing()={playing_after_0_5s} | "
            f"opus_loaded_after_play={opus_loaded_after_play} | "
            f"speak_permission={speak_perm} | "
            f"server_muted={server_muted} | "
            f"suppressed={server_suppressed} | "
            f"dave_protocol_version={dave_protocol_version} | "
            f"voice_endpoint={voice_endpoint} | "
            f"voice_port={voice_port}"
        )
        logger.info(handshake_line)
        print(handshake_line, flush=True)

        await asyncio.sleep(0.5)
        playing_after_1s = vc.is_playing()
        after_1s_line = (
            f"[Dhwani vctest] after 1s vc.is_playing()={playing_after_1s} | "
            f"discord.py={discord.__version__} | opus_loaded={opus_loaded_after_play} | ffmpeg={ffmpeg_path}"
        )
        logger.info(after_1s_line)
        print(after_1s_line, flush=True)

        await send_info(
            ctx,
            "VC Audio Test Started",
            (
                f"Played **3-second 440Hz beep** in {vc.channel.mention if vc.channel else 'VC'}.\n"
                f"**discord.py:** `{discord.__version__}`\n"
                f"**Opus loaded:** `{opus_loaded}`\n"
                f"**Opus loaded (after play):** `{opus_loaded_after_play}`\n"
                f"**VC connected:** `{vc_connected}`\n"
                f"**is_playing (immediate / 0.5s / 1s):** `{playing_immediate}` / `{playing_after_0_5s}` / `{playing_after_1s}`\n"
                f"**Speak permission:** `{speak_perm}`\n"
                f"**Server muted / suppressed:** `{server_muted}` / `{server_suppressed}`\n"
                f"**DAVE protocol version:** `{dave_protocol_version}`\n"
                f"**Voice endpoint & port:** `{voice_endpoint}` : `{voice_port}`\n"
                f"**FFmpeg:** `{ffmpeg_path}`"
            ),
        )


async def setup(bot: DhwaniBot) -> None:
    """Register the MusicCog with the bot."""
    await bot.add_cog(MusicCog(bot))

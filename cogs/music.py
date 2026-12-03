"""Multi-server voice-channel music player cog with YouTube, Spotify, ?join, and ?247."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import shutil
import sys
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import discord
import spotipy
import yt_dlp
from discord import app_commands
from discord.ext import commands
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyClientCredentials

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
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?(track|playlist|album)/([A-Za-z0-9]+)|spotify:(track|playlist|album):([A-Za-z0-9]+))"
)
URL_RE = re.compile(r"^https?://", re.IGNORECASE)

FFMPEG_BEFORE_OPTIONS = (
    "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
)
FFMPEG_OPTIONS = "-vn"

YTDL_SEARCH_OPTS: dict[str, Any] = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "extract_flat": False,
    "nocheckcertificate": True,
    "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
}

YTDL_PLAYLIST_FLAT_OPTS: dict[str, Any] = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": "in_playlist",
    "skip_download": True,
    "playlistend": MAX_QUEUE_SIZE,
    "nocheckcertificate": True,
    "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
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
        footer=f"Dhwani • Requested by {track.requester_name}",
        thumbnail_url=track.thumbnail,
    )


class MusicCog(commands.Cog, name="Music"):
    """Multi-server voice-channel music player supporting YouTube, Spotify, ?join, and ?247."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        self.states: dict[int, GuildMusicState] = {}
        self._spotify_client: spotipy.Spotify | None = None

        ffmpeg_path = shutil.which("ffmpeg")
        logger.info("Dhwani MusicCog initialized — ffmpeg path: %s", ffmpeg_path)
        print(f"[Dhwani Music] ffmpeg path: {ffmpeg_path}", flush=True)
        if ffmpeg_path is None:
            logger.error(
                "FFmpeg executable was not found in PATH. Voice audio playback will fail until FFmpeg is installed."
            )

    def _get_state(self, guild_id: int) -> GuildMusicState:
        state = self.states.get(guild_id)
        if state is None:
            state = GuildMusicState()
            self.states[guild_id] = state
        return state

    def _get_spotify(self) -> spotipy.Spotify:
        if self._spotify_client is not None:
            return self._spotify_client

        client_id = os.getenv("SPOTIPY_CLIENT_ID", "").strip()
        client_secret = os.getenv("SPOTIPY_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            raise MusicError(
                "Spotify credentials (`SPOTIPY_CLIENT_ID` and `SPOTIPY_CLIENT_SECRET`) are not configured in `.env`."
            )

        auth_manager = SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
        )
        self._spotify_client = spotipy.Spotify(
            auth_manager=auth_manager,
            requests_timeout=10,
        )
        return self._spotify_client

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
                            footer="Dhwani • Music Player",
                        )
                    except discord.HTTPException:
                        pass

        state.inactivity_task = asyncio.create_task(_disconnect_after_idle())

    async def _extract_yt_info(
        self, target: str, *, flat_playlist: bool = False
    ) -> dict[str, Any]:
        opts = YTDL_PLAYLIST_FLAT_OPTS if flat_playlist else YTDL_SEARCH_OPTS

        def _run() -> dict[str, Any]:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target, download=False)
                if not info:
                    raise MusicError("No results found on YouTube.")
                return info

        try:
            return await asyncio.wait_for(asyncio.to_thread(_run), timeout=25.0)
        except asyncio.TimeoutError as exc:
            logger.exception("YouTube lookup timed out for target: %s", target)
            raise MusicError("YouTube lookup timed out. Please try again.") from exc
        except yt_dlp.utils.DownloadError as exc:
            logger.exception("yt-dlp DownloadError for target: %s", target)
            raise MusicError(f"Could not extract audio from YouTube: {exc}") from exc

    @staticmethod
    def _extract_user_agent(
        info: dict[str, Any], fmt: dict[str, Any] | None = None
    ) -> str | None:
        for source in (fmt, info):
            if not source:
                continue
            headers = source.get("http_headers") or {}
            ua = headers.get("User-Agent") or headers.get("user-agent")
            if ua:
                return str(ua)
        return None

    @classmethod
    def _pick_audio_stream_url(
        cls, info: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        direct = info.get("url")
        if direct and info.get("acodec") != "none":
            return str(direct), cls._extract_user_agent(info)

        formats = info.get("formats") or []
        audio_only = [
            fmt
            for fmt in formats
            if fmt.get("url")
            and fmt.get("acodec") not in (None, "none")
            and fmt.get("vcodec") in (None, "none")
        ]
        if audio_only:
            best = max(audio_only, key=lambda f: float(f.get("abr") or 0))
            return str(best["url"]), cls._extract_user_agent(info, best)

        any_audio = [
            fmt
            for fmt in formats
            if fmt.get("url") and fmt.get("acodec") not in (None, "none")
        ]
        if any_audio:
            chosen = any_audio[-1]
            return str(chosen["url"]), cls._extract_user_agent(info, chosen)

        return (str(direct), cls._extract_user_agent(info)) if direct else (None, None)

    async def _resolve_stream_url(
        self, track: Track
    ) -> tuple[str, str | None, Track]:
        """Resolve a fresh direct audio stream URL and User-Agent right before FFmpeg starts."""
        target = track.webpage_url or f"ytsearch1:{track.search_query}"
        info = await self._extract_yt_info(target, flat_playlist=False)
        if "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise MusicError(f"No YouTube match found for **{track.title}**.")
            info = entries[0]

        stream_url, user_agent = self._pick_audio_stream_url(info)
        if not stream_url:
            raise MusicError(f"No playable audio stream found for **{track.title}**.")

        resolved = Track(
            title=track.title if track.source == "Spotify" else (info.get("title") or track.title),
            search_query=track.search_query,
            requester_id=track.requester_id,
            requester_name=track.requester_name,
            source=track.source,
            webpage_url=info.get("webpage_url") or track.webpage_url,
            artist=track.artist or info.get("uploader") or info.get("channel"),
            duration=track.duration or info.get("duration"),
            thumbnail=track.thumbnail or info.get("thumbnail"),
        )
        return stream_url, user_agent, resolved

    async def _resolve_spotify_tracks(
        self, kind: str, item_id: str, requester: discord.abc.User
    ) -> list[Track]:
        sp = self._get_spotify()
        max_items = MAX_QUEUE_SIZE

        def _fetch() -> list[Track]:
            tracks: list[Track] = []
            if kind == "track":
                item = sp.track(item_id)
                tracks.append(self._spotify_item_to_track(item, requester))
            elif kind == "album":
                album = sp.album(item_id)
                cover = (album.get("images") or [{}])[0].get("url")
                results = sp.album_tracks(item_id, limit=min(50, max_items))
                while results:
                    for item in results.get("items") or []:
                        if len(tracks) >= max_items:
                            break
                        tracks.append(
                            self._spotify_item_to_track(item, requester, cover_url=cover)
                        )
                    if len(tracks) >= max_items or not results.get("next"):
                        break
                    results = sp.next(results)
            elif kind == "playlist":
                results = sp.playlist_items(
                    item_id,
                    limit=min(100, max_items),
                    additional_types=("track",),
                )
                while results:
                    for entry in results.get("items") or []:
                        if len(tracks) >= max_items:
                            break
                        item = entry.get("track")
                        if item and item.get("name"):
                            tracks.append(self._spotify_item_to_track(item, requester))
                    if len(tracks) >= max_items or not results.get("next"):
                        break
                    results = sp.next(results)
            return tracks

        try:
            tracks = await asyncio.wait_for(asyncio.to_thread(_fetch), timeout=20.0)
        except asyncio.TimeoutError as exc:
            logger.exception("Spotify API request timed out.")
            raise MusicError("Spotify API request timed out.") from exc
        except SpotifyException as exc:
            logger.exception("Spotify API error.")
            raise MusicError(f"Spotify API error: {exc.msg}") from exc

        if not tracks:
            raise MusicError("No playable tracks were found in that Spotify link.")
        return tracks

    async def _search_spotify_track(
        self, query: str, requester: discord.abc.User
    ) -> list[Track]:
        """Search Spotify for a track by text query and return metadata for YouTube playback."""
        sp = self._get_spotify()

        def _search() -> list[Track]:
            res = sp.search(q=query, type="track", limit=1)
            items = ((res or {}).get("tracks") or {}).get("items") or []
            if not items:
                return []
            return [self._spotify_item_to_track(items[0], requester)]

        try:
            tracks = await asyncio.wait_for(asyncio.to_thread(_search), timeout=15.0)
        except asyncio.TimeoutError as exc:
            logger.exception("Spotify search timed out.")
            raise MusicError("Spotify search timed out.") from exc
        except SpotifyException as exc:
            logger.exception("Spotify search error.")
            raise MusicError(f"Spotify API error: {exc.msg}") from exc

        if not tracks:
            raise MusicError(f"No Spotify tracks matched **{query}**.")
        return tracks

    @staticmethod
    def _spotify_item_to_track(
        item: dict[str, Any],
        requester: discord.abc.User,
        cover_url: str | None = None,
    ) -> Track:
        title = item.get("name") or "Unknown Track"
        artists = ", ".join(
            a.get("name", "") for a in (item.get("artists") or []) if a.get("name")
        )
        duration_ms = item.get("duration_ms") or 0
        images = (item.get("album") or {}).get("images") or []
        thumb = cover_url or (images[0].get("url") if images else None)
        query = f"{title} {artists}".strip()
        return Track(
            title=title,
            artist=artists or None,
            search_query=query,
            requester_id=requester.id,
            requester_name=requester.display_name,
            source="Spotify",
            duration=int(duration_ms // 1000) if duration_ms else None,
            thumbnail=thumb,
        )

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

        webpage_url = info.get("webpage_url") or (query_or_url if is_url else None)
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
                thumbnail=info.get("thumbnail"),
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
                footer="Dhwani • Music Player",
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
                    footer="Dhwani • Music Player",
                )
                return None
            return existing_vc

        perms = target_channel.permissions_for(guild.me)
        if not perms.connect or not perms.speak:
            await send_error(
                ctx,
                "Missing Voice Permissions",
                f"Dhwani needs **Connect** and **Speak** permissions in {target_channel.mention}.",
                footer="Dhwani • Music Player",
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
                footer="Dhwani • Music Player",
            )
            return None

    async def _play_next(self, guild_id: int) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            return

        if shutil.which("ffmpeg") is None:
            state = self._get_state(guild_id)
            channel = (
                guild.get_channel(state.text_channel_id)
                if state.text_channel_id
                else None
            )
            if isinstance(channel, discord.abc.Messageable):
                try:
                    await send_error(
                        channel,
                        "FFmpeg Not Installed",
                        "FFmpeg was not found on the host system, so audio cannot play.",
                        footer="Dhwani • Music Player",
                    )
                except discord.HTTPException:
                    pass
            return

        state = self._get_state(guild_id)
        async with state.lock:
            if state.stopping or vc.is_playing() or vc.is_paused():
                return

            while state.queue:
                next_track = state.queue.popleft()
                try:
                    stream_url, user_agent, resolved_track = await self._resolve_stream_url(
                        next_track
                    )
                except MusicError as exc:
                    logger.warning(
                        "Failed to resolve track '%s' in guild %s: %s",
                        next_track.title,
                        guild_id,
                        exc,
                    )
                    channel = (
                        guild.get_channel(state.text_channel_id)
                        if state.text_channel_id
                        else None
                    )
                    if isinstance(channel, discord.abc.Messageable):
                        try:
                            await send_error(
                                channel,
                                "Skipped Unplayable Track",
                                f"Could not play **{next_track.title}**: {exc}",
                                footer="Dhwani • Music Player",
                            )
                        except discord.HTTPException:
                            pass
                    continue

                before_opts = FFMPEG_BEFORE_OPTIONS
                if user_agent:
                    safe_ua = user_agent.replace('"', "")
                    before_opts = f'{before_opts} -user_agent "{safe_ua}"'

                try:
                    audio_source = discord.FFmpegPCMAudio(
                        stream_url,
                        before_options=before_opts,
                        options=FFMPEG_OPTIONS,
                        stderr=sys.stderr,
                    )
                except Exception as exc:
                    logger.exception("Dhwani FFmpeg initialization failed in guild %s.", guild_id)
                    channel = (
                        guild.get_channel(state.text_channel_id)
                        if state.text_channel_id
                        else None
                    )
                    if isinstance(channel, discord.abc.Messageable):
                        try:
                            await send_error(
                                channel,
                                "Audio Playback Error",
                                f"FFmpeg could not start playback: {exc}",
                                footer="Dhwani • Music Player",
                            )
                        except discord.HTTPException:
                            pass
                    state.current = None
                    await self._sync_presence(None)
                    await self._schedule_inactivity_disconnect(guild_id)
                    return

                self._cancel_inactivity_timer(state)
                state.current = resolved_track

                def _after_playback(error: Exception | None) -> None:
                    if error is not None:
                        logger.error(
                            "Dhwani voice playback error in guild %s: %r",
                            guild_id,
                            error,
                            exc_info=error if isinstance(error, BaseException) else False,
                        )
                        print(
                            f"[Dhwani Music] Playback error in guild {guild_id}: {error}",
                            file=sys.stderr,
                            flush=True,
                        )
                    fut = asyncio.run_coroutine_threadsafe(
                        self._on_track_finished(guild_id), self.bot.loop
                    )
                    fut.add_done_callback(self._log_future_exception)

                logger.info(
                    "Dhwani starting playback in guild %s: '%s' (source=%s)",
                    guild_id,
                    resolved_track.title,
                    resolved_track.source,
                )
                vc.play(audio_source, after=_after_playback)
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

    async def _on_track_finished(self, guild_id: int) -> None:
        state = self._get_state(guild_id)
        async with state.lock:
            if state.stopping:
                state.skipping = False
                return
            finished_track = state.current
            was_skipped = state.skipping
            state.skipping = False
            state.current = None

            if finished_track is not None:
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
            footer="Dhwani • Music Player",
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
                footer="Dhwani • Music Player",
            )
        else:
            vc = ctx.guild.voice_client
            if isinstance(vc, discord.VoiceClient) and vc.is_connected() and not vc.is_playing():
                await self._schedule_inactivity_disconnect(ctx.guild.id)
            await send_neutral(
                ctx,
                "24/7 Mode Disabled",
                f"5-minute inactivity auto-disconnect is back on for **{ctx.guild.name}**.",
                footer="Dhwani • Music Player",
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
                footer="Dhwani • Music Player",
            )
            return

        clean_query = query.strip()
        lower_query = clean_query.lower()

        try:
            spotify_match = SPOTIFY_URL_RE.search(clean_query)
            if spotify_match:
                kind = spotify_match.group(1) or spotify_match.group(3)
                item_id = spotify_match.group(2) or spotify_match.group(4)
                tracks = await self._resolve_spotify_tracks(
                    kind, item_id, ctx.author
                )
            elif lower_query.startswith("sp "):
                sp_query = clean_query[3:].strip()
                if not sp_query:
                    raise MusicError("Provide a song name after `sp `, e.g. `?play sp blinding lights`.")
                tracks = await self._search_spotify_track(sp_query, ctx.author)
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
                footer="Dhwani • Music Player",
            )
            return

        added = tracks[:remaining_slots]
        state.queue.extend(added)
        self._cancel_inactivity_timer(state)

        was_idle = not vc.is_playing() and not vc.is_paused() and state.current is None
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
            "Starting Playback" if was_idle else "Added to Queue",
            msg,
            footer=f"Dhwani • Requested by {ctx.author.display_name}",
        )

        if was_idle:
            await self._play_next(ctx.guild.id)

    @commands.hybrid_command(name="pause", description="Pause the current track.")
    @commands.guild_only()
    async def pause(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Pause voice playback."""
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if guild is None or not isinstance(vc, discord.VoiceClient) or not vc.is_playing():
            await send_error(
                ctx, "Not Playing", "Nothing is currently playing.", footer="Dhwani • Music Player"
            )
            return

        vc.pause()
        await self._schedule_inactivity_disconnect(guild.id)
        await self._sync_presence(None)
        await send_neutral(ctx, "Paused", "Paused playback.", footer="Dhwani • Music Player")

    @commands.hybrid_command(name="resume", description="Resume the paused track.")
    @commands.guild_only()
    async def resume(self, ctx: commands.Context[DhwaniBot]) -> None:
        """Resume paused voice playback."""
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if guild is None or not isinstance(vc, discord.VoiceClient) or not vc.is_paused():
            await send_error(
                ctx, "Not Paused", "Playback is not paused.", footer="Dhwani • Music Player"
            )
            return

        state = self._get_state(guild.id)
        self._cancel_inactivity_timer(state)
        vc.resume()
        await self._sync_presence(state.current)
        await send_success(ctx, "Resumed", "Resumed playback.", footer="Dhwani • Music Player")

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
                footer="Dhwani • Music Player",
            )
            return

        state = self._get_state(guild.id)
        skipped_title = state.current.title if state.current else "Current track"
        state.skipping = True
        vc.stop()
        await send_neutral(
            ctx, "Skipped", f"Skipped **{skipped_title}**.", footer="Dhwani • Music Player"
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
                footer="Dhwani • Music Player",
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
                footer="Dhwani • Music Player",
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
                    footer="Dhwani • Music Player",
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
            footer="Dhwani • Music Player",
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
                footer="Dhwani • Music Player",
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
            footer=f"Dhwani • {ctx.guild.name}",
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
                footer="Dhwani • Music Player",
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
            await vc.disconnect(force=False)
            state.stopping = False

        await self._sync_presence(None)
        await send_success(
            ctx,
            "Stopped",
            "Stopped playback, cleared the queue, and disconnected.",
            footer="Dhwani • Music Player",
        )


async def setup(bot: DhwaniBot) -> None:
    """Register the MusicCog with the bot."""
    await bot.add_cog(MusicCog(bot))

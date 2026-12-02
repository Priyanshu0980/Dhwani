"""Voice-channel music player cog supporting YouTube and Spotify."""

from __future__ import annotations

import asyncio
import logging
import os
import re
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

if TYPE_CHECKING:
    from main import ShaantiNivasBot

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

FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
    ),
    "options": "-vn",
}

YTDL_SEARCH_OPTS: dict[str, Any] = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "extract_flat": False,
}

YTDL_PLAYLIST_FLAT_OPTS: dict[str, Any] = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": "in_playlist",
    "skip_download": True,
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


def _format_duration(seconds: int | None) -> str:
    if seconds is None or seconds <= 0:
        return "Live / Unknown"
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _music_embed(
    title: str,
    description: str,
    color: discord.Color,
    footer: str = "Dhwani • Music Player",
) -> discord.Embed:
    embed = discord.Embed(title=title, description=description, color=color)
    embed.set_footer(text=footer)
    return embed


def _build_now_playing_embed(track: Track) -> discord.Embed:
    embed = discord.Embed(
        title="Now Playing",
        description=(
            f"[{track.title}]({track.webpage_url})"
            if track.webpage_url
            else f"**{track.title}**"
        ),
        color=discord.Color.blurple(),
    )
    if track.artist:
        embed.add_field(name="Artist", value=track.artist, inline=True)
    embed.add_field(
        name="Duration", value=_format_duration(track.duration), inline=True
    )
    source_label = (
        "Spotify (via YouTube)" if track.source == "Spotify" else "YouTube"
    )
    embed.add_field(name="Source", value=source_label, inline=True)
    embed.set_footer(text=f"Dhwani • Requested by {track.requester_name}")
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    return embed


class MusicCog(commands.Cog, name="Music"):
    """Voice-channel music player with YouTube streaming and Spotify metadata lookup."""

    def __init__(self, bot: ShaantiNivasBot) -> None:
        self.bot = bot
        self.states: dict[int, GuildMusicState] = {}
        self._spotify_client: spotipy.Spotify | None = None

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

    def _schedule_inactivity_disconnect(self, guild_id: int) -> None:
        state = self._get_state(guild_id)
        self._cancel_inactivity_timer(state)
        timeout = INACTIVITY_TIMEOUT_SECONDS

        async def _disconnect_after_idle() -> None:
            try:
                await asyncio.sleep(timeout)
            except asyncio.CancelledError:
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
                        await channel.send(
                            embed=_music_embed(
                                "Disconnected",
                                f"Dhwani left the voice channel after {timeout // 60} minutes of inactivity.",
                                discord.Color.light_grey(),
                            )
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
            raise MusicError("YouTube lookup timed out. Please try again.") from exc
        except yt_dlp.utils.DownloadError as exc:
            raise MusicError(f"Could not extract audio from YouTube: {exc}") from exc

    async def _resolve_stream_url(self, track: Track) -> tuple[str, Track]:
        """Resolve a fresh direct audio stream URL right before FFmpeg starts."""
        target = track.webpage_url or f"ytsearch1:{track.search_query}"
        info = await self._extract_yt_info(target, flat_playlist=False)
        if "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise MusicError(f"No YouTube match found for **{track.title}**.")
            info = entries[0]

        stream_url = info.get("url")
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
        return stream_url, resolved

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
            raise MusicError("Spotify API request timed out.") from exc
        except SpotifyException as exc:
            raise MusicError(f"Spotify API error: {exc.msg}") from exc

        if not tracks:
            raise MusicError("No playable tracks were found in that Spotify link.")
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
        self, interaction: discord.Interaction
    ) -> discord.VoiceClient | None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "This command can only be used inside a server.", ephemeral=True
            )
            return None

        voice_state = interaction.user.voice
        if voice_state is None or voice_state.channel is None:
            await interaction.followup.send(
                "Join a voice channel first before playing music.", ephemeral=True
            )
            return None

        target_channel = voice_state.channel
        existing_vc = guild.voice_client

        if isinstance(existing_vc, discord.VoiceClient) and existing_vc.is_connected():
            if existing_vc.channel != target_channel:
                await interaction.followup.send(
                    f"I am already connected to {existing_vc.channel.mention}. Join me there or run `/stop` first.",
                    ephemeral=True,
                )
                return None
            return existing_vc

        perms = target_channel.permissions_for(guild.me)
        if not perms.connect or not perms.speak:
            await interaction.followup.send(
                f"I need **Connect** and **Speak** permissions in {target_channel.mention}.",
                ephemeral=True,
            )
            return None

        try:
            return await target_channel.connect(self_deaf=True)
        except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError) as exc:
            await interaction.followup.send(
                f"Failed to connect to {target_channel.mention}: {exc}",
                ephemeral=True,
            )
            return None

    async def _play_next(self, guild_id: int) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
            return

        state = self._get_state(guild_id)
        async with state.lock:
            if state.stopping or vc.is_playing() or vc.is_paused():
                return

            while state.queue:
                next_track = state.queue.popleft()
                try:
                    stream_url, resolved_track = await self._resolve_stream_url(
                        next_track
                    )
                except MusicError as exc:
                    logger.warning(
                        "Failed to resolve track '%s' in guild %s: %s",
                        next_track.title,
                        guild_id,
                        exc,
                    )
                    await self._send_to_text_channel(
                        guild,
                        state,
                        _music_embed(
                            "Skipped Unplayable Track",
                            f"Could not play **{next_track.title}**: {exc}",
                            discord.Color.orange(),
                        ),
                    )
                    continue

                try:
                    audio_source = discord.FFmpegPCMAudio(stream_url, **FFMPEG_OPTIONS)
                except discord.ClientException as exc:
                    logger.exception("Dhwani FFmpeg initialization failed")
                    await self._send_to_text_channel(
                        guild,
                        state,
                        _music_embed(
                            "Audio Playback Error",
                            f"FFmpeg could not start playback: {exc}",
                            discord.Color.red(),
                        ),
                    )
                    state.current = None
                    await self._sync_presence(None)
                    self._schedule_inactivity_disconnect(guild_id)
                    return

                self._cancel_inactivity_timer(state)
                state.current = resolved_track

                def _after_playback(error: Exception | None) -> None:
                    if error:
                        logger.error(
                            "Dhwani playback error in guild %s: %s", guild_id, error
                        )
                    fut = asyncio.run_coroutine_threadsafe(
                        self._on_track_finished(guild_id), self.bot.loop
                    )
                    fut.add_done_callback(self._log_future_exception)

                vc.play(audio_source, after=_after_playback)
                await self._sync_presence(resolved_track)
                await self._send_to_text_channel(
                    guild, state, _build_now_playing_embed(resolved_track)
                )
                return

            state.current = None
            await self._sync_presence(None)
            self._schedule_inactivity_disconnect(guild_id)

    async def _on_track_finished(self, guild_id: int) -> None:
        state = self._get_state(guild_id)
        if state.stopping:
            return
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

        if member.id == self.bot.user.id and before.channel and after.channel is None:  # type: ignore[union-attr]
            self._cancel_inactivity_timer(state)
            state.queue.clear()
            state.current = None
            await self._sync_presence(None)
            return

        vc = guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel:
            humans = [m for m in vc.channel.members if not m.bot]
            if not humans:
                self._schedule_inactivity_disconnect(guild.id)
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

    @app_commands.command(
        name="play",
        description="Play a YouTube search/URL or a Spotify track/album/playlist.",
    )
    @app_commands.guild_only()
    @app_commands.describe(query="YouTube URL, search query, or Spotify URL.")
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        """Queue and play audio from YouTube or Spotify."""
        await interaction.response.defer()
        vc = await self._ensure_voice(interaction)
        if vc is None or interaction.guild is None:
            return

        state = self._get_state(interaction.guild.id)
        if interaction.channel_id:
            state.text_channel_id = interaction.channel_id

        max_queue = MAX_QUEUE_SIZE
        remaining_slots = max_queue - len(state.queue)
        if remaining_slots <= 0:
            await interaction.followup.send(
                f"The queue is full (max {max_queue} tracks).", ephemeral=True
            )
            return

        try:
            spotify_match = SPOTIFY_URL_RE.search(query.strip())
            if spotify_match:
                kind = spotify_match.group(1) or spotify_match.group(3)
                item_id = spotify_match.group(2) or spotify_match.group(4)
                tracks = await self._resolve_spotify_tracks(
                    kind, item_id, interaction.user
                )
            else:
                tracks = await self._resolve_youtube_tracks(
                    query.strip(), interaction.user
                )
        except MusicError as exc:
            await interaction.followup.send(
                embed=_music_embed(
                    "Could Not Load Track",
                    str(exc),
                    discord.Color.red(),
                )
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

        await interaction.followup.send(
            embed=_music_embed(
                "Added to Queue" if not was_idle else "Starting Playback",
                msg,
                discord.Color.green(),
                footer=f"Dhwani • Requested by {interaction.user.display_name}",
            )
        )

        if was_idle:
            await self._play_next(interaction.guild.id)

    @app_commands.command(name="pause", description="Pause the current track.")
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction) -> None:
        """Pause voice playback."""
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if not isinstance(vc, discord.VoiceClient) or not vc.is_playing():
            await interaction.response.send_message(
                "Nothing is currently playing.", ephemeral=True
            )
            return

        vc.pause()
        self._schedule_inactivity_disconnect(guild.id)  # type: ignore[union-attr]
        await self._sync_presence(None)
        await interaction.response.send_message("Paused playback.")

    @app_commands.command(name="resume", description="Resume the paused track.")
    @app_commands.guild_only()
    async def resume(self, interaction: discord.Interaction) -> None:
        """Resume paused voice playback."""
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if not isinstance(vc, discord.VoiceClient) or not vc.is_paused():
            await interaction.response.send_message(
                "Playback is not paused.", ephemeral=True
            )
            return

        state = self._get_state(guild.id)  # type: ignore[union-attr]
        self._cancel_inactivity_timer(state)
        vc.resume()
        await self._sync_presence(state.current)
        await interaction.response.send_message("Resumed playback.")

    @app_commands.command(name="skip", description="Skip the current track.")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        """Skip the currently playing track."""
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if not isinstance(vc, discord.VoiceClient) or (
            not vc.is_playing() and not vc.is_paused()
        ):
            await interaction.response.send_message(
                "Nothing is currently playing to skip.", ephemeral=True
            )
            return

        state = self._get_state(guild.id)  # type: ignore[union-attr]
        skipped_title = state.current.title if state.current else "Current track"
        vc.stop()
        await interaction.response.send_message(f"Skipped **{skipped_title}**.")

    @app_commands.command(name="queue", description="Show the current music queue.")
    @app_commands.guild_only()
    async def queue_cmd(self, interaction: discord.Interaction) -> None:
        """Display the active track and upcoming queue."""
        if interaction.guild is None:
            return
        state = self._get_state(interaction.guild.id)

        if state.current is None and not state.queue:
            await interaction.response.send_message(
                "The queue is currently empty.", ephemeral=True
            )
            return

        embed = discord.Embed(
            title=f"{interaction.guild.name} Music Queue",
            color=discord.Color.blurple(),
        )
        if state.current:
            embed.add_field(
                name="Now Playing",
                value=f"**{state.current.title}** (`{_format_duration(state.current.duration)}`)",
                inline=False,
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
            embed.add_field(
                name=f"Up Next ({len(state.queue)})",
                value="\n".join(preview_lines),
                inline=False,
            )
        else:
            embed.add_field(name="Up Next", value="No tracks queued.", inline=False)

        embed.set_footer(text=f"Dhwani • {interaction.guild.name}")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(
        name="stop", description="Stop playback, clear the queue, and disconnect."
    )
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        """Stop playback, clear queue, and leave voice channel."""
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if guild is None or not isinstance(vc, discord.VoiceClient):
            await interaction.response.send_message(
                "Dhwani is not connected to a voice channel.", ephemeral=True
            )
            return

        state = self._get_state(guild.id)
        async with state.lock:
            state.stopping = True
            self._cancel_inactivity_timer(state)
            state.queue.clear()
            state.current = None
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect(force=False)
            state.stopping = False

        await self._sync_presence(None)
        await interaction.response.send_message(
            "Stopped playback, cleared the queue, and disconnected."
        )


async def setup(bot: ShaantiNivasBot) -> None:
    """Register the MusicCog with the bot."""
    await bot.add_cog(MusicCog(bot))

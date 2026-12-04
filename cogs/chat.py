"""Conversational LLM chatbot cog with selective replies, rich context cache, and SQLite user memory."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.embeds import send_error, send_neutral, send_success
from utils.llm import (
    ChatMessage,
    LLMClient,
    LLMConfigError,
    LLMError,
    LLMTimeoutError,
    create_llm_client_from_env,
)
from utils.permissions import is_bot_admin, is_server_admin_or_owner

if TYPE_CHECKING:
    from main import DhwaniBot

logger = logging.getLogger("dhwani.chat")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PERSONA_FALLBACK = (
    "you're dhwani, a 21-year-old girl hanging out on discord. "
    "keep replies casual, natural, and 1-2 short sentences max."
)
REACTION_EMOJIS: tuple[str, ...] = ("😂", "🔥", "✨", "👀", "💀", "🙌", "❤️")

PROACTIVE_QUIET_SECONDS = 2 * 3600  # 2 hours quiet before proactive ping
BOT_AFK_QUIET_SECONDS = 3 * 3600    # 3 hours quiet before simulated AFK break
PROACTIVE_COOLDOWN_SECONDS = 4 * 3600  # 4-hour cooldown per guild
SELECTIVE_CHIME_COOLDOWN_SECONDS = 30.0

DHWANI_NAME_RE = re.compile(r"\bdhwani\b", re.IGNORECASE)
QUESTION_STARTERS = (
    "what",
    "why",
    "how",
    "who",
    "when",
    "where",
    "anyone",
    "does",
    "is",
    "are",
    "can",
    "should",
    "would",
    "kya",
    "kaise",
    "koi",
    "kaun",
    "kab",
)


@dataclass(slots=True)
class CachedMessage:
    """In-memory context entry capturing non-bot and bot messages in a channel."""

    role: Literal["user", "assistant"]
    author_id: int
    author_name: str
    formatted_content: str
    timestamp: float
    reply_target_id: int | None = None


def _positive_env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _split_for_discord(text: str, limit: int = 1950) -> list[str]:
    """Split a long reply into Discord-safe chunks without breaking words."""
    clean = text.strip()
    if len(clean) <= limit:
        return [clean]

    chunks: list[str] = []
    while len(clean) > limit:
        split_at = clean.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = clean.rfind(" ", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(clean[:split_at].rstrip())
        clean = clean[split_at:].lstrip()
    if clean:
        chunks.append(clean)
    return chunks


class ChatCog(commands.Cog, name="Chat"):
    """Dhwani's selective, context-aware AI chatbot with per-user SQLite memories."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        self._llm: LLMClient | None = None
        self._llm_init_error: str | None = None
        try:
            self._llm = create_llm_client_from_env()
            logger.info(
                "Dhwani AI chat initialized with provider '%s' (model '%s').",
                self._llm.provider_name,
                self._llm.model_name,
            )
        except LLMConfigError as exc:
            self._llm_init_error = str(exc)
            logger.warning("Dhwani AI chat disabled until configured: %s", exc)

        self._tenor_api_key = os.getenv("TENOR_API_KEY", "").strip()
        self._persona_path = self._resolve_persona_path()
        self._persona_cache: tuple[float, str] | None = None
        self._load_persona()

        self._memory_limit = max(15, min(25, _positive_env_int("AI_MEMORY_LIMIT", 18)))
        self._max_response_tokens = _positive_env_int("AI_MAX_TOKENS", 250)
        self._memories: dict[tuple[int, int], deque[CachedMessage]] = defaultdict(
            lambda: deque(maxlen=self._memory_limit)
        )
        self._channel_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(
            asyncio.Lock
        )
        self._last_channel_activity: dict[tuple[int, int], float] = {}
        self._last_unprompted_reply: dict[tuple[int, int], float] = {}
        self._bot_is_afk: bool = False
        self._bg_tasks: set[asyncio.Task[None]] = set()

    async def cog_load(self) -> None:
        now = time.time()
        for guild_id, channel_id in await self.bot.db.get_all_chat_channels():
            self._last_channel_activity.setdefault((guild_id, channel_id), now)
        if not self.proactive_and_afk_loop.is_running():
            self.proactive_and_afk_loop.start()

    async def cog_unload(self) -> None:
        if self.proactive_and_afk_loop.is_running():
            self.proactive_and_afk_loop.cancel()
        for task in list(self._bg_tasks):
            task.cancel()

    @staticmethod
    def _resolve_persona_path() -> Path:
        raw_path = os.getenv("PERSONA_PATH", "").strip() or "persona.txt"
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = PROJECT_ROOT / candidate
        return candidate.resolve()

    def _load_persona(self) -> str:
        """Load Dhwani's persona prompt from persona.txt, reloading if modified."""
        try:
            stat = self._persona_path.stat()
        except FileNotFoundError:
            logger.warning(
                "Dhwani persona file not found at %s; using fallback prompt.",
                self._persona_path,
            )
            return DEFAULT_PERSONA_FALLBACK

        if self._persona_cache and self._persona_cache[0] == stat.st_mtime:
            return self._persona_cache[1]

        try:
            text = self._persona_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning(
                "Dhwani could not read persona file %s: %s",
                self._persona_path,
                exc,
            )
            return self._persona_cache[1] if self._persona_cache else DEFAULT_PERSONA_FALLBACK

        if not text:
            logger.warning(
                "Persona file %s is empty; using fallback prompt.", self._persona_path
            )
            return DEFAULT_PERSONA_FALLBACK

        self._persona_cache = (stat.st_mtime, text)
        logger.info("Dhwani loaded persona prompt from %s.", self._persona_path)
        return text

    async def _is_command_message(self, message: discord.Message) -> bool:
        """Avoid triggering AI chat on valid prefix commands or ?<bind_name> toggles."""
        ctx = await self.bot.get_context(message)
        if ctx.valid:
            return True
        if message.guild is None:
            return False
        prefixes = await self.bot.db.get_prefixes(message.guild.id)
        matched = next((p for p in prefixes if message.content.startswith(p)), None)
        if matched is None:
            return False
        remainder = message.content[len(matched) :].strip()
        if not remainder:
            return False
        alias = remainder.split()[0].lower()
        return (await self.bot.db.bind_name_owner(message.guild.id, alias)) is not None

    async def _resolve_reply_context(
        self, message: discord.Message
    ) -> tuple[bool, int | None, str | None]:
        """Return (is_reply_to_bot, replied_author_id, replied_author_name)."""
        ref = message.reference
        if not ref or not ref.message_id:
            return False, None, None

        replied_msg: discord.Message | None = None
        if isinstance(ref.resolved, discord.Message):
            replied_msg = ref.resolved
        else:
            try:
                replied_msg = await message.channel.fetch_message(ref.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return False, None, None

        author = replied_msg.author
        is_bot = self.bot.user is not None and author.id == self.bot.user.id
        display = (
            author.display_name
            if isinstance(author, discord.Member)
            else author.name
        )
        return is_bot, author.id, display

    def _clean_user_content(self, message: discord.Message) -> str:
        content = message.content
        if self.bot.user is not None:
            content = re.sub(rf"<@!?{self.bot.user.id}>", "", content).strip()
        if not content and message.attachments:
            names = ", ".join(a.filename for a in message.attachments[:3])
            content = f"[Shared attachment(s): {names}]"
        return content or "Hey!"

    def _should_selectively_chime_in(
        self,
        memory_key: tuple[int, int],
        cleaned_text: str,
        reply_target_id: int | None,
    ) -> bool:
        """Gate unprompted replies in activated channels so Dhwani doesn't spam."""
        now = time.time()
        last_chime = self._last_unprompted_reply.get(memory_key, 0.0)
        if now - last_chime < SELECTIVE_CHIME_COOLDOWN_SECONDS:
            return False

        # Never reply to single-word filler, pure emoji, or bare links.
        words = re.findall(r"[A-Za-z0-9']+", cleaned_text)
        if len(words) < 2 and "?" not in cleaned_text:
            return False
        if cleaned_text.startswith(("http://", "https://")) and len(words) <= 3:
            return False

        # Avoid interrupting a rapid 2-person back-and-forth unless Dhwani was addressed.
        if reply_target_id is not None and (
            self.bot.user is None or reply_target_id != self.bot.user.id
        ):
            return False

        history = self._memories.get(memory_key)
        if history and len(history) >= 3:
            recent = list(history)[-3:]
            recent_authors = {
                item.author_id for item in recent if item.role == "user"
            }
            if (
                len(recent_authors) == 2
                and all(item.role == "user" for item in recent)
                and (now - recent[0].timestamp) <= 45.0
            ):
                return False

        lower = cleaned_text.lower()
        is_question = "?" in cleaned_text or any(
            lower.startswith(f"{q} ") for q in QUESTION_STARTERS
        )
        if is_question:
            return random.random() < 0.55

        if len(words) >= 4:
            return random.random() < 0.22

        return False

    @staticmethod
    def _build_active_users_block(
        history: deque[CachedMessage], current_author: discord.abc.User
    ) -> list[tuple[int, str]]:
        """Return unique (user_id, display_name) pairs for active participants."""
        seen: dict[int, str] = {}
        for entry in history:
            if entry.role == "user" and entry.author_id not in seen:
                seen[entry.author_id] = entry.author_name
        curr_name = (
            current_author.display_name
            if isinstance(current_author, discord.Member)
            else current_author.name
        )
        seen[current_author.id] = curr_name
        return list(seen.items())[-10:]

    async def _build_system_prompt(
        self,
        message: discord.Message,
        history: deque[CachedMessage],
    ) -> str:
        guild = message.guild
        server_name = guild.name if guild else "this Discord server"
        channel_name = getattr(message.channel, "name", "chat")

        if isinstance(message.author, discord.Member):
            display_name = message.author.display_name
            role_names = [
                r.name
                for r in reversed(message.author.roles)
                if not r.is_default()
            ]
            roles_text = ", ".join(role_names[:6]) if role_names else "Member"
        else:
            display_name = message.author.display_name
            roles_text = "Member"

        participants = self._build_active_users_block(history, message.author)
        active_users_str = ", ".join(
            f"{name}={uid}" for uid, name in participants
        )

        memory_lines: list[str] = []
        if guild is not None:
            # Inject up to 8 saved facts for the current speaker + recent active participants.
            target_uids = [message.author.id] + [
                uid for uid, _ in participants if uid != message.author.id
            ][:2]
            name_map = dict(participants)
            for uid in target_uids:
                facts = await self.bot.db.get_user_facts(guild.id, uid)
                if facts:
                    uname = name_map.get(uid, str(uid))
                    memory_lines.append(f"  - {uname} (<@{uid}>): " + "; ".join(facts[:8]))

        memory_block = (
            "\n- Remembered user facts:\n" + "\n".join(memory_lines)
            if memory_lines
            else ""
        )

        persona = self._load_persona()
        return (
            f"{persona}\n\n"
            "Live Discord context:\n"
            f'- Current Discord server: "{server_name}"\n'
            f"- Current channel: #{channel_name}\n"
            f"- Current speaker: {display_name} (<@{message.author.id}>, roles: {roles_text})\n"
            f"- [Active Users in Chat: {active_users_str}]"
            f"{memory_block}\n"
            "- History messages show `[Author: Name | ID: 123]: text` for context only—NEVER echo that bracketed prefix in your reply.\n"
            "- Never invent private channels, hidden info, or permissions you cannot see."
        )

    async def _extract_and_save_fact(
        self,
        guild_id: int,
        user_id: int,
        speaker_name: str,
        user_text: str,
        existing_facts: list[str],
    ) -> None:
        """Background task to extract a concise personal fact without blocking replies."""
        if self._llm is None or len(user_text.strip()) < 8:
            return

        existing_summary = "; ".join(existing_facts) if existing_facts else "None"
        extraction_system = (
            "You extract short, durable personal facts about a Discord user from a single chat message "
            "(such as their name/nickname, favorite artist/music, games they play, hobbies, or running jokes). "
            "If the message reveals a clear, new, lasting fact not already in existing facts, reply with ONLY "
            "one concise phrase under 12 words (no quotes, no prefix). Otherwise reply with exactly: NONE"
        )
        prompt_msg = ChatMessage(
            role="user",
            content=(
                f"Existing facts for {speaker_name}: {existing_summary}\n"
                f"Message: {user_text}"
            ),
        )
        try:
            result = await self._llm.generate(
                system_prompt=extraction_system,
                messages=[prompt_msg],
                max_tokens=40,
            )
        except Exception:
            logger.debug("Background fact extraction skipped due to LLM error.", exc_info=True)
            return

        clean = result.strip().strip('"').strip("'")
        if not clean or clean.upper().startswith("NONE") or len(clean) > 100:
            return
        await self.bot.db.add_user_fact(guild_id, user_id, clean)

    @staticmethod
    def _pick_matching_sticker(
        guild: discord.Guild, user_text: str, reply_text: str
    ) -> discord.GuildSticker | None:
        available = [s for s in guild.stickers if s.available]
        if not available:
            return None

        combined_words = set(
            re.findall(r"[a-z0-9]+", f"{user_text} {reply_text}".lower())
        )
        for sticker in available:
            sticker_words = set(re.findall(r"[a-z0-9]+", sticker.name.lower()))
            if sticker_words & combined_words:
                return sticker

        if random.random() < 0.08:
            return random.choice(available)
        return None

    async def _fetch_rare_tenor_gif(self, query: str) -> str | None:
        """Fetch a valid GIF URL from Tenor only when TENOR_API_KEY is configured."""
        if not self._tenor_api_key:
            return None

        clean_query = " ".join(re.findall(r"[A-Za-z0-9]+", query)[:4]) or "vibe"
        params = {
            "q": clean_query,
            "key": self._tenor_api_key,
            "limit": "5",
            "media_filter": "gif",
            "contentfilter": "medium",
        }
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    "https://tenor.googleapis.com/v2/search", params=params
                ) as resp:
                    if resp.status != 200:
                        logger.warning("Tenor API returned status %s.", resp.status)
                        return None
                    data = await resp.json()
        except Exception:
            logger.exception("Failed to fetch GIF from Tenor API.")
            return None

        results = data.get("results") or []
        if not results:
            return None
        chosen = random.choice(results)
        gif_url = (
            (chosen.get("media_formats") or {}).get("gif") or {}
        ).get("url")
        return str(gif_url) if gif_url else None

    async def _maybe_add_reaction(
        self, message: discord.Message, user_text: str
    ) -> None:
        lower = user_text.lower()
        emoji: str | None = None
        if any(w in lower for w in ("lol", "lmao", "haha", "ded", "dead")):
            emoji = random.choice(("😂", "💀"))
        elif any(w in lower for w in ("fire", "lit", "w ", "goat", "nice")):
            emoji = "🔥"
        elif any(w in lower for w in ("love", "heart", "sweet", "thanks", "ty")):
            emoji = "❤️"
        elif random.random() < 0.12:
            emoji = random.choice(REACTION_EMOJIS)

        if emoji:
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException:
                pass

    def _is_any_guild_playing_music(self) -> bool:
        return any(
            isinstance(g.voice_client, discord.VoiceClient)
            and g.voice_client.is_playing()
            for g in self.bot.guilds
        )

    async def _exit_bot_afk_if_needed(self) -> None:
        if not self._bot_is_afk:
            return
        self._bot_is_afk = False
        if not self._is_any_guild_playing_music():
            try:
                await self.bot.set_default_presence()
            except discord.HTTPException:
                pass

    # ------------------------------------------------------------------
    # Background AFK & Proactive Online Pings
    # ------------------------------------------------------------------

    @tasks.loop(minutes=5)
    async def proactive_and_afk_loop(self) -> None:
        now = time.time()
        all_channels = await self.bot.db.get_all_chat_channels()
        if not all_channels:
            return

        if self._last_channel_activity:
            most_recent = max(self._last_channel_activity.values())
            if now - most_recent >= BOT_AFK_QUIET_SECONDS and not self._bot_is_afk:
                self._bot_is_afk = True
                if not self._is_any_guild_playing_music():
                    try:
                        await self.bot.change_presence(
                            status=discord.Status.idle,
                            activity=discord.Activity(
                                type=discord.ActivityType.watching,
                                name="Taking a break | AFK",
                            ),
                        )
                    except discord.HTTPException:
                        pass

        by_guild: dict[int, list[int]] = defaultdict(list)
        for gid, cid in all_channels:
            by_guild[gid].append(cid)

        for guild_id, channel_ids in by_guild.items():
            if not await self.bot.db.is_proactive_enabled(guild_id):
                continue
            last_proactive = await self.bot.db.get_last_proactive_at(guild_id)
            if now - last_proactive < PROACTIVE_COOLDOWN_SECONDS:
                continue

            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue

            quiet_channels: list[discord.TextChannel] = []
            for cid in channel_ids:
                last_msg_ts = self._last_channel_activity.get((guild_id, cid), now)
                if now - last_msg_ts >= PROACTIVE_QUIET_SECONDS:
                    ch = guild.get_channel(cid)
                    if isinstance(ch, discord.TextChannel):
                        perms = ch.permissions_for(guild.me)
                        if perms.view_channel and perms.send_messages:
                            quiet_channels.append(ch)

            if not quiet_channels:
                continue

            target_channel = random.choice(quiet_channels)
            afk_ids = await self.bot.db.get_afk_user_ids(guild_id)
            eligible = [
                m
                for m in guild.members
                if not m.bot
                and m.status == discord.Status.online
                and m.id not in afk_ids
                and target_channel.permissions_for(m).view_channel
                and target_channel.permissions_for(m).send_messages
            ]
            if not eligible:
                continue

            chosen_member = random.choice(eligible)
            facts = await self.bot.db.get_user_facts(guild_id, chosen_member.id)
            starter = await self._generate_proactive_message(
                guild.name, chosen_member, facts
            )
            if not starter:
                continue

            try:
                await target_channel.send(f"{chosen_member.mention} {starter}")
                ts_int = int(now)
                await self.bot.db.set_last_proactive_at(guild_id, ts_int)
                self._last_channel_activity[(guild_id, target_channel.id)] = now
                await self._exit_bot_afk_if_needed()
            except discord.HTTPException:
                pass

    @proactive_and_afk_loop.before_loop
    async def _before_proactive_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _generate_proactive_message(
        self, server_name: str, member: discord.Member, facts: list[str]
    ) -> str | None:
        if self._llm is None:
            return random.choice(
                (
                    "dead chat fr, what are u up to rn?",
                    "lowkey bored, save me from this silence 😭",
                    "yo what's the scene today?",
                )
            )
        persona = self._load_persona()
        fact_hint = f" Known facts about them: {'; '.join(facts)}." if facts else ""
        sys_prompt = (
            f"{persona}\n\n"
            f'You are in the "{server_name}" Discord server and the chat has been quiet for a couple hours. '
            f"Write ONE super short, casual conversation starter (under 15 words) addressed to {member.display_name}.{fact_hint} "
            "Do NOT include their @mention yourself (it will be prepended)."
        )
        try:
            text = await self._llm.generate(
                system_prompt=sys_prompt,
                messages=[ChatMessage(role="user", content="Say hi to wake up the chat.")],
                max_tokens=60,
            )
            return text.strip()
        except Exception:
            logger.debug("Proactive starter LLM generation failed.", exc_info=True)
            return "dead chat fr, what are u up to rn?"

    # ------------------------------------------------------------------
    # Channel Activation & Proactive Toggle Slash-Only Commands
    # ------------------------------------------------------------------

    async def _require_chat_config_admin(
        self, interaction: discord.Interaction
    ) -> bool:
        if interaction.guild is None:
            await send_error(
                interaction,
                "Server Only",
                "This command can only be used inside a server.",
            )
            return False
        if not (
            is_server_admin_or_owner(interaction.guild, interaction.user)
            or await is_bot_admin(self.bot, interaction.guild, interaction.user)
        ):
            await send_error(
                interaction,
                "Permission Denied",
                "Only **Server Admins**, **Bot Admins**, or the **Server Owner** can configure AI chat.",
            )
            return False
        return True

    @app_commands.command(
        name="activate",
        description="Activate Dhwani to chime in selectively in a channel without @mentions.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        channel="Channel to activate (defaults to the current channel)."
    )
    async def activate_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not await self._require_chat_config_admin(interaction) or interaction.guild is None:
            return

        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await send_error(
                interaction,
                "Invalid Channel",
                "Please specify a standard server text channel.",
            )
            return

        added = await self.bot.db.add_chat_channel(interaction.guild.id, target.id)
        self._last_channel_activity[(interaction.guild.id, target.id)] = time.time()
        if added:
            await send_success(
                interaction,
                "Chat Channel Activated",
                f"Dhwani will now follow conversation in {target.mention} and chime in naturally.",
            )
        else:
            await send_neutral(
                interaction,
                "Already Activated",
                f"Dhwani is already active in {target.mention}.",
            )

    @app_commands.command(
        name="disable",
        description="Disable Dhwani's auto-chat in a channel (mentions/replies still work).",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        channel="Channel to disable (defaults to the current channel)."
    )
    async def disable_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not await self._require_chat_config_admin(interaction) or interaction.guild is None:
            return

        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await send_error(
                interaction,
                "Invalid Channel",
                "Please specify a standard server text channel.",
            )
            return

        removed = await self.bot.db.remove_chat_channel(interaction.guild.id, target.id)
        self._last_channel_activity.pop((interaction.guild.id, target.id), None)
        if removed:
            await send_neutral(
                interaction,
                "Chat Channel Disabled",
                f"Dhwani will stop auto-chiming in {target.mention}. Tagging or replying to her still works!",
            )
        else:
            await send_error(
                interaction,
                "Not Activated",
                f"{target.mention} was not an activated chat channel.",
            )

    @app_commands.command(
        name="proactive",
        description="Toggle Dhwani's proactive online pings in quiet activated channels (on/off).",
    )
    @app_commands.guild_only()
    @app_commands.describe(mode="Turn proactive pings 'on' or 'off'.")
    async def proactive_cmd(
        self,
        interaction: discord.Interaction,
        mode: Literal["on", "off"],
    ) -> None:
        if not await self._require_chat_config_admin(interaction) or interaction.guild is None:
            return

        enabled = mode.lower() == "on"
        await self.bot.db.set_proactive_enabled(interaction.guild.id, enabled)
        if enabled:
            await send_success(
                interaction,
                "Proactive Mode Enabled",
                "If an activated chat channel is quiet for 2+ hours, Dhwani may occasionally ping a random online member (4-hour cooldown).",
            )
        else:
            await send_neutral(
                interaction,
                "Proactive Mode Disabled",
                "Dhwani will no longer proactively ping members when chat goes quiet.",
            )

    # ------------------------------------------------------------------
    # Conversational Listener (Context Caching + Selective Triggering)
    # ------------------------------------------------------------------

    @commands.Cog.listener("on_message")
    async def handle_ai_chat(self, message: discord.Message) -> None:
        """Cache channel context and reply when addressed or selectively in activated channels."""
        if message.author.bot or message.guild is None or self.bot.user is None:
            return
        if message.type not in (
            discord.MessageType.default,
            discord.MessageType.reply,
        ):
            return
        if await self._is_command_message(message):
            return

        guild_id = message.guild.id
        channel_id = message.channel.id
        memory_key = (guild_id, channel_id)
        is_activated = await self.bot.db.is_chat_channel(guild_id, channel_id)

        if is_activated:
            self._last_channel_activity[memory_key] = time.time()
            await self._exit_bot_afk_if_needed()

        is_mentioned = self.bot.user in message.mentions
        is_reply_to_bot, reply_target_id, reply_target_name = (
            await self._resolve_reply_context(message)
        )
        cleaned = self._clean_user_content(message)
        mentions_name = bool(DHWANI_NAME_RE.search(cleaned))
        directly_addressed = is_mentioned or is_reply_to_bot or mentions_name

        # Always cache messages in activated channels OR directly addressed messages.
        if not is_activated and not directly_addressed:
            return

        speaker_name = (
            message.author.display_name
            if isinstance(message.author, discord.Member)
            else message.author.name
        )
        reply_tag = f" (replying to {reply_target_name})" if reply_target_name else ""
        formatted_entry = (
            f"[Author: {speaker_name} | ID: {message.author.id}]{reply_tag}: {cleaned}"
        )

        lock = self._channel_locks[memory_key]
        should_reply = False

        async with lock:
            history = self._memories[memory_key]
            if directly_addressed:
                should_reply = True
            elif is_activated:
                should_reply = self._should_selectively_chime_in(
                    memory_key, cleaned, reply_target_id
                )

            history.append(
                CachedMessage(
                    role="user",
                    author_id=message.author.id,
                    author_name=speaker_name,
                    formatted_content=formatted_entry,
                    timestamp=time.time(),
                    reply_target_id=reply_target_id,
                )
            )

            if not should_reply:
                return

            await self._exit_bot_afk_if_needed()

            if self._llm is None:
                await send_error(
                    message,
                    "AI Chat Not Configured",
                    f"Dhwani's AI provider isn't configured yet ({self._llm_init_error or 'missing API key'}).",
                    reply=True,
                )
                return

            llm_messages = [
                ChatMessage(role=entry.role, content=entry.formatted_content)
                for entry in history
            ]
            system_prompt = await self._build_system_prompt(message, history)

            try:
                async with message.channel.typing():
                    reply_text = await self._llm.generate(
                        system_prompt=system_prompt,
                        messages=llm_messages,
                        max_tokens=self._max_response_tokens,
                    )
            except LLMTimeoutError:
                logger.exception(
                    "Dhwani LLM request timed out in guild %s channel %s.",
                    guild_id,
                    channel_id,
                )
                await message.reply(
                    "wait my brain lagged for a sec—say that again?",
                    mention_author=False,
                )
                return
            except LLMError:
                logger.exception(
                    "Dhwani LLM generation failed in guild %s channel %s.",
                    guild_id,
                    channel_id,
                )
                await message.reply(
                    "oof something glitched on my end—check the logs or try again in a sec",
                    mention_author=False,
                )
                return
            except Exception:
                logger.exception(
                    "Unexpected error during Dhwani AI chat in guild %s channel %s.",
                    guild_id,
                    channel_id,
                )
                await message.reply(
                    "oof something glitched on my end—check the logs or try again in a sec",
                    mention_author=False,
                )
                return

            history.append(
                CachedMessage(
                    role="assistant",
                    author_id=self.bot.user.id,
                    author_name=self.bot.bot_name,
                    formatted_content=reply_text,
                    timestamp=time.time(),
                )
            )
            if not directly_addressed:
                self._last_unprompted_reply[memory_key] = time.time()

        existing_facts = await self.bot.db.get_user_facts(guild_id, message.author.id)
        fact_task = asyncio.create_task(
            self._extract_and_save_fact(
                guild_id,
                message.author.id,
                speaker_name,
                cleaned,
                existing_facts,
            )
        )
        self._bg_tasks.add(fact_task)
        fact_task.add_done_callback(self._bg_tasks.discard)

        chunks = _split_for_discord(reply_text)
        sticker = self._pick_matching_sticker(message.guild, cleaned, reply_text)

        try:
            reply_kwargs: dict[str, object] = {"mention_author": False}
            if sticker is not None:
                reply_kwargs["stickers"] = [sticker]
            await message.reply(chunks[0], **reply_kwargs)  # type: ignore[arg-type]
        except discord.HTTPException:
            try:
                await message.reply(chunks[0], mention_author=False)
            except discord.HTTPException:
                logger.exception(
                    "Dhwani failed to send AI reply in guild %s channel %s.",
                    guild_id,
                    channel_id,
                )
                return

        for extra in chunks[1:]:
            try:
                await message.channel.send(extra)
            except discord.HTTPException:
                break

        await self._maybe_add_reaction(message, cleaned)

        wants_gif = "gif" in cleaned.lower()
        if self._tenor_api_key and (wants_gif or random.random() < 0.05):
            gif_url = await self._fetch_rare_tenor_gif(cleaned)
            if gif_url:
                try:
                    await message.channel.send(gif_url)
                except discord.HTTPException:
                    pass


async def setup(bot: DhwaniBot) -> None:
    """Register the ChatCog with the bot."""
    await bot.add_cog(ChatCog(bot))

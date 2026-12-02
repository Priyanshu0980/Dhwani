"""Conversational LLM chatbot cog for Dhwani with per-user SQLite memory & proactive pings."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import time
from collections import defaultdict, deque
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
    """Dhwani's realistic AI chatbot with rolling memory, user facts, and proactive pings."""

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

        self._memory_limit = _positive_env_int("AI_MEMORY_LIMIT", 12)
        self._max_response_tokens = _positive_env_int("AI_MAX_TOKENS", 250)
        self._memories: dict[tuple[int, int], deque[ChatMessage]] = defaultdict(
            lambda: deque(maxlen=self._memory_limit)
        )
        self._channel_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(
            asyncio.Lock
        )
        self._last_channel_activity: dict[tuple[int, int], float] = {}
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
        """Avoid triggering AI chat on valid prefix commands."""
        ctx = await self.bot.get_context(message)
        return bool(ctx.valid)

    async def _should_respond(self, message: discord.Message) -> bool:
        if message.author.bot or message.guild is None:
            return False
        if self.bot.user is None:
            return False
        if message.type not in (
            discord.MessageType.default,
            discord.MessageType.reply,
        ):
            return False
        if await self._is_command_message(message):
            return False

        if await self.bot.db.is_chat_channel(message.guild.id, message.channel.id):
            return True

        if self.bot.user in message.mentions:
            return True

        ref = message.reference
        if ref and ref.message_id:
            if isinstance(ref.resolved, discord.Message):
                return ref.resolved.author.id == self.bot.user.id
            try:
                replied = await message.channel.fetch_message(ref.message_id)
                return replied.author.id == self.bot.user.id
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return False

        return False

    def _clean_user_content(self, message: discord.Message) -> str:
        content = message.content
        if self.bot.user is not None:
            content = re.sub(rf"<@!?{self.bot.user.id}>", "", content).strip()
        if not content and message.attachments:
            names = ", ".join(a.filename for a in message.attachments[:3])
            content = f"[Shared attachment(s): {names}]"
        return content or "Hey!"

    async def _build_system_prompt(self, message: discord.Message) -> str:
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

        facts: list[str] = []
        if guild is not None:
            facts = await self.bot.db.get_user_facts(guild.id, message.author.id)

        facts_block = (
            "\n- Things you remember about this user: " + "; ".join(facts)
            if facts
            else ""
        )

        persona = self._load_persona()
        return (
            f"{persona}\n\n"
            "Live Discord context:\n"
            f'- Current Discord server: "{server_name}"\n'
            f"- Current channel: #{channel_name}\n"
            f"- Speaker: {display_name} (roles: {roles_text}){facts_block}\n"
            "- History messages are formatted as [DisplayName]: message so you know who is talking.\n"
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

        # 1. Check if all activated channels have been quiet for 3+ hours -> simulated AFK.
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

        # 2. Check per-guild proactive pings (2+ hours quiet + strict 4-hour cooldown).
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
    # Channel Activation & Proactive Toggle Hybrid Commands
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="activate",
        description="Activate Dhwani to chat naturally in a channel without @mentions.",
    )
    @commands.guild_only()
    @app_commands.describe(
        channel="Channel to activate (defaults to the current channel)."
    )
    async def activate_channel(
        self,
        ctx: commands.Context[DhwaniBot],
        channel: discord.TextChannel | None = None,
    ) -> None:
        if ctx.guild is None:
            return
        if not (
            is_server_admin_or_owner(ctx.guild, ctx.author)
            or await is_bot_admin(self.bot, ctx.guild, ctx.author)
        ):
            await send_error(
                ctx,
                "Permission Denied",
                "Only **Server Admins**, **Bot Admins**, or the **Server Owner** can activate chat channels.",
            )
            return

        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await send_error(
                ctx, "Invalid Channel", "Please specify a standard server text channel."
            )
            return

        added = await self.bot.db.add_chat_channel(ctx.guild.id, target.id)
        self._last_channel_activity[(ctx.guild.id, target.id)] = time.time()
        if added:
            await send_success(
                ctx,
                "Chat Channel Activated",
                f"Dhwani will now reply naturally in {target.mention} without needing an `@mention`.",
            )
        else:
            await send_neutral(
                ctx,
                "Already Activated",
                f"Dhwani is already active in {target.mention}.",
            )

    @commands.hybrid_command(
        name="disable",
        description="Disable Dhwani's auto-chat in a channel (mentions/replies still work).",
    )
    @commands.guild_only()
    @app_commands.describe(
        channel="Channel to disable (defaults to the current channel)."
    )
    async def disable_channel(
        self,
        ctx: commands.Context[DhwaniBot],
        channel: discord.TextChannel | None = None,
    ) -> None:
        if ctx.guild is None:
            return
        if not (
            is_server_admin_or_owner(ctx.guild, ctx.author)
            or await is_bot_admin(self.bot, ctx.guild, ctx.author)
        ):
            await send_error(
                ctx,
                "Permission Denied",
                "Only **Server Admins**, **Bot Admins**, or the **Server Owner** can disable chat channels.",
            )
            return

        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await send_error(
                ctx, "Invalid Channel", "Please specify a standard server text channel."
            )
            return

        removed = await self.bot.db.remove_chat_channel(ctx.guild.id, target.id)
        self._last_channel_activity.pop((ctx.guild.id, target.id), None)
        if removed:
            await send_neutral(
                ctx,
                "Chat Channel Disabled",
                f"Dhwani will stop auto-replying in {target.mention}. Tagging or replying to her still works!",
            )
        else:
            await send_error(
                ctx,
                "Not Activated",
                f"{target.mention} was not an activated chat channel.",
            )

    @commands.hybrid_command(
        name="proactive",
        description="Toggle Dhwani's proactive online pings in quiet activated channels (on/off).",
    )
    @commands.guild_only()
    @app_commands.describe(mode="Turn proactive pings 'on' or 'off'.")
    async def proactive_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        mode: Literal["on", "off"],
    ) -> None:
        if ctx.guild is None:
            return
        if not (
            is_server_admin_or_owner(ctx.guild, ctx.author)
            or await is_bot_admin(self.bot, ctx.guild, ctx.author)
        ):
            await send_error(
                ctx,
                "Permission Denied",
                "Only **Server Admins**, **Bot Admins**, or the **Server Owner** can toggle proactive pings.",
            )
            return

        enabled = mode.lower() == "on"
        await self.bot.db.set_proactive_enabled(ctx.guild.id, enabled)
        if enabled:
            await send_success(
                ctx,
                "Proactive Mode Enabled",
                "If an activated chat channel is quiet for 2+ hours, Dhwani may occasionally ping a random online member (4-hour cooldown).",
            )
        else:
            await send_neutral(
                ctx,
                "Proactive Mode Disabled",
                "Dhwani will no longer proactively ping members when chat goes quiet.",
            )

    # ------------------------------------------------------------------
    # Conversational Listener
    # ------------------------------------------------------------------

    @commands.Cog.listener("on_message")
    async def handle_ai_chat(self, message: discord.Message) -> None:
        """Listen for mentions, replies, or activated channels and reply as Dhwani."""
        if not message.author.bot and message.guild is not None:
            if await self.bot.db.is_chat_channel(message.guild.id, message.channel.id):
                self._last_channel_activity[(message.guild.id, message.channel.id)] = time.time()
                await self._exit_bot_afk_if_needed()

        if not await self._should_respond(message) or message.guild is None:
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

        cleaned = self._clean_user_content(message)
        speaker_name = (
            message.author.display_name
            if isinstance(message.author, discord.Member)
            else message.author.name
        )
        formatted_user_msg = f"[{speaker_name}]: {cleaned}"

        memory_key = (message.guild.id, message.channel.id)
        lock = self._channel_locks[memory_key]

        async with lock:
            history = self._memories[memory_key]
            history.append(ChatMessage(role="user", content=formatted_user_msg))
            system_prompt = await self._build_system_prompt(message)

            try:
                async with message.channel.typing():
                    reply_text = await self._llm.generate(
                        system_prompt=system_prompt,
                        messages=list(history),
                        max_tokens=self._max_response_tokens,
                    )
            except LLMTimeoutError:
                logger.exception(
                    "Dhwani LLM request timed out in guild %s channel %s.",
                    message.guild.id,
                    message.channel.id,
                )
                await message.reply(
                    "wait my brain lagged for a sec—say that again?",
                    mention_author=False,
                )
                return
            except LLMError:
                logger.exception(
                    "Dhwani LLM generation failed in guild %s channel %s.",
                    message.guild.id,
                    message.channel.id,
                )
                await message.reply(
                    "oof something glitched on my end—check the logs or try again in a sec",
                    mention_author=False,
                )
                return
            except Exception:
                logger.exception(
                    "Unexpected error during Dhwani AI chat in guild %s channel %s.",
                    message.guild.id,
                    message.channel.id,
                )
                await message.reply(
                    "oof something glitched on my end—check the logs or try again in a sec",
                    mention_author=False,
                )
                return

            history.append(ChatMessage(role="assistant", content=reply_text))

        # Extract & save durable user facts asynchronously without slowing down the reply.
        existing_facts = await self.bot.db.get_user_facts(
            message.guild.id, message.author.id
        )
        fact_task = asyncio.create_task(
            self._extract_and_save_fact(
                message.guild.id,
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
                    message.guild.id,
                    message.channel.id,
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

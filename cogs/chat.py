"""Conversational LLM chatbot cog for Dhwani with per-(guild, channel) rolling memory."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from utils.llm import (
    ChatMessage,
    LLMClient,
    LLMConfigError,
    LLMError,
    LLMTimeoutError,
    create_llm_client_from_env,
)

if TYPE_CHECKING:
    from main import ShaantiNivasBot

logger = logging.getLogger("dhwani.chat")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PERSONA_FALLBACK = (
    "You are Dhwani, a 21-year-old girl who hangs out on Discord. "
    "Keep replies short, natural, and conversational (1-2 sentences)."
)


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
    """Dhwani's multi-server AI chatbot triggered via mentions, replies, or configured channels."""

    def __init__(self, bot: ShaantiNivasBot) -> None:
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

        self._persona_path = self._resolve_persona_path()
        self._persona_cache: tuple[float, str] | None = None
        self._load_persona()

        self._memory_limit = _positive_env_int("AI_MEMORY_LIMIT", 10)
        self._max_response_tokens = _positive_env_int("AI_MAX_TOKENS", 220)
        self._memories: dict[tuple[int, int], deque[ChatMessage]] = defaultdict(
            lambda: deque(maxlen=self._memory_limit)
        )
        self._channel_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(
            asyncio.Lock
        )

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

    def _build_system_prompt(self, message: discord.Message) -> str:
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

        persona = self._load_persona()
        return (
            f"{persona}\n\n"
            "Live Discord context:\n"
            f'- Current Discord server: "{server_name}"\n'
            f"- Current channel: #{channel_name}\n"
            f"- Speaker: {display_name} (roles: {roles_text})\n"
            "- History messages are formatted as [DisplayName]: message so you know who is talking.\n"
            "- Never invent private channels, hidden info, or permissions you cannot see."
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Listen for triggers and reply as Dhwani using the configured LLM provider."""
        if not await self._should_respond(message) or message.guild is None:
            return

        if self._llm is None:
            await message.reply(
                f"Dhwani's AI chat isn't configured yet ({self._llm_init_error or 'missing API key'}).",
                mention_author=False,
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
            system_prompt = self._build_system_prompt(message)

            try:
                async with message.channel.typing():
                    reply_text = await self._llm.generate(
                        system_prompt=system_prompt,
                        messages=list(history),
                        max_tokens=self._max_response_tokens,
                    )
            except LLMTimeoutError:
                await message.reply(
                    "Wait, my brain lagged for a sec—say that again?",
                    mention_author=False,
                )
                return
            except LLMError as exc:
                logger.error(
                    "Dhwani LLM generation failed in guild %s channel %s: %s",
                    message.guild.id,
                    message.channel.id,
                    exc,
                )
                await message.reply(
                    "Oof, something glitched on my end—try again in a bit.",
                    mention_author=False,
                )
                return

            history.append(ChatMessage(role="assistant", content=reply_text))

        chunks = _split_for_discord(reply_text)
        try:
            await message.reply(chunks[0], mention_author=False)
            for extra in chunks[1:]:
                await message.channel.send(extra)
        except discord.HTTPException as exc:
            logger.warning(
                "Dhwani failed to send reply in guild %s channel %s: %s",
                message.guild.id,
                message.channel.id,
                exc,
            )


async def setup(bot: ShaantiNivasBot) -> None:
    """Register the ChatCog with the bot."""
    await bot.add_cog(ChatCog(bot))

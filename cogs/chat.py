"""Conversational LLM chatbot cog for Dhwani with /activate, /disable, emojis, stickers & rare Tenor GIFs."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import error_embed, neutral_embed, success_embed
from utils.llm import (
    ChatMessage,
    LLMClient,
    LLMConfigError,
    LLMError,
    LLMTimeoutError,
    create_llm_client_from_env,
)
from utils.permissions import is_bot_admin

if TYPE_CHECKING:
    from main import ShaantiNivasBot

logger = logging.getLogger("dhwani.chat")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PERSONA_FALLBACK = (
    "You are Dhwani, a 21-year-old girl who hangs out on Discord. "
    "Keep replies short, natural, and conversational (1-2 sentences)."
)
REACTION_EMOJIS: tuple[str, ...] = ("😂", "🔥", "✨", "👀", "💀", "🙌", "❤️")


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
    """Dhwani's multi-server AI chatbot with /activate, /disable, and expressive media."""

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

        self._tenor_api_key = os.getenv("TENOR_API_KEY", "").strip()
        self._persona_path = self._resolve_persona_path()
        self._persona_cache: tuple[float, str] | None = None
        self._load_persona()

        self._memory_limit = _positive_env_int("AI_MEMORY_LIMIT", 10)
        self._max_response_tokens = _positive_env_int("AI_MAX_TOKENS", 250)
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

    async def _is_command_message(self, message: discord.Message) -> bool:
        """Avoid triggering AI chat on built-in prefix commands or ?<perk> toggles."""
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
        return (await self.bot.db.get_perk_role(message.guild.id, alias)) is not None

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

    @staticmethod
    def _pick_matching_sticker(
        guild: discord.Guild, user_text: str, reply_text: str
    ) -> discord.GuildSticker | None:
        available = [s for s in guild.stickers if s.available]
        if not available:
            return None

        combined_words = set(re.findall(r"[a-z0-9]+", f"{user_text} {reply_text}".lower()))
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

    # ------------------------------------------------------------------
    # Channel Activation Hybrid Commands (/activate, /disable)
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
        ctx: commands.Context[ShaantiNivasBot],
        channel: discord.TextChannel | None = None,
    ) -> None:
        if ctx.guild is None:
            return
        if not await is_bot_admin(self.bot, ctx.guild, ctx.author):
            await ctx.send(
                embed=error_embed(
                    "Permission Denied",
                    "Only the **Server Owner**, **Bot Admins**, or the **Bot Owner** can activate chat channels.",
                )
            )
            return

        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.send(
                embed=error_embed(
                    "Invalid Channel",
                    "Please specify a standard server text channel.",
                )
            )
            return

        added = await self.bot.db.add_chat_channel(ctx.guild.id, target.id)
        if added:
            await ctx.send(
                embed=success_embed(
                    "Chat Channel Activated",
                    f"Dhwani will now reply naturally in {target.mention} without needing an `@mention`.",
                )
            )
        else:
            await ctx.send(
                embed=neutral_embed(
                    "Already Activated",
                    f"Dhwani is already active in {target.mention}.",
                )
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
        ctx: commands.Context[ShaantiNivasBot],
        channel: discord.TextChannel | None = None,
    ) -> None:
        if ctx.guild is None:
            return
        if not await is_bot_admin(self.bot, ctx.guild, ctx.author):
            await ctx.send(
                embed=error_embed(
                    "Permission Denied",
                    "Only the **Server Owner**, **Bot Admins**, or the **Bot Owner** can disable chat channels.",
                )
            )
            return

        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.send(
                embed=error_embed(
                    "Invalid Channel",
                    "Please specify a standard server text channel.",
                )
            )
            return

        removed = await self.bot.db.remove_chat_channel(ctx.guild.id, target.id)
        if removed:
            await ctx.send(
                embed=neutral_embed(
                    "Chat Channel Disabled",
                    f"Dhwani will stop auto-replying in {target.mention}. Tagging or replying to her still works!",
                )
            )
        else:
            await ctx.send(
                embed=error_embed(
                    "Not Activated",
                    f"{target.mention} was not an activated chat channel.",
                )
            )

    # ------------------------------------------------------------------
    # Conversational Listener
    # ------------------------------------------------------------------

    @commands.Cog.listener("on_message")
    async def handle_ai_chat(self, message: discord.Message) -> None:
        """Listen for mentions, replies, or activated channels and reply as Dhwani."""
        if not await self._should_respond(message) or message.guild is None:
            return

        if self._llm is None:
            await message.reply(
                embed=error_embed(
                    "AI Chat Not Configured",
                    f"Dhwani's AI provider isn't configured yet ({self._llm_init_error or 'missing API key'}).",
                ),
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
                logger.exception(
                    "Dhwani LLM request timed out in guild %s channel %s.",
                    message.guild.id,
                    message.channel.id,
                )
                await message.reply(
                    "Wait, my brain lagged for a sec—say that again?",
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
                    "Oof, something glitched on my end—check the console logs or try again in a bit.",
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
                    "Oof, something glitched on my end—check the console logs or try again in a bit.",
                    mention_author=False,
                )
                return

            history.append(ChatMessage(role="assistant", content=reply_text))

        chunks = _split_for_discord(reply_text)
        sticker = self._pick_matching_sticker(message.guild, cleaned, reply_text)

        try:
            reply_kwargs: dict[str, object] = {"mention_author": False}
            if sticker is not None:
                reply_kwargs["stickers"] = [sticker]
            await message.reply(chunks[0], **reply_kwargs)  # type: ignore[arg-type]
        except discord.HTTPException:
            # Retry without sticker if sticker sending failed in this channel.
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

        # Very rarely send a verified Tenor GIF if TENOR_API_KEY is configured.
        wants_gif = "gif" in cleaned.lower()
        if self._tenor_api_key and (wants_gif or random.random() < 0.05):
            gif_url = await self._fetch_rare_tenor_gif(cleaned)
            if gif_url:
                try:
                    await message.channel.send(gif_url)
                except discord.HTTPException:
                    pass


async def setup(bot: ShaantiNivasBot) -> None:
    """Register the ChatCog with the bot."""
    await bot.add_cog(ChatCog(bot))

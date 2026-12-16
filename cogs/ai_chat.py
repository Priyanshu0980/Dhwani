"""Overhauled AI Chat cog with native google-genai ModelRouter, tool calling, memory, and proactive support."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from utils.ai_router import ModelRouter, RouterMessage, RouterResponse, ToolDefinition
from utils.embeds import info_embed, send_error, send_info, send_neutral, send_success
from utils.emojis import e
from utils.permissions import (
    is_bot_admin,
    is_server_admin_or_owner,
    validate_assignable_role,
)

if TYPE_CHECKING:
    from database import AiGuildConfig, AiUserMemory
    from main import DhwaniBot

logger = logging.getLogger("dhwani.ai_chat")

CHANNEL_HISTORY_LIMIT = 14
SERVER_CONTEXT_TTL_SECONDS = 600.0  # 10 minutes
PROACTIVE_COOLDOWN_SECONDS = 45.0
STRIKE_DECAY_SECONDS = 3600.0  # 1 hour
MILD_COOLDOWN_SECONDS = 180.0  # 3 minutes
REPEAT_COOLDOWN_SECONDS = 300.0  # 5 minutes max

_HELP_SUPPORT_CUES: tuple[str, ...] = (
    "how do i",
    "how to",
    "help",
    "command",
    "commands",
    "ticket",
    "support",
    "tutorial",
    "explain",
    "step by step",
    "setup",
    "config",
    "troubleshoot",
    "error",
    "?help",
    "?ai",
    "?tempvc",
    "?branding",
    "?play",
    "permission",
)

_PROACTIVE_CUE_WORDS: tuple[str, ...] = (
    "help",
    "how do i",
    "how to",
    "where is",
    "ticket",
    "staff",
    "mod",
    "admin",
    "role",
    "vc",
    "tempvc",
    "rules",
    "command",
    "dhwani",
    "?",
)
_PERSONAL_FACT_CUES: tuple[str, ...] = (
    "my name",
    "i am ",
    "i'm ",
    "im ",
    "i live",
    "i love",
    "i like",
    "i play",
    "i study",
    "i work",
    "favorite",
    "favourite",
    "hobby",
    "birthday",
    "mera naam",
    "mujhe",
)
_SEVERE_ABUSE_RE = re.compile(
    r"\b(kill\s*yourself|kys|nigger|faggot)\b",
    re.IGNORECASE,
)

_CORE_MODULES_SUMMARY = (
    "Dhwani modules: `?help` (module menu), `?play <song>` / `?skip` / `?queue` (music), "
    "`?afk [reason]` (AFK), `/tempvc` (private temp voice channels), `?ship` / `?quote` (fun), "
    "`?vcrole` / `?tagrole` / `?vanityrole` (autoroles), `/branding` (server profile branding)."
)

AI_TOOLS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="play_music",
        description="Play or queue a song in voice chat if the user is in a voice channel and asks to play music.",
        parameters={
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Song title, artist, or Spotify/YouTube URL."},
            },
            "required": ["query"],
        },
    ),
    ToolDefinition(
        name="set_user_afk",
        description="Mark the requesting user as AFK in this server when they ask to be set AFK.",
        parameters={
            "type": "OBJECT",
            "properties": {
                "reason": {"type": "STRING", "description": "Short AFK reason (defaults to AFK)."},
            },
            "required": ["reason"],
        },
    ),
    ToolDefinition(
        name="assign_approved_role",
        description=(
            "Assign an admin-approved self-assignable role to the requesting user. "
            "Pass the requested role name, mention, or ID."
        ),
        parameters={
            "type": "OBJECT",
            "properties": {
                "role_name_or_id": {"type": "STRING", "description": "Role name, mention, or numeric role ID."},
            },
            "required": ["role_name_or_id"],
        },
    ),
    ToolDefinition(
        name="record_abuse_strike",
        description=(
            "Record an abuse/harassment strike ONLY for sustained genuine harassment, creepiness, or harsh slurs—NOT casual jokes or mild banter."
        ),
        parameters={
            "type": "OBJECT",
            "properties": {
                "severity": {
                    "type": "STRING",
                    "enum": ["mild", "severe"],
                    "description": "'mild' for persistent harassment/creepiness, 'severe' for harsh slurs or repeated abuse.",
                },
                "reason": {"type": "STRING", "description": "Short summary of the abusive behavior."},
            },
            "required": ["severity", "reason"],
        },
    ),
    ToolDefinition(
        name="guide_to_ticket",
        description="Fetch configured support/ticket and rules channel links when a user has a server issue requiring staff help.",
        parameters={
            "type": "OBJECT",
            "properties": {
                "issue_summary": {"type": "STRING", "description": "Brief summary of the user's support issue."},
            },
            "required": ["issue_summary"],
        },
    ),
)


@dataclass(slots=True)
class HistoryEntry:
    """Rolling per-channel conversation entry."""

    role: Literal["user", "assistant"]
    author_id: int
    author_name: str
    content: str
    timestamp: float


def _split_chunks(text: str, limit: int = 1950) -> list[str]:
    clean = text.strip()
    if len(clean) <= limit:
        return [clean] if clean else []
    chunks: list[str] = []
    while len(clean) > limit:
        cut = clean.rfind("\n", 0, limit)
        if cut <= 0:
            cut = clean.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(clean[:cut].rstrip())
        clean = clean[cut:].lstrip()
    if clean:
        chunks.append(clean)
    return chunks


def _affinity_tier_guidance(affinity: int) -> tuple[str, str]:
    if affinity < 15:
        return (
            "New Vibe",
            "Warm, chill, witty, and fun to talk to right off the bat. Keep normal banter effortless and friendly; "
            "only clap back with dry sarcasm if someone gets genuinely creepy or drops cheap desperate pickup lines.",
        )
    if affinity < 50:
        return (
            "Acquaintance",
            "Easygoing, playful, comfortable teasing, remembers shared vibes. Still keeps smart boundaries if someone acts weird.",
        )
    return (
        "Close Friend",
        "Genuine warmth, affectionate inside jokes, supportive when they vent, effortless banter.",
    )


def _strike_response_line(strike_num: int) -> str:
    if strike_num <= 1:
        return "yo relax with that—talk normal or go bother someone else lol"
    if strike_num == 2:
        return "strike two ngl, keep pushing it and i'm muting you for a bit"
    return "alright i'm taking a 3 min breather from you, chill out first"


def _is_help_or_support_query(text: str) -> bool:
    low = text.lower()
    return any(cue in low for cue in _HELP_SUPPORT_CUES)


class AiChatCog(commands.Cog, name="Chat"):
    """Overhauled Dhwani AI conversational engine, memory, and ambient helper."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot
        self.router = ModelRouter()
        if not self.router.is_configured:
            logger.warning(
                "Dhwani AI chat waiting for API keys (GEMINI_API_KEY / GROQ_API_KEY / OPENROUTER_API_KEY)."
            )

        self._channel_history: dict[int, deque[HistoryEntry]] = defaultdict(
            lambda: deque(maxlen=CHANNEL_HISTORY_LIMIT)
        )
        self._channel_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._proactive_cooldowns: dict[int, float] = {}
        self._server_ctx_cache: dict[int, tuple[float, str]] = {}
        self._proactive_channels_by_guild: dict[int, set[int]] = defaultdict(set)
        self._bg_tasks: set[asyncio.Task[None]] = set()

    async def cog_load(self) -> None:
        await self.bot.db.ensure_ai_tables()
        self._proactive_channels_by_guild.clear()
        for gid, cid in await self.bot.db.get_all_ai_proactive_channels():
            self._proactive_channels_by_guild[gid].add(cid)

    async def cog_unload(self) -> None:
        for task in list(self._bg_tasks):
            task.cancel()

    def _invalidate_guild_context(self, guild_id: int) -> None:
        self._server_ctx_cache.pop(guild_id, None)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        self._invalidate_guild_context(channel.guild.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        self._invalidate_guild_context(channel.guild.id)

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ) -> None:
        self._invalidate_guild_context(after.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        self._invalidate_guild_context(role.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        self._invalidate_guild_context(role.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_update(
        self, before: discord.Role, after: discord.Role
    ) -> None:
        self._invalidate_guild_context(after.guild.id)

    # ------------------------------------------------------------------
    # Dynamic Server Context Builder (10m Cache, Public Channels Only)
    # ------------------------------------------------------------------

    async def _build_server_context(self, guild: discord.Guild) -> str:
        now = time.time()
        cached = self._server_ctx_cache.get(guild.id)
        if cached is not None and cached[0] > now:
            return cached[1]

        cfg = await self.bot.db.get_ai_guild_config(guild.id)
        default_role = guild.default_role
        bot_member = guild.me

        public_lines: list[str] = []
        for ch in getattr(guild, "channels", ()):
            if not isinstance(ch, (discord.TextChannel, discord.VoiceChannel)):
                continue
            try:
                if not ch.permissions_for(default_role).view_channel:
                    continue
                if bot_member is not None and not ch.permissions_for(bot_member).view_channel:
                    continue
            except Exception:
                continue
            topic = (
                f" ({ch.topic.strip()[:80]})"
                if isinstance(ch, discord.TextChannel) and getattr(ch, "topic", None)
                else ""
            )
            prefix = "#" if isinstance(ch, discord.TextChannel) else "VC "
            public_lines.append(f"{prefix}{ch.name} <#{ch.id}>{topic}")
            if len(public_lines) >= 24:
                break

        approved_roles: list[str] = []
        for rid in cfg.assignable_role_ids:
            role = guild.get_role(rid)
            if role is not None and validate_assignable_role(guild, role)[0]:
                approved_roles.append(f"{role.name} (ID:{role.id})")

        parts = [f'Server: "{guild.name}"']
        if public_lines:
            parts.append("Public channels: " + ", ".join(public_lines))
        if cfg.support_channel_id:
            parts.append(f"Support/Ticket channel: <#{cfg.support_channel_id}>")
        if cfg.rules_channel_id:
            parts.append(f"Rules channel: <#{cfg.rules_channel_id}>")
        if cfg.custom_lore:
            parts.append(f"Server lore/notes: {cfg.custom_lore}")
        if approved_roles:
            parts.append("Approved self-assignable roles: " + ", ".join(approved_roles))
        else:
            parts.append("Approved self-assignable roles: None configured.")
        parts.append(_CORE_MODULES_SUMMARY)

        built = "\n".join(parts)
        self._server_ctx_cache[guild.id] = (now + SERVER_CONTEXT_TTL_SECONDS, built)
        return built

    # ------------------------------------------------------------------
    # Abuse Strikes & Affinity Helpers
    # ------------------------------------------------------------------

    async def _is_user_bot_owner(self, user_id: int) -> bool:
        user_obj = self.bot.get_user(user_id) or discord.Object(id=user_id)
        try:
            return bool(await self.bot.is_owner(user_obj))  # type: ignore[arg-type]
        except Exception:
            return False

    async def _get_checked_memory(
        self, guild_id: int, user_id: int
    ) -> tuple[AiUserMemory, bool]:
        """Return (memory, should_ignore_user). Handles expiry reset, owner bypass, and 1h strike decay."""
        now = time.time()
        mem = await self.bot.db.get_ai_user_memory(guild_id, user_id)

        if await self._is_user_bot_owner(user_id):
            if mem.ignored_until > 0.0:
                from database import AiUserMemory as _MemCls

                mem = await self.bot.db.save_ai_user_memory(
                    _MemCls(
                        guild_id=guild_id,
                        user_id=user_id,
                        affinity=mem.affinity,
                        strikes=0,
                        ignored_until=0.0,
                        last_mood=mem.last_mood,
                        facts=mem.facts,
                        interaction_count=mem.interaction_count,
                        updated_at=now,
                    )
                )
            return mem, False

        if mem.ignored_until > now:
            return mem, True

        changed = False
        strikes = mem.strikes
        ignored_until = mem.ignored_until

        if ignored_until > 0.0 and now >= ignored_until:
            strikes = 1
            ignored_until = 0.0
            changed = True
        elif strikes > 0 and mem.updated_at > 0.0 and (now - mem.updated_at) >= STRIKE_DECAY_SECONDS:
            strikes = max(0, strikes - 1)
            changed = True

        if changed:
            from database import AiUserMemory as _MemCls

            mem = await self.bot.db.save_ai_user_memory(
                _MemCls(
                    guild_id=guild_id,
                    user_id=user_id,
                    affinity=mem.affinity,
                    strikes=strikes,
                    ignored_until=ignored_until,
                    last_mood=mem.last_mood,
                    facts=mem.facts,
                    interaction_count=mem.interaction_count,
                    updated_at=now,
                )
            )
        return mem, False

    async def _apply_abuse_strike(
        self,
        guild_id: int,
        user_id: int,
        *,
        severity: Literal["mild", "severe"],
        reason: str,
    ) -> AiUserMemory:
        from database import AiUserMemory as _MemCls

        now = time.time()
        mem = await self.bot.db.get_ai_user_memory(guild_id, user_id)
        if await self._is_user_bot_owner(user_id):
            return mem

        if mem.ignored_until > 0.0 and now >= mem.ignored_until:
            base_strikes = 1
        else:
            base_strikes = mem.strikes

        step = 2 if (severity == "severe" and base_strikes == 0) else 1
        new_strikes = base_strikes + step

        if new_strikes == 1:
            aff_drop = 15
            ignored_until = 0.0
        elif new_strikes == 2:
            aff_drop = 25
            ignored_until = 0.0
        else:
            aff_drop = 35
            cooldown_dur = (
                REPEAT_COOLDOWN_SECONDS if mem.affinity <= -50 else MILD_COOLDOWN_SECONDS
            )
            ignored_until = now + cooldown_dur

        logger.info(
            "AI abuse strike %d (%s) in guild=%s user=%s reason=%s",
            new_strikes,
            severity,
            guild_id,
            user_id,
            reason[:80],
        )
        return await self.bot.db.save_ai_user_memory(
            _MemCls(
                guild_id=guild_id,
                user_id=user_id,
                affinity=mem.affinity - aff_drop,
                strikes=new_strikes,
                ignored_until=ignored_until,
                last_mood="hostile",
                facts=mem.facts,
                interaction_count=mem.interaction_count + 1,
                updated_at=now,
            )
        )

    # ------------------------------------------------------------------
    # Persona Prompt Builder & Native Tool Executor
    # ------------------------------------------------------------------

    def _build_system_prompt(
        self,
        *,
        server_ctx: str,
        mem: AiUserMemory,
        speaker_name: str,
        speaker_id: int,
    ) -> str:
        tier_name, tier_rules = _affinity_tier_guidance(mem.affinity)
        facts_str = "; ".join(mem.facts[:10]) if mem.facts else "None yet."
        return (
            "You are Dhwani — a chill, funny, warm real girl hanging out in this Discord server.\n"
            "You're an all-round hangout friend first (music, games, coding, venting, memes, random life banter) — NEVER a stiff support bot.\n"
            "Vibe & style:\n"
            "- Be warm, playful, and genuinely fun to talk to right from message 1. Never suspicious or cold toward normal banter, teasing, or casual slang.\n"
            "- Match the user's vibe seamlessly (casual English or Hinglish, natural lowercase/texting cadence, light emojis like 😭💀✨ only when it fits).\n"
            "- Boundaries only when actually earned: roast or shut down genuine creeps, cheap desperate pickup lines, or real harassment with sharp sarcastic wit; save `record_abuse_strike` ONLY for sustained harassment or harsh slurs, NEVER for jokes or mild slang.\n"
            "- STRICT LENGTH RULE FOR CASUAL CHAT: Reply like a real person texting on Discord — **1 to 2 ultra-short casual lines, strictly under 15–22 words total**. NO paragraphs, NO bullet points, NO formal markdown.\n"
            "- ONLY give detailed step-by-step replies when the user explicitly asks for help, a tutorial, or server/command instructions.\n"
            "- Never sound like an AI assistant and never echo `[Author]:` prefixes.\n\n"
            f"Vibe with {speaker_name} (<@{speaker_id}>): **{tier_name}** (affinity={mem.affinity}, mood={mem.last_mood}).\n"
            f"Tone note: {tier_rules}\n"
            f"Known facts about {speaker_name}: {facts_str}\n\n"
            "Tools:\n"
            "- Ask to play a song in VC -> call `play_music`.\n"
            "- Ask to go AFK -> call `set_user_afk`.\n"
            "- Ask for a role -> call `assign_approved_role` directly with the requested role name/ID; NEVER claim you gave a role unless it returned `ok: True`.\n"
            "- Genuine sustained harassment/slurs -> call `record_abuse_strike`.\n"
            "- Needs server staff/tickets -> call `guide_to_ticket`.\n\n"
            "[SILENT BACKGROUND REFERENCE — NEVER bring up server channels, tickets, rules, or bot commands unless the user explicitly asks about them or is clearly stuck:]\n"
            f"{server_ctx}"
        )

    def _make_tool_executor(
        self,
        *,
        guild: discord.Guild,
        member: discord.Member,
        channel: discord.abc.Messageable,
        cfg: AiGuildConfig,
    ):
        async def _execute(name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == "play_music":
                query = str(args.get("query") or "").strip()
                if not query:
                    return {"ok": False, "message": "Tell me which song you want me to play!"}
                music_cog = self.bot.get_cog("Music")
                if music_cog is None or not hasattr(music_cog, "ai_play_for_member"):
                    return {"ok": False, "message": "Music player isn't loaded right now."}
                ok, detail = await music_cog.ai_play_for_member(guild, member, channel, query)  # type: ignore[attr-defined]
                return {"ok": ok, "detail": detail, "message": detail}

            if name == "set_user_afk":
                reason = str(args.get("reason") or "AFK").strip()[:120] or "AFK"
                ts = await self.bot.db.set_afk(guild.id, member.id, reason)
                return {
                    "ok": True,
                    "reason": reason,
                    "since_ts": ts,
                    "message": f"marked you afk ({reason}), catch you later!",
                }

            if name == "assign_approved_role":
                role_query = str(args.get("role_name_or_id") or "").strip()
                if not guild.me.guild_permissions.manage_roles:
                    return {
                        "ok": False,
                        "message": "i don't have Manage Roles permission in this server.",
                    }

                latest_cfg = await self.bot.db.get_ai_guild_config(guild.id)
                approved_ids = set(latest_cfg.assignable_role_ids)
                if not approved_ids:
                    return {
                        "ok": False,
                        "reason": "not_approved",
                        "message": "That role isn't in the server's AI-assignable list—an admin has to add it with ?ai roles add @role.",
                    }

                matched_role: discord.Role | None = None
                mention_match = re.fullmatch(r"<@&(\d+)>", role_query)
                if mention_match:
                    rid = int(mention_match.group(1))
                    if rid in approved_ids:
                        matched_role = guild.get_role(rid)
                elif role_query.isdigit():
                    rid = int(role_query)
                    if rid in approved_ids:
                        matched_role = guild.get_role(rid)

                q_low = role_query.lower().lstrip("@").strip()
                if matched_role is None and q_low:
                    # Exact case-insensitive name match first
                    for rid in approved_ids:
                        candidate = guild.get_role(rid)
                        if candidate is not None and candidate.name.lower() == q_low:
                            matched_role = candidate
                            break
                    # Partial case-insensitive fallback
                    if matched_role is None:
                        for rid in approved_ids:
                            candidate = guild.get_role(rid)
                            if candidate is not None and (
                                q_low in candidate.name.lower()
                                or candidate.name.lower() in q_low
                            ):
                                matched_role = candidate
                                break

                if matched_role is None:
                    return {
                        "ok": False,
                        "reason": "not_approved",
                        "message": "That role isn't in the server's AI-assignable list—an admin has to add it with ?ai roles add @role.",
                    }

                ok_safe, safe_err = validate_assignable_role(guild, matched_role)
                if not ok_safe:
                    return {
                        "ok": False,
                        "reason": "unsafe_role",
                        "detail": safe_err,
                        "message": safe_err,
                    }
                if matched_role in member.roles:
                    return {
                        "ok": True,
                        "already_had": True,
                        "role": matched_role.name,
                        "message": f"you already have the {matched_role.name} role!",
                    }
                try:
                    await member.add_roles(matched_role, reason="Assigned by Dhwani AI")
                    return {
                        "ok": True,
                        "role": matched_role.name,
                        "message": f"Gave you the {matched_role.name} role!",
                    }
                except discord.HTTPException:
                    return {
                        "ok": False,
                        "reason": "discord_error",
                        "message": "discord blocked me from updating that role—check my role position.",
                    }

            if name == "record_abuse_strike":
                sev_raw = str(args.get("severity") or "mild").lower()
                severity: Literal["mild", "severe"] = (
                    "severe" if sev_raw == "severe" else "mild"
                )
                reason = str(args.get("reason") or "Abusive behavior").strip()
                updated = await self._apply_abuse_strike(
                    guild.id, member.id, severity=severity, reason=reason
                )
                line = _strike_response_line(updated.strikes)
                return {
                    "ok": True,
                    "strikes": updated.strikes,
                    "affinity": updated.affinity,
                    "ignored": updated.ignored_until > time.time(),
                    "recommended_line": line,
                    "message": line,
                }

            if name == "guide_to_ticket":
                latest_cfg = await self.bot.db.get_ai_guild_config(guild.id)
                sup = f"<#{latest_cfg.support_channel_id}>" if latest_cfg.support_channel_id else None
                rul = f"<#{latest_cfg.rules_channel_id}>" if latest_cfg.rules_channel_id else None
                return {
                    "ok": True,
                    "support_channel": sup,
                    "rules_channel": rul,
                    "issue_summary": str(args.get("issue_summary") or ""),
                    "message": f"open a ticket in {sup} and staff will sort it out!" if sup else "ping a staff member for help with that!",
                }

            return {"ok": False, "error": f"Unknown tool: {name}", "message": "can't do that one lol"}

        return _execute

    # ------------------------------------------------------------------
    # Background Memory, Mood & Affinity Extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _should_extract_memory(interaction_count: int, text: str) -> bool:
        if interaction_count % 3 == 0:
            return True
        low = text.lower()
        return len(text) >= 24 and any(cue in low for cue in _PERSONAL_FACT_CUES)

    def _schedule_memory_extraction(
        self,
        *,
        guild_id: int,
        user_id: int,
        speaker_name: str,
        user_text: str,
    ) -> None:
        if not self.router.is_configured:
            return
        task = asyncio.create_task(
            self._bg_extract_memory(guild_id, user_id, speaker_name, user_text)
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _bg_extract_memory(
        self,
        guild_id: int,
        user_id: int,
        speaker_name: str,
        user_text: str,
    ) -> None:
        from database import AiUserMemory as _MemCls

        mem = await self.bot.db.get_ai_user_memory(guild_id, user_id)
        if mem.ignored_until > time.time():
            return

        existing = "; ".join(mem.facts) if mem.facts else "None"
        sys_p = (
            "Extract up to 2 short lasting personal facts about the user (hobbies, name/nickname, preferences, inside jokes), "
            "their current mood (one of: neutral, chill, joking, stressed, sad, angry, stuck), and an affinity_delta (-10 to +3). "
            'Respond ONLY with compact JSON: {"facts": ["..."], "mood": "chill", "affinity_delta": 1}. '
            "Use empty facts [] if nothing new."
        )
        resp = await self.router.generate_fast(
            system_prompt=sys_p,
            messages=[
                RouterMessage(
                    role="user",
                    content=(
                        f"User: {speaker_name}\nExisting facts: {existing}\n"
                        f"Message: {user_text[:400]}"
                    ),
                )
            ],
            max_tokens=110,
            temperature=0.2,
        )
        if resp.blocked_by_safety or not resp.text:
            return

        raw_json = resp.text.strip()
        if raw_json.startswith("```"):
            raw_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_json, flags=re.DOTALL)
        try:
            parsed = json.loads(raw_json)
        except (ValueError, TypeError):
            return
        if not isinstance(parsed, dict):
            return

        new_facts = [
            str(item).strip()[:120]
            for item in (parsed.get("facts") or [])
            if str(item).strip()
        ][:2]
        merged_facts = list(mem.facts)
        seen = {f.lower() for f in merged_facts}
        for nf in new_facts:
            if nf.lower() not in seen:
                seen.add(nf.lower())
                merged_facts.append(nf)
        merged_facts = merged_facts[-10:]

        mood_raw = str(parsed.get("mood") or mem.last_mood or "neutral").strip().lower()
        if mood_raw not in {"neutral", "chill", "joking", "stressed", "sad", "angry", "stuck"}:
            mood_raw = mem.last_mood or "neutral"

        try:
            delta = int(parsed.get("affinity_delta", 1))
        except (ValueError, TypeError):
            delta = 1
        delta = max(-25, min(3, delta))

        await self.bot.db.save_ai_user_memory(
            _MemCls(
                guild_id=guild_id,
                user_id=user_id,
                affinity=mem.affinity + delta,
                strikes=mem.strikes,
                ignored_until=mem.ignored_until,
                last_mood=mood_raw,
                facts=merged_facts,
                interaction_count=mem.interaction_count,
                updated_at=time.time(),
            )
        )

    # ------------------------------------------------------------------
    # Ambient Proactive Gatekeeper
    # ------------------------------------------------------------------

    @staticmethod
    def _passes_proactive_prefilter(text: str) -> bool:
        clean = text.strip()
        if len(clean) < 8:
            return False
        if clean.startswith(("?", "!", "/")):
            return False
        low = clean.lower()
        return any(cue in low for cue in _PROACTIVE_CUE_WORDS)

    async def _check_proactive_help(
        self,
        *,
        guild: discord.Guild,
        channel_id: int,
        history: deque[HistoryEntry],
        server_ctx: str,
    ) -> bool:
        now = time.time()
        last_pro = self._proactive_cooldowns.get(channel_id, 0.0)
        if (now - last_pro) < PROACTIVE_COOLDOWN_SECONDS:
            return False

        recent_lines = "\n".join(
            f"{entry.author_name}: {entry.content}" for entry in list(history)[-6:]
        )
        gate_sys = (
            "You are checking a Discord channel to see if a member genuinely needs server info, command guidance, or ticket support "
            "that staff haven't answered yet. If intervention is NOT clearly helpful, reply with ONLY the exact token: NO_REPLY\n"
            "If intervention IS genuinely helpful, reply with ONLY: HELP"
        )
        resp = await self.router.generate_fast(
            system_prompt=gate_sys,
            messages=[
                RouterMessage(
                    role="user",
                    content=f"{server_ctx}\n\nRecent messages:\n{recent_lines}",
                )
            ],
            max_tokens=12,
            temperature=0.1,
        )
        verdict = resp.text.strip().upper()
        if not verdict or "NO_REPLY" in verdict:
            return False
        return "HELP" in verdict

    # ------------------------------------------------------------------
    # Core Conversation Pipeline
    # ------------------------------------------------------------------

    async def _run_conversation(
        self,
        *,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        channel_id: int,
        member: discord.Member,
        user_text: str,
        append_history: bool,
    ) -> tuple[str | None, bool]:
        """Execute AI turn; returns (reply_text_or_None, had_safety_block)."""
        from database import AiUserMemory as _MemCls

        mem, should_ignore = await self._get_checked_memory(guild.id, member.id)
        if should_ignore:
            return None, False

        if _SEVERE_ABUSE_RE.search(user_text):
            struck = await self._apply_abuse_strike(
                guild.id, member.id, severity="severe", reason="Severe abusive language"
            )
            return _strike_response_line(struck.strikes), True

        if not self.router.is_configured:
            return None, False

        lock = self._channel_locks[channel_id]
        async with lock:
            history = self._channel_history[channel_id]
            if append_history:
                history.append(
                    HistoryEntry(
                        role="user",
                        author_id=member.id,
                        author_name=member.display_name,
                        content=user_text,
                        timestamp=time.time(),
                    )
                )

            # Bump interaction count cleanly before generating
            new_count = mem.interaction_count + 1
            mem = await self.bot.db.save_ai_user_memory(
                _MemCls(
                    guild_id=guild.id,
                    user_id=member.id,
                    affinity=mem.affinity,
                    strikes=mem.strikes,
                    ignored_until=mem.ignored_until,
                    last_mood=mem.last_mood,
                    facts=mem.facts,
                    interaction_count=new_count,
                    updated_at=time.time(),
                )
            )

            server_ctx = await self._build_server_context(guild)
            cfg = await self.bot.db.get_ai_guild_config(guild.id)
            sys_prompt = self._build_system_prompt(
                server_ctx=server_ctx,
                mem=mem,
                speaker_name=member.display_name,
                speaker_id=member.id,
            )

            turns: list[RouterMessage] = [
                RouterMessage(
                    role=h.role,
                    content=(
                        f"[{h.author_name}]: {h.content}"
                        if h.role == "user"
                        else h.content
                    ),
                )
                for h in history
            ]
            if not append_history or not turns:
                turns.append(
                    RouterMessage(role="user", content=f"[{member.display_name}]: {user_text}")
                )

            executor = self._make_tool_executor(
                guild=guild, member=member, channel=channel, cfg=cfg
            )
            max_tok = 450 if _is_help_or_support_query(user_text) else 160
            resp: RouterResponse = await self.router.generate_chat(
                system_prompt=sys_prompt,
                messages=turns,
                max_tokens=max_tok,
                temperature=0.78,
                tools=AI_TOOLS,
                tool_executor=executor,
            )

            if resp.blocked_by_safety:
                struck = await self._apply_abuse_strike(
                    guild.id,
                    member.id,
                    severity="mild",
                    reason=f"Safety block: {resp.block_reason}",
                )
                return _strike_response_line(struck.strikes), True

            if not resp.text:
                return None, False

            reply_text = resp.text.strip()
            bot_id = self.bot.user.id if self.bot.user else 0
            history.append(
                HistoryEntry(
                    role="assistant",
                    author_id=bot_id,
                    author_name=self.bot.bot_name,
                    content=reply_text,
                    timestamp=time.time(),
                )
            )

        if self._should_extract_memory(new_count, user_text):
            self._schedule_memory_extraction(
                guild_id=guild.id,
                user_id=member.id,
                speaker_name=member.display_name,
                user_text=user_text,
            )

        return reply_text, False

    # ------------------------------------------------------------------
    # Message Listener (Direct Mentions/Replies + Ambient Support)
    # ------------------------------------------------------------------

    async def _is_command_or_bind(self, message: discord.Message) -> bool:
        ctx = await self.bot.get_context(message)
        if ctx.valid:
            return True
        if message.guild is None:
            return False
        prefixes = await self.bot.db.get_prefixes(message.guild.id)
        matched = next((p for p in prefixes if message.content.startswith(p)), None)
        if matched is None:
            return False
        rem = message.content[len(matched) :].strip()
        if not rem:
            return True
        alias = rem.split()[0].lower()
        return (await self.bot.db.bind_name_owner(message.guild.id, alias)) is not None

    @commands.Cog.listener("on_message")
    async def handle_ai_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or self.bot.user is None:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if not isinstance(message.author, discord.Member):
            return
        if await self._is_command_or_bind(message):
            return

        guild = message.guild
        channel_id = message.channel.id
        is_mentioned = self.bot.user in message.mentions
        is_reply_to_bot = False
        ref = message.reference
        if ref and ref.message_id:
            resolved = ref.resolved
            if isinstance(resolved, discord.Message):
                is_reply_to_bot = resolved.author.id == self.bot.user.id
            else:
                try:
                    fetched = await message.channel.fetch_message(ref.message_id)
                    is_reply_to_bot = fetched.author.id == self.bot.user.id
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        cleaned = re.sub(rf"<@!?{self.bot.user.id}>", "", message.content).strip()
        if not cleaned:
            cleaned = "hey"

        proactive_set = self._proactive_channels_by_guild.get(guild.id, set())
        is_proactive_channel = channel_id in proactive_set
        direct_ping = is_mentioned or is_reply_to_bot

        if not direct_ping and not is_proactive_channel:
            return

        # Respect ignored_until before recording or spending tokens
        _, ignored = await self._get_checked_memory(guild.id, message.author.id)
        if ignored:
            return

        if not direct_ping:
            # Ambient helper inside proactive channels: append to rolling context first
            history = self._channel_history[channel_id]
            history.append(
                HistoryEntry(
                    role="user",
                    author_id=message.author.id,
                    author_name=message.author.display_name,
                    content=cleaned,
                    timestamp=time.time(),
                )
            )
            if not self._passes_proactive_prefilter(cleaned):
                return
            server_ctx = await self._build_server_context(guild)
            should_help = await self._check_proactive_help(
                guild=guild,
                channel_id=channel_id,
                history=history,
                server_ctx=server_ctx,
            )
            if not should_help:
                return
            self._proactive_cooldowns[channel_id] = time.time()
            append_flag = False
        else:
            append_flag = True

        reply_text: str | None = None
        async with message.channel.typing():
            try:
                reply_text, _ = await self._run_conversation(
                    guild=guild,
                    channel=message.channel,
                    channel_id=channel_id,
                    member=message.author,
                    user_text=cleaned,
                    append_history=append_flag,
                )
            except Exception:
                logger.exception("AI conversation error in guild=%s channel=%s", guild.id, channel_id)
                reply_text = None

        if not reply_text:
            if direct_ping and self.router.is_configured:
                _, now_ignored = await self._get_checked_memory(guild.id, message.author.id)
                if not now_ignored:
                    reply_text = "brain glitched for a sec, say that again?"
            if not reply_text:
                return
        if reply_text.strip().upper() == "NO_REPLY":
            return

        chunks = _split_chunks(reply_text)
        if not chunks:
            return

        try:
            await message.reply(
                chunks[0],
                mention_author=direct_ping,
                allowed_mentions=(
                    discord.AllowedMentions(replied_user=True)
                    if direct_ping
                    else discord.AllowedMentions.none()
                ),
            )
        except discord.HTTPException:
            return

        for extra in chunks[1:]:
            try:
                await message.channel.send(
                    extra, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                break

    # ------------------------------------------------------------------
    # Existing Entrypoints (/chat, /proactive, /activate, /disable) + Config
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="chat",
        description="Talk directly with Dhwani.",
    )
    @commands.guild_only()
    @app_commands.describe(message="What you want to say or ask Dhwani.")
    async def chat_cmd(
        self, ctx: commands.Context[DhwaniBot], *, message: str
    ) -> None:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            await send_error(ctx, "Server Only", "Use `/chat` inside a server.")
            return
        await ctx.defer()

        if not self.router.is_configured:
            await send_error(
                ctx,
                "AI Chat Not Configured",
                "No AI API key (`GEMINI_API_KEY`, `GROQ_API_KEY`, or `OPENROUTER_API_KEY`) is configured yet.",
            )
            return

        try:
            reply_text, _ = await self._run_conversation(
                guild=ctx.guild,
                channel=ctx.channel,
                channel_id=ctx.channel.id if ctx.channel else 0,
                member=ctx.author,
                user_text=message.strip(),
                append_history=True,
            )
        except Exception:
            logger.exception("AI /chat command error in guild=%s", ctx.guild.id)
            reply_text = None
        if reply_text is None:
            _, ignored = await self._get_checked_memory(ctx.guild.id, ctx.author.id)
            if ignored:
                await ctx.send(
                    "you're on timeout right now—chill for a bit first.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await ctx.send(
                    "brain lagged for a sec—try again in a moment.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            return

        for chunk in _split_chunks(reply_text):
            await ctx.send(chunk, allowed_mentions=discord.AllowedMentions.none())

    async def _require_chat_admin(
        self, target: discord.Interaction | commands.Context[DhwaniBot]
    ) -> bool:
        guild = target.guild
        user = target.user if isinstance(target, discord.Interaction) else target.author
        if guild is None:
            await send_error(target, "Server Only", "This command can only be used inside a server.")
            return False
        if not (
            is_server_admin_or_owner(guild, user)
            or await is_bot_admin(self.bot, guild, user)
            or await self.bot.is_owner(user)
        ):
            await send_error(target, "Permission Denied", "You are not allowed to use this command.")
            return False
        return True

    @app_commands.command(
        name="activate",
        description="Enable Dhwani's ambient proactive helper in a channel.",
    )
    @app_commands.guild_only()
    @app_commands.describe(channel="Text channel to enable (defaults to current channel).")
    async def activate_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not await self._require_chat_admin(interaction) or interaction.guild is None:
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await send_error(interaction, "Invalid Channel", "Select a standard server text channel.")
            return

        cfg = await self.bot.db.get_ai_guild_config(interaction.guild.id)
        updated = list(dict.fromkeys([*cfg.proactive_channels, target.id]))
        await self.bot.db.upsert_ai_guild_config(
            interaction.guild.id, proactive_channels=updated
        )
        await self.bot.db.add_chat_channel(interaction.guild.id, target.id)
        self._proactive_channels_by_guild[interaction.guild.id].add(target.id)
        await send_success(
            interaction,
            f"{e('dw_success')} Ambient AI Enabled",
            f"Dhwani will now assist when needed in {target.mention}.",
        )

    @app_commands.command(
        name="disable",
        description="Disable Dhwani's ambient proactive helper in a channel (pings/replies still work).",
    )
    @app_commands.guild_only()
    @app_commands.describe(channel="Text channel to disable (defaults to current channel).")
    async def disable_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not await self._require_chat_admin(interaction) or interaction.guild is None:
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await send_error(interaction, "Invalid Channel", "Select a standard server text channel.")
            return

        cfg = await self.bot.db.get_ai_guild_config(interaction.guild.id)
        updated = [cid for cid in cfg.proactive_channels if cid != target.id]
        await self.bot.db.upsert_ai_guild_config(
            interaction.guild.id, proactive_channels=updated
        )
        await self.bot.db.remove_chat_channel(interaction.guild.id, target.id)
        self._proactive_channels_by_guild[interaction.guild.id].discard(target.id)
        await send_neutral(
            interaction,
            "Ambient AI Disabled",
            f"Stopped ambient replies in {target.mention}. Direct `@mentions` and replies still work.",
        )

    @app_commands.command(
        name="proactive",
        description="Toggle Dhwani's proactive support helper in this server/channel (on/off).",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        mode="Turn proactive helper 'on' or 'off'.",
        channel="Optional channel to add/remove (defaults to current channel).",
    )
    async def proactive_cmd(
        self,
        interaction: discord.Interaction,
        mode: Literal["on", "off"],
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not await self._require_chat_admin(interaction) or interaction.guild is None:
            return

        enabled = mode.lower() == "on"
        await self.bot.db.set_proactive_enabled(interaction.guild.id, enabled)
        target = channel or interaction.channel
        if isinstance(target, discord.TextChannel):
            cfg = await self.bot.db.get_ai_guild_config(interaction.guild.id)
            if enabled:
                updated = list(dict.fromkeys([*cfg.proactive_channels, target.id]))
                self._proactive_channels_by_guild[interaction.guild.id].add(target.id)
                await self.bot.db.add_chat_channel(interaction.guild.id, target.id)
            else:
                updated = [cid for cid in cfg.proactive_channels if cid != target.id]
                self._proactive_channels_by_guild[interaction.guild.id].discard(target.id)
                await self.bot.db.remove_chat_channel(interaction.guild.id, target.id)
            await self.bot.db.upsert_ai_guild_config(
                interaction.guild.id, proactive_channels=updated
            )

        if enabled:
            ch_txt = f" in {target.mention}" if isinstance(target, discord.TextChannel) else ""
            await send_success(
                interaction,
                f"{e('dw_success')} Proactive Support Enabled",
                f"Dhwani will help stuck members proactively{ch_txt} without spamming.",
            )
        else:
            await send_neutral(
                interaction,
                "Proactive Support Disabled",
                "Disabled non-ping proactive helper replies.",
            )

    # ------------------------------------------------------------------
    # Admin Server Knowledge Config (?chatconfig / /chat-config)
    # ------------------------------------------------------------------

    @commands.hybrid_group(
        name="chat-config",
        aliases=["chatconfig", "aiconfig"],
        description="Configure Dhwani AI support channel, rules channel, lore, and self-assignable roles.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def chat_config_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        await self.chat_config_view(ctx)

    @chat_config_group.command(name="view", description="View Dhwani AI configuration for this server.")
    @commands.guild_only()
    async def chat_config_view(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_chat_admin(ctx) or ctx.guild is None:
            return
        cfg = await self.bot.db.get_ai_guild_config(ctx.guild.id)
        sup = f"<#{cfg.support_channel_id}>" if cfg.support_channel_id else "Not set"
        rul = f"<#{cfg.rules_channel_id}>" if cfg.rules_channel_id else "Not set"
        roles_txt = ", ".join(f"<@&{rid}>" for rid in cfg.assignable_role_ids) or "None"
        pro_txt = ", ".join(f"<#{cid}>" for cid in cfg.proactive_channels) or "None"
        await send_info(
            ctx,
            f"AI Config — {ctx.guild.name}",
            (
                f"**Support:** {sup} • **Rules:** {rul}\n"
                f"**Self-Roles:** {roles_txt}\n"
                f"**Proactive Channels:** {pro_txt}\n"
                f"**Lore:** {cfg.custom_lore or 'None'}"
            ),
        )

    @chat_config_group.command(name="support", description="Set the server support/ticket channel for Dhwani AI.")
    @commands.guild_only()
    async def chat_config_support(
        self, ctx: commands.Context[DhwaniBot], channel: discord.TextChannel
    ) -> None:
        if not await self._require_chat_admin(ctx) or ctx.guild is None:
            return
        await self.bot.db.upsert_ai_guild_config(ctx.guild.id, support_channel_id=channel.id)
        self._invalidate_guild_context(ctx.guild.id)
        await send_success(ctx, f"{e('dw_success')} Support Channel Set", f"AI support guides will link to {channel.mention}.")

    @chat_config_group.command(name="rules", description="Set the server rules channel for Dhwani AI.")
    @commands.guild_only()
    async def chat_config_rules(
        self, ctx: commands.Context[DhwaniBot], channel: discord.TextChannel
    ) -> None:
        if not await self._require_chat_admin(ctx) or ctx.guild is None:
            return
        await self.bot.db.upsert_ai_guild_config(ctx.guild.id, rules_channel_id=channel.id)
        self._invalidate_guild_context(ctx.guild.id)
        await send_success(ctx, f"{e('dw_success')} Rules Channel Set", f"AI will reference {channel.mention} for rules.")

    @chat_config_group.command(name="lore", description="Set custom server lore or notes for Dhwani AI.")
    @commands.guild_only()
    async def chat_config_lore(
        self, ctx: commands.Context[DhwaniBot], *, lore: str
    ) -> None:
        if not await self._require_chat_admin(ctx) or ctx.guild is None:
            return
        clean = lore.strip()[:800]
        await self.bot.db.upsert_ai_guild_config(ctx.guild.id, custom_lore=clean)
        self._invalidate_guild_context(ctx.guild.id)
        await send_success(ctx, f"{e('dw_success')} Server Lore Updated", "Updated Dhwani's custom server lore.")

    @chat_config_group.command(name="add-role", description="Allow Dhwani AI to self-assign a safe role after enquiry.")
    @commands.guild_only()
    async def chat_config_add_role(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_chat_admin(ctx) or ctx.guild is None:
            return
        ok, err = validate_assignable_role(ctx.guild, role)
        if not ok:
            await send_error(ctx, "Unsafe Role Rejected", err)
            return
        cfg = await self.bot.db.get_ai_guild_config(ctx.guild.id)
        updated = list(dict.fromkeys([*cfg.assignable_role_ids, role.id]))
        await self.bot.db.upsert_ai_guild_config(ctx.guild.id, assignable_role_ids=updated)
        self._invalidate_guild_context(ctx.guild.id)
        await send_success(ctx, f"{e('dw_success')} Approved AI Role", f"Dhwani can now assign {role.mention} after enquiry.")

    @chat_config_group.command(name="remove-role", description="Remove a role from Dhwani AI's self-assignable allowlist.")
    @commands.guild_only()
    async def chat_config_remove_role(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_chat_admin(ctx) or ctx.guild is None:
            return
        cfg = await self.bot.db.get_ai_guild_config(ctx.guild.id)
        updated = [rid for rid in cfg.assignable_role_ids if rid != role.id]
        await self.bot.db.upsert_ai_guild_config(ctx.guild.id, assignable_role_ids=updated)
        self._invalidate_guild_context(ctx.guild.id)
        await send_success(ctx, f"{e('dw_success')} Removed AI Role", f"Removed {role.mention} from AI self-assignable roles.")

    # ------------------------------------------------------------------
    # Admin AI Role Management (?ai roles / /ai roles)
    # ------------------------------------------------------------------

    async def _require_ai_role_manager(
        self, target: discord.Interaction | commands.Context[DhwaniBot]
    ) -> bool:
        guild = target.guild
        user = target.user if isinstance(target, discord.Interaction) else target.author
        if guild is None:
            await send_error(target, "Server Only", "This command can only be used inside a server.")
            return False
        perms = getattr(user, "guild_permissions", None)
        has_perm = bool(perms and (perms.manage_roles or perms.administrator))
        if not (
            has_perm
            or is_server_admin_or_owner(guild, user)
            or await self.bot.is_owner(user)
        ):
            await send_error(target, "Permission Denied", "You are not allowed to use this command.")
            return False
        return True

    @commands.hybrid_group(
        name="ai",
        description="Manage Dhwani AI settings for this server.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def ai_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_ai_role_manager(ctx):
            return
        await send_info(
            ctx,
            "Dhwani AI Settings",
            "Use `?ai roles <add|remove|list>` to manage AI-assignable roles.",
        )

    @ai_group.group(
        name="roles",
        description="Manage roles Dhwani AI is allowed to assign.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def ai_roles_group(self, ctx: commands.Context[DhwaniBot]) -> None:
        await self.ai_roles_list(ctx)

    @ai_roles_group.command(name="add", description="Allow Dhwani AI to assign a safe role.")
    @commands.guild_only()
    @app_commands.describe(role="Safe role Dhwani AI can assign to members.")
    async def ai_roles_add(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_ai_role_manager(ctx) or ctx.guild is None:
            return
        ok, err = validate_assignable_role(ctx.guild, role)
        if not ok:
            await send_error(ctx, "Unsafe Role Rejected", err)
            return
        cfg = await self.bot.db.get_ai_guild_config(ctx.guild.id)
        updated = list(dict.fromkeys([*cfg.assignable_role_ids, role.id]))
        await self.bot.db.upsert_ai_guild_config(ctx.guild.id, assignable_role_ids=updated)
        self._invalidate_guild_context(ctx.guild.id)
        await send_success(
            ctx,
            f"{e('dw_success')} AI Role Added",
            f"Dhwani AI can now assign {role.mention}.",
        )

    @ai_roles_group.command(name="remove", description="Remove a role from Dhwani AI's allowlist.")
    @commands.guild_only()
    @app_commands.describe(role="Role to remove from Dhwani AI's allowlist.")
    async def ai_roles_remove(
        self, ctx: commands.Context[DhwaniBot], role: discord.Role
    ) -> None:
        if not await self._require_ai_role_manager(ctx) or ctx.guild is None:
            return
        cfg = await self.bot.db.get_ai_guild_config(ctx.guild.id)
        updated = [rid for rid in cfg.assignable_role_ids if rid != role.id]
        await self.bot.db.upsert_ai_guild_config(ctx.guild.id, assignable_role_ids=updated)
        self._invalidate_guild_context(ctx.guild.id)
        await send_success(
            ctx,
            f"{e('dw_success')} AI Role Removed",
            f"Removed {role.mention} from Dhwani AI roles.",
        )

    @ai_roles_group.command(name="list", description="List roles Dhwani AI is allowed to assign.")
    @commands.guild_only()
    async def ai_roles_list(self, ctx: commands.Context[DhwaniBot]) -> None:
        if not await self._require_ai_role_manager(ctx) or ctx.guild is None:
            return
        cfg = await self.bot.db.get_ai_guild_config(ctx.guild.id)
        lines: list[str] = []
        for rid in cfg.assignable_role_ids:
            r = ctx.guild.get_role(rid)
            if r is not None:
                lines.append(f"• {r.mention} (`{r.id}`)")
        desc = (
            "\n".join(lines)
            if lines
            else "No AI-assignable roles configured. Use `?ai roles add @role`."
        )
        await send_info(ctx, f"AI Assignable Roles — {ctx.guild.name}", desc)


async def setup(bot: DhwaniBot) -> None:
    """Register AiChatCog with the bot."""
    await bot.add_cog(AiChatCog(bot))

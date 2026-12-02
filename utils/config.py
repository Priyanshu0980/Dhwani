"""Configuration loader and typed dataclasses for config.json."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"


class ConfigError(RuntimeError):
    """Raised when config.json cannot be loaded or is invalid."""


@dataclass(frozen=True, slots=True)
class RolesConfig:
    """Configuration for custom staff-managed perk roles."""

    allowed_staff_role_ids: tuple[int, ...] = ()
    perk_roles: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MusicConfig:
    """Configuration for the voice music player."""

    inactivity_timeout_seconds: int = 300
    max_queue_size: int = 100


@dataclass(frozen=True, slots=True)
class AIChatConfig:
    """Configuration for the conversational AI chatbot."""

    channel_ids: tuple[int, ...] = ()
    memory_limit: int = 10
    max_response_tokens: int = 220
    persona_file: str = "persona.txt"


@dataclass(frozen=True, slots=True)
class BotConfig:
    """Top-level bot configuration loaded from config.json."""

    server_name: str = "Shaanti Nivas"
    guild_id: int | None = None
    roles: RolesConfig = field(default_factory=RolesConfig)
    music: MusicConfig = field(default_factory=MusicConfig)
    ai_chat: AIChatConfig = field(default_factory=AIChatConfig)


def _to_int_tuple(raw: Any, field_name: str) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"Expected '{field_name}' to be a JSON array of IDs.")
    result: list[int] = []
    for item in raw:
        try:
            val = int(item)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"Invalid ID '{item}' in '{field_name}'.") from exc
        if val > 0:
            result.append(val)
    return tuple(result)


def _to_positive_int(raw: Any, default: int, field_name: str) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Expected '{field_name}' to be an integer.") from exc
    if value <= 0:
        raise ConfigError(f"Expected '{field_name}' to be greater than 0.")
    return value


def load_config(path: str | Path | None = None) -> BotConfig:
    """Load and validate configuration from config.json."""
    resolved_path = Path(
        path or os.getenv("CONFIG_PATH", "") or DEFAULT_CONFIG_PATH
    ).resolve()

    if not resolved_path.is_file():
        raise ConfigError(f"Configuration file not found: {resolved_path}")

    try:
        with resolved_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"Malformed JSON in {resolved_path}: {exc.msg} (line {exc.lineno})"
        ) from exc

    if not isinstance(raw, dict):
        raise ConfigError("Root of config.json must be a JSON object.")

    raw_guild_id = raw.get("guild_id")
    guild_id: int | None = None
    if raw_guild_id not in (None, 0, ""):
        try:
            guild_id = int(raw_guild_id)
        except (TypeError, ValueError) as exc:
            raise ConfigError("Invalid 'guild_id' in config.json.") from exc
        if guild_id <= 0:
            guild_id = None

    roles_section = raw.get("roles") or {}
    if not isinstance(roles_section, dict):
        raise ConfigError("'roles' section in config.json must be an object.")

    raw_perk_roles = roles_section.get("perk_roles") or {}
    if not isinstance(raw_perk_roles, dict):
        raise ConfigError("'roles.perk_roles' in config.json must be an object.")

    perk_roles: dict[str, int] = {}
    for label, role_id in raw_perk_roles.items():
        clean_label = str(label).strip()
        if not clean_label:
            continue
        try:
            perk_roles[clean_label] = int(role_id or 0)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"Invalid role ID for perk role '{clean_label}'."
            ) from exc

    roles_cfg = RolesConfig(
        allowed_staff_role_ids=_to_int_tuple(
            roles_section.get("allowed_staff_role_ids"),
            "roles.allowed_staff_role_ids",
        ),
        perk_roles=perk_roles,
    )

    music_section = raw.get("music") or {}
    if not isinstance(music_section, dict):
        raise ConfigError("'music' section in config.json must be an object.")

    music_cfg = MusicConfig(
        inactivity_timeout_seconds=_to_positive_int(
            music_section.get("inactivity_timeout_seconds"),
            300,
            "music.inactivity_timeout_seconds",
        ),
        max_queue_size=_to_positive_int(
            music_section.get("max_queue_size"),
            100,
            "music.max_queue_size",
        ),
    )

    ai_section = raw.get("ai_chat") or {}
    if not isinstance(ai_section, dict):
        raise ConfigError("'ai_chat' section in config.json must be an object.")

    persona_file = str(ai_section.get("persona_file") or "persona.txt").strip()

    ai_cfg = AIChatConfig(
        channel_ids=_to_int_tuple(
            ai_section.get("channel_ids"), "ai_chat.channel_ids"
        ),
        memory_limit=_to_positive_int(
            ai_section.get("memory_limit"), 10, "ai_chat.memory_limit"
        ),
        max_response_tokens=_to_positive_int(
            ai_section.get("max_response_tokens"),
            220,
            "ai_chat.max_response_tokens",
        ),
        persona_file=persona_file,
    )

    return BotConfig(
        server_name=str(raw.get("server_name") or "Shaanti Nivas").strip(),
        guild_id=guild_id,
        roles=roles_cfg,
        music=music_cfg,
        ai_chat=ai_cfg,
    )

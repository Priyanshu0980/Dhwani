"""Async SQLite persistence layer for per-guild Dhwani configuration and state."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import secrets
import sqlite3
import string
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, TypeVar

import aiosqlite

T = TypeVar("T")

logger = logging.getLogger("dhwani.database")

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "dhwani.db"
DEFAULT_PREFIX = "?"
MAX_CUSTOM_PREFIXES = 2  # Plus permanent '?' = 3 total max.
MAX_USER_MEMORY_FACTS = 8
MAX_AFK_PINGS_PER_SESSION = 25
DEFAULT_TEMPVC_NAME = "{user}'s VC"
DEFAULT_TEMPVC_LIMIT = 0
DEFAULT_TEMPVC_BITRATE = 64
MAX_TEMPVC_CREATORS = 3
DEFAULT_BOT_FEATURE_FLAGS: dict[str, bool] = {
    "waiting_room": False,
    "chat": False,
    "region": False,
}
_UNSET = object()

ID_ALPHABET = string.ascii_uppercase + string.digits
ID_LENGTH = 5
_ALLOWED_ID_TARGETS: dict[str, set[str]] = {
    "cases": {"case_id"},
    "chat_warnings": {"id"},
}


async def generate_unique_id(
    conn: aiosqlite.Connection,
    table: str,
    column: str,
    *,
    extra_checks: tuple[tuple[str, str], ...] = (),
) -> str:
    """Generate a unique 5-char uppercase alphanumeric ID guaranteed absent in table.column."""
    if column not in _ALLOWED_ID_TARGETS.get(table, set()):
        raise ValueError(f"Unsupported ID target: {table}.{column}")
    checks: list[tuple[str, str]] = [(table, column)]
    for t, c in extra_checks:
        if c not in _ALLOWED_ID_TARGETS.get(t, set()):
            raise ValueError(f"Unsupported ID target: {t}.{c}")
        if (t, c) != (table, column):
            checks.append((t, c))

    while True:
        candidate = "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH))
        collision = False
        for tbl, col in checks:
            async with conn.execute(
                f"SELECT 1 FROM {tbl} WHERE {col} = ? LIMIT 1",
                (candidate,),
            ) as cursor:
                if (await cursor.fetchone()) is not None:
                    collision = True
                    break
        if not collision:
            return candidate


@dataclass(frozen=True, slots=True)
class GuildBranding:
    """Per-guild custom branding settings."""

    guild_id: int
    accent_color: int | None = None
    bio: str | None = None


@dataclass(frozen=True, slots=True)
class GuildBrandingStyle:
    """Per-guild persisted Display Name Style font, effect, and hex colors."""

    guild_id: int
    font_id: int = 11
    effect_id: int = 1
    fcolor: str = "#FFFFFF"
    gcolor: str | None = None


@dataclass(frozen=True, slots=True)
class BoundRoleEntry:
    """Represents a Mod role or Binded role with its lowercase alias."""

    role_id: int
    bind_name: str


@dataclass(frozen=True, slots=True)
class AfkRecord:
    """Active AFK status for a user in a guild."""

    user_id: int
    reason: str
    since_ts: int


@dataclass(frozen=True, slots=True)
class AfkPingRecord:
    """Saved mention while a user was AFK."""

    pinger_id: int
    snippet: str
    channel_id: int
    jump_url: str
    pinged_at: int


@dataclass(frozen=True, slots=True)
class VcPunishmentRecord:
    """Persistent VC mute, deafen, or ban record for a guild member."""

    guild_id: int
    user_id: int
    type: str
    expires_at: int | None
    pending_revert: bool
    reason: str
    actor_id: int


@dataclass(frozen=True, slots=True)
class VcHistoryRecord:
    """Permanent audit entry for VC punishments (mute/unmute/deaf/undeaf/ban/unban/dc/bomb)."""

    id: int
    guild_id: int
    user_id: int
    action_type: str
    actor_id: int
    duration: str | None
    reason: str
    created_at: int


@dataclass(frozen=True, slots=True)
class ChatWarningRecord:
    """Persistent warning record for a guild member."""

    id: str
    guild_id: int
    user_id: int
    actor_id: int
    reason: str
    created_at: int
    active: bool


@dataclass(frozen=True, slots=True)
class CaseRecord:
    """Unified moderation case across Chat Mod and VC Mod."""

    case_id: str
    guild_id: int
    module: str
    action_type: str
    target_id: int
    actor_id: int
    duration: str | None
    reason: str
    created_at: int


@dataclass(frozen=True, slots=True)
class ActiveJailRecord:
    """Active jail record holding saved role IDs to restore on unjail/expiry."""

    guild_id: int
    user_id: int
    saved_role_ids: list[int]
    expires_at: int | None
    actor_id: int
    reason: str


@dataclass(frozen=True, slots=True)
class ActiveMuteRecord:
    """Active mute record persisted for timeout/role rejoin enforcement."""

    guild_id: int
    user_id: int
    expires_at: int
    actor_id: int
    reason: str


@dataclass(frozen=True, slots=True)
class GuildEventRecord:
    """Telemetry guild lifecycle/update event row."""

    id: int
    guild_id: int
    guild_name: str
    event_type: str
    details: str
    member_count: int
    created_at: str


@dataclass(frozen=True, slots=True)
class VcRoleEntry:
    """Per-guild voice auto-role binding."""

    guild_id: int
    target_type: Literal["humans", "bots"]
    role_id: int


@dataclass(frozen=True, slots=True)
class VanityRoleEntry:
    """Per-guild custom-status vanity auto-role binding."""

    guild_id: int
    role_id: int
    vanity_slug: str


@dataclass(frozen=True, slots=True)
class AiUserMemory:
    """Per-guild AI relationship state, strikes, mood, and personal facts for a user."""

    guild_id: int
    user_id: int
    affinity: int = 0
    strikes: int = 0
    ignored_until: float = 0.0
    last_mood: str = "neutral"
    facts: list[str] = field(default_factory=list)
    interaction_count: int = 0
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class AiGuildConfig:
    """Per-guild AI support, lore, self-assignable roles, and proactive channels."""

    guild_id: int
    support_channel_id: int | None = None
    rules_channel_id: int | None = None
    custom_lore: str = ""
    assignable_role_ids: list[int] = field(default_factory=list)
    proactive_channels: list[int] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ChatHistoryRecord:
    """Permanent audit entry for chat moderation actions."""

    id: int
    guild_id: int
    user_id: int
    action_type: str
    actor_id: int
    duration: str | None
    reason: str
    created_at: int


@dataclass(frozen=True, slots=True)
class TempVcConfig:
    """Per-guild TempVoice configuration."""

    guild_id: int
    creator_channel_id: int | None = None
    category_id: int | None = None
    default_name: str = DEFAULT_TEMPVC_NAME
    default_limit: int = DEFAULT_TEMPVC_LIMIT
    interface_channel_id: int | None = None
    interface_message_id: int | None = None
    log_channel_id: int | None = None


@dataclass(frozen=True, slots=True)
class TempVcCreator:
    """Configured Join-to-Create hub channel (max 3 per server)."""

    channel_id: int
    guild_id: int
    category_id: int | None = None
    fallback_category_id: int | None = None
    default_limit: int = DEFAULT_TEMPVC_LIMIT
    default_name: str = DEFAULT_TEMPVC_NAME
    bitrate_kbps: int = DEFAULT_TEMPVC_BITRATE


@dataclass(frozen=True, slots=True)
class ActiveTempVc:
    """Active Temporary Voice Channel tracked for lifecycle and permissions."""

    channel_id: int
    guild_id: int
    owner_id: int
    creator_channel_id: int | None = None
    waiting_channel_id: int | None = None
    interface_msg_id: int | None = None
    chat_enabled: bool = True
    privacy_mode: str = "unlock"
    is_locked: bool = False
    is_hidden: bool = False
    trusted_users: tuple[int, ...] = ()
    blocked_users: tuple[int, ...] = ()
    created_at: int = 0


@dataclass(frozen=True, slots=True)
class GuildSettings:
    """Snapshot of all persisted settings for a single Discord guild."""

    guild_id: int
    prefixes: list[str] = field(default_factory=lambda: [DEFAULT_PREFIX])
    bot_admins: list[int] = field(default_factory=list)
    management_roles: list[int] = field(default_factory=list)
    mod_roles: list[BoundRoleEntry] = field(default_factory=list)
    binded_roles: list[BoundRoleEntry] = field(default_factory=list)
    vc_mod_roles: list[int] = field(default_factory=list)
    chat_mod_roles: list[int] = field(default_factory=list)
    chat_channels: list[int] = field(default_factory=list)
    always_on_247: bool = False
    proactive_enabled: bool = False
    role_log_channel_id: int | None = None
    jail_role_id: int | None = None
    muted_role_id: int | None = None
    setup_complete: bool = False
    jail_channel_id: int | None = None
    punishment_log_channel_id: int | None = None
    mod_log_channel_id: int | None = None


class Database:
    """Manages guild-isolated settings, roles, AFK state, and memories in async SQLite."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw = db_path or os.getenv("DB_PATH", "").strip() or DEFAULT_DB_PATH
        self.db_path = Path(raw).resolve()
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._tx_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
            f"dhwani_db_tx_{id(self)}", default=0
        )
        self._prefix_cache: dict[int, list[str]] = {}
        self._branding_cache: dict[int, GuildBranding] = {}
        self._setup_complete_cache: dict[int, bool] = {}
        self._active_tempvc_ids: set[int] = set()
        self._tempvc_creator_ids: set[int] = set()
        self._feature_flags_cache: dict[str, bool] = dict(DEFAULT_BOT_FEATURE_FLAGS)

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database connection has not been initialized.")
        return self._conn

    @staticmethod
    def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg

    async def run_with_retry(
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        retries: int = 5,
        base_delay: float = 0.05,
    ) -> T:
        """Retry transient SQLite lock contention without dropping writes."""
        attempt = 0
        while True:
            try:
                return await operation()
            except sqlite3.OperationalError as exc:
                if attempt + 1 >= retries or not self._is_locked_error(exc):
                    raise
                delay = base_delay * (2**attempt)
                attempt += 1
                logger.warning(
                    "SQLite busy/locked (attempt %d/%d); retrying in %.2fs.",
                    attempt,
                    retries,
                    delay,
                )
                await asyncio.sleep(delay)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Serialize multi-step SQLite writes with commit/rollback guarantees."""
        depth = self._tx_depth.get()
        if depth > 0:
            yield self.conn
            return

        async with self._write_lock:
            token = self._tx_depth.set(depth + 1)
            try:
                yield self.conn
                await self.conn.commit()
            except BaseException:
                try:
                    await self.conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                self._tx_depth.reset(token)

    async def execute_write(
        self,
        fn: Callable[[aiosqlite.Connection], Awaitable[T]],
        *,
        retries: int = 5,
    ) -> T:
        """Run *fn(conn)* inside a serialized transaction with SQLite lock retry."""

        async def _op() -> T:
            async with self.transaction() as conn:
                return await fn(conn)

        return await self.run_with_retry(_op, retries=retries)

    async def connect(self) -> None:
        """Create data directory/database if needed and initialize schema."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path, timeout=30.0)
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._create_tables()
        await self._run_migrations()
        await self.preload_branding_cache()
        await self.preload_tempvc_cache()
        await self.preload_feature_flags_cache()
        logger.info("Dhwani database ready at %s.", self.db_path)

    async def close(self) -> None:
        """Close the SQLite database connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            self._prefix_cache.clear()
            self._branding_cache.clear()
            self._setup_complete_cache.clear()
            self._active_tempvc_ids.clear()
            self._tempvc_creator_ids.clear()
            self._feature_flags_cache = dict(DEFAULT_BOT_FEATURE_FLAGS)
            logger.info("Dhwani database connection closed.")

    async def _create_tables(self) -> None:
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS prefixes (
                guild_id   INTEGER NOT NULL,
                prefix     TEXT NOT NULL,
                is_primary INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, prefix)
            );

            CREATE TABLE IF NOT EXISTS bot_admins (
                guild_id INTEGER NOT NULL,
                user_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS management_roles (
                guild_id INTEGER NOT NULL,
                role_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS mod_roles (
                guild_id  INTEGER NOT NULL,
                role_id   INTEGER NOT NULL,
                bind_name TEXT NOT NULL COLLATE NOCASE,
                PRIMARY KEY (guild_id, role_id),
                UNIQUE (guild_id, bind_name)
            );

            CREATE TABLE IF NOT EXISTS binded_roles (
                guild_id  INTEGER NOT NULL,
                role_id   INTEGER NOT NULL,
                bind_name TEXT NOT NULL COLLATE NOCASE,
                PRIMARY KEY (guild_id, role_id),
                UNIQUE (guild_id, bind_name)
            );

            CREATE TABLE IF NOT EXISTS mod_role_permissions (
                guild_id       INTEGER NOT NULL,
                mod_role_id    INTEGER NOT NULL,
                binded_role_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, mod_role_id, binded_role_id)
            );

            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id                  INTEGER PRIMARY KEY,
                role_log_channel_id       INTEGER DEFAULT NULL,
                jail_role_id              INTEGER DEFAULT NULL,
                muted_role_id             INTEGER DEFAULT NULL,
                setup_complete            INTEGER NOT NULL DEFAULT 0,
                jail_channel_id           INTEGER DEFAULT NULL,
                punishment_log_channel_id INTEGER DEFAULT NULL,
                mod_log_channel_id        INTEGER DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS vc_mod_roles (
                guild_id INTEGER NOT NULL,
                role_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS chat_mod_roles (
                guild_id INTEGER NOT NULL,
                role_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS chat_channels (
                guild_id   INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            );

            CREATE TABLE IF NOT EXISTS music_settings (
                guild_id  INTEGER PRIMARY KEY,
                always_on INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS afk_users (
                guild_id INTEGER NOT NULL,
                user_id  INTEGER NOT NULL,
                reason   TEXT NOT NULL,
                since_ts INTEGER NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS afk_pings (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id       INTEGER NOT NULL,
                target_user_id INTEGER NOT NULL,
                pinger_id      INTEGER NOT NULL,
                snippet        TEXT NOT NULL,
                channel_id     INTEGER NOT NULL,
                jump_url       TEXT NOT NULL,
                pinged_at      INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_memories (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                fact       TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chat_settings (
                guild_id          INTEGER PRIMARY KEY,
                proactive_enabled INTEGER NOT NULL DEFAULT 0,
                last_proactive_at INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS guild_branding (
                guild_id     INTEGER PRIMARY KEY,
                accent_color INTEGER DEFAULT NULL,
                footer_text  TEXT DEFAULT NULL,
                bio          TEXT DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS guild_branding_style (
                guild_id  INTEGER PRIMARY KEY,
                font_id   INTEGER NOT NULL DEFAULT 11,
                effect_id INTEGER NOT NULL DEFAULT 1,
                fcolor    TEXT NOT NULL DEFAULT '#FFFFFF',
                gcolor    TEXT DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS vc_punishments (
                guild_id       INTEGER NOT NULL,
                user_id        INTEGER NOT NULL,
                type           TEXT NOT NULL CHECK (type IN ('mute', 'deaf', 'ban')),
                expires_at     INTEGER DEFAULT NULL,
                pending_revert INTEGER NOT NULL DEFAULT 0,
                reason         TEXT NOT NULL DEFAULT 'No reason provided',
                actor_id       INTEGER NOT NULL,
                PRIMARY KEY (guild_id, user_id, type)
            );

            CREATE TABLE IF NOT EXISTS vc_punishment_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id    INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                actor_id    INTEGER NOT NULL,
                duration    TEXT DEFAULT NULL,
                reason      TEXT NOT NULL,
                created_at  INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS vc_command_logs (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id     INTEGER NOT NULL,
                command_name TEXT NOT NULL,
                actor_id     INTEGER NOT NULL,
                target_id    INTEGER DEFAULT NULL,
                details      TEXT NOT NULL,
                created_at   INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chat_warnings (
                id         TEXT PRIMARY KEY,
                guild_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                actor_id   INTEGER NOT NULL,
                reason     TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                active     INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS cases (
                case_id     TEXT PRIMARY KEY,
                guild_id    INTEGER NOT NULL,
                module      TEXT NOT NULL,
                action_type TEXT NOT NULL,
                target_id   INTEGER NOT NULL,
                actor_id    INTEGER NOT NULL,
                duration    TEXT DEFAULT NULL,
                reason      TEXT NOT NULL,
                created_at  INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_cases_guild_target
                ON cases (guild_id, target_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_cases_guild_actor
                ON cases (guild_id, actor_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS tempvc_config (
                guild_id             INTEGER PRIMARY KEY,
                creator_channel_id   INTEGER DEFAULT NULL,
                category_id          INTEGER DEFAULT NULL,
                default_name         TEXT NOT NULL DEFAULT '{user}''s VC',
                default_limit        INTEGER NOT NULL DEFAULT 0,
                interface_channel_id INTEGER DEFAULT NULL,
                interface_message_id INTEGER DEFAULT NULL,
                log_channel_id       INTEGER DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS tempvc_creators (
                channel_id           INTEGER PRIMARY KEY,
                guild_id             INTEGER NOT NULL,
                category_id          INTEGER DEFAULT NULL,
                fallback_category_id INTEGER DEFAULT NULL,
                default_limit        INTEGER NOT NULL DEFAULT 0,
                default_name         TEXT NOT NULL DEFAULT '{user}''s VC',
                bitrate_kbps         INTEGER NOT NULL DEFAULT 64
            );

            CREATE INDEX IF NOT EXISTS idx_tempvc_creators_guild
                ON tempvc_creators (guild_id);

            CREATE TABLE IF NOT EXISTS active_tempvcs (
                channel_id         INTEGER PRIMARY KEY,
                guild_id           INTEGER NOT NULL,
                owner_id           INTEGER NOT NULL,
                creator_channel_id INTEGER DEFAULT NULL,
                waiting_channel_id INTEGER DEFAULT NULL,
                interface_msg_id   INTEGER DEFAULT NULL,
                chat_enabled       INTEGER NOT NULL DEFAULT 1,
                privacy_mode       TEXT NOT NULL DEFAULT 'unlock',
                is_locked          INTEGER NOT NULL DEFAULT 0,
                is_hidden          INTEGER NOT NULL DEFAULT 0,
                trusted_users      TEXT NOT NULL DEFAULT '[]',
                blocked_users      TEXT NOT NULL DEFAULT '[]',
                created_at         INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_active_tempvcs_guild
                ON active_tempvcs (guild_id);
            CREATE INDEX IF NOT EXISTS idx_active_tempvcs_waiting
                ON active_tempvcs (waiting_channel_id);

            CREATE TABLE IF NOT EXISTS bot_feature_flags (
                feature_name TEXT PRIMARY KEY,
                enabled      INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS active_jails (
                guild_id       INTEGER NOT NULL,
                user_id        INTEGER NOT NULL,
                saved_role_ids TEXT NOT NULL,
                expires_at     INTEGER DEFAULT NULL,
                actor_id       INTEGER NOT NULL,
                reason         TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS active_mutes (
                guild_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                actor_id   INTEGER NOT NULL,
                reason     TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS bot_settings (
                key   TEXT PRIMARY KEY,
                value TEXT DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS telemetry_guild_events (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id     INTEGER NOT NULL,
                guild_name   TEXT NOT NULL,
                event_type   TEXT NOT NULL,
                details      TEXT NOT NULL DEFAULT '',
                member_count INTEGER NOT NULL DEFAULT 0,
                created_at   TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_telemetry_guild_events_created
                ON telemetry_guild_events (id DESC);

            CREATE TABLE IF NOT EXISTS telemetry_daily_usage (
                date         TEXT NOT NULL,
                guild_id     INTEGER NOT NULL,
                command_name TEXT NOT NULL,
                count        INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (date, guild_id, command_name)
            );

            CREATE TABLE IF NOT EXISTS premium_guilds (
                guild_id   INTEGER PRIMARY KEY,
                tier       TEXT NOT NULL DEFAULT 'pro',
                expires_at TEXT DEFAULT NULL,
                granted_by INTEGER DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS guild_vcroles (
                guild_id    INTEGER NOT NULL,
                target_type TEXT NOT NULL,
                role_id     INTEGER NOT NULL,
                PRIMARY KEY (guild_id, target_type, role_id)
            );

            CREATE TABLE IF NOT EXISTS guild_tagroles (
                guild_id INTEGER NOT NULL,
                role_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS guild_vanityroles (
                guild_id    INTEGER NOT NULL,
                role_id     INTEGER NOT NULL,
                vanity_slug TEXT NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS ai_user_memory (
                guild_id          INTEGER NOT NULL,
                user_id           INTEGER NOT NULL,
                affinity          INTEGER NOT NULL DEFAULT 0,
                strikes           INTEGER NOT NULL DEFAULT 0,
                ignored_until     REAL NOT NULL DEFAULT 0,
                last_mood         TEXT NOT NULL DEFAULT 'neutral',
                facts_json        TEXT NOT NULL DEFAULT '[]',
                interaction_count INTEGER NOT NULL DEFAULT 0,
                updated_at        REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS ai_guild_config (
                guild_id                INTEGER PRIMARY KEY,
                support_channel_id      INTEGER DEFAULT NULL,
                rules_channel_id        INTEGER DEFAULT NULL,
                custom_lore             TEXT NOT NULL DEFAULT '',
                assignable_role_ids     TEXT NOT NULL DEFAULT '[]',
                proactive_channels_json TEXT NOT NULL DEFAULT '[]'
            );

            CREATE TABLE IF NOT EXISTS chat_punishment_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id    INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                actor_id    INTEGER NOT NULL,
                duration    TEXT DEFAULT NULL,
                reason      TEXT NOT NULL,
                created_at  INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_name_history (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                old_name   TEXT NOT NULL,
                new_name   TEXT NOT NULL,
                kind       TEXT NOT NULL,
                changed_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_user_name_history_lookup
                ON user_name_history (user_id, changed_at DESC);
            """
        )
        await self.conn.commit()

    async def _run_migrations(self) -> None:
        """Apply non-destructive migrations for existing databases."""
        async with self.conn.execute("PRAGMA table_info(bot_admins)") as cursor:
            bot_admin_cols = {row[1] for row in await cursor.fetchall()}
        if "target_type" in bot_admin_cols:
            logger.info("Migrating legacy bot_admins table to user_id schema.")
            await self.conn.executescript(
                """
                CREATE TABLE bot_admins_new (
                    guild_id INTEGER NOT NULL,
                    user_id  INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                );
                INSERT OR IGNORE INTO bot_admins_new (guild_id, user_id)
                SELECT guild_id, target_id FROM bot_admins WHERE target_type = 'user';
                DROP TABLE bot_admins;
                ALTER TABLE bot_admins_new RENAME TO bot_admins;
                """
            )

        # Migrate legacy perk_roles into binded_roles if present and binded_roles is empty.
        async with self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='perk_roles'"
        ) as cursor:
            has_legacy_perks = (await cursor.fetchone()) is not None
        if has_legacy_perks:
            async with self.conn.execute("SELECT COUNT(*) FROM binded_roles") as cursor:
                binded_count = int((await cursor.fetchone())[0])  # type: ignore[index]
            if binded_count == 0:
                await self.conn.execute(
                    """
                    INSERT OR IGNORE INTO binded_roles (guild_id, role_id, bind_name)
                    SELECT guild_id, role_id, LOWER(alias_name) FROM perk_roles
                    """
                )

        async with self.conn.execute("PRAGMA table_info(guild_settings)") as cursor:
            guild_settings_cols = {row[1] for row in await cursor.fetchall()}
        for col_name, col_def in (
            ("jail_role_id", "INTEGER DEFAULT NULL"),
            ("muted_role_id", "INTEGER DEFAULT NULL"),
            ("setup_complete", "INTEGER NOT NULL DEFAULT 0"),
            ("jail_channel_id", "INTEGER DEFAULT NULL"),
            ("punishment_log_channel_id", "INTEGER DEFAULT NULL"),
            ("mod_log_channel_id", "INTEGER DEFAULT NULL"),
        ):
            if col_name not in guild_settings_cols:
                await self.conn.execute(
                    f"ALTER TABLE guild_settings ADD COLUMN {col_name} {col_def}"
                )

        # Migrate legacy integer chat_warnings.id to 5-character TEXT PRIMARY KEY.
        async with self.conn.execute("PRAGMA table_info(chat_warnings)") as cursor:
            cw_info = {str(row[1]): str(row[2]).upper() for row in await cursor.fetchall()}
        if cw_info.get("id", "TEXT") != "TEXT":
            logger.info("Migrating chat_warnings.id from INTEGER to 5-char TEXT.")
            await self.conn.execute(
                """
                CREATE TABLE chat_warnings_new (
                    id         TEXT PRIMARY KEY,
                    guild_id   INTEGER NOT NULL,
                    user_id    INTEGER NOT NULL,
                    actor_id   INTEGER NOT NULL,
                    reason     TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    active     INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            async with self.conn.execute(
                "SELECT guild_id, user_id, actor_id, reason, created_at, active FROM chat_warnings ORDER BY id ASC"
            ) as cursor:
                legacy_rows = await cursor.fetchall()
            used_ids: set[str] = set()
            for r in legacy_rows:
                while True:
                    new_id = await generate_unique_id(
                        self.conn, "cases", "case_id"
                    )
                    if new_id not in used_ids:
                        used_ids.add(new_id)
                        break
                await self.conn.execute(
                    """
                    INSERT INTO chat_warnings_new (id, guild_id, user_id, actor_id, reason, created_at, active)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (new_id, r[0], r[1], r[2], r[3], r[4], r[5]),
                )
            await self.conn.execute("DROP TABLE chat_warnings")
            await self.conn.execute(
                "ALTER TABLE chat_warnings_new RENAME TO chat_warnings"
            )

        # Migrate tempvc_config & active_tempvcs columns safely and seed feature flags.
        async with self.conn.execute("PRAGMA table_info(tempvc_config)") as cursor:
            tvc_cfg_cols = {row[1] for row in await cursor.fetchall()}
        for col_name, col_def in (
            ("interface_channel_id", "INTEGER DEFAULT NULL"),
            ("interface_message_id", "INTEGER DEFAULT NULL"),
            ("log_channel_id", "INTEGER DEFAULT NULL"),
        ):
            if col_name not in tvc_cfg_cols:
                await self.conn.execute(
                    f"ALTER TABLE tempvc_config ADD COLUMN {col_name} {col_def}"
                )

        async with self.conn.execute("PRAGMA table_info(active_tempvcs)") as cursor:
            active_tvc_cols = {row[1] for row in await cursor.fetchall()}
        for col_name, col_def in (
            ("creator_channel_id", "INTEGER DEFAULT NULL"),
            ("interface_msg_id", "INTEGER DEFAULT NULL"),
            ("is_locked", "INTEGER NOT NULL DEFAULT 0"),
            ("is_hidden", "INTEGER NOT NULL DEFAULT 0"),
            ("trusted_users", "TEXT NOT NULL DEFAULT '[]'"),
            ("blocked_users", "TEXT NOT NULL DEFAULT '[]'"),
            ("created_at", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in active_tvc_cols:
                await self.conn.execute(
                    f"ALTER TABLE active_tempvcs ADD COLUMN {col_name} {col_def}"
                )

        # Backfill legacy tempvc_config.creator_channel_id entries into tempvc_creators.
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO tempvc_creators (
                channel_id, guild_id, category_id, fallback_category_id,
                default_limit, default_name, bitrate_kbps
            )
            SELECT
                creator_channel_id, guild_id, category_id, NULL,
                default_limit, default_name, 64
            FROM tempvc_config
            WHERE creator_channel_id IS NOT NULL
            """
        )

        for flag_name, flag_default in DEFAULT_BOT_FEATURE_FLAGS.items():
            await self.conn.execute(
                "INSERT OR IGNORE INTO bot_feature_flags (feature_name, enabled) VALUES (?, ?)",
                (flag_name, 1 if flag_default else 0),
            )

        await self.conn.commit()

    # ------------------------------------------------------------------
    # Dynamic Prefixes (permanent '?' + up to 2 custom prefixes = 3 max)
    # ------------------------------------------------------------------

    async def _ensure_default_prefix(self, guild_id: int) -> None:
        await self.conn.execute(
            "INSERT OR IGNORE INTO prefixes (guild_id, prefix, is_primary) VALUES (?, ?, 1)",
            (guild_id, DEFAULT_PREFIX),
        )
        await self.conn.commit()

    async def get_prefixes_ordered(self, guild_id: int) -> list[str]:
        """Return prefixes with default '?' first, followed by custom prefixes."""
        await self._ensure_default_prefix(guild_id)
        async with self.conn.execute(
            """
            SELECT prefix
            FROM prefixes
            WHERE guild_id = ?
            ORDER BY (prefix = ?) DESC, rowid ASC
            """,
            (guild_id, DEFAULT_PREFIX),
        ) as cursor:
            rows = await cursor.fetchall()
        return [str(row[0]) for row in rows] or [DEFAULT_PREFIX]

    async def get_prefixes(self, guild_id: int) -> list[str]:
        """Return prefixes sorted longest-first for accurate command matching."""
        cached = self._prefix_cache.get(guild_id)
        if cached is not None:
            return cached
        ordered = await self.get_prefixes_ordered(guild_id)
        sorted_longest = sorted(ordered, key=len, reverse=True)
        self._prefix_cache[guild_id] = sorted_longest
        return sorted_longest

    async def add_prefix(self, guild_id: int, new_prefix: str) -> tuple[bool, str]:
        ordered = await self.get_prefixes_ordered(guild_id)
        if new_prefix == DEFAULT_PREFIX or new_prefix in ordered:
            return False, f"Prefix `{new_prefix}` is already active for this server."
        custom_prefixes = [p for p in ordered if p != DEFAULT_PREFIX]
        if len(custom_prefixes) >= MAX_CUSTOM_PREFIXES:
            return (
                False,
                f"This server already has {MAX_CUSTOM_PREFIXES} custom prefixes (3 total including `{DEFAULT_PREFIX}`). Remove one first.",
            )

        await self.conn.execute(
            "INSERT INTO prefixes (guild_id, prefix, is_primary) VALUES (?, ?, 0)",
            (guild_id, new_prefix),
        )
        await self.conn.commit()
        self._prefix_cache.pop(guild_id, None)
        return True, f"Added custom prefix `{new_prefix}`."

    async def set_custom_prefix(
        self, guild_id: int, new_prefix: str
    ) -> tuple[bool, str]:
        await self._ensure_default_prefix(guild_id)
        await self.conn.execute(
            "DELETE FROM prefixes WHERE guild_id = ? AND prefix != ?",
            (guild_id, DEFAULT_PREFIX),
        )
        if new_prefix != DEFAULT_PREFIX:
            await self.conn.execute(
                "INSERT INTO prefixes (guild_id, prefix, is_primary) VALUES (?, ?, 0)",
                (guild_id, new_prefix),
            )
            msg = f"Custom prefix set to `{new_prefix}` (`{DEFAULT_PREFIX}` remains active)."
        else:
            msg = f"Cleared custom prefixes; `{DEFAULT_PREFIX}` remains active."

        await self.conn.commit()
        self._prefix_cache.pop(guild_id, None)
        return True, msg

    async def remove_prefix(self, guild_id: int, target_prefix: str) -> tuple[bool, str]:
        if target_prefix == DEFAULT_PREFIX:
            return False, 'The default "?" prefix cannot be removed.'

        ordered = await self.get_prefixes_ordered(guild_id)
        if target_prefix not in ordered:
            return False, f"Prefix `{target_prefix}` is not configured for this server."

        await self.conn.execute(
            "DELETE FROM prefixes WHERE guild_id = ? AND prefix = ?",
            (guild_id, target_prefix),
        )
        await self.conn.commit()
        self._prefix_cache.pop(guild_id, None)
        return True, f"Removed custom prefix `{target_prefix}`."

    # ------------------------------------------------------------------
    # Bot Admins (User IDs per guild)
    # ------------------------------------------------------------------

    async def toggle_bot_admin(self, guild_id: int, user_id: int) -> bool:
        """Toggle Bot Admin status for a user. Returns True if added."""
        if await self.is_bot_admin(guild_id, user_id):
            await self.remove_bot_admin(guild_id, user_id)
            return False
        await self.add_bot_admin(guild_id, user_id)
        return True

    async def add_bot_admin(self, guild_id: int, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "INSERT OR IGNORE INTO bot_admins (guild_id, user_id) VALUES (?, ?)",
            (guild_id, user_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def remove_bot_admin(self, guild_id: int, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM bot_admins WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_bot_admins(self, guild_id: int) -> list[int]:
        async with self.conn.execute(
            "SELECT user_id FROM bot_admins WHERE guild_id = ? ORDER BY user_id",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def is_bot_admin(self, guild_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM bot_admins WHERE guild_id = ? AND user_id = ? LIMIT 1",
            (guild_id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Management Roles
    # ------------------------------------------------------------------

    async def add_management_role(self, guild_id: int, role_id: int) -> bool:
        cursor = await self.conn.execute(
            "INSERT OR IGNORE INTO management_roles (guild_id, role_id) VALUES (?, ?)",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def remove_management_role(self, guild_id: int, role_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM management_roles WHERE guild_id = ? AND role_id = ?",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_management_roles(self, guild_id: int) -> list[int]:
        async with self.conn.execute(
            "SELECT role_id FROM management_roles WHERE guild_id = ? ORDER BY role_id",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def is_management_role(self, guild_id: int, role_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM management_roles WHERE guild_id = ? AND role_id = ? LIMIT 1",
            (guild_id, role_id),
        ) as cursor:
            return (await cursor.fetchone()) is not None

    # ------------------------------------------------------------------
    # Mod Roles, Binded Roles & Permissions Mapping
    # ------------------------------------------------------------------

    async def bind_name_owner(
        self, guild_id: int, bind_name: str
    ) -> tuple[str, int] | None:
        """Check if bind_name is used in mod_roles or binded_roles for this guild."""
        clean = bind_name.strip().lower()
        async with self.conn.execute(
            "SELECT role_id FROM mod_roles WHERE guild_id = ? AND bind_name = ? LIMIT 1",
            (guild_id, clean),
        ) as cursor:
            row = await cursor.fetchone()
        if row is not None:
            return "mod", int(row[0])

        async with self.conn.execute(
            "SELECT role_id FROM binded_roles WHERE guild_id = ? AND bind_name = ? LIMIT 1",
            (guild_id, clean),
        ) as cursor:
            row = await cursor.fetchone()
        if row is not None:
            return "binded", int(row[0])
        return None

    async def upsert_mod_role(
        self, guild_id: int, role_id: int, bind_name: str
    ) -> bool:
        """Register or update a Mod role and its lowercase bind_name. Returns True if newly created."""
        clean = bind_name.strip().lower()
        existing = await self.get_mod_role_by_id(guild_id, role_id)
        if existing is None:
            await self.conn.execute(
                "INSERT INTO mod_roles (guild_id, role_id, bind_name) VALUES (?, ?, ?)",
                (guild_id, role_id, clean),
            )
            await self.conn.commit()
            return True

        await self.conn.execute(
            "UPDATE mod_roles SET bind_name = ? WHERE guild_id = ? AND role_id = ?",
            (clean, guild_id, role_id),
        )
        await self.conn.commit()
        return False

    async def delete_mod_role(self, guild_id: int, role_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM mod_roles WHERE guild_id = ? AND role_id = ?",
            (guild_id, role_id),
        )
        await self.conn.execute(
            "DELETE FROM mod_role_permissions WHERE guild_id = ? AND mod_role_id = ?",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_mod_roles(self, guild_id: int) -> list[BoundRoleEntry]:
        async with self.conn.execute(
            """
            SELECT role_id, bind_name
            FROM mod_roles
            WHERE guild_id = ?
            ORDER BY bind_name COLLATE NOCASE
            """,
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [BoundRoleEntry(role_id=int(r[0]), bind_name=str(r[1])) for r in rows]

    async def get_mod_role_by_id(
        self, guild_id: int, role_id: int
    ) -> BoundRoleEntry | None:
        async with self.conn.execute(
            "SELECT role_id, bind_name FROM mod_roles WHERE guild_id = ? AND role_id = ? LIMIT 1",
            (guild_id, role_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return BoundRoleEntry(role_id=int(row[0]), bind_name=str(row[1]))

    async def get_mod_role_by_name(
        self, guild_id: int, bind_name: str
    ) -> BoundRoleEntry | None:
        clean = bind_name.strip().lower()
        async with self.conn.execute(
            "SELECT role_id, bind_name FROM mod_roles WHERE guild_id = ? AND bind_name = ? LIMIT 1",
            (guild_id, clean),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return BoundRoleEntry(role_id=int(row[0]), bind_name=str(row[1]))

    async def upsert_binded_role(
        self, guild_id: int, role_id: int, bind_name: str
    ) -> bool:
        """Bind or update an assignable role's bind_name. Returns True if newly created."""
        clean = bind_name.strip().lower()
        existing = await self.get_binded_role_by_id(guild_id, role_id)
        if existing is None:
            await self.conn.execute(
                "INSERT INTO binded_roles (guild_id, role_id, bind_name) VALUES (?, ?, ?)",
                (guild_id, role_id, clean),
            )
            await self.conn.commit()
            return True

        await self.conn.execute(
            "UPDATE binded_roles SET bind_name = ? WHERE guild_id = ? AND role_id = ?",
            (clean, guild_id, role_id),
        )
        await self.conn.commit()
        return False

    async def delete_binded_role(self, guild_id: int, role_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM binded_roles WHERE guild_id = ? AND role_id = ?",
            (guild_id, role_id),
        )
        await self.conn.execute(
            "DELETE FROM mod_role_permissions WHERE guild_id = ? AND binded_role_id = ?",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_binded_roles(self, guild_id: int) -> list[BoundRoleEntry]:
        async with self.conn.execute(
            """
            SELECT role_id, bind_name
            FROM binded_roles
            WHERE guild_id = ?
            ORDER BY bind_name COLLATE NOCASE
            """,
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [BoundRoleEntry(role_id=int(r[0]), bind_name=str(r[1])) for r in rows]

    async def get_binded_role_by_id(
        self, guild_id: int, role_id: int
    ) -> BoundRoleEntry | None:
        async with self.conn.execute(
            "SELECT role_id, bind_name FROM binded_roles WHERE guild_id = ? AND role_id = ? LIMIT 1",
            (guild_id, role_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return BoundRoleEntry(role_id=int(row[0]), bind_name=str(row[1]))

    async def get_binded_role_by_name(
        self, guild_id: int, bind_name: str
    ) -> BoundRoleEntry | None:
        clean = bind_name.strip().lower()
        async with self.conn.execute(
            "SELECT role_id, bind_name FROM binded_roles WHERE guild_id = ? AND bind_name = ? LIMIT 1",
            (guild_id, clean),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return BoundRoleEntry(role_id=int(row[0]), bind_name=str(row[1]))

    async def map_mod_permission(
        self, guild_id: int, mod_role_id: int, binded_role_id: int
    ) -> bool:
        cursor = await self.conn.execute(
            """
            INSERT OR IGNORE INTO mod_role_permissions (guild_id, mod_role_id, binded_role_id)
            VALUES (?, ?, ?)
            """,
            (guild_id, mod_role_id, binded_role_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def unmap_mod_permission(
        self, guild_id: int, mod_role_id: int, binded_role_id: int
    ) -> bool:
        cursor = await self.conn.execute(
            """
            DELETE FROM mod_role_permissions
            WHERE guild_id = ? AND mod_role_id = ? AND binded_role_id = ?
            """,
            (guild_id, mod_role_id, binded_role_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_mod_allowed_binded_roles(
        self, guild_id: int, mod_role_ids: set[int] | list[int]
    ) -> list[BoundRoleEntry]:
        ids = [int(rid) for rid in mod_role_ids]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        query = f"""
            SELECT DISTINCT b.role_id, b.bind_name
            FROM mod_role_permissions p
            JOIN binded_roles b
              ON b.guild_id = p.guild_id AND b.role_id = p.binded_role_id
            WHERE p.guild_id = ? AND p.mod_role_id IN ({placeholders})
            ORDER BY b.bind_name COLLATE NOCASE
        """
        async with self.conn.execute(query, (guild_id, *ids)) as cursor:
            rows = await cursor.fetchall()
        return [BoundRoleEntry(role_id=int(r[0]), bind_name=str(r[1])) for r in rows]

    # ------------------------------------------------------------------
    # Guild Settings (Role Log Channel Hook)
    # ------------------------------------------------------------------

    async def get_role_log_channel_id(self, guild_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT role_log_channel_id FROM guild_settings WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or row[0] is None:
            return None
        return int(row[0])

    async def set_role_log_channel_id(
        self, guild_id: int, channel_id: int | None
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO guild_settings (guild_id, role_log_channel_id)
            VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET role_log_channel_id = excluded.role_log_channel_id
            """,
            (guild_id, channel_id),
        )
        await self.conn.commit()

    async def get_jail_role_id(self, guild_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT jail_role_id FROM guild_settings WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or row[0] is None:
            return None
        return int(row[0])

    async def set_jail_role_id(
        self, guild_id: int, role_id: int | None
    ) -> None:
        await self._set_guild_setting_col(guild_id, "jail_role_id", role_id)

    async def get_muted_role_id(self, guild_id: int) -> int | None:
        return await self._get_guild_setting_col(guild_id, "muted_role_id")

    async def set_muted_role_id(
        self, guild_id: int, role_id: int | None
    ) -> None:
        await self._set_guild_setting_col(guild_id, "muted_role_id", role_id)

    async def _get_guild_setting_col(self, guild_id: int, column: str) -> int | None:
        if column not in {
            "role_log_channel_id",
            "jail_role_id",
            "muted_role_id",
            "setup_complete",
            "jail_channel_id",
            "punishment_log_channel_id",
            "mod_log_channel_id",
        }:
            raise ValueError(f"Unsupported guild_settings column: {column}")
        async with self.conn.execute(
            f"SELECT {column} FROM guild_settings WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or row[0] is None:
            return None
        return int(row[0])

    async def _set_guild_setting_col(
        self, guild_id: int, column: str, value: int | None
    ) -> None:
        if column not in {
            "role_log_channel_id",
            "jail_role_id",
            "muted_role_id",
            "setup_complete",
            "jail_channel_id",
            "punishment_log_channel_id",
            "mod_log_channel_id",
        }:
            raise ValueError(f"Unsupported guild_settings column: {column}")

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                f"""
                INSERT INTO guild_settings (guild_id, {column})
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET {column} = excluded.{column}
                """,
                (guild_id, value),
            )

        await self.execute_write(_write)

    async def is_setup_complete(self, guild_id: int) -> bool:
        if guild_id in self._setup_complete_cache:
            return self._setup_complete_cache[guild_id]
        val = await self._get_guild_setting_col(guild_id, "setup_complete")
        done = bool(val)
        self._setup_complete_cache[guild_id] = done
        return done

    async def set_setup_complete(self, guild_id: int, complete: bool) -> None:
        await self._set_guild_setting_col(
            guild_id, "setup_complete", 1 if complete else 0
        )
        self._setup_complete_cache[guild_id] = bool(complete)

    async def get_jail_channel_id(self, guild_id: int) -> int | None:
        return await self._get_guild_setting_col(guild_id, "jail_channel_id")

    async def set_jail_channel_id(
        self, guild_id: int, channel_id: int | None
    ) -> None:
        await self._set_guild_setting_col(guild_id, "jail_channel_id", channel_id)

    async def get_punishment_log_channel_id(self, guild_id: int) -> int | None:
        return await self._get_guild_setting_col(guild_id, "punishment_log_channel_id")

    async def set_punishment_log_channel_id(
        self, guild_id: int, channel_id: int | None
    ) -> None:
        await self._set_guild_setting_col(
            guild_id, "punishment_log_channel_id", channel_id
        )

    async def get_mod_log_channel_id(self, guild_id: int) -> int | None:
        return await self._get_guild_setting_col(guild_id, "mod_log_channel_id")

    async def set_mod_log_channel_id(
        self, guild_id: int, channel_id: int | None
    ) -> None:
        await self._set_guild_setting_col(guild_id, "mod_log_channel_id", channel_id)

    # ------------------------------------------------------------------
    # VC Mod & Chat Mod Role Tiers
    # ------------------------------------------------------------------

    async def _toggle_role_membership(
        self, table: str, guild_id: int, role_id: int
    ) -> bool:
        async with self.conn.execute(
            f"SELECT 1 FROM {table} WHERE guild_id = ? AND role_id = ? LIMIT 1",
            (guild_id, role_id),
        ) as cursor:
            exists = (await cursor.fetchone()) is not None

        if exists:
            await self.conn.execute(
                f"DELETE FROM {table} WHERE guild_id = ? AND role_id = ?",
                (guild_id, role_id),
            )
            await self.conn.commit()
            return False

        await self.conn.execute(
            f"INSERT INTO {table} (guild_id, role_id) VALUES (?, ?)",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return True

    async def _get_role_ids(self, table: str, guild_id: int) -> list[int]:
        async with self.conn.execute(
            f"SELECT role_id FROM {table} WHERE guild_id = ? ORDER BY role_id",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def toggle_vc_mod_role(self, guild_id: int, role_id: int) -> bool:
        """Toggle a VC Mod role. Returns True if added, False if removed."""
        return await self._toggle_role_membership("vc_mod_roles", guild_id, role_id)

    async def get_vc_mod_roles(self, guild_id: int) -> list[int]:
        return await self._get_role_ids("vc_mod_roles", guild_id)

    async def toggle_chat_mod_role(self, guild_id: int, role_id: int) -> bool:
        """Toggle a Chat Mod role. Returns True if added, False if removed."""
        return await self._toggle_role_membership("chat_mod_roles", guild_id, role_id)

    async def get_chat_mod_roles(self, guild_id: int) -> list[int]:
        return await self._get_role_ids("chat_mod_roles", guild_id)

    # ------------------------------------------------------------------
    # Activated AI Chat Channels
    # ------------------------------------------------------------------

    async def add_chat_channel(self, guild_id: int, channel_id: int) -> bool:
        cursor = await self.conn.execute(
            "INSERT OR IGNORE INTO chat_channels (guild_id, channel_id) VALUES (?, ?)",
            (guild_id, channel_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def remove_chat_channel(self, guild_id: int, channel_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM chat_channels WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_chat_channels(self, guild_id: int) -> list[int]:
        async with self.conn.execute(
            "SELECT channel_id FROM chat_channels WHERE guild_id = ? ORDER BY channel_id",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def get_all_chat_channels(self) -> list[tuple[int, int]]:
        async with self.conn.execute(
            "SELECT guild_id, channel_id FROM chat_channels"
        ) as cursor:
            rows = await cursor.fetchall()
        return [(int(r[0]), int(r[1])) for r in rows]

    async def is_chat_channel(self, guild_id: int, channel_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM chat_channels WHERE guild_id = ? AND channel_id = ? LIMIT 1",
            (guild_id, channel_id),
        ) as cursor:
            row = await cursor.fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # 24/7 Music Mode
    # ------------------------------------------------------------------

    async def is_247_enabled(self, guild_id: int) -> bool:
        async with self.conn.execute(
            "SELECT always_on FROM music_settings WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return bool(row and row[0] == 1)

    async def toggle_247(self, guild_id: int) -> bool:
        current = await self.is_247_enabled(guild_id)
        new_value = 0 if current else 1
        await self.conn.execute(
            """
            INSERT INTO music_settings (guild_id, always_on)
            VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET always_on = excluded.always_on
            """,
            (guild_id, new_value),
        )
        await self.conn.commit()
        return bool(new_value)

    # ------------------------------------------------------------------
    # AFK System
    # ------------------------------------------------------------------

    async def set_afk(
        self, guild_id: int, user_id: int, reason: str, since_ts: int | None = None
    ) -> int:
        ts = since_ts if since_ts is not None else int(time.time())
        await self.conn.execute(
            """
            INSERT INTO afk_users (guild_id, user_id, reason, since_ts)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                reason = excluded.reason,
                since_ts = excluded.since_ts
            """,
            (guild_id, user_id, reason, ts),
        )
        await self.conn.commit()
        return ts

    async def get_afk(self, guild_id: int, user_id: int) -> AfkRecord | None:
        async with self.conn.execute(
            "SELECT user_id, reason, since_ts FROM afk_users WHERE guild_id = ? AND user_id = ? LIMIT 1",
            (guild_id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return AfkRecord(user_id=int(row[0]), reason=str(row[1]), since_ts=int(row[2]))

    async def get_afk_user_ids(self, guild_id: int) -> set[int]:
        async with self.conn.execute(
            "SELECT user_id FROM afk_users WHERE guild_id = ?",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {int(row[0]) for row in rows}

    async def add_afk_ping(
        self,
        guild_id: int,
        target_user_id: int,
        pinger_id: int,
        snippet: str,
        channel_id: int,
        jump_url: str,
        pinged_at: int | None = None,
    ) -> None:
        async with self.conn.execute(
            "SELECT COUNT(*) FROM afk_pings WHERE guild_id = ? AND target_user_id = ?",
            (guild_id, target_user_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row and int(row[0]) >= MAX_AFK_PINGS_PER_SESSION:
            return

        ts = pinged_at if pinged_at is not None else int(time.time())
        await self.conn.execute(
            """
            INSERT INTO afk_pings (
                guild_id, target_user_id, pinger_id, snippet, channel_id, jump_url, pinged_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, target_user_id, pinger_id, snippet[:100], channel_id, jump_url, ts),
        )
        await self.conn.commit()

    async def pop_afk_with_pings(
        self, guild_id: int, user_id: int
    ) -> tuple[AfkRecord | None, list[AfkPingRecord]]:
        record = await self.get_afk(guild_id, user_id)
        if record is None:
            return None, []

        async with self.conn.execute(
            """
            SELECT pinger_id, snippet, channel_id, jump_url, pinged_at
            FROM afk_pings
            WHERE guild_id = ? AND target_user_id = ?
            ORDER BY id ASC
            """,
            (guild_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()

        pings = [
            AfkPingRecord(
                pinger_id=int(r[0]),
                snippet=str(r[1]),
                channel_id=int(r[2]),
                jump_url=str(r[3]),
                pinged_at=int(r[4]),
            )
            for r in rows
        ]

        await self.conn.execute(
            "DELETE FROM afk_users WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.execute(
            "DELETE FROM afk_pings WHERE guild_id = ? AND target_user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()
        return record, pings

    # ------------------------------------------------------------------
    # Per-User AI Memory & Proactive Chat Settings
    # ------------------------------------------------------------------

    async def get_user_facts(self, guild_id: int, user_id: int) -> list[str]:
        async with self.conn.execute(
            """
            SELECT fact
            FROM user_memories
            WHERE guild_id = ? AND user_id = ?
            ORDER BY updated_at ASC, id ASC
            """,
            (guild_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()
        return [str(row[0]) for row in rows]

    async def add_user_fact(
        self,
        guild_id: int,
        user_id: int,
        fact: str,
        max_facts: int = MAX_USER_MEMORY_FACTS,
    ) -> None:
        clean_fact = fact.strip()[:120]
        if not clean_fact:
            return
        now = int(time.time())

        async with self.conn.execute(
            """
            SELECT id, fact
            FROM user_memories
            WHERE guild_id = ? AND user_id = ?
            ORDER BY updated_at ASC, id ASC
            """,
            (guild_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()

        lower_new = clean_fact.lower()
        for row_id, existing_fact in rows:
            if str(existing_fact).strip().lower() == lower_new:
                await self.conn.execute(
                    "UPDATE user_memories SET updated_at = ? WHERE id = ?",
                    (now, int(row_id)),
                )
                await self.conn.commit()
                return

        await self.conn.execute(
            """
            INSERT INTO user_memories (guild_id, user_id, fact, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, user_id, clean_fact, now),
        )

        overflow = len(rows) + 1 - max_facts
        if overflow > 0:
            ids_to_delete = [int(r[0]) for r in rows[:overflow]]
            placeholders = ",".join("?" for _ in ids_to_delete)
            await self.conn.execute(
                f"DELETE FROM user_memories WHERE id IN ({placeholders})",
                ids_to_delete,
            )

        await self.conn.commit()

    async def is_proactive_enabled(self, guild_id: int) -> bool:
        async with self.conn.execute(
            "SELECT proactive_enabled FROM chat_settings WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return bool(row and row[0] == 1)

    async def set_proactive_enabled(self, guild_id: int, enabled: bool) -> None:
        val = 1 if enabled else 0
        await self.conn.execute(
            """
            INSERT INTO chat_settings (guild_id, proactive_enabled, last_proactive_at)
            VALUES (?, ?, 0)
            ON CONFLICT(guild_id) DO UPDATE SET proactive_enabled = excluded.proactive_enabled
            """,
            (guild_id, val),
        )
        await self.conn.commit()

    async def get_last_proactive_at(self, guild_id: int) -> int:
        async with self.conn.execute(
            "SELECT last_proactive_at FROM chat_settings WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def set_last_proactive_at(self, guild_id: int, ts: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO chat_settings (guild_id, proactive_enabled, last_proactive_at)
            VALUES (?, 0, ?)
            ON CONFLICT(guild_id) DO UPDATE SET last_proactive_at = excluded.last_proactive_at
            """,
            (guild_id, ts),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Per-Guild Custom Branding
    # ------------------------------------------------------------------

    def get_branding_cached(self, guild_id: int) -> GuildBranding | None:
        return self._branding_cache.get(guild_id)

    async def get_branding(self, guild_id: int) -> GuildBranding:
        cached = self._branding_cache.get(guild_id)
        if cached is not None:
            return cached
        async with self.conn.execute(
            "SELECT accent_color, bio FROM guild_branding WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        branding = (
            GuildBranding(
                guild_id=guild_id,
                accent_color=int(row[0]) if row[0] is not None else None,
                bio=str(row[1]) if row[1] is not None else None,
            )
            if row
            else GuildBranding(guild_id=guild_id)
        )
        self._branding_cache[guild_id] = branding
        return branding

    async def preload_branding_cache(self) -> None:
        async with self.conn.execute(
            "SELECT guild_id, accent_color, bio FROM guild_branding"
        ) as cursor:
            rows = await cursor.fetchall()
        for gid, color, bio in rows:
            guild_id = int(gid)
            self._branding_cache[guild_id] = GuildBranding(
                guild_id=guild_id,
                accent_color=int(color) if color is not None else None,
                bio=str(bio) if bio is not None else None,
            )

    async def set_branding_field(
        self,
        guild_id: int,
        *,
        accent_color: int | None | object = ...,
        bio: str | None | object = ...,
    ) -> GuildBranding:
        current = await self.get_branding(guild_id)
        new_color = (
            current.accent_color if accent_color is ... else accent_color  # type: ignore[assignment]
        )
        new_bio = current.bio if bio is ... else bio  # type: ignore[assignment]

        await self.conn.execute(
            """
            INSERT INTO guild_branding (guild_id, accent_color, footer_text, bio)
            VALUES (?, ?, NULL, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                accent_color = excluded.accent_color,
                footer_text = NULL,
                bio = excluded.bio
            """,
            (guild_id, new_color, new_bio),
        )
        await self.conn.commit()
        updated = GuildBranding(
            guild_id=guild_id,
            accent_color=new_color,  # type: ignore[arg-type]
            bio=new_bio,  # type: ignore[arg-type]
        )
        self._branding_cache[guild_id] = updated
        return updated

    async def reset_branding(self, guild_id: int) -> None:
        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "DELETE FROM guild_branding WHERE guild_id = ?", (guild_id,)
            )

        await self.execute_write(_write)
        self._branding_cache.pop(guild_id, None)

    async def get_branding_style(self, guild_id: int) -> GuildBrandingStyle:
        async with self.conn.execute(
            """
            SELECT font_id, effect_id, fcolor, gcolor
            FROM guild_branding_style
            WHERE guild_id = ?
            LIMIT 1
            """,
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return GuildBrandingStyle(guild_id=guild_id)
        return GuildBrandingStyle(
            guild_id=guild_id,
            font_id=int(row[0]) if row[0] is not None else 11,
            effect_id=int(row[1]) if row[1] is not None else 1,
            fcolor=str(row[2] or "#FFFFFF"),
            gcolor=str(row[3]) if row[3] is not None else None,
        )

    async def upsert_branding_style(
        self,
        guild_id: int,
        *,
        font_id: int | object = _UNSET,
        effect_id: int | object = _UNSET,
        fcolor: str | object = _UNSET,
        gcolor: str | None | object = _UNSET,
    ) -> GuildBrandingStyle:
        current = await self.get_branding_style(guild_id)
        new_font = current.font_id if font_id is _UNSET else int(font_id)  # type: ignore[arg-type]
        new_effect = current.effect_id if effect_id is _UNSET else int(effect_id)  # type: ignore[arg-type]
        new_fcolor = current.fcolor if fcolor is _UNSET else str(fcolor)
        new_gcolor: str | None = (
            current.gcolor if gcolor is _UNSET else (str(gcolor) if gcolor is not None else None)
        )

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO guild_branding_style (guild_id, font_id, effect_id, fcolor, gcolor)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    font_id   = excluded.font_id,
                    effect_id = excluded.effect_id,
                    fcolor    = excluded.fcolor,
                    gcolor    = excluded.gcolor
                """,
                (guild_id, new_font, new_effect, new_fcolor, new_gcolor),
            )

        await self.execute_write(_write)
        return GuildBrandingStyle(
            guild_id=guild_id,
            font_id=new_font,
            effect_id=new_effect,
            fcolor=new_fcolor,
            gcolor=new_gcolor,
        )

    async def reset_branding_style(self, guild_id: int) -> None:
        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "DELETE FROM guild_branding_style WHERE guild_id = ?", (guild_id,)
            )

        await self.execute_write(_write)

    # ------------------------------------------------------------------
    # Voice Channel Punishments (Mute / Deafen / Ban)
    # ------------------------------------------------------------------

    async def upsert_vc_punishment(
        self,
        guild_id: int,
        user_id: int,
        ptype: str,
        expires_at: int | None,
        reason: str,
        actor_id: int,
        *,
        pending_revert: int = 0,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO vc_punishments (
                guild_id, user_id, type, expires_at, pending_revert, reason, actor_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id, type) DO UPDATE SET
                expires_at = excluded.expires_at,
                pending_revert = excluded.pending_revert,
                reason = excluded.reason,
                actor_id = excluded.actor_id
            """,
            (guild_id, user_id, ptype, expires_at, pending_revert, reason, actor_id),
        )
        await self.conn.commit()

    async def get_vc_punishment(
        self, guild_id: int, user_id: int, ptype: str
    ) -> VcPunishmentRecord | None:
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, type, expires_at, pending_revert, reason, actor_id
            FROM vc_punishments
            WHERE guild_id = ? AND user_id = ? AND type = ?
            LIMIT 1
            """,
            (guild_id, user_id, ptype),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return VcPunishmentRecord(
            guild_id=int(row[0]),
            user_id=int(row[1]),
            type=str(row[2]),
            expires_at=int(row[3]) if row[3] is not None else None,
            pending_revert=bool(row[4]),
            reason=str(row[5]),
            actor_id=int(row[6]),
        )

    async def get_user_vc_punishments(
        self, guild_id: int, user_id: int
    ) -> list[VcPunishmentRecord]:
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, type, expires_at, pending_revert, reason, actor_id
            FROM vc_punishments
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            VcPunishmentRecord(
                guild_id=int(r[0]),
                user_id=int(r[1]),
                type=str(r[2]),
                expires_at=int(r[3]) if r[3] is not None else None,
                pending_revert=bool(r[4]),
                reason=str(r[5]),
                actor_id=int(r[6]),
            )
            for r in rows
        ]

    async def add_vc_punishment_history(
        self,
        guild_id: int,
        user_id: int,
        action_type: str,
        actor_id: int,
        duration: str | None,
        reason: str,
        created_at: int | None = None,
    ) -> None:
        ts = created_at if created_at is not None else int(time.time())
        await self.conn.execute(
            """
            INSERT INTO vc_punishment_history (
                guild_id, user_id, action_type, actor_id, duration, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, action_type, actor_id, duration, reason, ts),
        )
        await self.conn.commit()

    async def get_vc_punishment_history(
        self, guild_id: int, user_id: int, limit: int = 10
    ) -> list[VcHistoryRecord]:
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, action_type, actor_id, duration, reason, created_at
            FROM vc_punishment_history
            WHERE guild_id = ? AND user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (guild_id, user_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            VcHistoryRecord(
                id=int(r[0]),
                guild_id=int(r[1]),
                user_id=int(r[2]),
                action_type=str(r[3]),
                actor_id=int(r[4]),
                duration=str(r[5]) if r[5] is not None else None,
                reason=str(r[6]),
                created_at=int(r[7]),
            )
            for r in rows
        ]

    async def add_vc_command_log(
        self,
        guild_id: int,
        command_name: str,
        actor_id: int,
        target_id: int | None,
        details: str,
        created_at: int | None = None,
    ) -> None:
        ts = created_at if created_at is not None else int(time.time())
        await self.conn.execute(
            """
            INSERT INTO vc_command_logs (
                guild_id, command_name, actor_id, target_id, details, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (guild_id, command_name, actor_id, target_id, details, ts),
        )
        await self.conn.commit()

    async def delete_vc_punishment(
        self, guild_id: int, user_id: int, ptype: str
    ) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM vc_punishments WHERE guild_id = ? AND user_id = ? AND type = ?",
            (guild_id, user_id, ptype),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def mark_vc_punishment_pending_revert(
        self, guild_id: int, user_id: int, ptype: str
    ) -> None:
        await self.conn.execute(
            """
            UPDATE vc_punishments
            SET pending_revert = 1
            WHERE guild_id = ? AND user_id = ? AND type = ?
            """,
            (guild_id, user_id, ptype),
        )
        await self.conn.commit()

    async def get_expired_vc_punishments(
        self, now_ts: int
    ) -> list[VcPunishmentRecord]:
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, type, expires_at, pending_revert, reason, actor_id
            FROM vc_punishments
            WHERE expires_at IS NOT NULL AND expires_at <= ? AND pending_revert = 0
            """,
            (now_ts,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            VcPunishmentRecord(
                guild_id=int(r[0]),
                user_id=int(r[1]),
                type=str(r[2]),
                expires_at=int(r[3]) if r[3] is not None else None,
                pending_revert=bool(r[4]),
                reason=str(r[5]),
                actor_id=int(r[6]),
            )
            for r in rows
        ]

    async def add_vc_punishment_history(
        self,
        guild_id: int,
        user_id: int,
        action_type: str,
        actor_id: int,
        duration: str | None,
        reason: str,
        created_at: int | None = None,
    ) -> None:
        ts = created_at if created_at is not None else int(time.time())
        await self.conn.execute(
            """
            INSERT INTO vc_punishment_history (
                guild_id, user_id, action_type, actor_id, duration, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, action_type, actor_id, duration, reason, ts),
        )
        await self.conn.commit()

    async def get_vc_punishment_history(
        self, guild_id: int, user_id: int, limit: int = 10
    ) -> list[VcHistoryRecord]:
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, action_type, actor_id, duration, reason, created_at
            FROM vc_punishment_history
            WHERE guild_id = ? AND user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (guild_id, user_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            VcHistoryRecord(
                id=int(r[0]),
                guild_id=int(r[1]),
                user_id=int(r[2]),
                action_type=str(r[3]),
                actor_id=int(r[4]),
                duration=str(r[5]) if r[5] is not None else None,
                reason=str(r[6]),
                created_at=int(r[7]),
            )
            for r in rows
        ]

    async def add_vc_command_log(
        self,
        guild_id: int,
        command_name: str,
        actor_id: int,
        target_id: int | None,
        details: str,
        created_at: int | None = None,
    ) -> None:
        ts = created_at if created_at is not None else int(time.time())
        await self.conn.execute(
            """
            INSERT INTO vc_command_logs (
                guild_id, command_name, actor_id, target_id, details, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (guild_id, command_name, actor_id, target_id, details, ts),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Chat Moderation (Warnings, Active Jails, History)
    # ------------------------------------------------------------------

    async def generate_unique_id(
        self,
        table: str = "cases",
        column: str = "case_id",
        *,
        extra_checks: tuple[tuple[str, str], ...] = (),
    ) -> str:
        """Generate a unique 5-char uppercase alphanumeric ID on this database."""
        return await generate_unique_id(
            self.conn, table, column, extra_checks=extra_checks
        )

    async def add_chat_warning(
        self,
        guild_id: int,
        user_id: int,
        actor_id: int,
        reason: str,
        *,
        warn_id: str | None = None,
        created_at: int | None = None,
    ) -> str:
        ts = created_at if created_at is not None else int(time.time())
        resolved_id = (
            warn_id.strip().upper()
            if warn_id
            else await generate_unique_id(
                self.conn,
                "chat_warnings",
                "id",
                extra_checks=(("cases", "case_id"),),
            )
        )
        await self.conn.execute(
            """
            INSERT INTO chat_warnings (id, guild_id, user_id, actor_id, reason, created_at, active)
            VALUES (?, ?, ?, ?, ?, ?, 1)
            """,
            (resolved_id, guild_id, user_id, actor_id, reason, ts),
        )
        await self.conn.commit()
        return resolved_id

    async def deactivate_chat_warning(
        self, guild_id: int, user_id: int, warn_id: str
    ) -> ChatWarningRecord | None:
        clean_id = warn_id.strip().upper()
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, actor_id, reason, created_at, active
            FROM chat_warnings
            WHERE UPPER(id) = ? AND guild_id = ? AND user_id = ? AND active = 1
            LIMIT 1
            """,
            (clean_id, guild_id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None

        actual_id = str(row[0])
        await self.conn.execute(
            "UPDATE chat_warnings SET active = 0 WHERE id = ? AND guild_id = ? AND user_id = ?",
            (actual_id, guild_id, user_id),
        )
        await self.conn.commit()
        return ChatWarningRecord(
            id=actual_id,
            guild_id=int(row[1]),
            user_id=int(row[2]),
            actor_id=int(row[3]),
            reason=str(row[4]),
            created_at=int(row[5]),
            active=False,
        )

    async def get_active_chat_warnings(
        self, guild_id: int, user_id: int, limit: int = 150
    ) -> list[ChatWarningRecord]:
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, actor_id, reason, created_at, active
            FROM chat_warnings
            WHERE guild_id = ? AND user_id = ? AND active = 1
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (guild_id, user_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            ChatWarningRecord(
                id=str(r[0]),
                guild_id=int(r[1]),
                user_id=int(r[2]),
                actor_id=int(r[3]),
                reason=str(r[4]),
                created_at=int(r[5]),
                active=bool(r[6]),
            )
            for r in rows
        ]

    async def count_recent_active_warnings(
        self, guild_id: int, user_id: int, since_ts: int
    ) -> int:
        async with self.conn.execute(
            """
            SELECT COUNT(*)
            FROM chat_warnings
            WHERE guild_id = ? AND user_id = ? AND active = 1 AND created_at >= ?
            """,
            (guild_id, user_id, since_ts),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def upsert_active_jail(
        self,
        guild_id: int,
        user_id: int,
        saved_role_ids: list[int],
        expires_at: int | None,
        actor_id: int,
        reason: str,
    ) -> None:
        encoded = json.dumps([int(rid) for rid in saved_role_ids])

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO active_jails (guild_id, user_id, saved_role_ids, expires_at, actor_id, reason)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    saved_role_ids = excluded.saved_role_ids,
                    expires_at = excluded.expires_at,
                    actor_id = excluded.actor_id,
                    reason = excluded.reason
                """,
                (guild_id, user_id, encoded, expires_at, actor_id, reason),
            )

        await self.execute_write(_write)

    def _row_to_active_jail(self, r: aiosqlite.Row | tuple) -> ActiveJailRecord:
        try:
            parsed = json.loads(str(r[2]))
            role_ids = [int(x) for x in parsed if isinstance(x, int)]
        except (ValueError, TypeError):
            role_ids = []
        return ActiveJailRecord(
            guild_id=int(r[0]),
            user_id=int(r[1]),
            saved_role_ids=role_ids,
            expires_at=int(r[3]) if r[3] is not None else None,
            actor_id=int(r[4]),
            reason=str(r[5]),
        )

    async def get_active_jail(
        self, guild_id: int, user_id: int
    ) -> ActiveJailRecord | None:
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, saved_role_ids, expires_at, actor_id, reason
            FROM active_jails
            WHERE guild_id = ? AND user_id = ?
            LIMIT 1
            """,
            (guild_id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_active_jail(row) if row is not None else None

    async def delete_active_jail(
        self, guild_id: int, user_id: int
    ) -> ActiveJailRecord | None:
        async def _write(conn: aiosqlite.Connection) -> ActiveJailRecord | None:
            record = await self.get_active_jail(guild_id, user_id)
            if record is None:
                return None
            await conn.execute(
                "DELETE FROM active_jails WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            return record

        return await self.execute_write(_write)

    async def get_expired_active_jails(
        self, now_ts: int
    ) -> list[ActiveJailRecord]:
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, saved_role_ids, expires_at, actor_id, reason
            FROM active_jails
            WHERE expires_at IS NOT NULL AND expires_at <= ?
            """,
            (now_ts,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_active_jail(r) for r in rows]

    async def add_chat_punishment_history(
        self,
        guild_id: int,
        user_id: int,
        action_type: str,
        actor_id: int,
        duration: str | None,
        reason: str,
        created_at: int | None = None,
    ) -> None:
        ts = created_at if created_at is not None else int(time.time())
        await self.conn.execute(
            """
            INSERT INTO chat_punishment_history (
                guild_id, user_id, action_type, actor_id, duration, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, action_type, actor_id, duration, reason, ts),
        )
        await self.conn.commit()

    async def get_chat_punishment_history(
        self, guild_id: int, user_id: int, limit: int = 150
    ) -> list[ChatHistoryRecord]:
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, action_type, actor_id, duration, reason, created_at
            FROM chat_punishment_history
            WHERE guild_id = ? AND user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (guild_id, user_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            ChatHistoryRecord(
                id=int(r[0]),
                guild_id=int(r[1]),
                user_id=int(r[2]),
                action_type=str(r[3]),
                actor_id=int(r[4]),
                duration=str(r[5]) if r[5] is not None else None,
                reason=str(r[6]),
                created_at=int(r[7]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Unified Cases (?cases @user)
    # ------------------------------------------------------------------

    async def create_case(
        self,
        *,
        guild_id: int,
        module: str,
        action_type: str,
        target_id: int,
        actor_id: int,
        duration: str | None,
        reason: str,
        case_id: str | None = None,
        created_at: int | None = None,
    ) -> str:
        ts = created_at if created_at is not None else int(time.time())

        async def _write(conn: aiosqlite.Connection) -> str:
            resolved_id = (
                case_id.strip().upper()
                if case_id
                else await generate_unique_id(
                    conn,
                    "cases",
                    "case_id",
                    extra_checks=(("chat_warnings", "id"),),
                )
            )
            await conn.execute(
                """
                INSERT INTO cases (
                    case_id, guild_id, module, action_type, target_id, actor_id, duration, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    resolved_id,
                    guild_id,
                    module,
                    action_type,
                    target_id,
                    actor_id,
                    duration,
                    reason,
                    ts,
                ),
            )
            return resolved_id

        return await self.execute_write(_write)

    async def get_user_cases(
        self,
        guild_id: int,
        user_id: int,
        *,
        role_filter: Literal["all", "received", "issued"] = "all",
        limit: int = 150,
    ) -> list[CaseRecord]:
        if role_filter == "received":
            where_clause = "guild_id = ? AND target_id = ?"
            params: tuple[int, ...] = (guild_id, user_id, limit)
        elif role_filter == "issued":
            where_clause = "guild_id = ? AND actor_id = ?"
            params = (guild_id, user_id, limit)
        else:
            where_clause = "guild_id = ? AND (target_id = ? OR actor_id = ?)"
            params = (guild_id, user_id, user_id, limit)

        async with self.conn.execute(
            f"""
            SELECT case_id, guild_id, module, action_type, target_id, actor_id, duration, reason, created_at
            FROM cases
            WHERE {where_clause}
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            params,
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            CaseRecord(
                case_id=str(r[0]),
                guild_id=int(r[1]),
                module=str(r[2]),
                action_type=str(r[3]),
                target_id=int(r[4]),
                actor_id=int(r[5]),
                duration=str(r[6]) if r[6] is not None else None,
                reason=str(r[7]),
                created_at=int(r[8]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # TempVoice Config & Active Channel State
    # ------------------------------------------------------------------

    async def ensure_tempvc_tables(self) -> None:
        """Ensure TempVoice tables and indexes exist and warm the channel ID cache."""
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tempvc_config (
                guild_id             INTEGER PRIMARY KEY,
                creator_channel_id   INTEGER DEFAULT NULL,
                category_id          INTEGER DEFAULT NULL,
                default_name         TEXT NOT NULL DEFAULT '{user}''s VC',
                default_limit        INTEGER NOT NULL DEFAULT 0,
                interface_channel_id INTEGER DEFAULT NULL,
                interface_message_id INTEGER DEFAULT NULL,
                log_channel_id       INTEGER DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS tempvc_creators (
                channel_id           INTEGER PRIMARY KEY,
                guild_id             INTEGER NOT NULL,
                category_id          INTEGER DEFAULT NULL,
                fallback_category_id INTEGER DEFAULT NULL,
                default_limit        INTEGER NOT NULL DEFAULT 0,
                default_name         TEXT NOT NULL DEFAULT '{user}''s VC',
                bitrate_kbps         INTEGER NOT NULL DEFAULT 64
            );

            CREATE INDEX IF NOT EXISTS idx_tempvc_creators_guild
                ON tempvc_creators (guild_id);

            CREATE TABLE IF NOT EXISTS active_tempvcs (
                channel_id         INTEGER PRIMARY KEY,
                guild_id           INTEGER NOT NULL,
                owner_id           INTEGER NOT NULL,
                creator_channel_id INTEGER DEFAULT NULL,
                waiting_channel_id INTEGER DEFAULT NULL,
                interface_msg_id   INTEGER DEFAULT NULL,
                chat_enabled       INTEGER NOT NULL DEFAULT 1,
                privacy_mode       TEXT NOT NULL DEFAULT 'unlock',
                is_locked          INTEGER NOT NULL DEFAULT 0,
                is_hidden          INTEGER NOT NULL DEFAULT 0,
                trusted_users      TEXT NOT NULL DEFAULT '[]',
                blocked_users      TEXT NOT NULL DEFAULT '[]',
                created_at         INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_active_tempvcs_guild
                ON active_tempvcs (guild_id);
            CREATE INDEX IF NOT EXISTS idx_active_tempvcs_waiting
                ON active_tempvcs (waiting_channel_id);

            CREATE TABLE IF NOT EXISTS bot_feature_flags (
                feature_name TEXT PRIMARY KEY,
                enabled      INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        await self.conn.commit()
        await self.preload_tempvc_cache()
        await self.preload_feature_flags_cache()

    async def preload_feature_flags_cache(self) -> None:
        """Seed default global bot feature flags and cache them in memory."""
        for flag_name, flag_default in DEFAULT_BOT_FEATURE_FLAGS.items():
            await self.conn.execute(
                "INSERT OR IGNORE INTO bot_feature_flags (feature_name, enabled) VALUES (?, ?)",
                (flag_name, 1 if flag_default else 0),
            )
        await self.conn.commit()
        async with self.conn.execute(
            "SELECT feature_name, enabled FROM bot_feature_flags"
        ) as cursor:
            rows = await cursor.fetchall()
        flags = dict(DEFAULT_BOT_FEATURE_FLAGS)
        for name, enabled in rows:
            flags[str(name)] = bool(enabled)
        self._feature_flags_cache = flags

    async def get_bot_feature_flags(self) -> dict[str, bool]:
        if not self._feature_flags_cache:
            await self.preload_feature_flags_cache()
        return dict(self._feature_flags_cache)

    def is_bot_feature_enabled(self, feature_name: str) -> bool:
        return bool(self._feature_flags_cache.get(feature_name, False))

    async def set_bot_feature_flag(
        self, feature_name: str, enabled: bool
    ) -> dict[str, bool]:
        clean = feature_name.strip().lower()
        await self.conn.execute(
            """
            INSERT INTO bot_feature_flags (feature_name, enabled)
            VALUES (?, ?)
            ON CONFLICT(feature_name) DO UPDATE SET enabled = excluded.enabled
            """,
            (clean, 1 if enabled else 0),
        )
        await self.conn.commit()
        self._feature_flags_cache[clean] = enabled
        return dict(self._feature_flags_cache)

    async def preload_tempvc_cache(self) -> None:
        """Load all active main, waiting, and creator TempVoice channel IDs into memory."""
        async with self.conn.execute(
            "SELECT channel_id, waiting_channel_id FROM active_tempvcs"
        ) as cursor:
            rows = await cursor.fetchall()
        ids: set[int] = set()
        for cid, wid in rows:
            ids.add(int(cid))
            if wid is not None:
                ids.add(int(wid))
        self._active_tempvc_ids = ids

        async with self.conn.execute("SELECT channel_id FROM tempvc_creators") as cursor:
            creator_rows = await cursor.fetchall()
        self._tempvc_creator_ids = {int(r[0]) for r in creator_rows}

    def is_tempvc_channel_cached(self, channel_id: int) -> bool:
        """Synchronously check whether channel_id belongs to active_tempvcs."""
        return channel_id in self._active_tempvc_ids

    def is_tempvc_creator_cached(self, channel_id: int) -> bool:
        """Synchronously check whether channel_id is a registered creator hub."""
        return channel_id in self._tempvc_creator_ids

    async def is_tempvc_channel(self, channel_id: int) -> bool:
        """Check whether channel_id is an active TempVoice or linked waiting room."""
        if channel_id in self._active_tempvc_ids:
            return True
        async with self.conn.execute(
            "SELECT 1 FROM active_tempvcs WHERE channel_id = ? OR waiting_channel_id = ? LIMIT 1",
            (channel_id, channel_id),
        ) as cursor:
            found = (await cursor.fetchone()) is not None
        if found:
            self._active_tempvc_ids.add(channel_id)
        return found

    async def get_tempvc_config(self, guild_id: int) -> TempVcConfig | None:
        async with self.conn.execute(
            """
            SELECT
                guild_id, creator_channel_id, category_id, default_name,
                default_limit, interface_channel_id, interface_message_id, log_channel_id
            FROM tempvc_config
            WHERE guild_id = ?
            """,
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return TempVcConfig(
            guild_id=int(row[0]),
            creator_channel_id=int(row[1]) if row[1] is not None else None,
            category_id=int(row[2]) if row[2] is not None else None,
            default_name=str(row[3]) if row[3] else DEFAULT_TEMPVC_NAME,
            default_limit=int(row[4]) if row[4] is not None else DEFAULT_TEMPVC_LIMIT,
            interface_channel_id=int(row[5]) if row[5] is not None else None,
            interface_message_id=int(row[6]) if row[6] is not None else None,
            log_channel_id=int(row[7]) if row[7] is not None else None,
        )

    async def set_tempvc_config(
        self,
        guild_id: int,
        *,
        creator_channel_id: int | None | object = _UNSET,
        category_id: int | None | object = _UNSET,
        default_name: str | None = None,
        default_limit: int | None = None,
        interface_channel_id: int | None | object = _UNSET,
        interface_message_id: int | None | object = _UNSET,
        log_channel_id: int | None | object = _UNSET,
    ) -> TempVcConfig:
        existing = await self.get_tempvc_config(guild_id)
        resolved_creator = (
            existing.creator_channel_id if existing else None
        ) if creator_channel_id is _UNSET else creator_channel_id
        resolved_category = (
            existing.category_id if existing else None
        ) if category_id is _UNSET else category_id
        resolved_name = (
            default_name
            if default_name is not None
            else (existing.default_name if existing else DEFAULT_TEMPVC_NAME)
        )
        resolved_limit = (
            default_limit
            if default_limit is not None
            else (existing.default_limit if existing else DEFAULT_TEMPVC_LIMIT)
        )
        resolved_iface = (
            existing.interface_channel_id if existing else None
        ) if interface_channel_id is _UNSET else interface_channel_id
        resolved_iface_msg = (
            existing.interface_message_id if existing else None
        ) if interface_message_id is _UNSET else interface_message_id
        resolved_log = (
            existing.log_channel_id if existing else None
        ) if log_channel_id is _UNSET else log_channel_id

        async def _write(conn: aiosqlite.Connection) -> TempVcConfig:
            await conn.execute(
                """
                INSERT INTO tempvc_config (
                    guild_id, creator_channel_id, category_id, default_name, default_limit,
                    interface_channel_id, interface_message_id, log_channel_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    creator_channel_id   = excluded.creator_channel_id,
                    category_id          = excluded.category_id,
                    default_name         = excluded.default_name,
                    default_limit        = excluded.default_limit,
                    interface_channel_id = excluded.interface_channel_id,
                    interface_message_id = excluded.interface_message_id,
                    log_channel_id       = excluded.log_channel_id
                """,
                (
                    guild_id,
                    resolved_creator,
                    resolved_category,
                    resolved_name,
                    resolved_limit,
                    resolved_iface,
                    resolved_iface_msg,
                    resolved_log,
                ),
            )
            return TempVcConfig(
                guild_id=guild_id,
                creator_channel_id=int(resolved_creator) if resolved_creator is not None else None,  # type: ignore[arg-type]
                category_id=int(resolved_category) if resolved_category is not None else None,  # type: ignore[arg-type]
                default_name=resolved_name,
                default_limit=resolved_limit,
                interface_channel_id=int(resolved_iface) if resolved_iface is not None else None,  # type: ignore[arg-type]
                interface_message_id=int(resolved_iface_msg) if resolved_iface_msg is not None else None,  # type: ignore[arg-type]
                log_channel_id=int(resolved_log) if resolved_log is not None else None,  # type: ignore[arg-type]
            )

        return await self.execute_write(_write)

    @staticmethod
    def _row_to_creator(row: tuple) -> TempVcCreator:
        return TempVcCreator(
            channel_id=int(row[0]),
            guild_id=int(row[1]),
            category_id=int(row[2]) if row[2] is not None else None,
            fallback_category_id=int(row[3]) if row[3] is not None else None,
            default_limit=int(row[4]) if row[4] is not None else DEFAULT_TEMPVC_LIMIT,
            default_name=str(row[5]) if row[5] else DEFAULT_TEMPVC_NAME,
            bitrate_kbps=int(row[6]) if row[6] is not None else DEFAULT_TEMPVC_BITRATE,
        )

    async def get_tempvc_creators(self, guild_id: int) -> list[TempVcCreator]:
        async with self.conn.execute(
            """
            SELECT channel_id, guild_id, category_id, fallback_category_id,
                   default_limit, default_name, bitrate_kbps
            FROM tempvc_creators
            WHERE guild_id = ?
            ORDER BY rowid ASC
            """,
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_creator(r) for r in rows]

    async def get_tempvc_creator(self, channel_id: int) -> TempVcCreator | None:
        async with self.conn.execute(
            """
            SELECT channel_id, guild_id, category_id, fallback_category_id,
                   default_limit, default_name, bitrate_kbps
            FROM tempvc_creators
            WHERE channel_id = ?
            """,
            (channel_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_creator(row) if row else None

    async def upsert_tempvc_creator(
        self,
        *,
        channel_id: int,
        guild_id: int,
        category_id: int | None = None,
        fallback_category_id: int | None = None,
        default_limit: int = DEFAULT_TEMPVC_LIMIT,
        default_name: str = DEFAULT_TEMPVC_NAME,
        bitrate_kbps: int = DEFAULT_TEMPVC_BITRATE,
    ) -> TempVcCreator:
        async def _write(conn: aiosqlite.Connection) -> TempVcCreator:
            await conn.execute(
                """
                INSERT INTO tempvc_creators (
                    channel_id, guild_id, category_id, fallback_category_id,
                    default_limit, default_name, bitrate_kbps
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    guild_id             = excluded.guild_id,
                    category_id          = excluded.category_id,
                    fallback_category_id = excluded.fallback_category_id,
                    default_limit        = excluded.default_limit,
                    default_name         = excluded.default_name,
                    bitrate_kbps         = excluded.bitrate_kbps
                """,
                (
                    channel_id,
                    guild_id,
                    category_id,
                    fallback_category_id,
                    default_limit,
                    default_name,
                    bitrate_kbps,
                ),
            )
            return TempVcCreator(
                channel_id=channel_id,
                guild_id=guild_id,
                category_id=category_id,
                fallback_category_id=fallback_category_id,
                default_limit=default_limit,
                default_name=default_name,
                bitrate_kbps=bitrate_kbps,
            )

        rec = await self.execute_write(_write)
        await self.preload_tempvc_cache()
        return rec

    async def delete_tempvc_creator(self, channel_id: int) -> bool:
        async def _write(conn: aiosqlite.Connection) -> bool:
            cursor = await conn.execute(
                "DELETE FROM tempvc_creators WHERE channel_id = ?",
                (channel_id,),
            )
            await conn.execute(
                "UPDATE tempvc_config SET creator_channel_id = NULL WHERE creator_channel_id = ?",
                (channel_id,),
            )
            return (cursor.rowcount or 0) > 0

        deleted = await self.execute_write(_write)
        await self.preload_tempvc_cache()
        return deleted

    async def prune_deleted_tempvc_creators(
        self, guild_id: int, live_channel_ids: set[int]
    ) -> list[int]:
        creators = await self.get_tempvc_creators(guild_id)
        stale = [c.channel_id for c in creators if c.channel_id not in live_channel_ids]
        if stale:
            async def _write(conn: aiosqlite.Connection) -> None:
                for cid in stale:
                    await conn.execute(
                        "DELETE FROM tempvc_creators WHERE channel_id = ?",
                        (cid,),
                    )

            await self.execute_write(_write)
            await self.preload_tempvc_cache()
        return stale

    async def disable_tempvc(self, guild_id: int) -> bool:
        creators = await self.get_tempvc_creators(guild_id)
        existing = await self.get_tempvc_config(guild_id)
        if not creators and (existing is None or existing.creator_channel_id is None):
            return False
        await self.conn.execute(
            "DELETE FROM tempvc_creators WHERE guild_id = ?",
            (guild_id,),
        )
        await self.conn.execute(
            "UPDATE tempvc_config SET creator_channel_id = NULL WHERE guild_id = ?",
            (guild_id,),
        )
        await self.conn.commit()
        await self.preload_tempvc_cache()
        return True

    @staticmethod
    def _decode_id_tuple(raw: str | None) -> tuple[int, ...]:
        if not raw:
            return ()
        try:
            loaded = json.loads(raw)
        except Exception:
            return ()
        if not isinstance(loaded, list):
            return ()
        out: list[int] = []
        for item in loaded:
            try:
                out.append(int(item))
            except (TypeError, ValueError):
                continue
        return tuple(out)

    @classmethod
    def _row_to_active_tempvc(cls, row: tuple) -> ActiveTempVc:
        return ActiveTempVc(
            channel_id=int(row[0]),
            guild_id=int(row[1]),
            owner_id=int(row[2]),
            creator_channel_id=int(row[3]) if row[3] is not None else None,
            waiting_channel_id=int(row[4]) if row[4] is not None else None,
            interface_msg_id=int(row[5]) if row[5] is not None else None,
            chat_enabled=bool(row[6]),
            privacy_mode=str(row[7] or "unlock"),
            is_locked=bool(row[8]),
            is_hidden=bool(row[9]),
            trusted_users=cls._decode_id_tuple(row[10]),
            blocked_users=cls._decode_id_tuple(row[11]),
            created_at=int(row[12] or 0),
        )

    _ACTIVE_TVC_COLS = (
        "channel_id, guild_id, owner_id, creator_channel_id, waiting_channel_id, interface_msg_id, "
        "chat_enabled, privacy_mode, is_locked, is_hidden, trusted_users, blocked_users, created_at"
    )

    async def get_active_tempvc(self, channel_id: int) -> ActiveTempVc | None:
        async with self.conn.execute(
            f"SELECT {self._ACTIVE_TVC_COLS} FROM active_tempvcs WHERE channel_id = ?",
            (channel_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_active_tempvc(row) if row else None

    async def get_owner_active_tempvc(
        self, guild_id: int, owner_id: int
    ) -> ActiveTempVc | None:
        async with self.conn.execute(
            f"""
            SELECT {self._ACTIVE_TVC_COLS}
            FROM active_tempvcs
            WHERE guild_id = ? AND owner_id = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT 1
            """,
            (guild_id, owner_id),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_active_tempvc(row) if row else None

    async def get_active_tempvc_by_waiting(self, waiting_channel_id: int) -> ActiveTempVc | None:
        async with self.conn.execute(
            f"SELECT {self._ACTIVE_TVC_COLS} FROM active_tempvcs WHERE waiting_channel_id = ?",
            (waiting_channel_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_active_tempvc(row) if row else None

    async def get_active_tempvc_by_channel_or_waiting(
        self, channel_id: int
    ) -> ActiveTempVc | None:
        async with self.conn.execute(
            f"""
            SELECT {self._ACTIVE_TVC_COLS}
            FROM active_tempvcs
            WHERE channel_id = ? OR waiting_channel_id = ?
            LIMIT 1
            """,
            (channel_id, channel_id),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_active_tempvc(row) if row else None

    async def get_guild_active_tempvcs(self, guild_id: int) -> list[ActiveTempVc]:
        async with self.conn.execute(
            f"SELECT {self._ACTIVE_TVC_COLS} FROM active_tempvcs WHERE guild_id = ?",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_active_tempvc(r) for r in rows]

    async def get_all_active_tempvcs(self) -> list[ActiveTempVc]:
        async with self.conn.execute(
            f"SELECT {self._ACTIVE_TVC_COLS} FROM active_tempvcs"
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_active_tempvc(r) for r in rows]

    async def is_bot_blocked_in_tempvc(self, channel_id: int, bot_id: int) -> bool:
        """Return True if *channel_id* is an active TempVoice whose owner blocked *bot_id*."""
        if not self.is_tempvc_channel_cached(channel_id):
            return False
        record = await self.get_active_tempvc(channel_id)
        if record is None:
            return False
        return bot_id in record.blocked_users

    async def upsert_active_tempvc(
        self,
        *,
        channel_id: int,
        guild_id: int,
        owner_id: int,
        creator_channel_id: int | None = None,
        waiting_channel_id: int | None = None,
        interface_msg_id: int | None = None,
        chat_enabled: bool = True,
        privacy_mode: str = "unlock",
        is_locked: bool = False,
        is_hidden: bool = False,
        trusted_users: tuple[int, ...] | list[int] = (),
        blocked_users: tuple[int, ...] | list[int] = (),
        created_at: int | None = None,
    ) -> ActiveTempVc:
        trusted_tuple = tuple(dict.fromkeys(int(u) for u in trusted_users))
        blocked_tuple = tuple(dict.fromkeys(int(u) for u in blocked_users))
        ts = int(time.time()) if created_at is None else int(created_at)
        async def _write(conn: aiosqlite.Connection) -> ActiveTempVc:
            await conn.execute(
                """
                INSERT INTO active_tempvcs (
                    channel_id, guild_id, owner_id, creator_channel_id, waiting_channel_id,
                    interface_msg_id, chat_enabled, privacy_mode, is_locked, is_hidden,
                    trusted_users, blocked_users, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    guild_id           = excluded.guild_id,
                    owner_id           = excluded.owner_id,
                    creator_channel_id = excluded.creator_channel_id,
                    waiting_channel_id = excluded.waiting_channel_id,
                    interface_msg_id   = excluded.interface_msg_id,
                    chat_enabled       = excluded.chat_enabled,
                    privacy_mode       = excluded.privacy_mode,
                    is_locked          = excluded.is_locked,
                    is_hidden          = excluded.is_hidden,
                    trusted_users      = excluded.trusted_users,
                    blocked_users      = excluded.blocked_users,
                    created_at         = excluded.created_at
                """,
                (
                    channel_id,
                    guild_id,
                    owner_id,
                    creator_channel_id,
                    waiting_channel_id,
                    interface_msg_id,
                    1 if chat_enabled else 0,
                    privacy_mode,
                    1 if is_locked else 0,
                    1 if is_hidden else 0,
                    json.dumps(list(trusted_tuple)),
                    json.dumps(list(blocked_tuple)),
                    ts,
                ),
            )
            return ActiveTempVc(
                channel_id=channel_id,
                guild_id=guild_id,
                owner_id=owner_id,
                creator_channel_id=creator_channel_id,
                waiting_channel_id=waiting_channel_id,
                interface_msg_id=interface_msg_id,
                chat_enabled=chat_enabled,
                privacy_mode=privacy_mode,
                is_locked=is_locked,
                is_hidden=is_hidden,
                trusted_users=trusted_tuple,
                blocked_users=blocked_tuple,
                created_at=ts,
            )

        rec = await self.execute_write(_write)
        await self.preload_tempvc_cache()
        return rec

    async def update_active_tempvc(
        self,
        channel_id: int,
        *,
        owner_id: int | object = _UNSET,
        waiting_channel_id: int | None | object = _UNSET,
        interface_msg_id: int | None | object = _UNSET,
        chat_enabled: bool | object = _UNSET,
        privacy_mode: str | object = _UNSET,
        is_locked: bool | object = _UNSET,
        is_hidden: bool | object = _UNSET,
        trusted_users: tuple[int, ...] | list[int] | object = _UNSET,
        blocked_users: tuple[int, ...] | list[int] | object = _UNSET,
    ) -> ActiveTempVc | None:
        async def _write(conn: aiosqlite.Connection) -> ActiveTempVc | None:
            existing = await self.get_active_tempvc(channel_id)
            if existing is None:
                return None
            new_owner = existing.owner_id if owner_id is _UNSET else int(owner_id)  # type: ignore[arg-type]
            new_waiting = (
                existing.waiting_channel_id
                if waiting_channel_id is _UNSET
                else waiting_channel_id
            )
            new_iface_msg = (
                existing.interface_msg_id
                if interface_msg_id is _UNSET
                else interface_msg_id
            )
            new_chat = existing.chat_enabled if chat_enabled is _UNSET else bool(chat_enabled)
            new_privacy = (
                existing.privacy_mode if privacy_mode is _UNSET else str(privacy_mode)
            )
            new_locked = existing.is_locked if is_locked is _UNSET else bool(is_locked)
            new_hidden = existing.is_hidden if is_hidden is _UNSET else bool(is_hidden)
            new_trusted = (
                existing.trusted_users
                if trusted_users is _UNSET
                else tuple(dict.fromkeys(int(u) for u in trusted_users))  # type: ignore[union-attr]
            )
            new_blocked = (
                existing.blocked_users
                if blocked_users is _UNSET
                else tuple(dict.fromkeys(int(u) for u in blocked_users))  # type: ignore[union-attr]
            )
            await conn.execute(
                """
                UPDATE active_tempvcs
                SET owner_id = ?, waiting_channel_id = ?, interface_msg_id = ?,
                    chat_enabled = ?, privacy_mode = ?, is_locked = ?, is_hidden = ?,
                    trusted_users = ?, blocked_users = ?
                WHERE channel_id = ?
                """,
                (
                    new_owner,
                    new_waiting,
                    new_iface_msg,
                    1 if new_chat else 0,
                    new_privacy,
                    1 if new_locked else 0,
                    1 if new_hidden else 0,
                    json.dumps(list(new_trusted)),
                    json.dumps(list(new_blocked)),
                    channel_id,
                ),
            )
            return ActiveTempVc(
                channel_id=channel_id,
                guild_id=existing.guild_id,
                owner_id=new_owner,
                creator_channel_id=existing.creator_channel_id,
                waiting_channel_id=int(new_waiting) if new_waiting is not None else None,  # type: ignore[arg-type]
                interface_msg_id=int(new_iface_msg) if new_iface_msg is not None else None,  # type: ignore[arg-type]
                chat_enabled=new_chat,
                privacy_mode=new_privacy,
                is_locked=new_locked,
                is_hidden=new_hidden,
                trusted_users=new_trusted,
                blocked_users=new_blocked,
                created_at=existing.created_at,
            )

        updated = await self.execute_write(_write)
        if updated is not None:
            await self.preload_tempvc_cache()
        return updated

    async def delete_active_tempvc(self, channel_id: int) -> None:
        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "DELETE FROM active_tempvcs WHERE channel_id = ?",
                (channel_id,),
            )

        await self.execute_write(_write)
        await self.preload_tempvc_cache()

    # ------------------------------------------------------------------
    # Active Mutes Persistence
    # ------------------------------------------------------------------

    async def upsert_active_mute(
        self,
        guild_id: int,
        user_id: int,
        expires_at: int,
        actor_id: int,
        reason: str,
    ) -> None:
        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO active_mutes (guild_id, user_id, expires_at, actor_id, reason)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    expires_at = excluded.expires_at,
                    actor_id   = excluded.actor_id,
                    reason     = excluded.reason
                """,
                (guild_id, user_id, expires_at, actor_id, reason),
            )

        await self.execute_write(_write)

    async def get_active_mute(
        self, guild_id: int, user_id: int
    ) -> ActiveMuteRecord | None:
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, expires_at, actor_id, reason
            FROM active_mutes
            WHERE guild_id = ? AND user_id = ?
            LIMIT 1
            """,
            (guild_id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return ActiveMuteRecord(
            guild_id=int(row[0]),
            user_id=int(row[1]),
            expires_at=int(row[2]),
            actor_id=int(row[3]),
            reason=str(row[4]),
        )

    async def delete_active_mute(self, guild_id: int, user_id: int) -> bool:
        async def _write(conn: aiosqlite.Connection) -> bool:
            cursor = await conn.execute(
                "DELETE FROM active_mutes WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            return (cursor.rowcount or 0) > 0

        return await self.execute_write(_write)

    async def get_expired_active_mutes(self, now_ts: int) -> list[ActiveMuteRecord]:
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, expires_at, actor_id, reason
            FROM active_mutes
            WHERE expires_at <= ?
            """,
            (now_ts,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            ActiveMuteRecord(
                guild_id=int(r[0]),
                user_id=int(r[1]),
                expires_at=int(r[2]),
                actor_id=int(r[3]),
                reason=str(r[4]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Bot Settings, Telemetry & Premium Guilds
    # ------------------------------------------------------------------

    async def get_bot_setting(self, key: str) -> str | None:
        async with self.conn.execute(
            "SELECT value FROM bot_settings WHERE key = ? LIMIT 1",
            (key,),
        ) as cursor:
            row = await cursor.fetchone()
        return str(row[0]) if row and row[0] is not None else None

    async def set_bot_setting(self, key: str, value: str | None) -> None:
        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO bot_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

        await self.execute_write(_write)

    async def is_premium_guild(self, guild_id: int) -> bool:
        async with self.conn.execute(
            "SELECT expires_at FROM premium_guilds WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return False
        raw_exp = row[0]
        if not raw_exp:
            return True
        try:
            exp_dt = datetime.fromisoformat(str(raw_exp))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            return exp_dt > datetime.now(timezone.utc)
        except ValueError:
            return True

    async def set_premium_guild(
        self,
        guild_id: int,
        *,
        tier: str = "pro",
        expires_at: str | None = None,
        granted_by: int | None = None,
    ) -> None:
        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO premium_guilds (guild_id, tier, expires_at, granted_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    tier       = excluded.tier,
                    expires_at = excluded.expires_at,
                    granted_by = excluded.granted_by
                """,
                (guild_id, tier, expires_at, granted_by),
            )

        await self.execute_write(_write)

    async def remove_premium_guild(self, guild_id: int) -> bool:
        async def _write(conn: aiosqlite.Connection) -> bool:
            cursor = await conn.execute(
                "DELETE FROM premium_guilds WHERE guild_id = ?",
                (guild_id,),
            )
            return (cursor.rowcount or 0) > 0

        return await self.execute_write(_write)

    async def list_premium_guild_ids(self) -> list[int]:
        async with self.conn.execute(
            "SELECT guild_id FROM premium_guilds"
        ) as cursor:
            rows = await cursor.fetchall()
        result: list[int] = []
        for r in rows:
            gid = int(r[0])
            if await self.is_premium_guild(gid):
                result.append(gid)
        return result

    async def record_guild_event(
        self,
        *,
        guild_id: int,
        guild_name: str,
        event_type: str,
        details: str = "",
        member_count: int = 0,
        created_at: str | None = None,
    ) -> None:
        ts_iso = created_at or datetime.now(timezone.utc).isoformat()

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO telemetry_guild_events (
                    guild_id, guild_name, event_type, details, member_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (guild_id, guild_name, event_type, details, member_count, ts_iso),
            )

        await self.execute_write(_write)

    async def increment_daily_usage(
        self,
        *,
        date_str: str,
        guild_id: int,
        command_name: str,
    ) -> None:
        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO telemetry_daily_usage (date, guild_id, command_name, count)
                VALUES (?, ?, ?, 1)
                ON CONFLICT(date, guild_id, command_name) DO UPDATE SET
                    count = telemetry_daily_usage.count + 1
                """,
                (date_str, guild_id, command_name),
            )

        await self.execute_write(_write)

    async def get_top_daily_usage(
        self, date_str: str, *, limit: int = 5
    ) -> list[tuple[str, int]]:
        async with self.conn.execute(
            """
            SELECT command_name, SUM(count) AS total
            FROM telemetry_daily_usage
            WHERE date = ?
            GROUP BY command_name
            ORDER BY total DESC, command_name ASC
            LIMIT ?
            """,
            (date_str, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [(str(r[0]), int(r[1])) for r in rows]

    async def get_recent_guild_events(self, *, limit: int = 5) -> list[GuildEventRecord]:
        async with self.conn.execute(
            """
            SELECT id, guild_id, guild_name, event_type, details, member_count, created_at
            FROM telemetry_guild_events
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            GuildEventRecord(
                id=int(r[0]),
                guild_id=int(r[1]),
                guild_name=str(r[2]),
                event_type=str(r[3]),
                details=str(r[4] or ""),
                member_count=int(r[5] or 0),
                created_at=str(r[6]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # AutoRoles Persistence (VC Roles, Tag Roles, Vanity Roles)
    # ------------------------------------------------------------------

    async def get_vcroles(
        self,
        guild_id: int,
        target_type: Literal["humans", "bots"] | None = None,
    ) -> list[VcRoleEntry]:
        if target_type is not None:
            sql = (
                "SELECT guild_id, target_type, role_id FROM guild_vcroles "
                "WHERE guild_id = ? AND target_type = ? ORDER BY rowid ASC"
            )
            params: tuple = (guild_id, target_type)
        else:
            sql = (
                "SELECT guild_id, target_type, role_id FROM guild_vcroles "
                "WHERE guild_id = ? ORDER BY target_type ASC, rowid ASC"
            )
            params = (guild_id,)
        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [
            VcRoleEntry(
                guild_id=int(r[0]),
                target_type="bots" if str(r[1]) == "bots" else "humans",
                role_id=int(r[2]),
            )
            for r in rows
        ]

    async def get_all_vcroles_guild_ids(self) -> list[int]:
        async with self.conn.execute(
            "SELECT DISTINCT guild_id FROM guild_vcroles"
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(r[0]) for r in rows]

    async def count_vcroles(self, guild_id: int) -> int:
        async with self.conn.execute(
            "SELECT COUNT(*) FROM guild_vcroles WHERE guild_id = ?",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def add_vcrole(
        self,
        guild_id: int,
        target_type: Literal["humans", "bots"],
        role_id: int,
    ) -> bool:
        async def _write(conn: aiosqlite.Connection) -> bool:
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO guild_vcroles (guild_id, target_type, role_id)
                VALUES (?, ?, ?)
                """,
                (guild_id, target_type, role_id),
            )
            return (cursor.rowcount or 0) > 0

        return await self.execute_write(_write)

    async def remove_vcrole(
        self,
        guild_id: int,
        target_type: Literal["humans", "bots"],
        role_id: int,
    ) -> bool:
        async def _write(conn: aiosqlite.Connection) -> bool:
            cursor = await conn.execute(
                """
                DELETE FROM guild_vcroles
                WHERE guild_id = ? AND target_type = ? AND role_id = ?
                """,
                (guild_id, target_type, role_id),
            )
            return (cursor.rowcount or 0) > 0

        return await self.execute_write(_write)

    async def get_tagroles(self, guild_id: int) -> list[int]:
        async with self.conn.execute(
            "SELECT role_id FROM guild_tagroles WHERE guild_id = ? ORDER BY rowid ASC",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(r[0]) for r in rows]

    async def get_all_tagrole_guild_ids(self) -> list[int]:
        async with self.conn.execute(
            "SELECT DISTINCT guild_id FROM guild_tagroles"
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(r[0]) for r in rows]

    async def add_tagrole(self, guild_id: int, role_id: int) -> bool:
        async def _write(conn: aiosqlite.Connection) -> bool:
            cursor = await conn.execute(
                "INSERT OR IGNORE INTO guild_tagroles (guild_id, role_id) VALUES (?, ?)",
                (guild_id, role_id),
            )
            return (cursor.rowcount or 0) > 0

        return await self.execute_write(_write)

    async def remove_tagrole(self, guild_id: int, role_id: int) -> bool:
        async def _write(conn: aiosqlite.Connection) -> bool:
            cursor = await conn.execute(
                "DELETE FROM guild_tagroles WHERE guild_id = ? AND role_id = ?",
                (guild_id, role_id),
            )
            return (cursor.rowcount or 0) > 0

        return await self.execute_write(_write)

    async def get_vanityroles(self, guild_id: int) -> list[VanityRoleEntry]:
        async with self.conn.execute(
            """
            SELECT guild_id, role_id, vanity_slug
            FROM guild_vanityroles
            WHERE guild_id = ?
            ORDER BY rowid ASC
            """,
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            VanityRoleEntry(
                guild_id=int(r[0]),
                role_id=int(r[1]),
                vanity_slug=str(r[2]),
            )
            for r in rows
        ]

    async def add_vanityrole(
        self, guild_id: int, role_id: int, vanity_slug: str
    ) -> None:
        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO guild_vanityroles (guild_id, role_id, vanity_slug)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id, role_id) DO UPDATE SET
                    vanity_slug = excluded.vanity_slug
                """,
                (guild_id, role_id, vanity_slug),
            )

        await self.execute_write(_write)

    async def remove_vanityrole(self, guild_id: int, role_id: int) -> bool:
        async def _write(conn: aiosqlite.Connection) -> bool:
            cursor = await conn.execute(
                "DELETE FROM guild_vanityroles WHERE guild_id = ? AND role_id = ?",
                (guild_id, role_id),
            )
            return (cursor.rowcount or 0) > 0

        return await self.execute_write(_write)

    # ------------------------------------------------------------------
    # AI Chat Memory, Affinity, Strikes & Server Configuration
    # ------------------------------------------------------------------

    async def ensure_ai_tables(self) -> None:
        """Ensure AI memory and guild config tables exist."""

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ai_user_memory (
                    guild_id          INTEGER NOT NULL,
                    user_id           INTEGER NOT NULL,
                    affinity          INTEGER NOT NULL DEFAULT 0,
                    strikes           INTEGER NOT NULL DEFAULT 0,
                    ignored_until     REAL NOT NULL DEFAULT 0,
                    last_mood         TEXT NOT NULL DEFAULT 'neutral',
                    facts_json        TEXT NOT NULL DEFAULT '[]',
                    interaction_count INTEGER NOT NULL DEFAULT 0,
                    updated_at        REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS ai_guild_config (
                    guild_id                INTEGER PRIMARY KEY,
                    support_channel_id      INTEGER DEFAULT NULL,
                    rules_channel_id        INTEGER DEFAULT NULL,
                    custom_lore             TEXT NOT NULL DEFAULT '',
                    assignable_role_ids     TEXT NOT NULL DEFAULT '[]',
                    proactive_channels_json TEXT NOT NULL DEFAULT '[]'
                );
                """
            )

        await self.execute_write(_write)

    @staticmethod
    def _decode_str_list(raw: str | None, *, limit: int = 10) -> list[str]:
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return []
        if not isinstance(parsed, list):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for item in parsed:
            clean = str(item).strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                out.append(clean[:140])
        return out[:limit]

    @staticmethod
    def _decode_int_list(raw: str | None) -> list[int]:
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return []
        if not isinstance(parsed, list):
            return []
        out: list[int] = []
        seen: set[int] = set()
        for item in parsed:
            try:
                val = int(item)
            except (ValueError, TypeError):
                continue
            if val not in seen:
                seen.add(val)
                out.append(val)
        return out

    async def get_ai_user_memory(self, guild_id: int, user_id: int) -> AiUserMemory:
        async with self.conn.execute(
            """
            SELECT affinity, strikes, ignored_until, last_mood, facts_json, interaction_count, updated_at
            FROM ai_user_memory
            WHERE guild_id = ? AND user_id = ?
            LIMIT 1
            """,
            (guild_id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            legacy_facts = await self.get_user_facts(guild_id, user_id)
            return AiUserMemory(guild_id=guild_id, user_id=user_id, facts=legacy_facts[:10])
        return AiUserMemory(
            guild_id=guild_id,
            user_id=user_id,
            affinity=int(row[0] or 0),
            strikes=int(row[1] or 0),
            ignored_until=float(row[2] or 0.0),
            last_mood=str(row[3] or "neutral"),
            facts=self._decode_str_list(str(row[4] or "[]"), limit=10),
            interaction_count=int(row[5] or 0),
            updated_at=float(row[6] or 0.0),
        )

    async def save_ai_user_memory(self, record: AiUserMemory) -> AiUserMemory:
        facts_capped = self._decode_str_list(json.dumps(record.facts), limit=10)
        encoded = json.dumps(facts_capped)
        clamped_affinity = max(-100, min(100, int(record.affinity)))
        updated_ts = float(record.updated_at or time.time())

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO ai_user_memory (
                    guild_id, user_id, affinity, strikes, ignored_until,
                    last_mood, facts_json, interaction_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    affinity          = excluded.affinity,
                    strikes           = excluded.strikes,
                    ignored_until     = excluded.ignored_until,
                    last_mood         = excluded.last_mood,
                    facts_json        = excluded.facts_json,
                    interaction_count = excluded.interaction_count,
                    updated_at        = excluded.updated_at
                """,
                (
                    record.guild_id,
                    record.user_id,
                    clamped_affinity,
                    max(0, int(record.strikes)),
                    float(record.ignored_until),
                    record.last_mood.strip() or "neutral",
                    encoded,
                    max(0, int(record.interaction_count)),
                    updated_ts,
                ),
            )

        await self.execute_write(_write)
        return AiUserMemory(
            guild_id=record.guild_id,
            user_id=record.user_id,
            affinity=clamped_affinity,
            strikes=max(0, int(record.strikes)),
            ignored_until=float(record.ignored_until),
            last_mood=record.last_mood.strip() or "neutral",
            facts=facts_capped,
            interaction_count=max(0, int(record.interaction_count)),
            updated_at=updated_ts,
        )

    async def get_ai_guild_config(self, guild_id: int) -> AiGuildConfig:
        async with self.conn.execute(
            """
            SELECT support_channel_id, rules_channel_id, custom_lore,
                   assignable_role_ids, proactive_channels_json
            FROM ai_guild_config
            WHERE guild_id = ?
            LIMIT 1
            """,
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            legacy_chans = await self.get_chat_channels(guild_id)
            return AiGuildConfig(guild_id=guild_id, proactive_channels=legacy_chans)
        return AiGuildConfig(
            guild_id=guild_id,
            support_channel_id=int(row[0]) if row[0] is not None else None,
            rules_channel_id=int(row[1]) if row[1] is not None else None,
            custom_lore=str(row[2] or ""),
            assignable_role_ids=self._decode_int_list(str(row[3] or "[]")),
            proactive_channels=self._decode_int_list(str(row[4] or "[]")),
        )

    async def upsert_ai_guild_config(
        self,
        guild_id: int,
        *,
        support_channel_id: int | None | object = _UNSET,
        rules_channel_id: int | None | object = _UNSET,
        custom_lore: str | object = _UNSET,
        assignable_role_ids: list[int] | object = _UNSET,
        proactive_channels: list[int] | object = _UNSET,
    ) -> AiGuildConfig:
        existing = await self.get_ai_guild_config(guild_id)
        new_support = (
            existing.support_channel_id
            if support_channel_id is _UNSET
            else support_channel_id
        )
        new_rules = (
            existing.rules_channel_id
            if rules_channel_id is _UNSET
            else rules_channel_id
        )
        new_lore = (
            existing.custom_lore if custom_lore is _UNSET else str(custom_lore).strip()[:800]
        )
        new_roles = (
            existing.assignable_role_ids
            if assignable_role_ids is _UNSET
            else list(dict.fromkeys(int(r) for r in assignable_role_ids))  # type: ignore[union-attr]
        )
        new_proactive = (
            existing.proactive_channels
            if proactive_channels is _UNSET
            else list(dict.fromkeys(int(c) for c in proactive_channels))  # type: ignore[union-attr]
        )

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO ai_guild_config (
                    guild_id, support_channel_id, rules_channel_id, custom_lore,
                    assignable_role_ids, proactive_channels_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    support_channel_id      = excluded.support_channel_id,
                    rules_channel_id        = excluded.rules_channel_id,
                    custom_lore             = excluded.custom_lore,
                    assignable_role_ids     = excluded.assignable_role_ids,
                    proactive_channels_json = excluded.proactive_channels_json
                """,
                (
                    guild_id,
                    new_support,
                    new_rules,
                    new_lore,
                    json.dumps(new_roles),
                    json.dumps(new_proactive),
                ),
            )

        await self.execute_write(_write)
        return AiGuildConfig(
            guild_id=guild_id,
            support_channel_id=int(new_support) if new_support is not None else None,  # type: ignore[arg-type]
            rules_channel_id=int(new_rules) if new_rules is not None else None,  # type: ignore[arg-type]
            custom_lore=new_lore,
            assignable_role_ids=new_roles,
            proactive_channels=new_proactive,
        )

    async def get_all_ai_proactive_channels(self) -> list[tuple[int, int]]:
        async with self.conn.execute(
            "SELECT guild_id, proactive_channels_json FROM ai_guild_config"
        ) as cursor:
            rows = await cursor.fetchall()
        pairs: list[tuple[int, int]] = []
        seen_guilds: set[int] = set()
        for gid, raw_json in rows:
            g_int = int(gid)
            seen_guilds.add(g_int)
            for cid in self._decode_int_list(str(raw_json or "[]")):
                pairs.append((g_int, cid))
        for g_int, c_int in await self.get_all_chat_channels():
            if g_int not in seen_guilds:
                pairs.append((g_int, c_int))
        return pairs

    # ------------------------------------------------------------------
    # Lightweight Name History Tracking
    # ------------------------------------------------------------------

    async def record_user_name_change(
        self,
        guild_id: int,
        user_id: int,
        old_name: str,
        new_name: str,
        kind: str,
        *,
        changed_at: int | None = None,
        limit_per_user: int = 15,
    ) -> None:
        ts = int(changed_at if changed_at is not None else time.time())
        clean_old = (old_name or "").strip()[:100]
        clean_new = (new_name or "").strip()[:100]
        clean_kind = (kind or "name").strip()[:32]
        if clean_old == clean_new:
            return

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO user_name_history (guild_id, user_id, old_name, new_name, kind, changed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (guild_id, user_id, clean_old, clean_new, clean_kind, ts),
            )
            await conn.execute(
                """
                DELETE FROM user_name_history
                WHERE user_id = ?
                  AND id NOT IN (
                      SELECT id FROM user_name_history
                      WHERE user_id = ?
                      ORDER BY changed_at DESC, id DESC
                      LIMIT ?
                  )
                """,
                (user_id, user_id, max(1, int(limit_per_user))),
            )

        await self.execute_write(_write)

    async def get_user_name_history(
        self,
        user_id: int,
        *,
        guild_id: int | None = None,
        limit: int = 15,
    ) -> list[tuple[int, str, str, str, int]]:
        """Return recent (guild_id, old_name, new_name, kind, changed_at) entries."""
        capped = max(1, min(15, int(limit)))
        if guild_id is not None:
            sql = """
                SELECT guild_id, old_name, new_name, kind, changed_at
                FROM user_name_history
                WHERE user_id = ? AND (guild_id = 0 OR guild_id = ?)
                ORDER BY changed_at DESC, id DESC
                LIMIT ?
            """
            params: tuple[Any, ...] = (user_id, guild_id, capped)
        else:
            sql = """
                SELECT guild_id, old_name, new_name, kind, changed_at
                FROM user_name_history
                WHERE user_id = ?
                ORDER BY changed_at DESC, id DESC
                LIMIT ?
            """
            params = (user_id, capped)
        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [
            (int(r[0]), str(r[1]), str(r[2]), str(r[3]), int(r[4]))
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Aggregate Snapshot
    # ------------------------------------------------------------------

    async def get_guild_settings(self, guild_id: int) -> GuildSettings:
        return GuildSettings(
            guild_id=guild_id,
            prefixes=await self.get_prefixes_ordered(guild_id),
            bot_admins=await self.get_bot_admins(guild_id),
            management_roles=await self.get_management_roles(guild_id),
            mod_roles=await self.get_mod_roles(guild_id),
            binded_roles=await self.get_binded_roles(guild_id),
            vc_mod_roles=await self.get_vc_mod_roles(guild_id),
            chat_mod_roles=await self.get_chat_mod_roles(guild_id),
            chat_channels=await self.get_chat_channels(guild_id),
            always_on_247=await self.is_247_enabled(guild_id),
            proactive_enabled=await self.is_proactive_enabled(guild_id),
            role_log_channel_id=await self.get_role_log_channel_id(guild_id),
            jail_role_id=await self.get_jail_role_id(guild_id),
            muted_role_id=await self.get_muted_role_id(guild_id),
            setup_complete=await self.is_setup_complete(guild_id),
            jail_channel_id=await self.get_jail_channel_id(guild_id),
            punishment_log_channel_id=await self.get_punishment_log_channel_id(guild_id),
            mod_log_channel_id=await self.get_mod_log_channel_id(guild_id),
        )

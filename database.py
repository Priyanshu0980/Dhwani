"""Async SQLite persistence layer for per-guild Dhwani configuration and state."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiosqlite

logger = logging.getLogger("dhwani.database")

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "dhwani.db"
DEFAULT_PREFIX = "?"
MAX_CUSTOM_PREFIXES = 2  # Plus permanent '?' = 3 total max.
MAX_USER_MEMORY_FACTS = 8
MAX_AFK_PINGS_PER_SESSION = 25


@dataclass(frozen=True, slots=True)
class GuildBranding:
    """Per-guild custom branding settings."""

    guild_id: int
    accent_color: int | None = None
    footer_text: str | None = None
    bio: str | None = None


@dataclass(frozen=True, slots=True)
class PerkRoleEntry:
    """Represents a bound assignable role and its optional staff-role scope."""

    alias_name: str
    role_id: int
    staff_role_id: int | None = None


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
class GuildSettings:
    """Snapshot of all persisted settings for a single Discord guild."""

    guild_id: int
    prefixes: list[str] = field(default_factory=lambda: [DEFAULT_PREFIX])
    management_roles: list[int] = field(default_factory=list)
    staff_roles: list[int] = field(default_factory=list)
    perk_roles: list[PerkRoleEntry] = field(default_factory=list)
    chat_channels: list[int] = field(default_factory=list)
    bot_admins: list[int] = field(default_factory=list)
    always_on_247: bool = False
    proactive_enabled: bool = False


class Database:
    """Manages guild-isolated settings, AFK state, and memories in async SQLite."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw = db_path or os.getenv("DB_PATH", "").strip() or DEFAULT_DB_PATH
        self.db_path = Path(raw).resolve()
        self._conn: aiosqlite.Connection | None = None
        self._prefix_cache: dict[int, list[str]] = {}
        self._branding_cache: dict[int, GuildBranding] = {}

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database connection has not been initialized.")
        return self._conn

    async def connect(self) -> None:
        """Create data directory/database if needed and initialize schema."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._create_tables()
        await self._run_migrations()
        await self.preload_branding_cache()
        logger.info("Dhwani database ready at %s.", self.db_path)

    async def close(self) -> None:
        """Close the SQLite database connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            self._prefix_cache.clear()
            self._branding_cache.clear()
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

            CREATE TABLE IF NOT EXISTS management_roles (
                guild_id INTEGER NOT NULL,
                role_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS staff_roles (
                guild_id INTEGER NOT NULL,
                role_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS perk_roles (
                guild_id      INTEGER NOT NULL,
                alias_name    TEXT NOT NULL COLLATE NOCASE,
                role_id       INTEGER NOT NULL,
                staff_role_id INTEGER DEFAULT NULL,
                PRIMARY KEY (guild_id, alias_name)
            );

            CREATE TABLE IF NOT EXISTS chat_channels (
                guild_id   INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            );

            CREATE TABLE IF NOT EXISTS bot_admins (
                guild_id INTEGER NOT NULL,
                user_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, user_id)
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
            """
        )
        await self.conn.commit()

    async def _run_migrations(self) -> None:
        """Apply non-destructive schema migrations for existing databases."""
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

        async with self.conn.execute("PRAGMA table_info(perk_roles)") as cursor:
            perk_cols = {row[1] for row in await cursor.fetchall()}
        if "staff_role_id" not in perk_cols:
            logger.info("Adding staff_role_id column to perk_roles table.")
            await self.conn.execute(
                "ALTER TABLE perk_roles ADD COLUMN staff_role_id INTEGER DEFAULT NULL"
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
        """Add a custom prefix (up to 2 custom prefixes alongside '?')."""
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
        """Replace all custom prefixes with <new_prefix> while keeping '?' active."""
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
        """Remove a custom prefix; never allow removing default '?'."""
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
    # Management & Staff Roles
    # ------------------------------------------------------------------

    async def toggle_management_role(self, guild_id: int, role_id: int) -> bool:
        """Toggle a Management role for the guild. Returns True if added."""
        async with self.conn.execute(
            "SELECT 1 FROM management_roles WHERE guild_id = ? AND role_id = ? LIMIT 1",
            (guild_id, role_id),
        ) as cursor:
            exists = await cursor.fetchone()

        if exists is not None:
            await self.conn.execute(
                "DELETE FROM management_roles WHERE guild_id = ? AND role_id = ?",
                (guild_id, role_id),
            )
            await self.conn.commit()
            return False

        await self.conn.execute(
            "INSERT INTO management_roles (guild_id, role_id) VALUES (?, ?)",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return True

    async def get_management_roles(self, guild_id: int) -> list[int]:
        async with self.conn.execute(
            "SELECT role_id FROM management_roles WHERE guild_id = ? ORDER BY role_id",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    async def toggle_staff_role(self, guild_id: int, role_id: int) -> bool:
        """Toggle a staff role for the guild. Returns True if added, False if removed."""
        async with self.conn.execute(
            "SELECT 1 FROM staff_roles WHERE guild_id = ? AND role_id = ? LIMIT 1",
            (guild_id, role_id),
        ) as cursor:
            exists = await cursor.fetchone()

        if exists is not None:
            await self.conn.execute(
                "DELETE FROM staff_roles WHERE guild_id = ? AND role_id = ?",
                (guild_id, role_id),
            )
            await self.conn.commit()
            return False

        await self.conn.execute(
            "INSERT INTO staff_roles (guild_id, role_id) VALUES (?, ?)",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return True

    async def get_staff_roles(self, guild_id: int) -> list[int]:
        async with self.conn.execute(
            "SELECT role_id FROM staff_roles WHERE guild_id = ? ORDER BY role_id",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(row[0]) for row in rows]

    # ------------------------------------------------------------------
    # Bound Assignable Perk Roles (optionally scoped to a staff role)
    # ------------------------------------------------------------------

    async def upsert_perk_role(
        self,
        guild_id: int,
        alias_name: str,
        role_id: int,
        staff_role_id: int | None = None,
    ) -> bool:
        """Insert or update a perk role alias. Returns True if newly created."""
        existing = await self.get_perk_role_entry(guild_id, alias_name)
        if existing is None:
            await self.conn.execute(
                """
                INSERT INTO perk_roles (guild_id, alias_name, role_id, staff_role_id)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, alias_name, role_id, staff_role_id),
            )
            await self.conn.commit()
            return True

        await self.conn.execute(
            """
            UPDATE perk_roles
            SET alias_name = ?, role_id = ?, staff_role_id = ?
            WHERE guild_id = ? AND alias_name = ?
            """,
            (alias_name, role_id, staff_role_id, guild_id, alias_name),
        )
        await self.conn.commit()
        return False

    async def remove_perk_role(self, guild_id: int, alias_name: str) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM perk_roles WHERE guild_id = ? AND alias_name = ?",
            (guild_id, alias_name),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_perk_role_entry(
        self, guild_id: int, alias_name: str
    ) -> PerkRoleEntry | None:
        async with self.conn.execute(
            """
            SELECT alias_name, role_id, staff_role_id
            FROM perk_roles
            WHERE guild_id = ? AND alias_name = ?
            """,
            (guild_id, alias_name),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return PerkRoleEntry(
            alias_name=str(row[0]),
            role_id=int(row[1]),
            staff_role_id=int(row[2]) if row[2] is not None else None,
        )

    async def get_perk_role(
        self, guild_id: int, alias_name: str
    ) -> tuple[str, int] | None:
        entry = await self.get_perk_role_entry(guild_id, alias_name)
        if entry is None:
            return None
        return entry.alias_name, entry.role_id

    async def get_perk_roles_detailed(
        self, guild_id: int, staff_role_id: int | None = None
    ) -> list[PerkRoleEntry]:
        if staff_role_id is None:
            query = """
                SELECT alias_name, role_id, staff_role_id
                FROM perk_roles
                WHERE guild_id = ?
                ORDER BY alias_name COLLATE NOCASE
            """
            params: tuple[int, ...] = (guild_id,)
        else:
            query = """
                SELECT alias_name, role_id, staff_role_id
                FROM perk_roles
                WHERE guild_id = ? AND (staff_role_id IS NULL OR staff_role_id = ?)
                ORDER BY alias_name COLLATE NOCASE
            """
            params = (guild_id, staff_role_id)

        async with self.conn.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        return [
            PerkRoleEntry(
                alias_name=str(row[0]),
                role_id=int(row[1]),
                staff_role_id=int(row[2]) if row[2] is not None else None,
            )
            for row in rows
        ]

    async def get_perk_roles(self, guild_id: int) -> dict[str, int]:
        entries = await self.get_perk_roles_detailed(guild_id)
        return {e.alias_name: e.role_id for e in entries}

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
            "SELECT accent_color, footer_text, bio FROM guild_branding WHERE guild_id = ? LIMIT 1",
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        branding = (
            GuildBranding(
                guild_id=guild_id,
                accent_color=int(row[0]) if row[0] is not None else None,
                footer_text=str(row[1]) if row[1] is not None else None,
                bio=str(row[2]) if row[2] is not None else None,
            )
            if row
            else GuildBranding(guild_id=guild_id)
        )
        self._branding_cache[guild_id] = branding
        return branding

    async def preload_branding_cache(self) -> None:
        async with self.conn.execute(
            "SELECT guild_id, accent_color, footer_text, bio FROM guild_branding"
        ) as cursor:
            rows = await cursor.fetchall()
        for gid, color, footer, bio in rows:
            guild_id = int(gid)
            self._branding_cache[guild_id] = GuildBranding(
                guild_id=guild_id,
                accent_color=int(color) if color is not None else None,
                footer_text=str(footer) if footer is not None else None,
                bio=str(bio) if bio is not None else None,
            )

    async def set_branding_field(
        self,
        guild_id: int,
        *,
        accent_color: int | None | object = ...,
        footer_text: str | None | object = ...,
        bio: str | None | object = ...,
    ) -> GuildBranding:
        current = await self.get_branding(guild_id)
        new_color = (
            current.accent_color if accent_color is ... else accent_color  # type: ignore[assignment]
        )
        new_footer = (
            current.footer_text if footer_text is ... else footer_text  # type: ignore[assignment]
        )
        new_bio = current.bio if bio is ... else bio  # type: ignore[assignment]

        await self.conn.execute(
            """
            INSERT INTO guild_branding (guild_id, accent_color, footer_text, bio)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                accent_color = excluded.accent_color,
                footer_text = excluded.footer_text,
                bio = excluded.bio
            """,
            (guild_id, new_color, new_footer, new_bio),
        )
        await self.conn.commit()
        updated = GuildBranding(
            guild_id=guild_id,
            accent_color=new_color,  # type: ignore[arg-type]
            footer_text=new_footer,  # type: ignore[arg-type]
            bio=new_bio,  # type: ignore[arg-type]
        )
        self._branding_cache[guild_id] = updated
        return updated

    async def reset_branding(self, guild_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM guild_branding WHERE guild_id = ?", (guild_id,)
        )
        await self.conn.commit()
        self._branding_cache.pop(guild_id, None)

    # ------------------------------------------------------------------
    # Aggregate Snapshot
    # ------------------------------------------------------------------

    async def get_guild_settings(self, guild_id: int) -> GuildSettings:
        return GuildSettings(
            guild_id=guild_id,
            prefixes=await self.get_prefixes_ordered(guild_id),
            management_roles=await self.get_management_roles(guild_id),
            staff_roles=await self.get_staff_roles(guild_id),
            perk_roles=await self.get_perk_roles_detailed(guild_id),
            chat_channels=await self.get_chat_channels(guild_id),
            bot_admins=await self.get_bot_admins(guild_id),
            always_on_247=await self.is_247_enabled(guild_id),
            proactive_enabled=await self.is_proactive_enabled(guild_id),
        )

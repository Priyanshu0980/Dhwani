"""Async SQLite persistence layer for per-guild Dhwani configuration."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import aiosqlite

logger = logging.getLogger("dhwani.database")

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "dhwani.db"
DEFAULT_PREFIX = "?"
MAX_PREFIXES_PER_GUILD = 3


@dataclass(frozen=True, slots=True)
class GuildSettings:
    """Snapshot of all persisted settings for a single Discord guild."""

    guild_id: int
    prefixes: list[str] = field(default_factory=lambda: [DEFAULT_PREFIX])
    staff_roles: list[int] = field(default_factory=list)
    perk_roles: dict[str, int] = field(default_factory=dict)
    chat_channels: list[int] = field(default_factory=list)
    bot_admins: list[int] = field(default_factory=list)
    always_on_247: bool = False


class Database:
    """Manages guild-isolated settings in an async SQLite database."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw = db_path or os.getenv("DB_PATH", "").strip() or DEFAULT_DB_PATH
        self.db_path = Path(raw).resolve()
        self._conn: aiosqlite.Connection | None = None
        self._prefix_cache: dict[int, list[str]] = {}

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
        await self._migrate_bot_admins_if_needed()
        logger.info("Dhwani database ready at %s.", self.db_path)

    async def close(self) -> None:
        """Close the SQLite database connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            self._prefix_cache.clear()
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

            CREATE TABLE IF NOT EXISTS staff_roles (
                guild_id INTEGER NOT NULL,
                role_id  INTEGER NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS perk_roles (
                guild_id   INTEGER NOT NULL,
                alias_name TEXT NOT NULL COLLATE NOCASE,
                role_id    INTEGER NOT NULL,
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
            """
        )
        await self.conn.commit()

    async def _migrate_bot_admins_if_needed(self) -> None:
        """Migrate legacy role/user bot_admins schema to user_id-only schema."""
        async with self.conn.execute("PRAGMA table_info(bot_admins)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}

        if "target_type" not in columns:
            return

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
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Dynamic Prefixes (up to 3 per guild, default '?')
    # ------------------------------------------------------------------

    async def _ensure_default_prefix(self, guild_id: int) -> None:
        async with self.conn.execute(
            "SELECT 1 FROM prefixes WHERE guild_id = ? LIMIT 1", (guild_id,)
        ) as cursor:
            exists = await cursor.fetchone()
        if exists is None:
            await self.conn.execute(
                "INSERT INTO prefixes (guild_id, prefix, is_primary) VALUES (?, ?, 1)",
                (guild_id, DEFAULT_PREFIX),
            )
            await self.conn.commit()

    async def get_prefixes_ordered(self, guild_id: int) -> list[str]:
        """Return prefixes ordered with the primary prefix first."""
        await self._ensure_default_prefix(guild_id)
        async with self.conn.execute(
            """
            SELECT prefix
            FROM prefixes
            WHERE guild_id = ?
            ORDER BY is_primary DESC, rowid ASC
            """,
            (guild_id,),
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

    async def set_primary_prefix(
        self, guild_id: int, new_prefix: str
    ) -> tuple[bool, str]:
        """Set or replace the guild's primary prefix."""
        await self._ensure_default_prefix(guild_id)
        async with self.conn.execute(
            "SELECT prefix, is_primary FROM prefixes WHERE guild_id = ?",
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()

        existing = {str(r[0]): int(r[1]) for r in rows}
        if existing.get(new_prefix) == 1:
            return False, f"`{new_prefix}` is already the primary prefix."

        if new_prefix in existing:
            # Promote existing secondary prefix and remove old primary if another exists.
            await self.conn.execute(
                "DELETE FROM prefixes WHERE guild_id = ? AND is_primary = 1",
                (guild_id,),
            )
            await self.conn.execute(
                "UPDATE prefixes SET is_primary = 1 WHERE guild_id = ? AND prefix = ?",
                (guild_id, new_prefix),
            )
        else:
            await self.conn.execute(
                "DELETE FROM prefixes WHERE guild_id = ? AND is_primary = 1",
                (guild_id,),
            )
            await self.conn.execute(
                "INSERT INTO prefixes (guild_id, prefix, is_primary) VALUES (?, ?, 1)",
                (guild_id, new_prefix),
            )

        await self.conn.commit()
        self._prefix_cache.pop(guild_id, None)
        return True, f"Primary prefix set to `{new_prefix}`."

    async def add_prefix(self, guild_id: int, new_prefix: str) -> tuple[bool, str]:
        """Add an additional prefix (up to MAX_PREFIXES_PER_GUILD)."""
        ordered = await self.get_prefixes_ordered(guild_id)
        if new_prefix in ordered:
            return False, f"Prefix `{new_prefix}` is already configured for this server."
        if len(ordered) >= MAX_PREFIXES_PER_GUILD:
            return (
                False,
                f"This server already has the maximum of **{MAX_PREFIXES_PER_GUILD}** prefixes. Remove one before adding another.",
            )

        await self.conn.execute(
            "INSERT INTO prefixes (guild_id, prefix, is_primary) VALUES (?, ?, 0)",
            (guild_id, new_prefix),
        )
        await self.conn.commit()
        self._prefix_cache.pop(guild_id, None)
        return True, f"Added prefix `{new_prefix}`."

    async def remove_prefix(self, guild_id: int, target_prefix: str) -> tuple[bool, str]:
        """Remove an existing prefix unless it is the last remaining one."""
        ordered = await self.get_prefixes_ordered(guild_id)
        if target_prefix not in ordered:
            return False, f"Prefix `{target_prefix}` is not configured for this server."
        if len(ordered) <= 1:
            return (
                False,
                "You cannot remove the last remaining prefix. Use `set prefix` to change it instead.",
            )

        async with self.conn.execute(
            "SELECT is_primary FROM prefixes WHERE guild_id = ? AND prefix = ?",
            (guild_id, target_prefix),
        ) as cursor:
            row = await cursor.fetchone()
        was_primary = bool(row and row[0] == 1)

        await self.conn.execute(
            "DELETE FROM prefixes WHERE guild_id = ? AND prefix = ?",
            (guild_id, target_prefix),
        )

        if was_primary:
            await self.conn.execute(
                """
                UPDATE prefixes
                SET is_primary = 1
                WHERE rowid = (
                    SELECT rowid FROM prefixes WHERE guild_id = ? ORDER BY rowid ASC LIMIT 1
                )
                """,
                (guild_id,),
            )

        await self.conn.commit()
        self._prefix_cache.pop(guild_id, None)
        return True, f"Removed prefix `{target_prefix}`."

    # ------------------------------------------------------------------
    # Staff Roles
    # ------------------------------------------------------------------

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
    # Perk Roles
    # ------------------------------------------------------------------

    async def upsert_perk_role(
        self, guild_id: int, alias_name: str, role_id: int
    ) -> bool:
        """Insert or update a perk role alias. Returns True if newly created."""
        existing = await self.get_perk_role(guild_id, alias_name)
        if existing is None:
            await self.conn.execute(
                "INSERT INTO perk_roles (guild_id, alias_name, role_id) VALUES (?, ?, ?)",
                (guild_id, alias_name, role_id),
            )
            await self.conn.commit()
            return True

        await self.conn.execute(
            """
            UPDATE perk_roles
            SET alias_name = ?, role_id = ?
            WHERE guild_id = ? AND alias_name = ?
            """,
            (alias_name, role_id, guild_id, alias_name),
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

    async def get_perk_role(
        self, guild_id: int, alias_name: str
    ) -> tuple[str, int] | None:
        async with self.conn.execute(
            """
            SELECT alias_name, role_id
            FROM perk_roles
            WHERE guild_id = ? AND alias_name = ?
            """,
            (guild_id, alias_name),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return str(row[0]), int(row[1])

    async def get_perk_roles(self, guild_id: int) -> dict[str, int]:
        async with self.conn.execute(
            """
            SELECT alias_name, role_id
            FROM perk_roles
            WHERE guild_id = ?
            ORDER BY alias_name COLLATE NOCASE
            """,
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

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
    # Aggregate Snapshot
    # ------------------------------------------------------------------

    async def get_guild_settings(self, guild_id: int) -> GuildSettings:
        return GuildSettings(
            guild_id=guild_id,
            prefixes=await self.get_prefixes_ordered(guild_id),
            staff_roles=await self.get_staff_roles(guild_id),
            perk_roles=await self.get_perk_roles(guild_id),
            chat_channels=await self.get_chat_channels(guild_id),
            bot_admins=await self.get_bot_admins(guild_id),
            always_on_247=await self.is_247_enabled(guild_id),
        )

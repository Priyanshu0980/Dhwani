"""Async SQLite persistence layer for per-guild Dhwani configuration."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import aiosqlite

logger = logging.getLogger("dhwani.database")

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "dhwani.db"


@dataclass(frozen=True, slots=True)
class GuildSettings:
    """Snapshot of all persisted settings for a single Discord guild."""

    guild_id: int
    staff_roles: list[int] = field(default_factory=list)
    perk_roles: dict[str, int] = field(default_factory=dict)
    chat_channels: list[int] = field(default_factory=list)
    admin_roles: list[int] = field(default_factory=list)
    admin_users: list[int] = field(default_factory=list)


class Database:
    """Manages guild-isolated settings in an async SQLite database."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw = db_path or os.getenv("DB_PATH", "").strip() or DEFAULT_DB_PATH
        self.db_path = Path(raw).resolve()
        self._conn: aiosqlite.Connection | None = None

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
        logger.info("Dhwani database ready at %s.", self.db_path)

    async def close(self) -> None:
        """Close the SQLite database connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            logger.info("Dhwani database connection closed.")

    async def _create_tables(self) -> None:
        await self.conn.executescript(
            """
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
                guild_id    INTEGER NOT NULL,
                target_id   INTEGER NOT NULL,
                target_type TEXT NOT NULL CHECK (target_type IN ('role', 'user')),
                PRIMARY KEY (guild_id, target_id, target_type)
            );
            """
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Staff Roles
    # ------------------------------------------------------------------

    async def add_staff_role(self, guild_id: int, role_id: int) -> bool:
        cursor = await self.conn.execute(
            "INSERT OR IGNORE INTO staff_roles (guild_id, role_id) VALUES (?, ?)",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def remove_staff_role(self, guild_id: int, role_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM staff_roles WHERE guild_id = ? AND role_id = ?",
            (guild_id, role_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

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
    # AI Chat Channels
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
    # Bot Admins
    # ------------------------------------------------------------------

    async def add_bot_admin(
        self, guild_id: int, target_id: int, target_type: str = "role"
    ) -> bool:
        cursor = await self.conn.execute(
            """
            INSERT OR IGNORE INTO bot_admins (guild_id, target_id, target_type)
            VALUES (?, ?, ?)
            """,
            (guild_id, target_id, target_type),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def remove_bot_admin(
        self, guild_id: int, target_id: int, target_type: str = "role"
    ) -> bool:
        cursor = await self.conn.execute(
            """
            DELETE FROM bot_admins
            WHERE guild_id = ? AND target_id = ? AND target_type = ?
            """,
            (guild_id, target_id, target_type),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_bot_admins(self, guild_id: int) -> tuple[list[int], list[int]]:
        async with self.conn.execute(
            """
            SELECT target_id, target_type
            FROM bot_admins
            WHERE guild_id = ?
            ORDER BY target_id
            """,
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        role_ids: list[int] = []
        user_ids: list[int] = []
        for target_id, target_type in rows:
            if target_type == "user":
                user_ids.append(int(target_id))
            else:
                role_ids.append(int(target_id))
        return role_ids, user_ids

    async def is_bot_admin(
        self, guild_id: int, user_id: int, role_ids: set[int]
    ) -> bool:
        admin_roles, admin_users = await self.get_bot_admins(guild_id)
        if user_id in admin_users:
            return True
        return bool(role_ids & set(admin_roles))

    # ------------------------------------------------------------------
    # Aggregate Snapshot
    # ------------------------------------------------------------------

    async def get_guild_settings(self, guild_id: int) -> GuildSettings:
        staff_roles = await self.get_staff_roles(guild_id)
        perk_roles = await self.get_perk_roles(guild_id)
        chat_channels = await self.get_chat_channels(guild_id)
        admin_roles, admin_users = await self.get_bot_admins(guild_id)
        return GuildSettings(
            guild_id=guild_id,
            staff_roles=staff_roles,
            perk_roles=perk_roles,
            chat_channels=chat_channels,
            admin_roles=admin_roles,
            admin_users=admin_users,
        )

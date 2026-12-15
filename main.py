"""Entrypoint for Dhwani, the multi-server modular Discord bot."""

from __future__ import annotations

import logging
import os
import sys

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from cogs.telemetry import register_telemetry_db
from database import DEFAULT_PREFIX, Database
from utils.embeds import COLOR_ERROR, register_branding_db, send_card, send_error
from utils.emojis import get_emoji, sync_application_emojis
from utils.logging_hooks import register_logging_db
from utils.permissions import NOT_FOUND_FIX_MSG, ROLE_HIERARCHY_FIX_MSG

BOT_NAME = "Dhwani"
ENABLE_BRANDING = False

_CORE_EXTENSIONS: tuple[str, ...] = (
    "cogs.setup",
    "cogs.config",
    "cogs.help",
    "cogs.roles",
    "cogs.autoroles",
    "cogs.vc",
    "cogs.tempvoice",
    "cogs.chatmod",
    "cogs.music",
    "cogs.chat",
    "cogs.afk",
    "cogs.utility",
    "cogs.fun",
    "cogs.telemetry",
)
INITIAL_EXTENSIONS: tuple[str, ...] = (
    *_CORE_EXTENSIONS,
    *(("cogs.branding",) if ENABLE_BRANDING else ()),
)

logger = logging.getLogger("dhwani")


def _configure_logging() -> None:
    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


async def _resolve_prefix(
    bot: DhwaniBot, message: discord.Message
) -> list[str]:
    if message.guild is None:
        return [DEFAULT_PREFIX]
    return await bot.db.get_prefixes(message.guild.id)


class DhwaniBot(commands.Bot):
    """Dhwani — multi-server modular Discord bot with per-guild SQLite configuration."""

    bot_name: str = BOT_NAME

    def __init__(self, db: Database) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.presences = True

        super().__init__(
            command_prefix=_resolve_prefix,  # type: ignore[arg-type]
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.db = db
        register_branding_db(db)
        register_logging_db(db)
        register_telemetry_db(db)
        self.default_status_text = (
            os.getenv("BOT_STATUS_TEXT", "music & vibes | ?help").strip()
            or "music & vibes | ?help"
        )
        self.tree.on_error = self.on_app_command_error
        self.tree.interaction_check = self._global_app_setup_check  # type: ignore[method-assign]
        self.add_check(self._global_setup_check)
        self._register_core_commands()

    async def _global_setup_check(self, ctx: commands.Context[DhwaniBot]) -> bool:
        """Block guild commands (except ?setup, ?config, ?ping, ?help) until setup_complete is True."""
        if ctx.guild is None:
            return True
        cmd = ctx.command
        root = (
            cmd.root_parent.name
            if (cmd is not None and cmd.root_parent is not None)
            else (cmd.name if cmd is not None else "")
        )
        if root in {"setup", "config", "ping", "help", "syncemojis", "botadmin"}:
            return True
        if await self.db.is_setup_complete(ctx.guild.id):
            return True
        raise commands.CheckFailure(
            "Setup is not complete. A Server Admin must run ?setup before using Dhwani."
        )

    async def _global_app_setup_check(
        self, interaction: discord.Interaction
    ) -> bool:
        """Mirror the ?setup gatekeeper for slash/app commands."""
        if interaction.guild is None:
            return True
        cmd = interaction.command
        root_parent = getattr(cmd, "root_parent", None) if cmd is not None else None
        root = (
            root_parent.name
            if root_parent is not None
            else (cmd.name if cmd is not None else "")
        )
        if root in {"setup", "config", "ping", "help", "syncemojis", "botadmin"}:
            return True
        if await self.db.is_setup_complete(interaction.guild.id):
            return True
        raise app_commands.CheckFailure(
            "Setup is not complete. A Server Admin must run ?setup before using Dhwani."
        )

    def _register_core_commands(self) -> None:
        @self.hybrid_command(
            name="ping",
            description="Check Dhwani's WebSocket latency.",
        )
        async def ping_command(ctx: commands.Context[DhwaniBot]) -> None:
            latency_ms = round(self.latency * 1000)
            await ctx.send(f"Pong! {latency_ms}ms")

    async def set_default_presence(self) -> None:
        """Set Dhwani's default listening status."""
        activity = discord.Activity(
            type=discord.ActivityType.listening,
            name=self.default_status_text,
        )
        await self.change_presence(status=discord.Status.online, activity=activity)

    async def set_music_presence(
        self, track_title: str, artist: str | None = None
    ) -> None:
        """Update Dhwani's status to show the currently playing track."""
        label = f"{track_title} — {artist}" if artist else track_title
        activity = discord.Activity(
            type=discord.ActivityType.listening,
            name=label[:128],
        )
        await self.change_presence(status=discord.Status.online, activity=activity)

    async def setup_hook(self) -> None:
        """Initialize database, resolve team/owner IDs, sync emojis, load cogs, and sync commands."""
        await self.db.connect()

        extra_owner_ids: set[int] = set()
        for env_key in ("BOT_OWNER_ID", "OWNER_ID", "BOT_OWNER_IDS"):
            raw_val = os.getenv(env_key, "")
            for part in raw_val.replace(";", ",").split(","):
                clean = part.strip()
                if clean.isdigit() and int(clean) > 0:
                    extra_owner_ids.add(int(clean))

        if getattr(self.http, "token", None) or "application_info" in self.__dict__:
            try:
                app_info = await self.application_info()
                team = getattr(app_info, "team", None)
                if team is not None:
                    self.owner_id = None
                    self.owner_ids = {m.id for m in team.members} | extra_owner_ids
                    logger.info(
                        "Resolved %d bot owner ID(s) from Developer Team.",
                        len(self.owner_ids),
                    )
                elif app_info.owner is not None:
                    if extra_owner_ids:
                        self.owner_id = None
                        self.owner_ids = {app_info.owner.id} | extra_owner_ids
                    else:
                        self.owner_id = app_info.owner.id
            except discord.HTTPException as exc:
                logger.warning("Could not fetch application_info: %s", exc)
                if extra_owner_ids:
                    self.owner_id = None
                    self.owner_ids = extra_owner_ids
        elif extra_owner_ids:
            self.owner_id = None
            self.owner_ids = extra_owner_ids

        try:
            await sync_application_emojis(self)
        except discord.HTTPException as exc:
            logger.warning("Could not sync dw_* application emojis during setup_hook: %s", exc)

        for extension in INITIAL_EXTENSIONS:
            try:
                await self.load_extension(extension)
                logger.info("Dhwani loaded extension: %s", extension)
            except Exception:
                logger.exception("Dhwani failed to load extension: %s", extension)
                raise

        dev_guild_raw = os.getenv("DEV_GUILD_ID", "").strip()
        if dev_guild_raw.isdigit() and int(dev_guild_raw) > 0:
            guild_obj = discord.Object(id=int(dev_guild_raw))
            self.tree.copy_global_to(guild=guild_obj)
            synced = await self.tree.sync(guild=guild_obj)
            logger.info(
                "Dhwani synced %d slash command(s) to dev guild %s.",
                len(synced),
                dev_guild_raw,
            )
        else:
            synced = await self.tree.sync()
            logger.info("Dhwani synced %d global slash command(s).", len(synced))

    async def close(self) -> None:
        """Cleanly shut down Discord connection and SQLite database."""
        try:
            await super().close()
        finally:
            register_branding_db(None)
            register_logging_db(None)
            register_telemetry_db(None)
            await self.db.close()

    async def on_ready(self) -> None:
        """Log connection readiness and set Dhwani's presence."""
        assert self.user is not None
        logger.info(
            "Dhwani logged in as %s (ID: %s) across %d guild(s).",
            self.user,
            self.user.id,
            len(self.guilds),
        )
        await self.set_default_presence()

    @staticmethod
    def _unwrap_error(error: BaseException) -> BaseException:
        seen: set[int] = set()
        cur: BaseException = error
        while id(cur) not in seen:
            seen.add(id(cur))
            nxt = getattr(cur, "original", None) or getattr(cur, "__cause__", None)
            if nxt is None:
                break
            cur = nxt
        return cur

    async def on_command_error(
        self,
        ctx: commands.Context[DhwaniBot],
        error: commands.CommandError,
    ) -> None:
        """Global public error handler for prefix and hybrid commands."""
        if isinstance(error, commands.CommandNotFound):
            return

        orig = self._unwrap_error(error)
        if isinstance(error, commands.NoPrivateMessage):
            message = "This command can only be used inside a server."
        elif isinstance(error, commands.MissingRequiredArgument):
            message = f"Missing required argument: `{error.param.name}`."
        elif isinstance(error, commands.MemberNotFound):
            err_icon = get_emoji("dw_error", guild=ctx.guild)
            try:
                await send_card(
                    ctx,
                    title=f"{err_icon} Member Not Found",
                    description=f"Could not find **{error.argument}** in this server.",
                    color=COLOR_ERROR,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.debug("Could not send error response for command %s.", ctx.command)
            return
        elif isinstance(orig, commands.MemberNotFound):
            err_icon = get_emoji("dw_error", guild=ctx.guild)
            try:
                await send_card(
                    ctx,
                    title=f"{err_icon} Member Not Found",
                    description=f"Could not find **{orig.argument}** in this server.",
                    color=COLOR_ERROR,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.debug("Could not send error response for command %s.", ctx.command)
            return
        elif isinstance(orig, discord.NotFound):
            message = NOT_FOUND_FIX_MSG
        elif isinstance(orig, discord.Forbidden):
            message = ROLE_HIERARCHY_FIX_MSG
        elif isinstance(error, (commands.ChannelNotFound, commands.RoleNotFound, commands.MessageNotFound)):
            message = NOT_FOUND_FIX_MSG
        elif isinstance(error, commands.BadArgument):
            message = f"Invalid argument: {error}"
        elif isinstance(error, commands.MissingPermissions):
            missing = ", ".join(error.missing_permissions)
            message = f"You are missing required permission(s): `{missing}`."
        elif isinstance(error, commands.BotMissingPermissions):
            missing = ", ".join(error.missing_permissions)
            message = f"{self.bot_name} is missing required permission(s): `{missing}`."
        elif isinstance(error, commands.CommandOnCooldown):
            message = f"Slow down! Try again in `{error.retry_after:.1f}s`."
        elif isinstance(error, commands.CheckFailure):
            message = str(error) or "You do not meet the requirements to run this command."
        else:
            logger.error(
                "Dhwani unhandled prefix command error in '%s'",
                ctx.command.qualified_name if ctx.command else "unknown",
                exc_info=orig,
            )
            message = f"{self.bot_name} ran into an unexpected error while running that command."

        try:
            await send_error(
                ctx,
                "Command Error",
                message,
            )
        except discord.HTTPException:
            logger.debug("Could not send error response for command %s.", ctx.command)

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """Global public error handler for slash commands."""
        orig_cause = self._unwrap_error(error)
        if isinstance(orig_cause, commands.MemberNotFound):
            err_icon = get_emoji("dw_error", guild=interaction.guild)
            try:
                await send_card(
                    interaction,
                    title=f"{err_icon} Member Not Found",
                    description=f"Could not find **{orig_cause.argument}** in this server.",
                    color=COLOR_ERROR,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.debug("Could not send error response to interaction %s.", interaction.id)
            return
        if isinstance(orig_cause, discord.NotFound):
            message = NOT_FOUND_FIX_MSG
        elif isinstance(orig_cause, discord.Forbidden):
            message = ROLE_HIERARCHY_FIX_MSG
        elif isinstance(error, app_commands.NoPrivateMessage):
            message = str(error) or "This command can only be used inside a server."
        elif isinstance(error, app_commands.MissingPermissions):
            missing = ", ".join(error.missing_permissions)
            message = f"You are missing required permission(s): `{missing}`."
        elif isinstance(error, app_commands.BotMissingPermissions):
            missing = ", ".join(error.missing_permissions)
            message = f"{self.bot_name} is missing required permission(s): `{missing}`."
        elif isinstance(error, app_commands.CommandOnCooldown):
            message = f"Slow down! Try again in `{error.retry_after:.1f}s`."
        elif isinstance(error, app_commands.CheckFailure):
            message = str(error) or "You do not meet the requirements to run this command."
        else:
            logger.error(
                "Dhwani unhandled slash command error in '/%s'",
                interaction.command.name if interaction.command else "unknown",
                exc_info=error,
            )
            message = f"{self.bot_name} ran into an unexpected error while running that command."

        try:
            await send_error(
                interaction,
                "Command Error",
                message,
            )
        except discord.HTTPException:
            logger.debug("Could not send error response to interaction %s.", interaction.id)


def main() -> int:
    """Initialize environment, SQLite storage, and run Dhwani."""
    load_dotenv()
    _configure_logging()

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        logger.error(
            "Dhwani could not start: DISCORD_TOKEN is not set. Copy .env.example to .env and add your bot token."
        )
        return 1

    bot = DhwaniBot(db=Database())
    try:
        bot.run(token, log_handler=None)
    except discord.LoginFailure:
        logger.error("Dhwani login failed: invalid DISCORD_TOKEN in .env.")
        return 1
    except KeyboardInterrupt:
        logger.info("Dhwani shutdown requested by user.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

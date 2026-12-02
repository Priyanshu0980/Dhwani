"""Entrypoint for Dhwani, the multi-server modular Discord bot."""

from __future__ import annotations

import logging
import os
import sys

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from database import DEFAULT_PREFIX, Database
from utils.embeds import error_embed, info_embed

BOT_NAME = "Dhwani"

INITIAL_EXTENSIONS: tuple[str, ...] = (
    "cogs.setup",
    "cogs.roles",
    "cogs.music",
    "cogs.chat",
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
    bot: ShaantiNivasBot, message: discord.Message
) -> list[str]:
    if message.guild is None:
        return [DEFAULT_PREFIX]
    return await bot.db.get_prefixes(message.guild.id)


class ShaantiNivasBot(commands.Bot):
    """Dhwani — multi-server modular Discord bot with per-guild SQLite configuration."""

    bot_name: str = BOT_NAME

    def __init__(self, db: Database) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True

        super().__init__(
            command_prefix=_resolve_prefix,  # type: ignore[arg-type]
            intents=intents,
            help_command=None,
        )
        self.db = db
        self.default_status_text = (
            os.getenv("BOT_STATUS_TEXT", "Shaanti Nivas").strip() or "Shaanti Nivas"
        )
        self.tree.on_error = self.on_app_command_error
        self._register_core_commands()

    def _register_core_commands(self) -> None:
        @self.hybrid_command(
            name="ping",
            description="Check if Dhwani is online and show WebSocket latency.",
        )
        async def ping_command(ctx: commands.Context[ShaantiNivasBot]) -> None:
            latency_ms = round(self.latency * 1000)
            await ctx.send(f"Pong! Dhwani is online ({latency_ms}ms)")

        @self.hybrid_command(
            name="help",
            description="See everything Dhwani can do in this server.",
        )
        async def help_command(ctx: commands.Context[ShaantiNivasBot]) -> None:
            if ctx.guild is not None:
                prefixes = await self.db.get_prefixes_ordered(ctx.guild.id)
                primary = prefixes[0]
                prefix_display = ", ".join(f"`{p}`" for p in prefixes)
                server_label = ctx.guild.name
            else:
                primary = DEFAULT_PREFIX
                prefix_display = f"`{DEFAULT_PREFIX}`"
                server_label = "Discord"

            embed = info_embed(
                f"{self.bot_name} — Command Guide",
                (
                    f"Hey! I'm **{self.bot_name}**, hanging out in **{server_label}**.\n"
                    f"Active prefixes: {prefix_display} (or use `/` slash commands)"
                ),
                footer=f"{self.bot_name} • {server_label}",
            )
            embed.add_field(
                name="Music & Voice",
                value=(
                    f"`{primary}join` • `{primary}247` • `{primary}play <query/url>`\n"
                    f"`{primary}pause` • `{primary}resume` • `{primary}skip` • `{primary}queue` • `{primary}stop`"
                ),
                inline=False,
            )
            embed.add_field(
                name="Perk Roles (Staff)",
                value=(
                    f"`{primary}<perk> @user` (toggle) • `{primary}grant @user <perk>` • `{primary}revoke @user <perk>`"
                ),
                inline=False,
            )
            embed.add_field(
                name="Server Setup (Admins / Owner)",
                value=(
                    f"`{primary}set prefix <p>` • `{primary}add prefix <p>` • `{primary}remove prefix <p>` • `{primary}list prefix`\n"
                    f"`{primary}staff @role` • `{primary}perk <name> @role` • `{primary}remove-perk <name>`\n"
                    f"`{primary}activate [#channel]` • `{primary}disable [#channel]` • `{primary}config`\n"
                    f"`{primary}add-admin @user` • `{primary}remove-admin @user` *(Server Owner only)*"
                ),
                inline=False,
            )
            embed.add_field(
                name="AI Chat & Utility",
                value=(
                    f"Mention me, reply to me, or chat in `{primary}activate` channels.\n"
                    f"`{primary}ping` — Check bot latency"
                ),
                inline=False,
            )
            await ctx.send(embed=embed)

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
        """Initialize database, load all cogs, and synchronize slash commands."""
        await self.db.connect()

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

    async def on_command_error(
        self,
        ctx: commands.Context[ShaantiNivasBot],
        error: commands.CommandError,
    ) -> None:
        """Global public error handler for prefix and hybrid commands."""
        # Ignore unknown commands so dynamic ?<perk> @user toggles do not trigger errors.
        if isinstance(error, commands.CommandNotFound):
            return

        orig = getattr(error, "original", error)
        if isinstance(error, commands.NoPrivateMessage):
            message = "This command can only be used inside a server."
        elif isinstance(error, commands.MissingRequiredArgument):
            message = f"Missing required argument: `{error.param.name}`."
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

        footer_scope = ctx.guild.name if ctx.guild else "DM"
        try:
            await ctx.send(
                embed=error_embed(
                    "Command Error",
                    message,
                    footer=f"{self.bot_name} • {footer_scope}",
                )
            )
        except discord.HTTPException:
            logger.debug("Could not send error response for command %s.", ctx.command)

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """Global public error handler for slash commands."""
        if isinstance(error, app_commands.NoPrivateMessage):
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

        footer_scope = interaction.guild.name if interaction.guild else "DM"
        embed = error_embed(
            "Command Error",
            message,
            footer=f"{self.bot_name} • {footer_scope}",
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed)
            else:
                await interaction.response.send_message(embed=embed)
        except discord.HTTPException:
            logger.debug("Could not send error response to interaction %s.", interaction.id)


DhwaniBot = ShaantiNivasBot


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

    bot = ShaantiNivasBot(db=Database())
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

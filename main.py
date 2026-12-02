"""Entrypoint for Dhwani, the modular Discord bot for Shanti Nivas."""

from __future__ import annotations

import logging
import os
import sys

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from utils.config import BotConfig, ConfigError, load_config

BOT_NAME = "Dhwani"

INITIAL_EXTENSIONS: tuple[str, ...] = (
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


class ShaantiNivasBot(commands.Bot):
    """Dhwani — modular Discord bot for the Shaanti Nivas community server."""

    bot_name: str = BOT_NAME

    def __init__(self, config: BotConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True

        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
        )
        self.config = config
        self.tree.on_error = self.on_app_command_error
        self._register_core_commands()

    def _register_core_commands(self) -> None:
        @self.tree.command(
            name="help",
            description="See everything Dhwani can do in Shaanti Nivas.",
        )
        async def help_command(interaction: discord.Interaction) -> None:
            embed = discord.Embed(
                title=f"{self.bot_name} — {self.config.server_name} Guide",
                description=(
                    f"Hey! I'm **{self.bot_name}**, hanging out in **{self.config.server_name}**. "
                    "Here's what I can help with:"
                ),
                color=discord.Color.blurple(),
            )
            embed.add_field(
                name="Music",
                value=(
                    "`/play <query_or_url>` — Play YouTube or Spotify tracks/playlists\n"
                    "`/pause` • `/resume` • `/skip` • `/queue` • `/stop`"
                ),
                inline=False,
            )
            embed.add_field(
                name="Perk Roles (Staff)",
                value="`/grant <member> <role>` • `/revoke <member> <role>`",
                inline=False,
            )
            embed.add_field(
                name="Chat",
                value=(
                    f"Mention me, reply to my messages, or drop a message in configured AI chat channels."
                ),
                inline=False,
            )
            embed.set_footer(text=f"{self.bot_name} • {self.config.server_name}")
            await interaction.response.send_message(embed=embed, ephemeral=True)

    async def set_default_presence(self) -> None:
        """Set Dhwani's default status to Listening to Shaanti Nivas."""
        activity = discord.Activity(
            type=discord.ActivityType.listening,
            name=self.config.server_name,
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
        """Load all cogs and synchronize slash commands."""
        for extension in INITIAL_EXTENSIONS:
            try:
                await self.load_extension(extension)
                logger.info("Dhwani loaded extension: %s", extension)
            except Exception:
                logger.exception("Dhwani failed to load extension: %s", extension)
                raise

        if self.config.guild_id:
            guild_obj = discord.Object(id=self.config.guild_id)
            self.tree.copy_global_to(guild=guild_obj)
            synced = await self.tree.sync(guild=guild_obj)
            logger.info(
                "Dhwani synced %d slash command(s) to guild %s.",
                len(synced),
                self.config.guild_id,
            )
        else:
            synced = await self.tree.sync()
            logger.info("Dhwani synced %d global slash command(s).", len(synced))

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

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """Global error handler for slash commands."""
        if isinstance(error, app_commands.NoPrivateMessage):
            message = "This command can only be used inside a server."
        elif isinstance(error, app_commands.MissingPermissions):
            missing = ", ".join(error.missing_permissions)
            message = f"You are missing required permission(s): `{missing}`."
        elif isinstance(error, app_commands.BotMissingPermissions):
            missing = ", ".join(error.missing_permissions)
            message = f"{self.bot_name} is missing required permission(s): `{missing}`."
        elif isinstance(error, app_commands.CommandOnCooldown):
            message = f"Slow down! Try again in `{error.retry_after:.1f}s`."
        elif isinstance(error, app_commands.CheckFailure):
            message = "You do not meet the requirements to run this command."
        else:
            logger.exception(
                "Dhwani encountered an unhandled slash command error in '/%s': %s",
                interaction.command.name if interaction.command else "unknown",
                error,
            )
            message = f"{self.bot_name} ran into an unexpected error while running that command."

        embed = discord.Embed(
            title="Command Error",
            description=message,
            color=discord.Color.red(),
        )
        embed.set_footer(text=f"{self.bot_name} • {self.config.server_name}")
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except discord.HTTPException:
            logger.debug("Could not send error response to interaction %s.", interaction.id)


DhwaniBot = ShaantiNivasBot


def main() -> int:
    """Initialize environment, config, and run Dhwani."""
    load_dotenv()
    _configure_logging()

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        logger.error(
            "Dhwani could not start: DISCORD_TOKEN is not set. Copy .env.example to .env and add your bot token."
        )
        return 1

    try:
        config = load_config()
    except ConfigError as exc:
        logger.error("Dhwani configuration error: %s", exc)
        return 1

    bot = ShaantiNivasBot(config=config)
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

"""Interactive module-based ?help / /help command guide for Dhwani."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from database import DEFAULT_PREFIX
from utils.embeds import error_embed, info_embed

if TYPE_CHECKING:
    from main import DhwaniBot


@dataclass(frozen=True, slots=True)
class HelpModule:
    """Definition of a bot module shown in the ?help dropdown."""

    key: str
    label: str
    summary: str
    commands_template: str


HELP_MODULES: tuple[HelpModule, ...] = (
    HelpModule(
        key="setup_config",
        label="Setup & Config",
        summary="Server setup wizard, prefixes, staff tiers, and log channels.",
        commands_template=(
            "`{p}setup` — Interactive setup wizard & auto-creator (Admin+)\n"
            "`{p}config` — View Bot Admins, Management roles, and channels\n"
            "`{p}config bot-admin @user` • `{p}config management @role`\n"
            "`{p}config vc-mod [@role]` (`vcmod`) • `{p}config chat-mod [@role]` (`chatmod`)\n"
            "`{p}config jail-role [@role]` • `{p}config jail/punishments/modlogs [#ch]`\n"
            "`{p}prefix add/set/remove/list <prefix>` (Admin+)"
        ),
    ),
    HelpModule(
        key="roles",
        label="Roles",
        summary="Interactive role dropdowns and instant `?bind_name` role toggles.",
        commands_template=(
            "`{p}role add @user` — Multi-select dropdown to add authorized roles\n"
            "`{p}role remove @user` — Multi-select dropdown to remove authorized roles\n"
            "`{p}<bind_name> @user` — Instantly toggle a Mod or Binded role\n"
            "`{p}config mod @role <name>` • `{p}config mod-list [@role]`\n"
            "`{p}config mod-add @role <names>` • `{p}config mod-remove @role <names>`\n"
            "`{p}config role @role [bind_name]` • `{p}config role-list`"
        ),
    ),
    HelpModule(
        key="chatmod",
        label="Chat Moderation",
        summary="Warnings, timeouts, jails, purge, cases, and channel locks.",
        commands_template=(
            "`{p}warn @user <reason>` • `{p}unwarn @user <warn_id>` • `{p}warnings @user`\n"
            "`{p}mute @user [duration] [reason]` (1m–28d, default 4h) • `{p}unmute @user`\n"
            "`{p}jail @user [duration] [reason]` (min 1h, default 4h) • `{p}unjail @user`\n"
            "`{p}purge <1-50>` • `{p}purge @user <1-50>` • `{p}purge bots <1-50>` (Mgmt+)\n"
            "`{p}chathistory @user` (`{p}history`) • `{p}cases @user` (Mgmt+)\n"
            "`{p}lock` • `{p}unlock` (Admin+)"
        ),
    ),
    HelpModule(
        key="vc",
        label="Voice Channel",
        summary="VC requests, drag/pull, VC mute/deafen/ban, and VC bomb.",
        commands_template=(
            "`{p}vcreq @user` • `{p}vcinv @user` — Member VC join requests & invites\n"
            "`{p}vcdragme @user` • `{p}vcmute` / `{p}vcunmute` • `{p}vcdeaf` / `{p}vcundeaf` (VC Mod+)\n"
            "`{p}vchistory @user` — Paginated VC punishment history (VC Mod+)\n"
            "`{p}vcpull @user` • `{p}vcdrag @user #vc` • `{p}vcdc @user` (Mgmt+)\n"
            "`{p}vcban @user [dur] [reason]` • `{p}vcunban @user` (Mgmt+)\n"
            "`{p}vcpullall #vc` • `{p}vcbomb @user` • `{p}vcbomb stop @user` (Admin+)"
        ),
    ),
    HelpModule(
        key="music",
        label="Music",
        summary="YouTube & Spotify playback with queue controls and 24/7 mode.",
        commands_template=(
            "`{p}join` — Join your voice channel • `{p}247` — Toggle 24/7 stay mode\n"
            "`{p}play <query/url>` • `{p}play sp <query>` • `{p}play yt <query>`\n"
            "`{p}pause` • `{p}resume` • `{p}skip` • `{p}stop`\n"
            "`{p}loop [track|queue]` • `{p}shuffle` • `{p}queue`"
        ),
    ),
    HelpModule(
        key="ai",
        label="AI Chat",
        summary="Natural conversation in activated channels (slash config only).",
        commands_template=(
            "`/activate [channel]` — Enable selective AI replies in a channel\n"
            "`/disable [channel]` — Disable auto-chiming in a channel\n"
            "`/proactive <on|off>` — Toggle quiet-chat pings (Admin/Bot Admin)\n"
            "Tag **@Dhwani**, reply to her, or say `dhwani` in chat anywhere."
        ),
    ),
    HelpModule(
        key="branding",
        label="Branding",
        summary="Custom per-server avatar, banner, bio, color, and name font.",
        commands_template=(
            "`{p}brand` — View current per-server branding settings\n"
            "`{p}brand avatar <url/attachment>` • `{p}brand banner <url/attachment>`\n"
            "`{p}brand bio <text>` • `{p}brand color <hex>`\n"
            "`{p}brand font <font> [effect] [hex]` • `{p}brand font reset`\n"
            "`{p}brand reset` — Reset server branding to defaults"
        ),
    ),
    HelpModule(
        key="utility",
        label="Utility",
        summary="Nickname manager, AFK system, avatars, banners, and latency.",
        commands_template=(
            "`{p}nick [@user] [name/reset]` — Change or reset nicknames (Mod+)\n"
            "`{p}afk [reason]` — Set AFK status with mention tracking\n"
            "`{p}avatar [@user]` (`{p}av`) • `{p}banner [@user]`\n"
            "`{p}serveravatar [@user]` (`{p}sav`) • `{p}serverbanner [@user]` (`{p}sbanner`)\n"
            "`{p}ping` — Check bot WebSocket latency"
        ),
    ),
)

MODULES_BY_KEY: dict[str, HelpModule] = {m.key: m for m in HELP_MODULES}


class HelpModuleSelect(discord.ui.Select):
    """Dropdown selector to switch between Overview and individual Dhwani modules."""

    def __init__(self, current_key: str = "overview") -> None:
        options = [
            discord.SelectOption(
                label="Main Overview",
                value="overview",
                description="Browse all Dhwani modules",
                default=(current_key == "overview"),
            )
        ]
        for mod in HELP_MODULES:
            options.append(
                discord.SelectOption(
                    label=mod.label,
                    value=mod.key,
                    description=mod.summary[:100],
                    default=(current_key == mod.key),
                )
            )
        super().__init__(
            placeholder="Select a module to view its commands...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, HelpView):
            return
        if interaction.user.id != view.invoker_id:
            await interaction.response.send_message(
                embed=error_embed(
                    "Not For You",
                    f"Only <@{view.invoker_id}> can control this help menu.",
                    guild_id=view.guild_id,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        selected = self.values[0]
        view.selected_key = selected
        for opt in self.options:
            opt.default = opt.value == selected

        await interaction.response.edit_message(
            embed=view.build_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class HelpView(discord.ui.View):
    """Interactive module-based ?help view locked to the command invoker."""

    def __init__(
        self,
        *,
        invoker_id: int,
        guild_id: int | None,
        server_label: str,
        primary_prefix: str,
        all_prefixes: list[str],
    ) -> None:
        super().__init__(timeout=60)
        self.invoker_id = invoker_id
        self.guild_id = guild_id
        self.server_label = server_label
        self.primary_prefix = primary_prefix
        self.all_prefixes = all_prefixes
        self.selected_key = "overview"
        self.message: discord.Message | None = None
        self.add_item(HelpModuleSelect(self.selected_key))

    def build_embed(self) -> discord.Embed:
        prefix_list = ", ".join(f"`{p}`" for p in self.all_prefixes)
        if self.selected_key == "overview":
            lines = [f"**{m.label}** — {m.summary}" for m in HELP_MODULES]
            return info_embed(
                f"Dhwani Help — {self.server_label}",
                (
                    f"Prefixes: {prefix_list} • Slash `/` supported\n"
                    "Pick a module below to view its commands:\n\n"
                    + "\n".join(lines)
                ),
                guild_id=self.guild_id,
            )

        mod = MODULES_BY_KEY[self.selected_key]
        body = mod.commands_template.format(p=self.primary_prefix)
        return info_embed(
            f"Dhwani Help • {mod.label}",
            f"{mod.summary}\n\n{body}",
            guild_id=self.guild_id,
        )

    async def on_timeout(self) -> None:
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True  # type: ignore[attr-defined]
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass


class HelpCog(commands.Cog, name="Help"):
    """Interactive module-based ?help / /help command."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="help",
        description="Browse Dhwani's modules and commands interactively.",
    )
    async def help_cmd(self, ctx: commands.Context[DhwaniBot]) -> None:
        if ctx.guild is not None:
            prefixes = await self.bot.db.get_prefixes_ordered(ctx.guild.id)
            primary = prefixes[0]
            server_label = ctx.guild.name
            guild_id = ctx.guild.id
        else:
            prefixes = [DEFAULT_PREFIX]
            primary = DEFAULT_PREFIX
            server_label = "Discord"
            guild_id = None

        view = HelpView(
            invoker_id=ctx.author.id,
            guild_id=guild_id,
            server_label=server_label,
            primary_prefix=primary,
            all_prefixes=prefixes,
        )
        sent = await ctx.send(
            embed=view.build_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent


async def setup(bot: DhwaniBot) -> None:
    """Register HelpCog with the bot."""
    await bot.add_cog(HelpCog(bot))

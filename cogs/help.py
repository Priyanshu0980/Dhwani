"""Minimal, clutter-free interactive ?help / /help command guide for Dhwani."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from database import DEFAULT_PREFIX
from utils.embeds import error_embed, info_embed
from utils.emojis import get_emoji

if TYPE_CHECKING:
    from main import DhwaniBot


@dataclass(frozen=True, slots=True)
class HelpModule:
    """Definition of a bot module shown in the ?help dropdown."""

    key: str
    emoji: str
    label: str
    aliases: tuple[str, ...]
    commands_template: str


HELP_MODULES: tuple[HelpModule, ...] = (
    HelpModule(
        key="setup_config",
        emoji="⚙️",
        label="Setup & Config",
        aliases=("setup", "config", "cfg", "prefix", "prefixes", "setupconfig", "setup & config"),
        commands_template=(
            "`{p}setup` — Interactive setup wizard & auto-creator\n"
            "`{p}config` — View Bot Admins, Management roles, and channels\n"
            "`{p}config bot-admin @user` • `{p}config management @role`\n"
            "`{p}config vc-mod [@role]` (`vcmod`) • `{p}config chat-mod [@role]` (`chatmod`)\n"
            "`{p}config jail-role [@role]` • `{p}config mute-role [@role]`\n"
            "`{p}config jail/punishments/modlogs [#ch]` • `{p}prefix add/set/remove/list`"
        ),
    ),
    HelpModule(
        key="roles",
        emoji="🎭",
        label="Roles",
        aliases=("role", "roles", "bind", "binds"),
        commands_template=(
            "`{p}role add @user` — Dropdown to add authorized roles\n"
            "`{p}role remove @user` — Dropdown to remove authorized roles\n"
            "`{p}<bind_name> @user` — Instantly toggle a Mod or Binded role\n"
            "`{p}config mod @role <name>` • `{p}config mod-list [@role]`\n"
            "`{p}config mod-add @role <names>` • `{p}config mod-remove @role <names>`\n"
            "`{p}config role @role [bind_name]` • `{p}config role-list`"
        ),
    ),
    HelpModule(
        key="autoroles",
        emoji="🪪",
        label="AutoRoles",
        aliases=("autorole", "autoroles", "vcrole", "tagrole", "vanityrole"),
        commands_template=(
            "`{p}vcrole humans add/remove @role` • `{p}vcrole bots add/remove @role`\n"
            "`{p}vcrole list` — View configured VC AutoRoles\n"
            "`{p}tagrole add/remove @role` • `{p}tagrole refresh` • `{p}tagrole list`\n"
            "`{p}vanityrole add @role [/slug]` • `{p}vanityrole remove @role` • `{p}vanityrole list`"
        ),
    ),
    HelpModule(
        key="chatmod",
        emoji="🛡️",
        label="Chat Moderation",
        aliases=("chatmod", "chat mod", "chat moderation", "chat", "mod", "moderation"),
        commands_template=(
            "`{p}warn @user <reason>` • `{p}unwarn @user <warn_id>` • `{p}warnings @user`\n"
            "`{p}mute @user [duration] [reason]` (1m–28d, default 4h) • `{p}unmute @user`\n"
            "`{p}jail @user [duration] [reason]` (min 1h, default 4h) • `{p}unjail @user`\n"
            "`{p}purge <1-50>` • `{p}purge @user <1-50>` • `{p}purge bots <1-50>`\n"
            "`{p}chathistory @user` (`{p}history`) • `{p}cases @user`\n"
            "`{p}lock` • `{p}unlock`"
        ),
    ),
    HelpModule(
        key="vc",
        emoji="🔊",
        label="Voice Channel",
        aliases=("vc", "voice", "voice channel", "voicechannel"),
        commands_template=(
            "`{p}vcreq @user` • `{p}vcinv @user` — Member VC join requests & invites\n"
            "`{p}vcdragme @user` • `{p}vcmute` / `{p}vcunmute` • `{p}vcdeaf` / `{p}vcundeaf`\n"
            "`{p}vchistory @user` — Paginated VC punishment history\n"
            "`{p}vcpull @user` • `{p}vcdrag @user #vc` • `{p}vcdc @user`\n"
            "`{p}vcban @user [dur] [reason]` • `{p}vcunban @user`\n"
            "`{p}vcpullall #vc` • `{p}vcbomb @user` • `{p}vcbomb stop @user`"
        ),
    ),
    HelpModule(
        key="tempvoice",
        emoji="🎙️",
        label="TempVoice",
        aliases=("tempvoice", "tempvc", "temp", "temp vc", "temp voice"),
        commands_template=(
            "`{p}setup tempvc` — Owner-only idempotent TempVoice setup\n"
            "`/config tempvc <interface|logs|creator|remove>` — Admin config\n"
            "`/tempvc <name|limit|privacy|claim|transfer|delete>` — Room controls\n"
            "`/tempvc user <block|unblock|trust|untrust|invite|kick>` — Access controls"
        ),
    ),
    HelpModule(
        key="music",
        emoji="🎵",
        label="Music",
        aliases=("music", "song", "songs"),
        commands_template=(
            "`{p}join` • `{p}disconnect` (`{p}dc`) • `{p}247` — Session VC & 24/7\n"
            "`{p}play <query/url>` (`{p}p`) • `{p}to @user` — Play & session owner\n"
            "`{p}add <song> <pos>` • `{p}remove <pos>` • `{p}clear` — Queue control\n"
            "`{p}skip` (`{p}s`) • `{p}loop <track(t)|queue(q)|reset(r)>` • `{p}shuffle`\n"
            "`{p}autoplay` • `{p}filter <8d|lofi|slowmo|reset>`\n"
            "`{p}pause` • `{p}resume` • `{p}queue` • `{p}stop`"
        ),
    ),
    HelpModule(
        key="ai",
        emoji="🤖",
        label="AI Chat",
        aliases=("ai", "aichat", "ai chat", "chatbot"),
        commands_template=(
            "`{p}chat <message>` (`/chat`) — Talk directly with Dhwani\n"
            "`/activate [channel]` • `/disable [channel]` • `/proactive <on|off>`\n"
            "`{p}ai roles <add|remove|list>` (`/ai roles`) — Manage AI-assignable roles\n"
            "`{p}chatconfig` (`/chat-config`) — Configure support, rules, lore & self-roles\n"
            "Or ping **@Dhwani** / reply to her anywhere in chat."
        ),
    ),
    HelpModule(
        key="branding",
        emoji="🎨",
        label="Branding",
        aliases=("branding", "brand"),
        commands_template=(
            "`{p}branding` (`{p}brand`) — View current per-server branding settings\n"
            "`{p}branding name <text>` • `{p}branding font <font> [effect] [color]`\n"
            "`{p}branding fcolor <#hex>` • `{p}branding gcolor <#hex>` • `{p}branding color <hex>`\n"
            "`{p}branding avatar <url/file>` (`pfp`) • `{p}branding banner <url/file>`\n"
            "`{p}branding bio <text>` • `{p}branding reset [target]`"
        ),
    ),
    HelpModule(
        key="fun",
        emoji=get_emoji("mod_fun"),
        label="Fun",
        aliases=("fun", "gay", "lesbian", "pp", "ship", "quote"),
        commands_template=(
            "`{p}ship <@user1> [@user2]` — 16:9 compatibility card for 1 or 2 members\n"
            "`{p}quote <message>` — Custom 16:9 quote graphic (reply supported)\n"
            "`{p}gay [@user]` — Check gaydar percentage (0–100%)\n"
            "`{p}lesbian [@user]` — Check lesbian percentage (0–100%)\n"
            "`{p}pp [@user]` — Measure pp size (0–12 inches)"
        ),
    ),
    HelpModule(
        key="utility",
        emoji="🔧",
        label="Utility",
        aliases=("utility", "util", "utils", "nick", "afk", "userinfo", "ui", "whois", "serverinfo", "si", "server"),
        commands_template=(
            "`{p}userinfo [@user/id]` (`{p}ui`, `{p}whois`) — Inspect profile, permissions, names & avatar\n"
            "`{p}serverinfo` (`{p}si`) — View server stats, tag usage, channels & assets\n"
            "`{p}server banner` • `{p}server avatar` (`{p}server icon`) — Full-res server assets\n"
            "`{p}nick [@user] [name/reset]` — Change or reset nicknames\n"
            "`{p}afk [reason]` — Set AFK status with mention tracking\n"
            "`{p}avatar [@user]` (`{p}av`) • `{p}banner [@user]`\n"
            "`{p}serveravatar [@user]` (`{p}sav`) • `{p}serverbanner [@user]` (`{p}sbanner`)\n"
            "`{p}ping` — Check Websocket, API, and database latency"
        ),
    ),
)

MODULES_BY_KEY: dict[str, HelpModule] = {m.key: m for m in HELP_MODULES}

MODULE_ALIAS_MAP: dict[str, str] = {}
for _mod in HELP_MODULES:
    MODULE_ALIAS_MAP[_mod.key.lower()] = _mod.key
    MODULE_ALIAS_MAP[_mod.label.lower()] = _mod.key
    for _alias in _mod.aliases:
        MODULE_ALIAS_MAP[_alias.lower()] = _mod.key


def _active_modules(include_branding: bool | None = None) -> tuple[HelpModule, ...]:
    return HELP_MODULES


def resolve_help_module_key(
    raw: str | None,
    *,
    include_branding: bool | None = None,
) -> str:
    """Resolve user-supplied module name/shortcut to a module key, or 'overview'."""
    if not raw:
        return "overview"
    cleaned = " ".join(raw.strip().lower().split())
    if not cleaned:
        return "overview"
    return MODULE_ALIAS_MAP.get(cleaned, "overview")


class HelpModuleSelect(discord.ui.Select):
    """Sleek dropdown selector with only label and emoji per option."""

    def __init__(
        self,
        current_key: str = "overview",
        *,
        modules: tuple[HelpModule, ...] = HELP_MODULES,
    ) -> None:
        options = [
            discord.SelectOption(
                label="Overview",
                value="overview",
                emoji="🏠",
                default=(current_key == "overview"),
            )
        ]
        for mod in modules:
            options.append(
                discord.SelectOption(
                    label=mod.label,
                    value=mod.key,
                    emoji=mod.emoji,
                    default=(current_key == mod.key),
                )
            )
        super().__init__(
            placeholder="Select a module...",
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
    """Minimal interactive module-based ?help view locked to the command invoker."""

    def __init__(
        self,
        *,
        invoker_id: int,
        guild_id: int | None,
        server_label: str,
        primary_prefix: str,
        all_prefixes: list[str],
        selected_key: str = "overview",
        include_branding: bool | None = None,
    ) -> None:
        super().__init__(timeout=60)
        self.invoker_id = invoker_id
        self.guild_id = guild_id
        self.server_label = server_label
        self.primary_prefix = primary_prefix
        self.all_prefixes = all_prefixes
        self.modules = _active_modules(include_branding)
        active_keys = {m.key for m in self.modules}
        self.selected_key = selected_key if selected_key in active_keys else "overview"
        self.message: discord.Message | None = None
        self.add_item(HelpModuleSelect(self.selected_key, modules=self.modules))

    def build_embed(self) -> discord.Embed:
        if self.selected_key == "overview":
            lines = [f"{m.emoji} **{m.label}**" for m in self.modules]
            return info_embed(
                f"Dhwani Help — {self.server_label}",
                (
                    "\n".join(lines)
                    + f"\n\nSelect a module below or run `{self.primary_prefix}help <module>`."
                ),
                guild_id=self.guild_id,
            )

        mod = MODULES_BY_KEY[self.selected_key]
        body = mod.commands_template.format(p=self.primary_prefix)
        return info_embed(
            f"{mod.emoji} {mod.label}",
            body,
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
    """Minimal interactive module-based ?help / /help command."""

    def __init__(self, bot: DhwaniBot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="help",
        description="Browse Dhwani's modules and commands.",
    )
    @app_commands.describe(
        module_name="Optional module name (config, roles, chatmod, vc, tempvc, music, ai, fun, utility)."
    )
    async def help_cmd(
        self,
        ctx: commands.Context[DhwaniBot],
        *,
        module_name: str | None = None,
    ) -> None:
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

        include_branding = self.bot.get_cog("Branding") is not None
        selected_key = resolve_help_module_key(
            module_name, include_branding=include_branding
        )
        view = HelpView(
            invoker_id=ctx.author.id,
            guild_id=guild_id,
            server_label=server_label,
            primary_prefix=primary,
            all_prefixes=prefixes,
            selected_key=selected_key,
            include_branding=include_branding,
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

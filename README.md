# Dhwani — Multi-Utility Discord Bot

**Dhwani** is a modular, multi-server Discord bot built with `discord.py` (`commands.hybrid_command` + Cogs), **Discord Components V2** card layouts, and async SQLite (`aiosqlite`) persistence in `data/dhwani.db`.

## Features

1. **Components V2 Cards & Per-Server Branding (`utils/embeds.py`, `cogs/branding.py`)**
   - Uses `discord.ui.LayoutView`, `Container`, `TextDisplay`, `Separator`, `Section`, and `MediaGallery` with standardized accent colors (**Green** `0x2ECC71`, **Red** `0xE74C3C`, **Blue** `0x3498DB`, **Yellow** `0xF1C40F`).
   - Admins can customize Dhwani per server with `?brand avatar`, `?brand banner`, `?brand bio`, `?brand color <hex>`, `?brand footer <text>`, and `?brand reset`.
2. **Unified Prefix Management (`cogs/setup.py`)**
   - `?` is permanent and non-removable; Server Administrators / Server Owner can manage up to **2 extra custom prefixes** (3 total) via `?prefix add`, `?prefix set`, `?prefix remove`, and `?prefix list`.
3. **Tiered Role Management & Configuration (`cogs/config.py`, `cogs/roles.py`, `utils/logging_hooks.py`)**
   - Strict hierarchy: **Dhwani > Management > Mod > Binded Perks**, blocking dangerous permissions and name collisions with `bot.all_commands`.
   - `?config ...`: `bot-admin` (Owner/Admin only), `management`, `management-remove`, `management-list`, `mod @role <name>`, `mod-delete`, `mod-list [@role]`, `mod-add @role <a,b>`, `mod-remove @role <a,b>`, `role @role [name]`, `role-list`.
   - Member-facing commands: `?{bind_name} @user` dynamic toggles, `?role add @user` and `?role remove @user` interactive dropdowns, and `log_role_action(...)` audit hook when `role_log_channel_id` is set.
4. **Voice Channel (VC) Module (`cogs/vc.py`, `utils/logging_hooks.py`)**
   - Member commands (10s cooldown): `?vcreq @user`, `?vcinv @user` (Accept/Reject buttons, notifies target only).
   - Management moderation (2s cooldown): `?vcpull`, `?vcdrag`, `?vcdragme`, `?vcdc`, `?vcmute`/`?vcunmute`, `?vcdeaf`/`?vcundeaf`, `?vcban`/`?vcunban`, `?vchistory @user` (persistent SQLite timers, history & command logs, `pending_revert`, and `is_public_vc` TempVoice protection).
   - Admin commands: `?vcpullall #vc` (0.4s rate-limit safe delay) and `?vcbomb @user` / `?vcbomb stop @user` (5m across public VCs, persists across leaves/rejoins).
5. **Music Player (`cogs/music.py`)**
   - `?join`, `?247`, `?play <query/url>`, `?play sp <query>`, `?play yt <query>`, `?loop [track|queue]`, `?shuffle`, `?pause`, `?resume`, `?skip`, `?queue`, `?stop`.
   - Lazy-loads YouTube playlists (`list=`) and Spotify playlists/albums (`/playlist/`, `/album/`) up to 100 tracks.
5. **AFK System (`cogs/afk.py`)**
   - `?afk [reason]` (45s per-user cooldown, 120-char cap, up to 25 saved pings) replies when AFK users are pinged and delivers a welcome-back summary (latest 15 pings) with `[Jump to message]` links.
6. **Selective AI Chatbot, User Memory & Proactive Pings (`cogs/chat.py`, `persona.txt`)**
   - Swappable **Groq** / **Google Gemini** provider, 18-message rolling context cache per `(guild_id, channel_id)`, and up to 8 learned facts per user in SQLite (`user_memories`).
   - Always replies on `@mention`, direct replies, or `"dhwani"`; chimes in selectively in `?activate` channels without spamming. Supports `?proactive on/off` and simulated AFK after 3+ hours quiet.
7. **Utility & Minimal Ping (`cogs/utility.py`, `main.py`)**
   - `?nick [@user] [new_nickname|reset]`, `?avatar` (`av`), `?banner`, `?serveravatar` (`sav`), `?serverbanner` (`sbanner`), and plain-text `?ping` (`Pong! <latency>ms`).

---

## Setup

### 1. Discord Developer Portal
1. Create an application and put the Bot Token in `.env` (`DISCORD_TOKEN`).
2. Under **Bot -> Privileged Gateway Intents**, enable **Presence Intent**, **Server Members Intent**, and **Message Content Intent**.
3. Invite Dhwani with `bot` + `applications.commands` scopes and permissions: `Manage Roles`, `Manage Nicknames`, `Move Members`, `Mute Members`, `Deafen Members`, `View Channels`, `Send Messages`, `Embed Links`, `Add Reactions`, `Read Message History`, `Connect`, `Speak`.
4. Drag Dhwani's role above any perk/staff roles and nicknames she will manage.

### 2. Run Locally or via Docker
```bash
cp .env.example .env
# Fill in DISCORD_TOKEN, SPOTIPY_*, GROQ_API_KEY / GEMINI_API_KEY, optional TENOR_API_KEY
pip install -r requirements.txt
python main.py
```

Docker:
```bash
docker build -t dhwani-bot .
docker run -d --name dhwani-bot --restart unless-stopped \
  --env-file .env \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/persona.txt:/app/persona.txt:ro \
  dhwani-bot
```

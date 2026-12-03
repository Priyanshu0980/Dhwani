# Dhwani — Multi-Server Discord Bot

**Dhwani** is a modular, multi-server Discord bot built with `discord.py` (`commands.hybrid_command` + Cogs), **Discord Components V2** card layouts, and async SQLite (`aiosqlite`) persistence in `data/dhwani.db`.

## Features

1. **Components V2 Cards & Per-Server Branding (`utils/embeds.py`, `cogs/branding.py`)**
   - Uses `discord.ui.LayoutView`, `Container`, `TextDisplay`, `Separator`, `Section`, and `MediaGallery` with standardized accent colors (**Green** `0x2ECC71`, **Red** `0xE74C3C`, **Blue** `0x3498DB`, **Yellow** `0xF1C40F`).
   - Admins can customize Dhwani per server with `?brand avatar`, `?brand banner`, `?brand bio`, `?brand color <hex>`, `?brand footer <text>`, and `?brand reset`.
2. **Unified Prefix Management (`cogs/setup.py`)**
   - `?` is permanent and non-removable; Server Administrators / Server Owner can manage up to **2 extra custom prefixes** (3 total) via `?prefix add`, `?prefix set`, `?prefix remove`, and `?prefix list`.
3. **Tiered Role Management & Interactive Dropdown (`cogs/roles.py`)**
   - Unified `?role` group:
     - **Owner / Bot Owner:** `role bot-admin @user`, `role management @role`
     - **Management / Owner:** `role staff @role`, `role set <name> @role [@staff_role]`, `role delete <name>` (blocks roles >= Dhwani's highest role or with dangerous permissions)
     - **Staff / Management:** `role add <name> @user`, `role remove <name> @user`, `role list [@staff_role]`, and `?role @user` interactive multi-select dropdown + **Submit** button.
4. **Music Player (`cogs/music.py`)**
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
3. Invite Dhwani with `bot` + `applications.commands` scopes and permissions: `Manage Roles`, `Manage Nicknames`, `View Channels`, `Send Messages`, `Embed Links`, `Add Reactions`, `Read Message History`, `Connect`, `Speak`.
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

# Dhwani — Multi-Server Discord Bot

**Dhwani** is a modular, multi-server Discord bot built with `discord.py` (`commands.hybrid_command` + Cogs), **Discord Components V2** card layouts, and async SQLite (`aiosqlite`) persistence in `data/dhwani.db`.

## Features

1. **Components V2 Cards (`utils/embeds.py`)**
   - Uses `discord.ui.LayoutView`, `Container`, `TextDisplay`, and `Separator` with standardized accent colors (**Green** `0x2ECC71`, **Red** `0xE74C3C`, **Blue** `0x3498DB`, **Yellow** `0xF1C40F`), with automatic Embed fallback when interactive Views are attached.
2. **Unified Prefix Management (`cogs/setup.py`)**
   - `?` is permanent and non-removable; Server Administrators / Server Owner can add up to **2 extra custom prefixes** (3 total) via `?prefix add`, `?prefix set`, `?prefix remove`, and `?prefix list`.
3. **Tiered Role Management & Interactive Dropdown (`cogs/roles.py`)**
   - Unified `?role` group:
     - **Owner / Bot Owner:** `role bot-admin @user`, `role management @role`
     - **Management / Owner:** `role staff @role`, `role set <name> @role [@staff_role]`, `role delete <name>` (blocks roles >= Dhwani's highest role or with dangerous permissions)
     - **Staff / Management:** `role add <name> @user`, `role remove <name> @user`, `role list [@staff_role]`, and `?role @user` interactive multi-select dropdown + **Submit** button.
4. **Music Player (`cogs/music.py`)**
   - `?join`, `?247` (persisted per guild), `?play <query/url>`, `?play sp <query>` (Spotify search), `?play yt <query>` (YouTube search), `?pause`, `?resume`, `?skip`, `?queue`, `?stop`.
5. **AFK System (`cogs/afk.py`)**
   - `?afk [reason]` saves AFK status in SQLite, replies when AFK users are pinged, logs missed pings, and posts a welcome-back summary with `[Jump to message]` links when they return.
6. **Realistic AI Chatbot & Proactive Pings (`cogs/chat.py`, `persona.txt`)**
   - Swappable **Groq** / **Google Gemini** provider, 12-message channel context, up to 5 learned facts per user in SQLite (`user_memories`), simulated AFK after 3+ hours quiet, and optional `?proactive on/off` online member pings (2h quiet + 4h cooldown).
7. **Nickname Management (`cogs/utility.py`) & Minimal Ping (`main.py`)**
   - `?nick [@user] [new_nickname|reset]` with self-change exception and owner/hierarchy safety checks.
   - `?ping` / `/ping` replies with plain text `Pong! <latency>ms`.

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

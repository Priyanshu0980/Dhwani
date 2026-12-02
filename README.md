# Dhwani — Multi-Server Discord Bot

**Dhwani** is a modular, multi-server Discord bot built with `discord.py` 2.x (`commands.hybrid_command` + Cogs) and async SQLite (`aiosqlite`) persistence. Every server is isolated in `data/dhwani.db` and configured directly in Discord—no manual JSON or code edits required.

## Highlights

1. **Dynamic Prefixes & Hybrid Commands (`main.py`, `cogs/setup.py`)**
   - Supports **both** prefix commands (default `?`) and `/` slash commands.
   - Up to **3 custom prefixes per server** (`?set prefix`, `?add prefix`, `?remove prefix`, `?list prefix`).
2. **Consistent Public Embeds (`utils/embeds.py`)**
   - All command responses are public in the channel (except `?ping` / `/ping`, which replies in plain text with WebSocket latency):
     - **Green** (`0x2ECC71`): Success
     - **Red** (`0xE74C3C`): Errors & warnings
     - **Blue** (`0x3498DB`): Info, lists & status
     - **Yellow** (`0xF1C40F`): Toggles & neutral prompts
3. **Simplified Admin, Staff & Safe Perk Roles (`cogs/setup.py`, `cogs/roles.py`)**
   - **Server Owner** (and Bot Owner) automatically have full Bot Admin and Staff access.
   - Only the **Server Owner** (or Bot Owner) can run `?add-admin @user` and `?remove-admin @user`.
   - `?staff @role` toggles authorized Staff roles.
   - `?perk <name> @role` binds a short alias (e.g. `?perk media @Media`) and **blocks** roles equal/above Dhwani's highest role or with dangerous permissions (`administrator`, `manage_guild`, `manage_roles`, `manage_channels`, `ban_members`, `kick_members`, `manage_webhooks`).
   - Authorized Staff can toggle perks with `?<perk-name> @user` (e.g. `?media @user`) or `/grant` & `/revoke` with per-server autocomplete.
4. **AI Chatbot (`cogs/chat.py`, `persona.txt`, `utils/llm.py`)**
   - Supports **Groq** (`llama-3.3-70b-versatile`) and **Google Gemini** (`gemini-2.5-flash`) via `.env`.
   - Replies when `@mentioned`/replied to anywhere, or naturally in channels enabled with `/activate #channel` (`?activate`) and turned off with `/disable #channel` (`?disable`).
   - Uses `persona.txt` with Unicode emojis, occasional reactions/stickers, and rare Tenor GIFs (only when `TENOR_API_KEY` is configured).
5. **Music Player & 24/7 VC (`cogs/music.py`)**
   - Hybrid prefix + slash commands: `?join`, `?247`, `?play`, `?pause`, `?resume`, `?skip`, `?queue`, `?stop`.
   - YouTube (`yt-dlp` + `FFmpegPCMAudio` with reconnect options) and Spotify (`spotipy`) support, plus 24/7 mode persisted per guild.

---

## Project Structure

```text
.
├── main.py                # Dhwani entrypoint, dynamic prefix loader, ?ping, ?help
├── database.py            # Async SQLite (aiosqlite) per-guild storage
├── cogs/
│   ├── setup.py           # Prefix, Bot Admin, Staff, Perk & ?config commands
│   ├── roles.py           # ?<perk> @user toggle + /grant & /revoke autocomplete
│   ├── music.py           # Multi-server YouTube + Spotify music player + ?join / ?247
│   └── chat.py            # Multi-server AI chatbot + /activate /disable
├── utils/
│   ├── embeds.py          # Standardized Green/Red/Blue/Yellow embed helpers
│   ├── permissions.py     # Owner/Admin/Staff & dangerous role-safety checks
│   └── llm.py             # Abstracted Groq / Gemini async LLM client
├── persona.txt            # Dhwani's editable AI personality prompt
├── data/                  # Auto-created at runtime for dhwani.db (gitignored)
├── .env.example           # Environment variable template
├── requirements.txt       # Python dependencies (includes PyNaCl & aiosqlite)
├── Dockerfile             # Container image with FFmpeg & Opus pre-installed
└── README.md
```

---

## Setup & Running

### 1. Discord Developer Portal
1. Create an application and copy the Bot Token into `.env` (`DISCORD_TOKEN`).
2. Under **Bot -> Privileged Gateway Intents**, enable **Server Members Intent** and **Message Content Intent**.
3. Invite Dhwani with scopes `bot` + `applications.commands` and permissions: `Manage Roles`, `View Channels`, `Send Messages`, `Embed Links`, `Add Reactions`, `Read Message History`, `Connect`, `Speak`.
4. Drag Dhwani's role above any perk roles she needs to manage.

### 2. Environment Variables (`.env`)
```bash
cp .env.example .env
```
Fill in `DISCORD_TOKEN`, `SPOTIPY_CLIENT_ID`/`SPOTIPY_CLIENT_SECRET`, `LLM_PROVIDER` (`groq` or `gemini`), the corresponding API key, and optionally `TENOR_API_KEY`.

### 3. Run Locally or via Docker
**Locally (Python 3.11+ with `ffmpeg` on `PATH`):**
```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

**Docker:**
```bash
docker build -t dhwani-bot .
docker run -d \
  --name dhwani-bot \
  --restart unless-stopped \
  --env-file .env \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/persona.txt:/app/persona.txt:ro \
  dhwani-bot
```

---

## Command Reference

| Command | Who Can Use | Description |
| :--- | :--- | :--- |
| `?ping` / `/ping` | Everyone | Plain-text online & latency check |
| `?help` / `/help` | Everyone | Show command guide |
| `?add-admin @user` | Server Owner / Bot Owner | Grant Dhwani Bot Admin access |
| `?remove-admin @user` | Server Owner / Bot Owner | Revoke Dhwani Bot Admin access |
| `?set prefix <p>` | Server Owner / Bot Admins | Replace primary prefix |
| `?add prefix <p>` | Server Owner / Bot Admins | Add an extra prefix (max 3) |
| `?remove prefix <p>` | Server Owner / Bot Admins | Remove a prefix (min 1 must remain) |
| `?list prefix` | Server Owner / Bot Admins | List active server prefixes |
| `?staff @role` | Server Owner / Bot Admins | Toggle a role as Staff |
| `?perk <name> @role` | Server Owner / Bot Admins | Bind a safe perk role alias |
| `?remove-perk <name>` | Server Owner / Bot Admins | Remove a perk role alias |
| `?activate [#channel]` | Server Owner / Bot Admins | Enable auto-chat in a channel |
| `?disable [#channel]` | Server Owner / Bot Admins | Disable auto-chat in a channel |
| `?config` | Server Owner / Bot Admins | View all server settings |
| `?<perk> @user` | Staff / Bot Admins / Owner | Toggle a perk role on a user |
| `?grant` / `?revoke` | Staff / Bot Admins / Owner | Grant or revoke a perk role |
| `?join` / `?247` | Voice Members | Join VC / toggle 24/7 stay mode |
| `?play`, `?pause`, `?resume`, `?skip`, `?queue`, `?stop` | Voice Members | Playback & queue controls |

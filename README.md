# Dhwani — Multi-Server Discord Bot

**Dhwani** is a modular, multi-server Discord bot built with `discord.py` 2.x (`app_commands` + Cogs) and async SQLite (`aiosqlite`) persistence. Every server is completely isolated and configured directly inside Discord using `/config` slash commands—no manual JSON or code edits required.

## Features

1. **In-Discord Server Configuration (`cogs/setup.py` + `database.py`)**
   - `/config` command group restricted to **Server Administrators**, configured **Dhwani Bot Admins**, or the **Bot Owner**.
   - All settings are stored per `guild_id` in `data/dhwani.db` (auto-created on startup).
   - Configure perk roles, staff roles, AI auto-chat channels, and Bot Admin roles directly in Discord, and inspect everything anytime with `/config view`.
2. **Custom Perk Role System (`cogs/roles.py`)**
   - `/grant <member> <role>` and `/revoke <member> <role>` with **dynamic per-server autocomplete** backed by SQLite.
   - Allows designated staff roles to assign/remove perk roles (e.g., `Media`, `GIF`, `React`) **without** Discord's native `Manage Roles` permission.
   - Verifies staff authorization and Dhwani's role hierarchy before modifying roles, replying with clean ephemeral embeds.
3. **YouTube + Spotify Music Player (`cogs/music.py`)**
   - `/play`, `/pause`, `/resume`, `/skip`, `/queue`, `/stop` with strictly per-server queues, voice clients, and 5-minute inactivity timers.
   - Streams YouTube URLs, playlists, and search queries via `yt-dlp` + `FFmpeg`.
   - Resolves Spotify track/album/playlist metadata via `spotipy` and lazily streams matching YouTube audio at playback time.
   - Dynamically updates Dhwani's Discord status to `Listening to <track>` while playing and reverts to `Listening to Shaanti Nivas` when idle.
4. **Dhwani AI Persona (`cogs/chat.py` + `persona.txt` + `utils/llm.py`)**
   - Swappable LLM provider via `.env`: **Groq** (`llama-3.3-70b-versatile`) or **Google Gemini** (`gemini-2.5-flash`).
   - Loads Dhwani's server-agnostic character prompt from `persona.txt` (auto-reloaded on file edits) and injects the current server's name, `#channel`, and speaker context dynamically.
   - Responds on `@mention`, replies to Dhwani, or in channels added via `/config add-chat-channel`, with rolling 10-message memory isolated per `(guild_id, channel_id)`.

---

## Project Structure

```text
.
├── main.py                # Dhwani entrypoint, intents, SQLite init, presence, /help
├── database.py            # Async SQLite (aiosqlite) per-guild configuration store
├── cogs/
│   ├── setup.py           # /config slash command group for server admins
│   ├── roles.py           # /grant and /revoke with dynamic per-guild autocomplete
│   ├── music.py           # Multi-server YouTube + Spotify voice music player
│   └── chat.py            # Multi-server AI chatbot loading persona.txt
├── utils/
│   └── llm.py             # Abstracted Groq / Gemini async LLM client
├── persona.txt            # Dhwani's editable AI character & style prompt
├── data/                  # Auto-created at runtime for dhwani.db (gitignored)
├── .env.example           # Environment variable template
├── requirements.txt       # Python dependencies
├── Dockerfile             # Container image with FFmpeg & Opus pre-installed
└── README.md
```

---

## 1. Discord Bot Setup

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and create a **New Application**.
2. Go to the **Bot** tab:
   - Copy your bot token for `.env` (`DISCORD_TOKEN`).
   - Enable **Privileged Gateway Intents**:
     - **Server Members Intent** (`members = True`)
     - **Message Content Intent** (`message_content = True`)
3. Go to **OAuth2 -> URL Generator**:
   - **Scopes**: `bot`, `applications.commands`
   - **Bot Permissions**:
     - `Manage Roles` (required for `/grant` and `/revoke`)
     - `View Channels`, `Send Messages`, `Embed Links`, `Read Message History`
     - `Connect`, `Speak` (required for voice playback)
4. Invite Dhwani to any server where you want to use her.
5. **Role Hierarchy Reminder**: In each server's **Server Settings -> Roles**, drag Dhwani's role **above** any perk roles you plan to assign with `/grant`.

---

## 2. Environment Variables (`.env`)

Copy `.env.example` to `.env`:

```bash
cp .env.example .env
```

Configure:
- `DISCORD_TOKEN`: Required bot token.
- `SPOTIPY_CLIENT_ID` & `SPOTIPY_CLIENT_SECRET`: From [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) (for Spotify links in `/play`).
- `LLM_PROVIDER`: `groq` (default) or `gemini`.
  - **Groq**: Set `GROQ_API_KEY` from [Groq Console](https://console.groq.com/) (`GROQ_MODEL=llama-3.3-70b-versatile`).
  - **Gemini**: Set `GEMINI_API_KEY` from [Google AI Studio](https://aistudio.google.com/) (`GEMINI_MODEL=gemini-2.5-flash`).

---

## 3. Running the Bot

### Option A: Run Locally (Python 3.11+)

1. Install **FFmpeg** on your system (`winget install Gyan.FFmpeg` on Windows, `brew install ffmpeg` on macOS, or `sudo apt install -y ffmpeg libopus0` on Ubuntu/Debian).
2. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # Linux/macOS:
   source .venv/bin/activate

   pip install -r requirements.txt
   ```
3. Start Dhwani:
   ```bash
   python main.py
   ```
   `data/dhwani.db` will be created automatically on first run.

### Option B: Run with Docker (VPS / Container Host)

Mount `/app/data` so your per-server SQLite settings persist across container rebuilds:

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

View logs:
```bash
docker logs -f dhwani-bot
```

---

## 4. In-Discord Server Setup (`/config`)

Once Dhwani is online in a server, a **Server Administrator** (or the **Bot Owner**) can configure that server directly in Discord:

1. **Add perk roles** for `/grant` and `/revoke`:
   - `/config add-perk name:Media role:@Media`
   - `/config add-perk name:GIF role:@GIF`
   - `/config add-perk name:React role:@React`
2. **Authorize staff roles** who can run `/grant` and `/revoke` (without needing Discord's `Manage Roles` permission):
   - `/config add-staff role:@Moderator`
3. **Enable AI auto-chat channels** (optional—mentions and replies work everywhere):
   - `/config add-chat-channel channel:#ai-lounge`
4. **Delegate Dhwani Admin access** (optional):
   - `/config add-admin role:@HeadMod`
5. **Inspect current server settings**:
   - `/config view`

---

## Slash Command Reference

| Command | Who Can Use | Description |
| :--- | :--- | :--- |
| `/help` | Everyone | Show Dhwani's command overview |
| `/config add-perk <name> <role>` | Server Admin / Bot Admin / Owner | Add or update a perk role alias |
| `/config remove-perk <name>` | Server Admin / Bot Admin / Owner | Remove a perk role alias |
| `/config add-staff <role>` | Server Admin / Bot Admin / Owner | Authorize a staff role for `/grant` & `/revoke` |
| `/config remove-staff <role>` | Server Admin / Bot Admin / Owner | Remove a staff role |
| `/config add-chat-channel <channel>` | Server Admin / Bot Admin / Owner | Enable auto-chat in a channel |
| `/config remove-chat-channel <channel>` | Server Admin / Bot Admin / Owner | Disable auto-chat in a channel |
| `/config add-admin <role>` | Server Admin / Bot Admin / Owner | Grant Dhwani `/config` access to a role |
| `/config remove-admin <role>` | Server Admin / Bot Admin / Owner | Revoke Dhwani `/config` access from a role |
| `/config view` | Server Admin / Bot Admin / Owner | View all settings for this server |
| `/grant <member> <role>` | Configured Staff Roles | Grant a perk role (with per-server autocomplete) |
| `/revoke <member> <role>` | Configured Staff Roles | Revoke a perk role (with per-server autocomplete) |
| `/play <query>` | Voice Members | Play YouTube URL/search/playlist or Spotify link |
| `/pause` / `/resume` | Voice Members | Pause or resume playback |
| `/skip` / `/stop` | Voice Members | Skip track or stop & disconnect |
| `/queue` | Server Members | Show the current server's music queue |

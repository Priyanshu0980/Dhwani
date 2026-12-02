# Dhwani — Shaanti Nivas Discord Bot

**Dhwani** is a modular, production-ready Discord bot built with `discord.py` 2.x (`app_commands` + Cogs) for the **Shaanti Nivas** private community server.

## Features

1. **Custom Perk Role System (`cogs/roles.py`)**
   - `/grant <member> <role>` and `/revoke <member> <role>` slash commands with dynamic dropdown choices from `config.json`.
   - Allows designated staff roles to assign/remove perk roles (e.g., `Media`, `GIF`, `React`, `Spam`) **without** Discord's native `Manage Roles` permission.
   - Enforces staff role authorization and checks Dhwani's role hierarchy before updating roles, returning clean ephemeral embeds.
2. **YouTube + Spotify Music Player (`cogs/music.py`)**
   - `/play`, `/pause`, `/resume`, `/skip`, `/queue`, `/stop`.
   - Streams YouTube URLs, playlists, and search queries directly via `yt-dlp` + `FFmpeg`.
   - Resolves Spotify track, album, and playlist metadata via `spotipy` and streams matching YouTube audio lazily so stream URLs never expire in long queues.
   - Includes per-server queues, "Now Playing" embeds, automatic disconnect after 5 minutes of inactivity, and dynamic Discord status (`Listening to <track>` while playing, reverting to `Listening to Shaanti Nivas` when idle).
3. **Dhwani AI Persona (`cogs/chat.py` + `persona.txt` + `utils/llm.py`)**
   - Swappable LLM provider via `.env`: **Groq** (`llama-3.3-70b-versatile`) or **Google Gemini** (`gemini-2.5-flash`).
   - Loads Dhwani's personality from `persona.txt` (auto-reloaded whenever `persona.txt` changes—no Python edits or restarts required).
   - Responds when `@mentioned`, replied to, or messaged in designated channels configured in `config.json`.
   - Maintains a rolling 10-message conversation window per channel and injects lightweight server/channel/user context into the system prompt.
4. **Help & Branding (`main.py`)**
   - `/help` slash command displaying Dhwani's available commands and default `Listening to Shaanti Nivas` status.

---

## Project Structure

```text
.
├── main.py                # Dhwani entrypoint, intents, presence, /help, cog loader
├── cogs/
│   ├── roles.py           # /grant and /revoke custom perk role commands
│   ├── music.py           # YouTube + Spotify voice music player + track presence
│   └── chat.py            # Conversational AI chatbot loading persona.txt
├── utils/
│   ├── config.py          # Typed config.json loader and validator
│   └── llm.py             # Abstracted Groq / Gemini async LLM client
├── persona.txt            # Dhwani's editable AI character & style prompt
├── config.json            # Role IDs, staff roles, music & AI chat channel settings
├── .env.example           # Environment variable template
├── requirements.txt       # Python dependencies
├── Dockerfile             # Container image with FFmpeg & Opus pre-installed
└── README.md
```

---

## 1. Discord Bot Setup

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and create a **New Application**.
2. Open the **Bot** tab:
   - Click **Reset Token** and copy your bot token for `.env`.
   - Under **Privileged Gateway Intents**, enable:
     - **Server Members Intent** (`members = True`)
     - **Message Content Intent** (`message_content = True`)
3. Open **OAuth2 -> URL Generator**:
   - **Scopes**: `bot`, `applications.commands`
   - **Bot Permissions**:
     - `Manage Roles` (required for `/grant` and `/revoke`)
     - `View Channels`, `Send Messages`, `Embed Links`, `Read Message History`
     - `Connect`, `Speak` (required for voice playback)
4. Invite the bot to **Shaanti Nivas** using the generated URL.
5. **Important Role Hierarchy Step**: In Discord Server Settings -> **Roles**, drag the bot's role **above** all perk roles (`Media`, `GIF`, `React`, `Spam`, etc.).

---

## 2. Environment Variables (`.env`)

Copy `.env.example` to `.env`:

```bash
cp .env.example .env
```

Fill in the required values:

### Discord Token
- `DISCORD_TOKEN`: Your bot token from the Discord Developer Portal.

### Spotify API Credentials (for Spotify URLs in `/play`)
1. Open the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) and click **Create app**.
2. Give the app a name/description (Redirect URI can be `http://localhost:8888/callback`—not used for Client Credentials flow).
3. Open **Settings** and copy the **Client ID** and **Client Secret** into `.env`:
   ```env
   SPOTIPY_CLIENT_ID=your_client_id
   SPOTIPY_CLIENT_SECRET=your_client_secret
   ```

### LLM Provider (Groq or Google Gemini)
Set `LLM_PROVIDER` to either `groq` or `gemini` in `.env`:

- **Option A: Groq (Default — Free Tier)**
  1. Create an API key at [Groq Console](https://console.groq.com/).
  2. Set in `.env`:
     ```env
     LLM_PROVIDER=groq
     GROQ_API_KEY=your_groq_api_key
     GROQ_MODEL=llama-3.3-70b-versatile
     ```

- **Option B: Google Gemini (Free Tier)**
  1. Create an API key at [Google AI Studio](https://aistudio.google.com/).
  2. Set in `.env`:
     ```env
     LLM_PROVIDER=gemini
     GEMINI_API_KEY=your_gemini_api_key
     GEMINI_MODEL=gemini-2.5-flash
     ```

---

## 3. Server Configuration (`config.json`)

Enable **Developer Mode** in Discord (**User Settings -> Advanced -> Developer Mode**) so you can right-click roles, channels, and your server to **Copy ID**.

Update `config.json`:

```json
{
  "server_name": "Shaanti Nivas",
  "guild_id": 123456789012345678,
  "roles": {
    "allowed_staff_role_ids": [111111111111111111],
    "perk_roles": {
      "Media": 222222222222222222,
      "GIF": 333333333333333333,
      "React": 444444444444444444,
      "Spam": 555555555555555555
    }
  },
  "music": {
    "inactivity_timeout_seconds": 300,
    "max_queue_size": 100
  },
  "ai_chat": {
    "channel_ids": [666666666666666666],
    "memory_limit": 10,
    "max_response_tokens": 220,
    "persona_file": "persona.txt"
  }
}
```

- `guild_id`: Set to your server ID for instant slash-command syncing on startup (leave `null` for global sync, which can take up to an hour to propagate).
- `roles.allowed_staff_role_ids`: Role IDs allowed to run `/grant` and `/revoke`.
- `roles.perk_roles`: Mapping of dropdown label -> Discord Role ID (up to 25 roles).
- `ai_chat.channel_ids`: Text channel IDs where Dhwani replies automatically without needing an `@mention`.
- `ai_chat.persona_file`: Path to Dhwani's system prompt file (defaults to `persona.txt`, reloaded automatically when edited).

---

## 4. Running the Bot

### Option A: Run Locally (Python 3.11+)

1. Install **FFmpeg** on your system and ensure `ffmpeg` is available on your `PATH`.
   - **Windows**: `winget install Gyan.FFmpeg`
   - **macOS**: `brew install ffmpeg`
   - **Ubuntu/Debian**: `sudo apt update && sudo apt install -y ffmpeg libopus0`
2. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # Linux/macOS:
   source .venv/bin/activate

   pip install -r requirements.txt
   ```
3. Start the bot:
   ```bash
   python main.py
   ```

### Option B: Run with Docker (VPS / Container Host)

The `Dockerfile` comes with `ffmpeg` and `libopus0` pre-installed.

```bash
docker build -t dhwani-bot .

docker run -d \
  --name dhwani-bot \
  --restart unless-stopped \
  --env-file .env \
  -v $(pwd)/config.json:/app/config.json:ro \
  -v $(pwd)/persona.txt:/app/persona.txt:ro \
  dhwani-bot
```

View logs:
```bash
docker logs -f dhwani-bot
```

---

## Slash Command Reference

| Command | Description |
| :--- | :--- |
| `/help` | Show Dhwani's command overview |
| `/grant <member> <role>` | Grant a configured perk role (staff roles from `config.json` only) |
| `/revoke <member> <role>` | Revoke a configured perk role (staff roles from `config.json` only) |
| `/play <query>` | Play a YouTube URL/search/playlist or Spotify track/album/playlist |
| `/pause` | Pause the current track |
| `/resume` | Resume playback |
| `/skip` | Skip to the next track in the queue |
| `/queue` | Display the current track and upcoming queue |
| `/stop` | Stop playback, clear the queue, and disconnect from voice |

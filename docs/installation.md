# Installation and configuration

For a container deployment, follow [Run with Docker](#run-with-docker). The
numbered steps below cover a local Python installation.

## Run from source

### 1. Prerequisites

- Python 3.12 or later.
- [uv](https://docs.astral.sh/uv/) to manage dependencies and run the
  application.
- A MongoDB deployment: install it directly, run it with Docker, or use
  MongoDB Atlas.
- Optional: `ffmpeg` on `PATH`, needed only to summarize Twitch VODs, X Spaces, and
  other media URLs, or to use the YouTube audio fallback. `yt-dlp` is already a
  Python dependency of this project.
- A Discord Application with a bot user.
- A Google account that can use NotebookLM.

### 2. Get the source and install dependencies

```bash
git clone https://github.com/homulily85/VSummary.git
cd VSummary
uv sync
```

#### MongoDB

Use a MongoDB instance installed directly on the host, a Docker deployment, or
[MongoDB Atlas](https://www.mongodb.com/atlas). Set `MONGODB_URI` to the
connection string for the deployment you choose.

#### `ffmpeg` (optional)

Skip this if you only summarize YouTube videos and leave
`youtube.yt_dlp_fallback_enabled` off. Without `ffmpeg`, the bot still runs, but
summaries that need it fail. The Docker image already includes it.

Ubuntu/Debian:

```bash
sudo apt install ffmpeg
```

macOS with Homebrew:

```bash
brew install ffmpeg
```

### 3. Create and invite the Discord bot

1. Open the Discord Developer Portal and create or select an Application.
2. In **Bot**, create the bot user and reset/copy its token. Keep the token
   secret.
3. In **OAuth2 → URL Generator**, select the `bot` and `applications.commands`
   scopes, then open the generated URL to invite the bot to your server.
   Each server needs its own bot, MongoDB server, and NotebookLM account. The bot
   works only in the server set by `discord.guild_id` and **leaves every other
   server**. Turn off **Public Bot** on the **Bot** page so others cannot invite it.
4. Grant the bot these permissions in each destination channel, including the
   automatic-summary channel:
   - **View Channel**
   - **Send Messages**
   - **Create Public Threads** and **Send Messages in Threads**, required for
     automatic summaries and for `/detail` without a topic number
   - **Embed Links** (optional), to post results as cards instead of plain text

   When the bot connects, it checks the automatic-summary and log channels and
   logs anything missing. Automatic summaries pause while a required permission is
   missing and resume at the next poll, within 30 minutes of granting it.

### 4. Configure secrets and operational settings

Create `.env` from the sample file:

```bash
cp .env.example .env
```

```dotenv
DISCORD_TOKEN=replace-with-a-bot-token
MONGODB_URI=replace-with-a-mongodb-uri
HOLODEX_API_KEY=replace-with-a-holodex-api-key
```

Get the required API key from your Holodex account settings. The bot uses it to
look up channels and discover finished streams. See the [Holodex API guide](https://docs.holodex.net/#section/Getting-Started).

```bash
cp config.example.toml config.toml
```

For example:

```toml
[discord]
guild_id = 345678901234567890
auto_summary_channel_id = 123456789012345678
send_interval_seconds = 1.0

[logging]
discord_channel_id = 234567890123456789
level = "INFO"
```

`discord.guild_id` is required. To copy it, enable **Developer Mode** in Discord's
advanced settings, then right-click your server and choose **Copy Server ID**.
Other omitted settings use the defaults below.

Followed channels, ignored topics, and jobs belong to the server they were created for.
If you change `discord.guild_id`, add the channels and topics again in the new server.

| TOML option | Default | Purpose |
| --- | --- | --- |
| `discord.guild_id` | Required | The only server the bot serves. Channels below must belong to it. |
| `discord.auto_summary_channel_id` | Omitted | Destination for automatic summaries. |
| `discord.send_interval_seconds` | `1.0` | Minimum gap between outbound messages. |
| `retries.source_limit` | `5` | Native generation failure threshold. |
| `retries.delivery_limit` | `5` | Discord delivery failure threshold. |
| `retries.initial_delay_seconds` | `3600` | First durable retry delay. |
| `retries.multiplier` | `2` | Multiplier for each subsequent retry delay; at least 1. |
| `retries.invalid_response_retries` | `1` | Immediate malformed-response retries per native generation attempt. |
| `autosummary.transcript_delay_seconds` | `7200` | Delay after stream completion before first generation. |
| `summary.output_language` | `"English"` | Language for generated topic names and details. |
| `youtube.yt_dlp_fallback_enabled` | `false` | One final audio attempt after native retries. Requires `ffmpeg`. |
| `logging.path` | `"logs/vsummary.log"` | Rotating file-log destination. |
| `logging.level` | `"INFO"` | Global minimum severity. |
| `logging.rotation_interval_days` | `1` | File rotation interval in UTC days. |
| `logging.backup_count` | `14` | Retained rotated files; 0 disables deletion of backups. |
| `logging.discord_channel_id` | Omitted | Optional Discord log destination. |
| `logging.discord_queue_size` | `1000` | Maximum queued Discord log events. |
| `logging.discord_min_level` | `"WARNING"` | Discord severity threshold, also subject to the global minimum. |

### 5. Sign in to NotebookLM

VSummary uses a Google login through `notebooklm-py`, not a NotebookLM API key. Use a
separate, throwaway Google account, not your personal one: the saved master token gives
long-lived access to the account.

Install the sign-in browser once, then sign in with the bot's account:

```bash
uv run playwright install chromium
uv run notebooklm login --master-token --account bot@example.com
```

A browser window opens for the sign-in. The command then saves `master_token.json` and the
first cookies, and the bot uses the token to replace cookies when they expire.

If Google says the browser may not be secure, start your own Chrome with
`--remote-debugging-port=9222` and a separate `--user-data-dir`, then add
`--cdp-url http://localhost:9222` to the login command. For other problems, see the
[notebooklm-py installation guide](https://github.com/teng-lin/notebooklm-py/blob/v0.8.6/docs/installation.md).

If the login stops working while the bot runs, summaries pause and the bot logs an error.
Set `logging.discord_channel_id` to receive it in Discord. Run the login command again;
summaries then resume without a restart.

### 6. Start the bot

```bash
uv run vsummary
```

## Run with Docker

### 1. Sign in to NotebookLM

Use a Google account dedicated to VSummary. This step needs
[uv](https://docs.astral.sh/uv/) and a display for the browser window, but not the VSummary
source code.

From the deployment directory, run the following as the user who will run the container:

```bash
install -d -m 700 .notebooklm logs
uvx --from 'notebooklm-py[browser,headless]==0.8.6' playwright install chromium
NOTEBOOKLM_HOME="$PWD/.notebooklm" uvx --from 'notebooklm-py[browser,headless]==0.8.6' \
  notebooklm login --master-token --account bot@example.com
```

This saves the login in `.notebooklm`, which the container mounts. `uvx` may warn that
`playwright` comes from a dependency; you can ignore it.

If the Docker host has no display, run these commands on another computer and copy the
`.notebooklm` directory to the deployment directory. Keep it private and owned by the user
who will run the container.

If the login stops working later, run the last command again, and copy the directory again
if needed. The container does not need a restart. If Google blocks the browser, see
[Sign in to NotebookLM](#5-sign-in-to-notebooklm) above.

### 2. Pull and start the container

Fill in `DISCORD_TOKEN`, `MONGODB_URI`, and `HOLODEX_API_KEY` in `.env` using the
[example environment file](../.env.example). Create `config.toml` with at
least `discord.guild_id`, or customize the [example configuration](../config.example.toml).

```bash
chmod 600 .env
printf '[discord]\nguild_id = 345678901234567890\n' > config.toml  # Use your server ID.
docker pull homulily85/vsummary:latest
docker run -d --name vsummary --init --restart unless-stopped \
  --user "$(id -u):$(id -g)" \
  --env-file .env \
  --mount "type=bind,src=$PWD/config.toml,dst=/app/config.toml,readonly" \
  --mount "type=bind,src=$PWD/logs,dst=/app/logs" \
  --mount "type=bind,src=$PWD/.notebooklm,dst=/var/lib/vsummary/notebooklm" \
  homulily85/vsummary:latest
```

## Upgrade to 1.8.0

Version 1.8.0 stores which server each channel, topic, and job belongs to. Run
`vsummary-migrate` once to assign your existing data to the server in
`discord.guild_id`. The bot does not do this by itself: until you run the command,
earlier channels, topics, and jobs do not work and automatic summaries stop.

Every member can now use `/canceljob` by default. To restrict it, open
**Server Settings → Integrations** in Discord.

1. Stop the bot.
2. Back up the database, for example with `mongodump`.
3. Install the new version and run the command.

   From source, after updating your checkout:

   ```bash
   uv sync
   uv run vsummary-migrate
   ```

   With Docker, from the deployment directory:

   ```bash
   docker pull homulily85/vsummary:latest
   docker run --rm --env-file .env \
     --mount "type=bind,src=$PWD/config.toml,dst=/app/config.toml,readonly" \
     homulily85/vsummary:latest vsummary-migrate
   ```

4. Start the new version. With Docker, remove the old container first.

The command prints how many records it assigned. It is safe to run again. New
installations do not need it.

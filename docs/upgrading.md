# Upgrading

For a self-hosted bot. Before you update, check the sections below for every version after
the one you run. Versions without a section need no extra steps, which so far includes
1.8.1 to 1.8.4.

## Update the bot

From source, stop the bot, then:

```bash
git pull
uv sync
uv run vsummary
```

With Docker, from the deployment directory:

```bash
docker pull homulily85/vsummary:latest
docker stop vsummary
docker rm vsummary
```

Then start it again with the `docker run` command from
[Pull and start the container](installation.md#2-pull-and-start-the-container). Your
settings, login, and data are kept outside the container.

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

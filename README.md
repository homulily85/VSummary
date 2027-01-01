# VSummary

VSummary is a Discord bot for Vtuber fans who want to catch up on long streams,
zatsudan, game sessions, announcements, and other video content without losing
the important context. It uses NotebookLM to turn public video and audio recordings
into topic lists and detailed, readable summaries right in Discord.

Follow your favourite Vtuber channels for automatic recaps, or request a summary
for a video shared in your server.

## Choose a version

| | Hosted bot | Self-hosted bot |
| --- | --- | --- |
| Setup | Invite it to your server | Run it yourself with Docker or Python |
| Servers | Any server | One server for each bot |
| Sources | YouTube videos from Hololive channels | Every source [listed below](#supported-sources) |
| Limits | 5 new summaries per server in any 24 hours, and 3 followed channels | The quota of your own NotebookLM account |

### Use the hosted bot

1. [Invite the bot](https://discord.com/oauth2/authorize?client_id=1588594040406937673).
   You need the **Manage Server** permission.
2. Try `/topics` or `/detail` with a video from a Hololive channel.
3. For automatic summaries, choose a channel with `/setsummarychannel`, then follow a
   Hololive channel with `/addchannel`.

The hosted bot does not summarize song covers, original songs, or members-only videos. It
aims to leave out anything that the streamer asks viewers not to clip.

### Host it yourself

You need a Discord application, a MongoDB database, a Holodex API key, and a separate
Google account for NotebookLM. Then follow one of these guides:

- [Run with Docker](docs/installation.md#run-with-docker)
- [Run from source](docs/installation.md#run-from-source)

## Features

- **Catch up on streams faster** — get a topic list or a detailed explanation of a
  public recording.
- **Ask for exactly what you need** — use `/detail` for one topic or for the complete
  summary.
- **Follow favourite Vtubers** — track Holodex/YouTube channels and post summaries of
  new streams automatically.
- **Skip the wait for known videos** — saved summaries are reused instead of generated
  again.
- **See what is happening** — failed jobs are tried again, and `/queue` shows when and why
  a job is waiting.

## Supported sources

The self-hosted bot accepts all of these. The hosted bot accepts only YouTube.

| Source | Accepted input | Notes |
| --- | --- | --- |
| YouTube | A video URL or video ID | Supports `/topics` and `/detail`. |
| Twitch | A full public VOD URL | Requires `ffmpeg`; bare VOD IDs are not supported. |
| X (Twitter) Space | A public archived Space URL or post URL containing a Space | Supports `/topics` and `/detail`; requires `ffmpeg`. Upcoming, live, and unarchived Spaces are rejected. |
| Other media supported by `yt-dlp` | A public HTTP(S) URL for one finished video or audio item | Requires `ffmpeg`. Playlists, live media, and private sources are rejected. |

## How it works

1. Use `/topics` to get a numbered list of a video's topics.
2. Use `/detail` with a topic number for a focused explanation, or without one for the
   full summary, which is posted in a thread.
3. The bot posts the result in the channel where you asked.

For automatic summaries, follow a Vtuber's channel with `/addchannel`. The bot looks for
finished streams every 30 minutes and waits about 2 hours after a stream ends, so that its
transcript is ready.

A self-hosted bot serves one server, set with `discord.guild_id` in `config.toml`. Its
automatic summaries go to the channel set with `discord.auto_summary_channel_id`.

## Documentation

These pages describe the self-hosted bot:

- [Installation and configuration](docs/installation.md)
- [Upgrading](docs/upgrading.md)
- [Slash command reference](docs/commands.md)
- [System architecture and operations](docs/system.md)

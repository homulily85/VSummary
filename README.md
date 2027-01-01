# VSummary

VSummary is a Discord bot for Vtuber fans who want to catch up on long streams,
zatsudan, game sessions, announcements, and other video content without losing
the important context. It uses NotebookLM to turn public video and audio recordings
into topic lists and detailed, readable summaries right in Discord.

Follow your favourite Vtuber channels for automatic recaps, or request a summary
for a video shared in your server.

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

Each bot serves one server, set with `discord.guild_id` in `config.toml`. Its
automatic summaries go to the channel set with `discord.auto_summary_channel_id`.

## Host it yourself

You need a Discord application, a MongoDB database, a Holodex API key, and a separate
Google account for NotebookLM. Then follow one of these guides:

- [Run with Docker](docs/installation.md#run-with-docker)
- [Run from source](docs/installation.md#run-from-source)

## Documentation

- [Installation and configuration](docs/installation.md)
- [Upgrading](docs/upgrading.md)
- [Slash command reference](docs/commands.md)
- [System architecture and operations](docs/system.md)

## Hosted version

If you don't want to run the bot yourself,
[invite the hosted version](https://discord.com/oauth2/authorize?client_id=1588594040406937673).
You need the **Manage Server** permission.

To get automatic summaries, choose a channel with `/setsummarychannel`, then follow a
Hololive channel with `/addchannel`.

It has these limitations:

- **Hololive only:** it accepts only YouTube videos uploaded by Hololive channels. Twitch,
  X Spaces, and other sources do not work.
- **Excluded videos:** it does not summarize song covers, original songs, members-only
  videos, or streams that its owner has blocked.
- **No-clipping requests:** it aims to leave out anything that the streamer asks viewers
  not to clip, so a summary can be incomplete or refused. It can also miss a request.
- **5 new summaries per server in any 24 hours**, shared by commands and automatic
  summaries. Summaries that are already saved do not count.
- **Automatic summaries over the limit wait**, and are cancelled after 3 days.
- **3 followed channels per server.**
- **Shared capacity:** every server uses the same NotebookLM account, so summaries can be
  slow or paused when it is busy.
- **No custom settings:** servers cannot change the summary language or delete saved
  summaries.
- **Servers only:** it does not work in direct messages.

To avoid these limits, [host it yourself](#host-it-yourself).

## License

VSummary is available under the [PolyForm Noncommercial License 1.0.0](LICENSE.md). You may
use, change, and share it for free for any noncommercial purpose. For example, you may
change it to support several servers. You may not use it, or a changed version, to make
money. This summary does not replace the license.

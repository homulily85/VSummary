# Slash command reference

Command replies are visible only to the user who ran the command. For `/topics`
and `/detail`, this covers the queued confirmation and immediate errors; the
finished results, and notices for jobs that fail later, are posted publicly in the
channel.

If another job, such as an automatic summary, is already using the recording, the
confirmation says so. Your request starts after that job finishes and reuses any saved
results. A request whose results are already saved does not wait for other jobs.

If the bot lacks a permission it needs in the channel, `/topics` and `/detail`
reply privately with the missing permissions and queue nothing. `/detail` without
`topic_index` also needs **Create Public Threads** and **Send Messages in Threads**.

Commands work only in the server set by `discord.guild_id`, not in direct messages.
`/addchannel`, `/removechannel`, `/addignoredtopic`, `/removeignoredtopic`, and
`/deletecache` require **Manage Server** by default. Every member can use the other
commands, including `/canceljob`, which cancels anyone's job. Admins can change who may
use each command in **Server Settings → Integrations**.

## Manual summaries

| Command | Parameters | Description |
| --- | --- | --- |
| `/topics` | `video_url_or_id` (required) | Queues a topic-list request and posts numbered pages to the invoking channel. |
| `/detail` | `video_url_or_id` (required), `topic_index` (optional) | Generates detailed content. Omitting `topic_index` generates every topic and posts them in a thread; providing one generates only that topic. |
| `/deletecache` | `video_url_or_id` (required) | Deletes one video's cached topics and details across all languages.|
| `/queue` | None | Lists active auto-summary and manual-summary jobs with their IDs. Shows when a failed job is tried again, and why a job is waiting. |
| `/canceljob` | `job_id` (required) | Cancels an auto or manual job that is queued, generating, or ready to deliver. Copy its ID from `/queue`. |
| `/version` | None | Displays the running bot's version. |
| `/quota` | None | Shows the active NotebookLM account's 5h and 7d quota usage, remaining percentages, and reset times. |

### Supported video inputs

- **YouTube:** a valid YouTube URL or video ID, for example `dQw4w9WgXcQ` or
  `https://www.youtube.com/watch?v=dQw4w9WgXcQ`.
- **Twitch:** a full public VOD URL, for example
  `https://www.twitch.tv/videos/123456789`. Bare VOD IDs are not accepted.
- **X (Twitter) Space:** a public archived Space URL such as
  `https://x.com/i/spaces/1OwxWwQOPlNxQ`, or an X post URL whose media resolves
  to a Space.
- **Other media:** a public HTTP(S) URL for one finished video or audio item
  accessible to `yt-dlp`, including Twitch clips and public video posts.

## Automatic-summary channel tracking

| Command | Parameters | Description |
| --- | --- | --- |
| `/addchannel` | `channel_id` (required) | Starts following a Holodex/YouTube channel. |
| `/removechannel` | `channel_id` (required) | Stops following a channel and removes its related pending jobs. |
| `/listchannels` | None | Lists followed channels. |
| `/addignoredtopic` | `topic_id` (required) | Prevents future videos with this Holodex topic from creating auto-summary jobs. |
| `/removeignoredtopic` | `topic_id` (required) | Allows future videos with this Holodex topic to create auto-summary jobs. |
| `/listignoredtopics` | None | Lists Holodex topics currently ignored by auto-summary. |

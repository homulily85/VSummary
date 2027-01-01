# System architecture

VSummary is an asynchronous Discord application. It accepts manual video
requests and polls followed YouTube channels for automatic requests. Both
paths persist work in MongoDB, generate NotebookLM content outside the Discord
interaction lifetime, and send the saved output only after generation succeeds.

## Components

```text
Discord command or Holodex poll
             |
             v
   Summarizer / Autosummary cog
             |
             v
 MongoDB durable job collections <----> worker leases
             |                              |
             v                              v
     VideoWorkCoordinator ------------> NotebookLM
             |
             v
 shared Discord rate limiter ---> destination channel
```

`main.py` manages application startup and shutdown. It loads validated settings,
configures logging, opens MongoDB, registers Beanie documents, opens the
authenticated NotebookLM client, and starts `Bot`. `Bot` loads
the version, quota, manual-summary, slash-command, and auto-summary cogs. It also
holds shared services that cogs use: the NotebookLM client, settings, per-video coordinator, and Discord send
rate limiter.

Each bot serves one server, set by `discord.guild_id`. `Bot.setup_hook` registers the
commands only there and clears global commands from earlier versions; startup stops
if the server cannot be reached. `ServerCommandTree` refuses commands from anywhere
else. When ready, the bot leaves other servers, unless it is not a member of the
configured one. Discord enforces the Manage Server default on management commands,
and admins can override it under Integrations.

### Extension points

`SingleServerPolicy` in `servers.py` enforces the single server. No setting turns it
off. Another Python program can install this package and call `main.run_bot` with:

- `policy`: a `ServerPolicy` that decides which servers are served, where each one's
  automatic summaries go, whether a job may start NotebookLM work, and what new
  summaries must leave out. With
  `guild_id = None`, commands are registered globally, for server installs only.
- `extensions`: the modules to load instead of `bot.DEFAULT_EXTENSIONS`.
- `extra_models`: additional Beanie documents.

The image's `start-vsummary` script checks the NotebookLM login, then runs its arguments
or, without any, `vsummary`.

`ServerPolicy.before_generation` runs only when a result is not cached, after the
NotebookLM account check and before a notebook is created. Raising
`GenerationDeferred` postpones the job without using a retry. Raising `SummaryRefused`
ends it: a manual request gets the message, and an automatic job is cancelled without a
notice. Retries can call it again for the same job, so implementations must count work
by job ID.

`ServerPolicy.content_rules` adds instructions to the topic-list and detail questions.
If NotebookLM answers that they exclude the whole video, the job is refused in the same
way and no topics are saved. Results that are already saved are not checked again.

A subclass of `Summarizer` can override `prepare_request` to refuse a manual request
before it is queued. A subclass of `AutosummaryCommands` can override `channel_refusal`
to refuse a channel.

## Request workflows

### Manual requests

`/topics` and `/detail` normalize the user input into a `VideoRef`. X Space
post URLs are resolved to an archived Space before a job is created. Other
public media URLs are checked with `yt-dlp`; their URL is stored with the job
so the worker can download audio after a restart. The
command writes a manual `SummaryJob` and returns immediately so Discord does not
time out while NotebookLM is working.

The manual worker runs every ten seconds. It atomically claims one due job at a time,
generates topic output or details, persists Discord-sized delivery chunks, and
then sends the chunks to the original request channel. A failed send keeps the
generated chunks and the confirmed chunk index, so the next delivery attempt
resumes instead of generating content again.

### Automatic requests

`/addchannel` stores a Holodex channel in `FollowedChannel`. The auto-summary
poller runs every 30 minutes, obtains streams published after the
channel was added, ignores configured unwanted Holodex topic types, and creates
an auto `SummaryJob` for each eligible stream. Generation is delayed until at least
`autosummary.transcript_delay_seconds` after the stream ends (two hours by
default) to give a transcript time to become available.

The first poll of a channel reads every stream since it was added. Later polls start
seven days before the last successful one. The extra week finds streams that were still
live or that Holodex listed late. A stream listed more than seven days late is missed.

If Holodex fails for a channel, the poller skips that channel for 30 minutes, then 1,
2, 4, and at most 8 hours until a poll succeeds. Other channels are not delayed, and
the next successful poll finds every stream missed in between. A restart clears the
delays.

If several servers follow a channel, one Holodex read serves all of them, and each gets
its own job. The first job fills the shared cache for the others.

The worker claims automatic jobs atomically, one at a time, renews the lease while working,
refreshes each video's Holodex topic before generation, and cancels the job
without posting when the topic is ignored under the policy effective at the
video's publication time. If the lookup fails or Holodex has no topic, the bot
tries once more and then proceeds with generation if the topic is still unknown.
Other jobs generate and persist topics, then deliver the saved chunks to
the channel given by the server policy, which is `discord.auto_summary_channel_id`.

A normal shutdown releases the job each worker is running, so the next start continues
it at once. After a crash, the job waits for its 15-minute lease to expire.

### Topic extraction and details

Manual and automatic requests share a two-pass topic workflow. For a video
without cached topics, NotebookLM first extracts substantive discussions in
chronological order, including brief discussions and secondary topics. A second
request in the same temporary notebook checks the candidate list against the
entire source for omissions, overly broad entries, and merged recurring
discussions. Both passes require names in `summary.output_language` (English by
default) and the existing topic JSON format. This adds one coverage-review
request per newly generated topic list.

The review refers to the complete draft in the immediately preceding answer
instead of embedding the topic list in another question. These consecutive
requests use the same temporary notebook and its current server-side
conversation, following `notebooklm-py`'s default `chat.ask()` behavior. Detail
questions contain only the selected topic, its chronological index, and the
previous/next topic boundaries. Topic count is not capped or truncated to fit a
question.

Every chat question passes a fixed 4,000-byte UTF-8 safety budget before it is
sent. This is a conservative application budget, not a documented Google limit.
Oversized questions fail locally, and server `ChatError` rejections with
`status 3` (`INVALID_ARGUMENT`) are treated as permanent request errors, avoiding
unchanged generation retries and yt-dlp fallback. Other errors retain their
existing retry policies. INFO logs record the phase, character count, UTF-8 byte
count, and topic count without recording the full question.

Only the validated, reviewed list is cached and used for detail generation. A
failure in either pass leaves no draft in the cache and follows the generation
retry policy appropriate to the error. The final YouTube audio fallback also
uses both passes, with no additional generation attempt. Topics and details are cached separately
for each trimmed, case-folded language name; aliases are not combined. Existing
untagged records are retained but excluded from all language-specific lookups.

Language changes take effect after a restart. Pending generation uses the
current setting, reusing that language's cache while leaving other languages
intact. Jobs with already saved output resume delivery unchanged. No language
is pinned to a job, and completed or failed jobs are not requeued.

Detail prompts use the same configured language and match length and paragraph
count to the source material: brief topics can use a short paragraph, while
substantial discussions can use several
paragraphs, up to 450 words per topic. There is no minimum word count or fixed
paragraph count. These are generation instructions; responses are not
automatically truncated, and coverage and length compliance depend on NotebookLM.

## Persistent data and state

| Collection/model | Purpose | Important invariants |
| --- | --- | --- |
| `FollowedChannel` | Channels followed for automatic summaries. | One record per `(guild_id, channel_id)`; `added_at` and `last_polled_at` are UTC. |
| `AutoSummaryTopicPolicy` | Effective-dated topic decisions of each server. | The latest decision before a video's publication controls whether it is queued. |
| `SummaryJob` | Automatic and user-requested generation/delivery jobs, distinguished by required `job_type` (`auto` / `manual`). | Belongs to one `guild_id`. Auto-only unique `(guild_id, channel_id, video_id)`; manual delivery uses `discord_channel_id`. Retry, lease, payload and chunk checkpoints share one schema. |
| `VideoSummary` | Cached NotebookLM topics and details, shared by every server. | Unique `(source, video_id, output_language)` cache key; untagged legacy records are preserved. |

Commands only read and change records of the server they are used in. The bot never
adds `guild_id` to records from before version 1.8.0. Owners run `vsummary-migrate`
(`migrate.py`) once for that, as [Upgrading](upgrading.md#upgrade-to-180) describes; it
also drops the old unique indexes.

Automatic jobs normally move through:

```text
queued -> generating -> ready_to_deliver -> delivering -> completed
                     ^                    |
                     |                    v
                   retry <-------------- failed

generating -> cancelled (refreshed Holodex topic is ignored)
```

Manual jobs use the same generation and delivery statuses. Jobs save generated
content before entering delivery. `claimed_by`, `claimed_at`, and
`lease_expires_at` protect automatic jobs from concurrent worker writes; every
write checks that the current worker still owns the lease.

## Concurrency, retries, and rate limits

`VideoWorkCoordinator` is process-local and serializes NotebookLM/cache work
for one normalized `(source, video_id)` pair. It prevents a manual and an
automatic request for the same video from building duplicate temporary
notebooks in one bot process. MongoDB job claims and leases provide durability
across processes and restarts.

Each worker finishes one job before claiming the next, so waiting jobs stay `queued`
and can still be cancelled. Saved results are posted first; then the job that has been
due longest runs next. The manual worker skips requests for a video that is in use, for
example by an automatic summary, and checks them again every ten seconds. The automatic
worker waits for a busy video instead, because its next poll can be 30 minutes away.

A second manual worker, `SavedSummaries`, runs at the same time and takes only requests
whose results are already in the cache. They are therefore posted while the first worker
summarizes another video, or adds details to the same one. It never uses NotebookLM: if a
saved result is deleted after the claim, the job returns to the queue. Automatic jobs
still run one at a time, including those with saved results.

Each automatic poll starts the automatic worker after checking Holodex, unless the worker
is still running. A slow summary therefore does not delay later Holodex checks, and a
running worker also picks up the jobs they queue.

A failed poll, for example while MongoDB is unavailable, is logged and tried again at
the next one: 10 seconds later for manual jobs and 30 minutes later for automatic
jobs. A saved job that cannot be read is logged and skipped, so other jobs still run.

`/queue` shows the attempt number of a job that is being retried. A postponed job, for
example while the NotebookLM quota is used up, shows its `wait_reason`, which is the
`GenerationDeferred` reason, so keep that text suitable for users. The channel gets a
notice only when a job finally fails.

Transient source and Discord delivery failures use exponential delays of 1, 2,
4, 8, and so on hours by default. The `retries` configuration section controls
source/delivery limits, initial delay, and multiplier. A malformed NotebookLM topic response
(`InvalidSummaryResponse`) gets `retries.invalid_response_retries` immediate
retries (one by default) while the job remains
claimed; only a subsequent failure enters the durable retry queue and consumes
one source retry. Permanent source failures bypass the source retry queue.

If NotebookLM rejects the login, generation pauses without using retries. The bot logs
one error, checks the login again when a job is due at least five minutes later, and
resumes by itself. It loads a replaced login from disk, so it does not need a restart.
Saved results are still posted during the pause. Manual jobs resume within about five
minutes and automatic jobs at the next poll after that.

Failed Twitch and X Space audio downloads are retried. Failed downloads from other
sites are permanent, so the user hears at once. Media that can never work, such as a
live stream or a file over the upload limit, is permanent for every source.

With `youtube.yt_dlp_fallback_enabled = true` (default `false`), a retryable
NotebookLM generation failure that exhausts normal YouTube retries queues one
final audio-based attempt. Both automatic and manual jobs persist the
`youtube_audio_fallback` flag before returning to the queue, so restart recovery
uses the same phase. Old records default to `false`, and historical failed jobs
are not requeued. Holodex and delivery errors do not activate the fallback.

The final attempt downloads temporary M4A audio through the existing yt-dlp
backend and uploads it to NotebookLM. It retains the YouTube identity, per-video
lock, and cache, reusing completed topics and details. It bypasses the immediate
malformed-response retry and ends generation on any failure. Delivery retries
still reuse the persisted output. Disabling the option stops queued audio
fallbacks without starting another native or audio attempt.

Every outbound Discord message passes through the bot's shared rate limiter.
Long output is split into non-empty chunks no longer than Discord's
2,000-character limit, and delivery checkpoints each successful chunk.

`/topics` pages, `/detail` results and automatic summaries are posted as embeds, with a plain-text
fallback where the bot lacks **Embed Links**. An embed holds up to 4,096
characters of details; longer topics are split and labelled `Part 1/2`.
Automatic summaries and `/detail` without a topic index post one overview card
with the video title and topic count, and put the details in a thread under it when there is more
than one part. If the destination is itself a thread, or a channel type without
threads, the details are posted in place without the overview. If the bot is not
allowed to create or post in threads, delivery fails and is retried; details are
never posted in the channel instead. The overview's
message ID is saved before the thread is created, so retries continue in the same
thread. Failure notices are always posted in the destination channel.

`util/permissions.py` lists the required permissions. `Bot.on_ready` logs the
state of the automatic-summary and log channels. The automatic worker checks its
channel again on every poll and claims no jobs for a server while its channel is unset,
missing, or lacks a permission. New videos are still queued, and other servers' jobs
still run. `/topics` and `/detail` check the invoking channel before
saving a job.

Automatic summary topic policies belong to a server and are stored as an
effective-dated history. Without an earlier decision, these built-in topics are ignored:
`Original_Song`, `membersonly`, `shorts`, and `Music_Cover`. Discord server
integrations control access to `/addignoredtopic`, `/removeignoredtopic`, and
`/listignoredtopics`. A policy is selected using the video's publication
timestamp, so adding or removing a topic affects only videos published after
the relevant command and never rewrites queued jobs.

## External integrations

- **Discord** supplies slash commands and receives generated summaries.
- **MongoDB/Beanie** stores subscriptions, jobs, leases, delivery checkpoints,
  and cached topic data.
- **Holodex** discovers past YouTube streams for followed channels. Its client
  validates responses and quickly retries transient HTTP and transport errors.
- **NotebookLM** creates temporary notebooks, adds a video URL or audio file,
  produces topic JSON, and generates detailed prose. It authenticates with a
  Google session, not an API key.
- **yt-dlp and ffmpeg** resolve metadata and prepare Twitch VOD or archived X
  Space audio as temporary M4A uploads. Public archived Spaces only are
  supported.

## Observability and operations

Logging is configured before external services are opened. The application
writes UTC console logs and a required rotating file log. The `logging`
configuration section controls its path, level, rotation, and retained backups
(daily rotation and 14 backups by default). Optional Discord logging queues
events at its configured severity (WARNING by default) without
blocking the application; it redacts common credential formats and reports
dropped events when its bounded queue recovers. Each Discord log shows an
explicit UTC timestamp and a Discord-rendered local timestamp for the viewer.

Secrets come from `.env` or process environment. Non-secret options come only
from optional `config.toml` in the working directory, with native TOML types
and centralized defaults for omitted values. Configuration is validated once
before opening external services, then injected into workers and logging.
Environment options do not override TOML.
Database name and Holodex behavior remain fixed in code.

Use the command guide for normal bot actions and the installation guide for
settings. Manage persistent schema changes through the deployment process and
preserve a database backup before changing models or indexes.

# DEVREF.md — TubeNews Full Developer Reference

## Project Summary

**TubeNews** is a Python automation tool that turns YouTube videos into RSS news feeds. It:

1. Discovers new videos on configured YouTube channels
2. Fetches transcripts via the Supadata API
3. Sends transcripts to Google Gemini AI with a journalistic prompt
4. Saves AI-generated news stories as Markdown files
5. Publishes per-channel RSS feeds and an aggregated feed

**Author:** James E. Pace | **License:** BSD 2-Clause

---

## Repository Layout

```
TubeNews/
├── TubeNews.py              # Main application (single-file)
├── config.json            # Runtime config (gitignored — copy from .sample)
├── config.json.sample     # Config template
├── channels.json.sample     # Channel config template (copied to state/channels.json)
├── requirements.txt         # Python dependencies
├── README.md
├── DEVREF.md                # This file (full developer reference)
├── TODO.md                  # Known issues and maintainability backlog
├── LICENSE
├── .gitignore
├── tubenews_utils.py        # Lightweight utils shared between TubeNews.py and helpers/
├── tests/
│   ├── __init__.py
│   └── test_tubenews.py     # pytest unit tests
├── helpers/
│   ├── catchup.py           # Mark all existing videos as "too old" (first-run util)
│   ├── check_quota.py       # Test Gemini API key quota across models
│   ├── dump_channel_html.py # Dump raw ytInitialData JSON (legacy debug tool — no longer used by main scraper)
│   └── reset_password.py    # Emergency CLI password reset (for locked-out admins)
└── web/
    ├── app.py               # Flask web UI (user accounts, subscriptions, admin)
    └── templates/           # Jinja2 HTML templates
```

---

## Architecture & Data Flow

```
YouTube channel Atom RSS feed
         │
         ▼  list of {id, title, date}
  discover_videos()
         │  (fetches https://www.youtube.com/feeds/videos.xml?channel_id=CHANNEL_ID;
         │   returns up to 15 most-recent entries with exact ISO dates)
         │
         ▼  IDs not yet in content store
  process_feed() ──► process_video() (one per new video)
         │
         └── fetch_transcript()  ──► Supadata API
                   returns transcript string
         │
         ▼  transcript saved to content/<channel>/<date>_<id>/transcript.txt
         │
  call_gemini_api()  ──► Google Gemini REST API
         │
         ▼  list of story dicts
  write_story_files()  ──► 01_title.md, 02_title.md, ...
  [saves metadata.json]
         │
         ▼
   rebuild_feed()      ──► content/<channel>/rss.xml
         │
         ▼
   rebuild_aggregate_feed() ──► content/rss.xml  (all channels combined)
```

### Key Design Decisions

- **Filesystem as database:** Story content is stored in `content/`; internal state (users, run logs, channel config, lock file) is stored in the sibling `state/` directory. No database required.
- **Incremental processing:** A video with an existing `metadata.json` is always skipped.
- **Auto-catchup for new feeds:** When a channel is added for the first time, only the most recent video is processed; the rest are marked `ignored_too_old`.
- **Transcript caching:** If `transcript.txt` already exists in a video directory, Supadata is not called again — AI runs on the cached transcript instead. This allows re-running AI analysis without consuming API quota.
- **Graceful AI degradation:** If Gemini returns HTTP 429 (rate limit), the session flag `ai_disabled` is set and all remaining videos skip the AI step. Transient Gemini errors (HTTP 5xx, network timeouts) do NOT write `metadata.json` so videos are retried on the next run.
- **Shared story parser:** `parse_story_file()` is used by both `rebuild_feed()` and `rebuild_aggregate_feed()` to read the Markdown story format into a structured dict. Edit this function if the story file format changes.
- **Per-user story attribution:** Each story is tagged at write time with the UUIDs of the users whose focus produced it (written as a `**Users:**` line in the `.md` file). At serve time `_get_user_stories()` and `build_user_feed_xml()` show a story only to users whose UUID is in that list. Stories with no `**Users:**` line (feed-level focus or legacy stories) are shown to everyone.
- **Multiple focuses per user:** Users may enter up to 3 focus lines per channel subscription in the dashboard. At processing time, `_collect_channel_focuses()` reads all subscribers' `user.json` files and returns a list of `(focus, user_ids)` pairs (capped at `MAX_FOCUSES_PER_CHANNEL = 10`). Gemini is called once per unique focus. Stories from all focus passes are merged into the same meeting directory, deduplicated by title; user_ids are merged when the same story title appears in multiple focus passes (unrestricted feed-level focus always wins). `metadata.json` records `processed_focuses` so subsequent runs only call Gemini for newly added focuses.

---

## Data Contracts (TypedDicts)

Defined at the top of `TubeNews.py` (and importable into `web/app.py`):

| TypedDict | Fields | Used by |
|---|---|---|
| `VideoInfo` | `id`, `title`, `date` (all `str`) | `discover_videos()` return type |
| `FeedConfig` | `channel_id`, `channel_name`, `focus` (all `str`); optional `disabled` (`bool`, default `False`) | Config array entries; `rebuild_feed`, `process_feed`, `process_video` parameters |
| `GeminiStory` | `title`, `dateline`, `content` (`str`), `start_time_seconds` (`int`), `topics` (`list[str]`) | `call_gemini_api()` return type; `write_story_files()` input |
| `ParsedStory` | `title`, `dateline`, `body_html` (`str`), `start_seconds` (`int`), `topics` (`list[str]`), `content_hash` (`str`), `user_ids` (`list[str]`) | `parse_story_file()` return type; imported by `web/app.py` |
| `MetadataDict` | `video_id`, `video_title`, `status`, `processed_at`, `processed_focuses` (`total=False`) | Internal; represents `metadata.json` content |
| `FeedResult` | `channel_id`, `channel_name` (`str`), `stories_written` (`int`) | `_main_body` / `_run_feed` inner dict; `_send_ntfy` parameter. Each run record written to `state/run_logs/run_log.json` also includes a top-level `"pid"` field (`int`, `os.getpid()`) so the web UI can link to `state/run_logs/run-<pid>.log`. |

Defined in `web/app.py`:

| TypedDict | Fields | Used by |
|---|---|---|
| `ChannelInfo` | `channel_id`, `channel_name` (both `str`) | `_channel_info_for_dir()` return type |
| `ChannelStat` | `channel_id`, `channel_name`, `processed`, `ignored`, `no_stories`, `story_count` (`int`), `last_processed` (`float`) | `_archive_channel_stats()` return type |
| `StoryDict` | `title`, `dateline`, `body_html`, `video_id`, `video_title`, `channel_name`, `channel_slug`, `meeting_id`, `story_filename`, `channel_id` (`str`), `start_seconds` (`int`), `processed_at` (`float`), `content_hash` (`str`) | `_get_user_stories()` and `_get_channel_stories()` return type; passed to Flask templates |

---

## Function Reference

### Utility

| Function | Description |
|---|---|
| `slugify(text)` | Converts a string to a filesystem-safe slug (non-alphanumeric → underscore). Defined in `tubenews_utils.py`; re-exported by `TubeNews.py`. |
| `resolve_roots(config_file, base_dir)` | Reads `content_dir` and `state_dir` from the JSON config at *config_file*, resolves relative paths against *base_dir*, and returns `(STORAGE_ROOT, STATE_ROOT)`. Falls back to `base_dir/content` and `base_dir/state` when the keys are absent. Defined in `tubenews_utils.py`. |
| `_fmt_no_leading_zeros(dt, fmt)` | Formats a `datetime` with `fmt` and strips POSIX-style leading zeros from day/hour fields. Portable replacement for `%-d`/`%-I`. |
| `parse_story_file(story_path)` | Reads a `.md` story file; returns `ParsedStory`. Body lines are HTML-escaped with `html.escape()` before joining, so `body_html` is safe for `{{ ... \| safe }}` rendering. |
| `_story_matches_focus(story_topics, focuses)` | Returns `True` if any story topic overlaps with any of the user's focus strings. *focuses* is a list of strings (one per focus line). Always `True` when all focuses are empty or `story_topics` is empty. Still used in internal logic; no longer drives serve-time filtering (replaced by `user_ids` attribution). |
| `_needs_processing(video_id, feed_dir)` | Returns `True` if the video has no `metadata.json` in the archive (new video or recovery path). Videos with any `metadata.json` are considered done and are not reprocessed. |
| `_collect_channel_focuses(channel_id, feed_focus)` | Reads `state/users/*/user.json` and returns a list of `(focus, user_ids)` pairs for *channel_id*. Feed-level *feed_focus* comes first with `user_ids=[]` (unrestricted). User focuses are read from `user["channels"][channel_id]`; if multiple users share a focus their IDs are merged into one entry. Returns `[("", [])]` if nothing is configured (single unrestricted call). Capped at `MAX_FOCUSES_PER_CHANNEL` (10). |
| `_wsb_lease_healthy(channel_id, subs, callback_url)` | True when a recorded WebSub lease is worth keeping: present, pointing at the current `websub_callback_url`, and not due for renewal within 24 h (the same threshold the processor's renewal check uses, so startup and renewal agree). Daemon startup consults this, so a restart no longer re-subscribes every enabled channel and unsubscribes every disabled one unconditionally — that cost one hub round trip per channel, plus a verification callback per subscribe, to re-assert what was already true. A changed callback URL invalidates the record, since the hub would otherwise keep pushing to the old address. |
| `_wsb_hub_backoff_remaining()` / `_wsb_note_hub_throttle(retry_after, channel_id)` | The hub rate-limits clients and answers 429/503 with `Retry-After`. The throttle is recorded hub-wide (not per channel — the limit is on us as a client) and gates both subscribe and unsubscribe. A missing or unparseable header falls back to `_WSB_HUB_BACKOFF_FALLBACK` (120s); an absurd one is capped at `_WSB_HUB_BACKOFF_MAX` (1h). |
| `_heartbeat_thread(interval=300)` / `_set_cycle_phase(name)` / `_cycle_phase_status()` | Thread 3. Reports liveness on its own clock so a blocked or slow cycle still produces output, naming the phase (`config-reload`, `websub-renewal`, `websub-subscribe-retry`, `orphan-recovery`, `user-cleanup`, `email-digest`, `podcast`, `queue-read`, `transcripts`, `gemini`, `sleeping`) and how long it has been there. Past `_CYCLE_PHASE_SLOW_SECONDS` (600) it logs a warning instead of info; `sleeping` is exempt. Failures inside the heartbeat are caught — the liveness signal must not be what dies. |
| `_wait_for_receiver(port, timeout=10)` | Blocks until the WebSub receiver accepts connections on *port*, so the hub has something to verify against before the first subscribe POST. Returns False on timeout after logging it; startup subscribes anyway and the processor retries failures. |
| `_read_subscriptions()` | Returns `state/subscriptions.json` as a dict; a missing, unparseable, or wrong-shaped file reads as `{}`. | The processor also re-attempts any enabled channel that holds no healthy lease and has no record at all — a subscribe POST that fails is never written to `subscriptions.json`, so the renewal check (which iterates that file) would never see it and the channel would silently receive no pushes until the next restart. Rate-limited per channel by `_WSB_RENEWAL_RETRY_COOLDOWN`.
| `_recover_orphaned_videos()` | Scans `content/` for meeting directories that have no `metadata.json` (interrupted runs or manually deleted metadata). Each orphaned video is added to `state/queue/push_queue.json` with `queued_at = null`, `next_try_at = null`, and `transcript_attempts = 0` so it is immediately ripe on the next processor cycle. Videos already in the queue are left untouched. Returns the number of newly queued videos. Called once per 24 hours by `_wsb_processor_thread`. |
| `_cleanup_stale_unverified_users()` | Scans `state/users/` and deletes any account where `email_verified` is `false` and more than `_UNVERIFIED_USER_MAX_AGE_HOURS` (72h) have passed since `email_verification_sent_at` (or `created_at` if that key is absent) — mainly registration spam/bots that never complete verification. Resending the verification email refreshes `email_verification_sent_at`, giving a real but slow-to-verify user a fresh window. Accounts with no `email_verified` key at all (pre-dating the feature) default to verified and are never touched, matching `User.is_verified` in web/app.py. Also drops the deleted account's entry from `state/users/index.json`. Returns the number of accounts deleted. Called once per 24 hours by `_wsb_processor_thread`, same cadence as `_recover_orphaned_videos`. |
| `_next_transcript_try(queued_at_iso, attempt)` | Returns the ISO 8601 UTC timestamp for the next transcript fetch attempt, computed as `queued_at + _TRANSCRIPT_RETRY_OFFSETS[attempt]`. Clamps `attempt` to the last table entry. Falls back to `now()` if `queued_at_iso` is malformed. |
| `_write_no_transcript_metadata(video_id, feed_dir, video_date, video_title, skip_reason)` | Creates the meeting directory if needed and writes `metadata.json` with `status = "no_transcript_available"`. Called from `process_video` (grace-window path, `_NO_CAPTIONS_GRACE_HOURS`), from the WebSub processor on retry exhaustion, and when a livestream never ends (`skip_reason="livestream_never_ended"`). |
| `_wsb_try_fetch_transcript(entry, feed_cfg, supadata_client, transcript_rate_limit_event)` | Phase-1 helper for the WebSub processor. Checks for a cached `transcript.txt`; if absent, calls `fetch_transcript()` and caches the result. Returns one of `"cached"`, `"success"`, `"no_captions"`, `"transient"`, `"permanent"`, `"livestream"`, or `"quota_exhausted"`. `"no_captions"` (Supadata answered: no captions) is capped at `_NO_CAPTIONS_MAX_ATTEMPTS`; `"transient"` (no answer — network/service error) gets the full `_TRANSCRIPT_MAX_ATTEMPTS` schedule. Never runs Gemini. | Phase 1 checks for a cached `transcript.txt` **before** consulting the credit budget, and on `"quota_exhausted"` the caller sets a `transcript_budget_spent` flag and keeps scanning rather than breaking — entries still needing a fetch stay queued untouched, while ones already cached continue to the Gemini phase.
| `_iter_all_users()` | Generator; yields each user's raw data dict from `state/users/*/user.json`. Adds `_uid` (UUID dir name) and `_user_dir` (`Path`) keys. Silently skips unreadable or malformed files. Used by `_send_daily_digests`. |
| `_scan_stories_since(user_data, user_id, cutoff_ts)` | Scans `content/` for stories from channels in `user_data["channels"]` whose `processed_at > cutoff_ts`. Respects `**Users:**` attribution (same logic as `_get_user_stories`). Returns a list of lightweight dicts: `title`, `channel_name`, `video_id`, `start_seconds`. Sorted newest-first. |
| `_build_digest_html(name, email, stories, feed_url, base_url)` | Builds the HTML email body for a daily digest. *feed_url* must be an absolute URL; each story links to `feed_url#s<video_id>-<start_seconds>`. Returns an HTML string safe for use as the Resend `html` parameter. |
| `_send_daily_digests(config)` | Sends morning digest emails to opted-in users via Resend. Skips silently when `resend_api_key` or `base_url` is absent. For each user with `digest_email_enabled=true`, calls `_scan_stories_since` using `last_digest_sent` as the cutoff (or `now - 24h` if absent), sends via `resend.Emails.send()`, and atomically writes `last_digest_sent` to `user.json`. |

### YouTube data-gathering

| Function | Description |
|---|---|
| `_is_youtube_short(video_id)` | Returns `True` if the video is a YouTube Short by following the watch URL redirect and checking for `/shorts/` in the final URL. Fails open (returns `False`) on any network error so a transient check failure never skips a real video. |
| `discover_videos(channel_id)` | Fetches YouTube's official Atom RSS feed (`feeds/videos.xml?channel_id=…`); returns `list[VideoInfo]` (up to 15 most-recent, exact ISO dates). Retries up to 3 times on network errors. |
| `fetch_transcript(video_id, supadata_client, ..., transcript_rate_limit_event=None, failure_reason=None)` | Fetches timed transcript segments from Supadata; returns formatted string or `None` (transient) or `False` (permanent). When a quota-exhausted error is detected (HTTP 402 or `SupadataError` with a credit-related `error` code), sets `transcript_rate_limit_event` before returning `None`. When Supadata raises an exception whose message contains `"live streaming"`, returns `None` (transient). When it returns `False` (permanent skip), appends a reason string to *failure_reason* if provided: `"no_captions"`, `"members_only_or_restricted"`, or `"video_not_found"`. |

### AI story generation

| Function | Description |
|---|---|
| `call_gemini_api(...)` | Posts to Gemini REST API; returns `list[GeminiStory]` (may be empty on success with no matches), `False` on HTTP 429 rate-limit (disable AI for session), `None` on transient failure (5xx, network error; will retry) |
| `write_story_files(stories, meeting_dir, video_id="", *, clear_existing=True, start_index=1)` | Writes each `GeminiStory` as a numbered `.md` file; includes `**Topics:**` when topics are present and `**Users:**` when the story dict has a non-empty `_user_ids` key (set by `process_video` before calling this function). Use `clear_existing=False, start_index=N` to append new stories from additional focus passes without removing existing files. |

### RSS feed builders

**Naming convention:** `build_*` functions return content (bytes or HTML) and never touch disk — the web app calls these directly to serve feeds dynamically. `rebuild_*` functions write to disk and are called by the CLI/scraper to produce static files. `rebuild_user_feed` is a thin wrapper: it calls `build_user_feed_xml` and writes the result to disk.

| Function | Description |
|---|---|
| `rebuild_feed(feed_dir, feed_cfg)` | Generates `content/<channel>/rss.xml` (all stories) |
| `rebuild_aggregate_feed(base_url)` | Generates `content/rss.xml` from all channels (all stories) |
| `build_user_feed_xml(user, base_url)` | Builds and returns RSS feed XML bytes for a user's subscribed channels; does **not** write to disk |
| `rebuild_user_feed(user, base_url)` | Thin CLI wrapper: calls `build_user_feed_xml` and writes `state/users/<slug>/rss.xml` to disk |
| `rebuild_user_feed_page(user, base_url)` | Generates `state/users/<slug>/index.html` — a self-contained feed page with stories from subscribed channels |

### Processing orchestration

| Function | Description |
|---|---|
| `process_video(video_id, ..., focuses=None, transcript_rate_limit_event=None)` | Fetch + analyse one video. *focuses* is a list of `(focus_string, user_ids)` pairs; calls Gemini once per pair and writes `**Users:**` metadata for each story. Falls back to `[(feed["focus"], [])]` (unrestricted) when omitted. Deduplicates stories by title across focus passes, merging user_ids. Returns `("content_written", n)`, `("ai_rate_limited", 0)`, `("transcript_quota_exhausted", 0)`, or `("skipped", 0)`. Skips the transcript API call immediately if `transcript_rate_limit_event` is already set. |
| `process_feed(feed, ..., ai_rate_limit_event=None, transcript_rate_limit_event=None)` | Collects focuses via `_collect_channel_focuses`, processes all videos needing work for any focus; returns `(content_changed, ai_rate_limited, stories_written)`. Breaks out of the video loop immediately when `transcript_rate_limit_event` is set. |
| `_read_channels(config)` | Reads channel list from `state/channels.json`; falls back to `config.get("feeds", [])` when `channels.json` does not exist (migration compatibility). |
| `_check_supadata_quota(config)` | Reads `state/supadata_balance.json` (written at the end of the previous run) and returns `(ok, balance)`. If `ok` is False, `_main_body` records `transcript_quota_exhausted: True` in the run log and exits without processing any videos. No live API call is made — uses only the cached file. |
| `_make_supadata_client(api_key)` | Builds the Supadata client and wraps its `requests` session so every SDK call carries `supadata_http_timeout` (default 120s) unless one is passed explicitly. The SDK sets no timeout and `socket.setdefaulttimeout()` does not bound `requests`, so without this a slow vendor blocks the processor thread indefinitely — observed at ~54 minutes. A timeout surfaces as a transient failure, so the video stays queued rather than being written off. |
| `_reconcile_supadata_usage(config)` | Calls `_cache_supadata_balance()` (GET `https://api.supadata.ai/v1/me`) and sets `cycle_count` to the vendor's `usedCredits`. The local tally counts requests, not billed credits, so it drifts; the vendor's figure is authoritative. Run on daemon start and every `supadata_balance_refresh_hours` (default 6). Leaves the daily counter and any active backoff untouched, and keeps the local count when the vendor cannot be reached — losing contact must not read as zero usage. Previously `_cache_supadata_balance` was only called from the `--single-run` path, so daemon installs never refreshed it at all. |
| `_interval_elapsed(last, every_seconds)` | True when *every_seconds* has passed since *last*; False when `every_seconds <= 0` (disabled). |
| `_supadata_effective_daily_limit()` | The daily cap actually enforced: `pace x supadata_daily_burst_factor` (2.0), further clamped by `supadata_daily_limit` only when that is set. A fixed daily number cannot be both a budget and an anomaly bound, so the bound scales with the pace instead — tighter than a fixed ceiling early in a cycle, looser late when credits would otherwise expire. Burst borrows from later days and is self-correcting via the pace; the cycle cap bounds the total. |
| `_supadata_dynamic_daily_limit()` | Remaining cycle budget ÷ days left × `supadata_pace_safety_factor` (0.9), or None when `supadata_dynamic_daily` is off or there is no cycle cap to pace against. Measures remaining from the **start of today** — including today's own spend would shrink today's allowance as it is used, so the nominal pace could never be reached. Returns 0 when the cycle is spent, and floors at 1 while any credit remains so a small remainder is not stranded. |
| `_supadata_cycle_end()` | End of the current billing cycle. Prefers the vendor's `resetDate`; falls back to one month past `_supadata_cycle_start()`, clamped to the month length. |
| `_supadata_budget_reserve()` | Reserves one Supadata credit against **both** `supadata_daily_limit` and `supadata_monthly_limit`. Returns `True` (call may proceed, reservation recorded) or `False` (a cap is reached), logging which bound was hit since the remedy differs — wait until tomorrow vs. wait for the plan to reset. Counts *before* the request so a crash mid-call cannot un-count a credit the vendor already charged. Called by `fetch_transcript` on every path. |
| `_supadata_backoff_remaining()` | Seconds left on a vendor-imposed pause, or 0. Read by `_supadata_budget_reserve()` **before** the limit checks, so it applies even when metering is disabled — a vendor refusal is about the vendor, not the local budget. |
| `_supadata_set_backoff(seconds, reason)` | Persists `backoff_until`/`backoff_reason` so the pause survives a daemon restart. Called on a credit refusal (6 h) or a rate limit (5 min). |
| `_supadata_budget_refund()` | Gives back a reserved credit the vendor never served. A refused request is not billed, so counting it would let one unfetchable video spend the whole daily allowance on retries. Floors at 0. |
| `_supadata_cycle_start(now=None)` | Returns the ISO date the current billing cycle began, from `supadata_billing_cycle_day`. Clamps a cycle day past the end of a short month to that month's last day. |
| `_supadata_monthly_limit()` | Reads `supadata_monthly_limit` from the live daemon config (hot-reloadable); `<= 0` disables the cycle bound. |
| `supadata_budget_status()` | Returns current usage against both bounds (`used_today`/`daily_limit`, `used_this_cycle`/`monthly_limit`, `cycle_start`) for logging and the admin UI. Logged in the daemon heartbeat every 5 minutes. |
| `_is_video_too_old(date_str, config=None)` | True when a queued video is older than `max_video_age_days`. Empty, malformed, or future dates return False — better to spend one credit than silently discard a video over an unparseable timestamp. |
| `_max_video_age_days(config=None)` | Reads `max_video_age_days`; falls back to `_MAX_VIDEO_AGE_DAYS_DEFAULT` (14) on a missing or non-numeric value. |
| `_write_too_old_metadata(video_id, feed_dir, video_date, video_title, video_published_at="")` | Writes a final `ignored_too_old` metadata.json for a stale queued video — the same status the new-feed backlog guard uses, so feed builders already skip it and `_needs_processing` treats it as done (no re-queue by orphan recovery). |
| `_tolerate_unknown_supadata_fields()` | Wraps `Transcript`/`TranscriptChunk` so a response field the installed SDK does not model is dropped with a one-time warning instead of raising `TypeError` on a call the vendor already billed. Idempotent; positional arguments pass through, so genuine misuse still raises. |
| `_read_supadata_usage()` | Returns `(utc_date, calls_made_today)` from `state/supadata_usage.json`. A missing, corrupt, or stale-dated file reads as zero. |
| `_supadata_daily_limit()` | Reads `supadata_daily_limit` from the live daemon config (hot-reloadable); `<= 0` disables metering. |
| `_supadata_plan_credits()` | The plan size Supadata reports, adopted from `maxCredits` and persisted as `cycle_limit` in `state/supadata_usage.json` so it survives a failed refresh and a restart. `0` when the vendor has never answered. |
| `_supadata_monthly_limit()` | The cycle cap in force. Precedence: an explicitly set `supadata_monthly_limit` (opt-in "spend only this much of my plan"), else the vendor's plan size, else `_SUPADATA_MONTHLY_LIMIT_DEFAULT`. The config key carried a default of 300, which pinned the budget when the plan grew to 1300. |
| `main()` | Entry point: loads config, calls `process_feed` for each configured channel |

### Story toolbar (web feed)

`feed.html` renders a `.story-toolbar` per story. `plainText(bar)` assembles the
shareable form of a story — title, dateline, YouTube link, body, then
`Feed: <article url>` and `Transcript: <url>` — and both Copy Article and the
native share button use it.

On a device with `navigator.share`, a 📤 Share button is inserted and the sheet
receives `{title, text: plainText(bar)}` with **no `url` field**; the link is
inside the text. Share targets are free to use `url` and discard `text`, so
sending both would let a target drop the story body silently. Email and
Mastodon are hidden in that mode (the sheet covers them) but **Copy Link is
not** — it becomes the only way to get the bare URL. Without a native share
sheet, Copy Link, Email (`mailto:` with the full text as the body) and Mastodon
are wired up instead.

The toolbar is JavaScript-only, which is why none of it travels into the digest
email; the email carries the destinations instead.

**🧠 Lobotomize** (shown when the user has set a Lobotomy URL and key on their
account page) sends the story to their Lobotomy reading list. The page posts
only `{video_id, start_seconds}` to `POST /api/lobotomy-push`, with the CSRF
token in `X-CSRFToken`; the reader stays on the feed and the button reports
"Sent" or "Already in Lobotomy". The server finds the story with
`_find_story()` (shared with `/article/`), builds the payload with
`_lobotomy_payload()` and POSTs it to `<lobotomy url>/api/push` with
`Authorization: Bearer <key>`:

| Field | Value |
|---|---|
| `title` | story headline |
| `content` | dateline, body (one paragraph per line), then `Source:`, `Watch:` and `TubeNews story:` lines |
| `url` | `<base_url>/article/<video_id>/<start>`; the timestamped YouTube link when `base_url` is unset. Lobotomy dedupes on it |
| `tags` | `[_lobotomy_tag(channel name)]` — lowercase, hyphenated |
| `author` | channel name |
| `source` | `"tubenews"` |

It used to answer the page with a redirect to Lobotomy's `GET /save?key=…&url=<youtube>`:
the story text was discarded (Lobotomy fetched the YouTube page instead), the
push key landed in browser history and every access log on the way, and the
fetch sent no CSRF token so it was refused before reaching the route. The key
now appears only in that one outbound header — never in a URL, a response or a
log line. Lobotomy's error text is not relayed: each status maps to a fixed
message, because the URL is user-supplied and an arbitrary server's response is
not ours to echo. For the same reason `_lobotomy_host_allowed()` refuses a URL
that resolves to a loopback, private or link-local address unless
`lobotomy_allow_private_hosts` is set, and redirects are not followed.

### Archive search (`tubenews_search.py`)

Read-only search over `content/`, with no MCP or Flask import, so the MCP server
and (potentially) a web search page share one implementation.

| Function | Purpose |
|---|---|
| `parse_query(raw)` | Splits into `"quoted phrases"` and bare terms. All are required (AND) — an OR search over an archive buries the one meeting you wanted. |
| `search_stories(root, query, channel, since, until, limit)` | Scans story `.md` files. Scores title matches far above body matches; ties break newest-first. Returns `StoryHit`. |
| `search_transcripts(root, query, channel, since, until, limit, context_lines)` | Scans `transcript.txt`. Matching runs over a window of `context_lines+1` segments so a phrase split by the transcriber is found; the hit is timestamped to the first segment actually containing a term (`_first_matching_offset`). One hit per meeting. Returns `TranscriptHit`, carrying `has_story`. |
| `get_story(root, video_id, start_seconds)` | One story in full, located as the `/article/` route locates it. |
| `list_channels(root)` | Per-channel meeting/story/transcript counts and date range. |
| `iter_meetings(root)` | Shared walk over `content/`, skipping `users/`, dotted/underscored dirs and meetings without `metadata.json`. |

**Stories are a filtered view of the archive; transcripts are not.** Gemini only
writes stories matching some user's focus, so anything nobody subscribed to was
read and discarded. `search_transcripts` is how you reach it, and
`meeting_has_stories: false` marks a meeting the feed never covered.

### Per-user API keys (`tubenews_apikeys.py`)

Keys live as a list under `api_keys` in `state/users/<uuid>/user.json`.

| Function | Purpose |
|---|---|
| `generate_key()` | `(key_id, plaintext, hash)`. Secret is `tnk_` + 32 random bytes; the prefix makes a leaked key recognisable. |
| `add_key(user_data, label, scope=SCOPE_SUBSCRIBED)` | Appends a record in place, returns `(record, plaintext)`, or `None` past `_MAX_KEYS_PER_USER` (10 active). Records the scope; does **not** authorise it. |
| `key_scope(record)` | `SCOPE_SUBSCRIBED` or `SCOPE_ALL`; anything unrecognised or missing reads as the narrow one. |
| `find_key(user_data, secret)` | Constant-time lookup over active keys; checks all of them even after a match, so timing reveals neither which matched nor how many exist. |
| `revoke_key(user_data, key_id)` | Marks revoked and stamps `revoked_at`. Records are kept — they are the evidence of what a key was and when it last ran. |
| `note_use(key)` | Bumps `use_count` and `last_used`; the caller persists. |

Only the SHA-256 of the secret is stored and the plaintext is shown once. A
single unsalted hash is correct for a 32-byte random secret: nothing to
brute-force or pre-compute, and a slow KDF would be paid on every MCP
request. Passwords stay on werkzeug's hasher.

### Deployed version and health (`tubenews_version.py`, `GET /health`)

| Function | Purpose |
|---|---|
| `deployed_version(base_dir=None)` | Reads `deployed_version.json` written by `deploy.sh`. Returns `commit`/`branch`/`dirty`/`deployed_at`, or `"unknown"` — never raises. |
| `write_daemon_status(state_root, phase, age, extra)` | Called from the heartbeat each cycle; writes `state/daemon_status.json` atomically. Swallows `OSError`: status reporting must not break the daemon. |
| `read_daemon_status(state_root)` | Adds `age_seconds` and `running` (false past `DAEMON_STALE_AFTER_SECONDS`, 15 min — two missed 5-minute beats). |

`GET /health` is public and returns 503 unless the daemon is reporting **and**
its commit matches the web app's. A mismatch is the signature of a deploy
where only one service was restarted, which is otherwise invisible from
outside. `deployed_version.json` is gitignored and written after rsync.

### Archive search in the browser (`GET /search`)

`serve_search` renders `search.html` using `tubenews_search` directly, scoped
to the logged-in user's subscribed channels and (for stories) their
`**Users:**` attribution — the same scoping `POST /mcp` applies. Links are
built with `as_dict("")`, so they stay relative and in-site.

Distinct from the `q=` filter on the feed views: that substring-matches
stories already in the feed within `lookback_days=365`. `/search` runs the
AND/phrase engine over the whole archive of the user's channels, and adds
transcripts, which is the only route to a subject that was discussed but
that no story covers. Hits in meetings with no story at all are badged.

### MCP over HTTP (`web/mcp_api.py`, `POST /mcp`)

JSON-RPC, bearer-authenticated, answering plain JSON (the spec allows a JSON
response to a POST; streaming buys nothing for request/response search).
Methods: `initialize`, `tools/list`, `tools/call`, `ping`, plus notifications
(answered `202` with no body). Discovery needs no key; `tools/call` does.

| Concern | How |
|---|---|
| Auth | `Authorization: Bearer tnk_…`; `_mcp_authenticate()` in `app.py` walks user records (no key index — a second source of truth to keep in step; the walk is bounded by account count and the limiter bounds its rate). |
| Scoping | `allowed_channel_ids` = the user's `channels` keys; `user_id` applies `**Users:**` attribution. **`None` means the whole archive, an empty set means nothing** — do not conflate them, or a user with no subscriptions would see everything. |
| Admin scope | A `SCOPE_ALL` key passes `allowed_channel_ids=None` and `user_id=""`, so it reaches every channel and ignores attribution. `_mcp_authenticate` returns `archive_wide` only when the key carries that scope **and** `user.is_admin` is true at that moment (`is_admin` reads `CONFIG_FILE` live). A demoted admin's key narrows to their subscriptions with a WARNING rather than failing. |
| `get_story` | Scoped too, so an id from elsewhere cannot fetch what search hid. |
| Rate limits | 60/min and 2000/day keyed on a hash of the token (`rate_limit_key`), never the raw secret. |
| Audit | Every call logs user, key id, tool and truncated args. |
| CSRF | Exempt: a bearer API reads no cookie, so there is no ambient authority to borrow. |

Tool names are validated **before** arguments; the other order made an
unknown tool report "query is required".

Routes: `/account/api-keys` (create), `/account/api-keys/<id>/revoke`,
`/admin/users/<uid>/api-keys/<id>/revoke` (the lever for a misbehaving agent).

### MCP server (`mcp_server.py`)

stdio MCP server (SDK v2 — `from mcp.server.mcpserver import MCPServer`; v1's
`FastMCP` was renamed). Same four tools, but **unscoped**: it searches the
whole archive and takes no user id. That is only acceptable because it is
reached over SSH, which already implies read access to `content/`. It is the
admin path; users get keyed access through `POST /mcp` instead.

It reads `content/` directly, so **it must run on the machine holding the
archive**; the client reaches it over SSH. `base_url` is re-read per call so
links follow a config edit without a restart. `mcp` is not in
`requirements.txt` — the daemon does not need it.

### Daily digest email

| Function | Purpose |
|---|---|
| `_build_digest_html(name, email, stories, feed_url, base_url)` | The HTML part: a one-line index of every story (within `_DIGEST_INDEX_RESERVE_BYTES`, omitted below `_DIGEST_INDEX_MIN_STORIES`, remainder counted), then full bodies grouped by channel within the rest of `_DIGEST_MAX_HTML_BYTES`. Each story shows its channel and AP dateline under the title, plus a link row matching the web feed: Watch source, Read transcript (omitted when `channel_slug`/`meeting_id` are absent) and Discuss on TubeNews. Budget is spent **before** grouping so the newest stories get the bodies. Titles, datelines and channel names are HTML-escaped; story links use the public `/article/<video_id>/<start_seconds>` page, which needs no token or session and carries comments. |
| `_build_digest_text(name, stories, feed_url, base_url="")` | The plain-text alternative part, grouped the same way. Not length-budgeted — it is the fallback for a client that cannot render the HTML, so truncating it would remove the fallback. |
| `_daily_window_start(user_data)` | Unix time both the digest and the podcast cover stories since. Prefers `last_daily_run`; falls back to the earliest of `last_digest_sent`/`last_podcast_generated` for installs predating it; else 24h ago. |
| `_mark_daily_run(user_dir)` | Advances the shared marker. |
| `_todays_episode(user_dir)` | Today's episode sidecar, but only when the MP3 exists — a failed synthesis can leave a sidecar with no audio, and linking that gives a dead download. |
| `_group_stories_by_channel(stories)` | Groups while preserving arrival order: channels appear in the order their newest story did, stories stay newest-first within a channel. |
| `_story_body_paragraphs(body_html)` | Renders the stored `<br>`-joined body as `<p>` elements with inline styles (email clients ignore stylesheets). |

**Why full bodies.** Stories are already a condensation of a whole transcript in inverted-pyramid form, so a teaser is a summary of a summary and loses the lede. A teaser earns its keep only when the goal is the click.

**Why a byte budget, not a story count.** Gmail clips past ~102 KB and hides the rest behind "[Message clipped] View entire message", which nothing in the logs would reveal. 60 KB of rendered HTML leaves room for transport encoding (base64 is 4/3; quoted-printable expands each byte of the em dashes and curly quotes these stories are full of into three characters). A measured story is ~1 KB of body, so roughly 40 full stories fit before anything degrades.

### Daily podcast (audio digest)

`_generate_daily_podcasts()` runs once a day at `podcast_generation_hour` (UTC, default `6`)
for each user whose preferences carry `podcast_enabled`. It selects unread stories since
`last_podcast_generated`, has Gemini write a spoken script, synthesises MP3 audio, and
rebuilds the per-user iTunes feed at `state/users/<uuid>/podcast.xml`.

| Function | Purpose |
|---|---|
| `_select_podcast_stories(user_data, user_id, cutoff_ts)` | The digest's own selection, newest first, truncated at `_PODCAST_TARGET_WORDS` (1300 ≈ 10 min at 130 WPM) — so the episode is a prefix of the email. `_scan_stories_since` already excludes read articles and carries `body_html`, so this neither re-filters nor re-opens the files. |
| `_generate_podcast_script(stories, user_name, date_str, config)` | One direct Gemini call (no JSON extraction) producing plain spoken prose: welcome → one segment per story → outro. Returns `None` on failure. |
| `_split_text_for_tts(text, max_bytes)` | Splits a script into chunks that each fit *max_bytes* of **UTF-8** — sentence boundaries first, then word boundaries, then a hard character split for a single over-long word. Two invariants: no chunk exceeds the limit, and no text is dropped. Measures bytes because the Google cap is in bytes and Gemini emits multi-byte punctuation a character count would under-measure. |
| `_tts_chunked(text, max_bytes, label, synth_one)` | Drives the split and concatenates the returned MP3 segments. Any failing chunk abandons the whole episode — a partial episode missing its middle is worse than none. |
| `_tts_post_audio(label, url, payload, headers=None, extract=None)` | Shared POST + error logging for one chunk; `extract` pulls audio out of a JSON body (Google) versus the raw response (everyone else). |
| `_tts_google` / `_tts_deepgram` / `_tts_elevenlabs` / `_tts_openai` | Per-vendor endpoint, auth and payload shape. Each passes its own byte cap to `_tts_chunked`. |
| `_tts_synthesize(script_text, config)` | Dispatches on `tts_provider`; returns `None` when `tts_api_key` is unset, so the whole feature stays dormant until configured. |
| `_build_podcast_feed(user_data, episodes, base_url)` | iTunes-namespaced RSS with `<enclosure>` and `<itunes:duration>` per episode. Requires absolute URLs, hence `base_url`. |

**Per-request input caps.** Every vendor rejects a request whose input exceeds its cap, and
a 1300-word script (~7.5 KB) exceeds all four — so chunking is the normal path, not an edge
case. MP3 is a sequence of self-contained frames, so byte concatenation yields a playable
file and the seam falls on a sentence boundary, where a speaker would pause anyway.

| Constant | Bytes | Vendor hard limit |
|---|---|---|
| `_TTS_GOOGLE_MAX_BYTES` | 4800 | 5000 bytes |
| `_TTS_OPENAI_MAX_BYTES` | 3900 | 4096 characters |
| `_TTS_DEEPGRAM_MAX_BYTES` | 1900 | 2000 characters |
| `_TTS_ELEVENLABS_MAX_BYTES` | 4800 | 5000 characters |

**Cost.** Unlike the Supadata integration, spend here is bounded by construction:
`_PODCAST_TARGET_WORDS` caps characters per episode, episodes are one per user per day, so
monthly characters are `users × ~7500 × 30` — arithmetic you can do in advance. One user is
~225k characters/month, inside Google Cloud TTS's perpetual free monthly allowance
(4M Standard / 1M Neural2). Cloud TTS still requires billing enabled and auto-charges past
the allowance, so set a cloud budget alert rather than relying on the quota alone.

---

## Setup

### Prerequisites
- Python 3.10+
- A [Supadata](https://supadata.ai) account and API key
- A [Google AI Studio](https://aistudio.google.com) Gemini API key

### Install Dependencies

```bash
# Production
pip install -r requirements.txt

# Development (adds pytest)
pip install -r requirements-dev.txt
```

Packages install globally — no virtual environment is used.

### Configure

```bash
cp config.json.sample config.json
```

Edit `config.json`:

```json
{
  "gemini_api_key": "YOUR_GEMINI_KEY",
  "gemini_model": "gemini-2.5-flash",
  "supadata_api_key": "YOUR_SUPADATA_KEY",
  "base_url": ""
}
```

Channel configuration lives in `state/channels.json` (see `channels.json.sample`). Channels are managed via the web UI admin panel or by editing `state/channels.json` directly.

---

## Running

```bash
# Daemon mode (default; runs indefinitely as WebSub receiver)
# Logs to state/run_logs/tubenews_daemon.log (rotating, 10MB max)
# Config changes to config.json are reloaded on each processor cycle
python3 TubeNews.py

# Debug mode with daemon (verbose logging, shows API calls and raw responses)
python3 TubeNews.py --debug

# Single-run mode (process all channels once and exit)
python3 TubeNews.py --single-run

# Single-run debug mode
python3 TubeNews.py --single-run --debug

# Start the web server (gunicorn — never use python3 web/app.py in any environment)
./serve.sh
```

**Daemon mode note:** TubeNews now runs in daemon mode by default, subscribing to YouTube push notifications and processing new videos immediately. Logs are written to `state/run_logs/tubenews_daemon.log` with automatic rotation at 10MB. Most config.json configuration changes (API keys, timeouts, daemon parameters, etc.) are automatically reloaded on each processor cycle without requiring a restart. See **Configuration Reference** section for details on which keys are reloadable vs. which require restart.

**Single-run mode:** Use `--single-run` to process all configured channels once and exit. Useful for cron jobs or ad-hoc processing. Logs to `state/run_logs/run-<pid>.log`.

### First Run on a Channel with Existing Videos

Run `catchup.py` **before** the first `TubeNews.py` run to avoid processing the entire backlog:

```bash
python3 helpers/catchup.py
```

This marks all currently visible videos as `ignored_too_old`. The main script will then only pick up truly new uploads going forward.

---

## Storage Layout

```
content/
├── <channel_slug>/             # slugified channel_name
│   ├── 2026-03-14_dQw4w9WgXcQ/
│   │   ├── transcript.txt      # Raw Supadata output (SECONDS --> TEXT)
│   │   ├── metadata.json       # {video_id, video_title, status, processed_at}
│   │   ├── 01_Story_Title.md
│   │   └── 02_Another_Story.md
│   ├── 2000-01-01_XXXXXXXXXXX/ # ignored_too_old stubs use 2000 date prefix
│   │   └── metadata.json       # {status: "ignored_too_old"}
│   └── rss.xml                 # Per-channel RSS feed
└── rss.xml                     # Regional aggregate feed (all channels)

state/
├── channels.json               # Channel configuration (replaces feeds[] in config.json)
├── subscriptions.json          # WebSub subscription tracking (keyed by channel_id)
├── .tubenews.lock              # Process lock file
├── supadata_balance.json       # Cached Supadata credit balance (written at end of each run)
├── supadata_usage.json         # Supadata counters: date/count (daily) + cycle_start/cycle_count (billing cycle) + backoff_until/backoff_reason (vendor refusal)
├── run_logs/                   # Run data (replaces content/_run_logs/)
│   ├── run_log.json            # Rolling summary of last 30 runs (written by TubeNews.py)
│   └── run-<pid>.log           # Full stdout/stderr for a single run (written by admin_run_now)
├── users/                      # User account data (replaces content/_users/)
│   ├── index.json              # email→UUID index for O(1) login lookup
│   └── <uuid>/
│       ├── user.json           # Account data (see schema in Web Application section)
│       ├── rss.xml             # Pre-built personal feed (CLI only; web app generates dynamically)
│       └── index.html          # Pre-built feed page (CLI only; web app generates dynamically)
└── queue/
    └── push_queue.json         # WebSub incoming video queue ({video_id, channel_id, date, queued_at, retry_count}); see WebSub Queue section below
```

All content scanners (`rebuild_aggregate_feed`, `build_user_feed_xml`, `_archive_channel_stats`, etc.) operate only on `content/` and ignore `state/`. The `serve_content` route serves only files under `content/`; `state/` is never web-accessible.

### Story Markdown Format

```markdown
# Story Title
*CITY, State — Month DD, YYYY*
Published April 5, 2026 at 3:15 PM EST

Story body text in AP inverted pyramid style...

---
**Segment Start:** 1234s
**Topics:** housing, zoning, permits
```

- `Published ...` is the timestamp when TubeNews processed the story, always stored in UTC on disk. Parsed by `parse_story_file()` into `ParsedStory.published` and reformatted at display time to the user's configured timezone by `_reformat_published_timestamp()`. Displayed in the story header with CSS styling (italics).
- `**Segment Start:**` links back to the exact timestamp in the source YouTube video. Parsed by `parse_story_file()` and embedded in RSS entry links as `?t=<seconds>`.
- `**Topics:**` is a comma-separated list of 2–6 lowercase keywords assigned by Gemini. Parsed into `ParsedStory.topics` and used by `_story_matches_focus()`. Not used for serve-time filtering — that role is now handled by `**Users:**`.
- `**Users:**` is a comma-separated list of user UUID directory names. Written by `write_story_files()` when the story was generated for a user-level focus (not the feed-level focus). At serve time, `_get_user_stories()` and `build_user_feed_xml()` skip stories whose `user_ids` list does not include the requesting user's UUID. Absent on feed-level stories and all legacy stories — those are always shown to every subscriber.

### metadata.json Schema

```json
{
  "video_id": "dQw4w9WgXcQ",
  "video_title": "Regular Meeting March 14 2026",
  "status": "processed",
  "processed_at": "2026-04-07T00:14:36Z",
  "processed_focuses": ["housing, zoning, permits", "transportation, roads"]
}
```

`status` values: `"processed"` | `"ignored_too_old"` | `"ignored_short"` (video is a YouTube Short; will not be retried) | `"no_stories"` (AI ran but returned no relevant stories) | `"no_transcript_available"` (Supadata confirmed no captions exist; will not be retried) | `"livestream_in_progress"` (video is a livestream currently broadcasting; will be retried after broadcast ends without penalty to retry_count)

`processed_at` — ISO 8601 UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ` format (e.g., `"2026-04-07T00:14:36Z"`). Stored as a string; represents when the video was processed by TubeNews. Supports backward compatibility with legacy Unix float timestamps.

`skip_reason` — present only when `status` is `"no_transcript_available"`. Values: `"no_captions"` (Supadata returned empty content or a generic error), `"members_only_or_restricted"` (HTTP 403 from Supadata — video is members-only or region-restricted), `"video_not_found"` (HTTP 404 from Supadata — video ID is invalid or deleted), `"livestream_never_ended"` (still broadcasting after `_LIVESTREAM_MAX_ATTEMPTS` checks). Key absent on all other status values and on older entries.

`processed_focuses` is a sorted list of all focus strings for which Gemini has been called on this video. Old `metadata.json` files that pre-date this field have no `processed_focuses` key and are treated as fully processed (not re-run).

### WebSub Queue Schema (push_queue.json)

The queue stores videos sent by YouTube's WebSub hub, pending processing. Each entry has:

```json
{
  "video_id": "dQw4w9WgXcQ",
  "channel_id": "UCxxxxxxx",
  "title": "Video Title",
  "date": "2026-03-14T14:30:00Z",
  "scheduled_start": "2026-03-14T18:00:00Z",
  "raw_entry_xml": "<entry><yt:videoId>dQw4w9WgXcQ</yt:videoId>...</entry>",
  "queued_at": "2026-04-07T00:14:36Z",
  "next_try_at": "2026-04-07T00:19:36Z",
  "transcript_attempts": 0,
  "retry_count": 0
}
```

**Fields:**
- `date`: The video's publish timestamp from YouTube's push notification (ISO 8601 format, may be UTC `Z`-suffixed). For regular videos, this is the upload time. Videos with **future dates are skipped during processing** — the processor holds them in the queue until the publish date passes, without incrementing `retry_count`. This prevents premature drop-off of videos scheduled days in advance.
- `scheduled_start`: Optional ISO 8601 timestamp from YouTube's Atom feed (via `yt:scheduledStartTime` element) if the video is a scheduled livestream. `null` or absent if not present in the push notification. When present, this represents the actual scheduled broadcast time (distinct from `date` which is video creation time).
- `raw_entry_xml`: Complete serialized Atom feed entry XML from YouTube's WebSub push notification. Preserved for future metadata extraction or debugging purposes. String format; contains all fields sent by YouTube.
- `queued_at`: ISO 8601 UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ` format when the notification arrived, or `null` for orphan-recovery entries. Not used for scheduling — `next_try_at` controls when the entry becomes ripe. Preserved unchanged through all retries. Supports backward compatibility with legacy Unix float timestamps.
- `next_try_at`: ISO 8601 UTC timestamp when the processor should next attempt this entry. Set to `queued_at + 5 minutes` when the entry is first created. On each transient transcript failure, advanced to the next slot in the retry schedule (T+1h, T+2h, … T+12h, anchored to `queued_at`). `null` or absent means immediately ripe (orphan-recovery entries and legacy entries pre-dating this field). The processor's `_read_push_queue()` filters by this field.
- `transcript_attempts`: Count of transcript fetch attempts that failed. New entries start at `0`. The cap depends on *why* it failed: `_NO_CAPTIONS_MAX_ATTEMPTS` (5) when Supadata answered "no captions", `_TRANSCRIPT_MAX_ATTEMPTS` (= `len(_TRANSCRIPT_RETRY_OFFSETS)`) for network/service errors. On exhaustion the video is written to disk as `no_transcript_available` and removed from the queue. Reset to `0` when a livestream entry is re-queued after the stream ends.
- `livestream_attempts`: Count of times the entry was re-queued because the stream was still broadcasting. Deliberately *not* reset by `_requeue_video` (unlike `transcript_attempts`), so a stream that never ends stops at `_LIVESTREAM_MAX_ATTEMPTS` (12) instead of being re-billed hourly forever.
- `retry_count`: Tracks Gemini-phase processing failures (after `transcript.txt` is cached). Incremented only when `process_feed` runs but does not produce `metadata.json` (e.g. AI rate limit or internal error). **Videos are dropped after exceeding `_QUEUE_MAX_RETRIES` (10)**, but this is rare because:
  - **Permanent failures** (members-only, video deleted, no captions) write `metadata.json` immediately, removing the video from the queue entirely.
  - **Transcript transient failures** are handled by `transcript_attempts` / `next_try_at` — `retry_count` is not touched.
  - **Future-dated videos** never hit either retry counter (held by date check until publish time).

---

## Configuration Reference

| Key | Required | Description |
|---|---|---|
| `gemini_api_key` | Yes | Google Gemini API key from AI Studio |
| `gemini_model` | Yes | Gemini model name (e.g. `gemini-2.5-flash`) |
| `supadata_api_key` | Yes | Supadata API key for transcript fetching |
| `websub_post_timeout` | No | Seconds to wait on a WebSub subscribe/unsubscribe POST (default `10`). Google's hub can be slow; raise this if subscribes time out. Startup attempts them serially, so a large value lengthens startup — the processor's periodic retry is the real safety net. |
| `supadata_daily_limit` | No | Hard cap on Supadata requests per UTC day (default `10`). Bounds the blast radius of a runaway retry loop to one day's worth. Set `0` to disable this bound (the cycle bound still applies). |
| `supadata_monthly_limit` | No | Hard cap on Supadata requests per billing cycle (default `300`). This is the number the vendor actually bills against — a daily cap alone cannot honour a monthly plan, since 10/day over a 31-day cycle is 310 requests against a 300-credit plan. Set to the plan size. `0` disables this bound. |
| `supadata_billing_cycle_day` | No | Day of month the vendor's plan resets (default `1`). Supadata bills from the signup date, not the 1st. A value past the end of a short month clamps to that month's last day. |
| `max_video_age_days` | No | Skip queued videos published more than this many days ago (default `14`), marking them `ignored_too_old`. Costs no credit — the age is decided from the queue entry. Prevents a backlog that accumulated while the daemon was down from consuming a fresh allowance before reaching current uploads. `0` disables. |
| `content_dir` | No | Path to the content directory (default: `content/` next to `TubeNews.py`). Use an absolute path (e.g. `/var/www/html/tubenews`) or a path relative to `TubeNews.py` to point it at your web server's document root. |
| `state_dir` | No | Path to the state directory (default: `state/` next to `TubeNews.py`). Stores users, run logs, channel config, lock file, and Supadata balance — never web-served. Use an absolute path or a path relative to `TubeNews.py`. |
| `request_timeout` | No | Seconds before giving up on YouTube RSS and Supadata API calls (default: `15`). Increase on slow or high-latency connections |
| `gemini_call_delay` | No | Minimum seconds between any two Gemini API calls, enforced globally via a lock (default: `8`). Applies across focus passes and across different videos so the free-tier 15 RPM limit is never exceeded regardless of backlog size. At 8 s the effective rate is ~7.5 RPM. Set to `0` to disable (not recommended). |
| `base_url` | No | Public URL of `content/rss.xml`, used as the aggregate feed self-link |
| `ntfy_topic` | No | ntfy.sh topic for run-summary push notifications (e.g. `"TubeNewsAdmin"`); omit to disable |
| `resend_api_key` | No | Resend API key for daily email digests; omit to disable digest sending |
| `resend_from_email` | No | "From" address for digest emails (must be a verified Resend sender, e.g. `"TubeNews <digest@yourdomain.com>"`); defaults to `"TubeNews <noreply@example.com>"` |
| `email_digest_send_hour` | No | UTC hour (0–23) at which the daemon sends daily digests (default: `7`). The daemon fires at the first processor cycle within that hour. Requires `base_url` to be set. |
| `max_parallel_feeds` | No | Max channels processed concurrently (default: `1`; capped at number of feeds). Keep at `1` unless you have a paid Gemini tier with higher RPM limits. |
| `port` | No | Port the Flask web UI listens on (default: `8000`) |
| `lobotomy_allow_private_hosts` | No | Let the Lobotomize button reach a Lobotomy server on a loopback/private address (default `false`). Users choose that URL and the web server makes the request, so by default only public addresses are allowed. |
| `tts_provider` | No | TTS vendor for the daily podcast: `google` (default), `deepgram`, `elevenlabs`, `openai`. An unknown value logs a warning and skips synthesis. |
| `tts_api_key` | No | Vendor API key. **Empty disables the podcast feature entirely** — `_tts_synthesize` returns `None` before any request. For `google` this is a Google Cloud Text-to-Speech key, not a Gemini API key. |
| `tts_voice_id` | No | Vendor voice identifier (e.g. `en-US-Neural2-J` for Google, `nova` for OpenAI, `aura-asteria-en` for Deepgram). Defaults per provider. |
| `tts_language_code` | No | BCP-47 language for Google TTS (default: `en-US`). Ignored by the other providers. |
| `podcast_generation_hour` | No | UTC hour (0–23) at which episodes are generated (default: `6`, one hour before the digest so the email can reference the episode). |
| `podcast_retention_days` | No | Episodes older than this many days are deleted and dropped from `podcast.xml` (default: `7`). |
| `tubenews_key` | Web UI only | Flask session secret key — generate with `python -c 'import secrets; print(secrets.token_hex(32))'`; also readable from `TUBENEWS_SECRET_KEY` env var |
| `admin_users` | No | List of email addresses granted admin access to the web UI (e.g. `["alice@example.com"]`) |
| `websub_callback_url` | No | Public HTTPS URL TubeNews registers with YouTube's hub as the push endpoint (e.g. `https://yourdomain.com/youtube/push`). Required for `--daemon` mode. |
| `websub_secret` | No | HMAC-SHA1 signing secret for verifying push payloads from the hub. Generate with `python3 -c 'import secrets; print(secrets.token_hex(32))'`. |
| `websub_daemon_port` | No | Port the WebSub HTTP receiver listens on (default: `8675`). Must be accessible from the internet or a reverse proxy. |
| `websub_min_age_minutes` | No | **Deprecated.** Previously controlled the minimum hold time before processing a queued entry. Replaced by per-entry `next_try_at` scheduling (T+5 min first try, then hourly for 12 hours). Setting this key logs a deprecation warning and has no effect. Safe to remove from `config.json`. |
| `websub_check_interval_minutes` | No | How often (minutes) the processor thread wakes to check for pending push notifications (default: `1`). Lower values make the T+5min first-try window more accurate; higher values reduce disk I/O at the cost of timing precision. |
| `websub_max_videos_per_cycle` | No | Maximum number of videos to run through Gemini per processor cycle (default: `3`). Transcript fetching is uncapped — only the Gemini phase is limited. Remaining Gemini-ready entries are deferred to the next cycle. |

### Daemon Config Reload

When running in daemon mode (the default, `python3 TubeNews.py`), the following configuration keys are **automatically reloaded** from `config.json` on each processor cycle (~every 1 minute):

**Every key reloads except the ones listed as immutable below.** A changed key
is logged as `Config reload: <key> <old> → <new>`; keys beginning with `_`
(documentation comments in `config.json.sample`) are ignored.

This used to be an *allowlist* of mutable keys, and anything not on it was
skipped in silence. Keys added later — `supadata_daily_limit`,
`supadata_monthly_limit`, `supadata_billing_cycle_day`,
`supadata_transcript_mode`, `supadata_http_timeout`, `max_video_age_days`,
`websub_post_timeout` — looked hot-reloadable because each getter reads
`_daemon_config` on every call, but the reloader never wrote the new value
there. Edits applied only after a restart, and nothing in the log said so.
`resend_api_key` and the podcast/TTS keys were documented as reloadable while
being silently skipped for the same reason. Do not reintroduce an allowlist.

A couple of keys apply specially rather than merely landing in the config dict:
- `request_timeout` — also applied immediately via `socket.setdefaulttimeout()`
- `websub_min_age_minutes` — deprecated; logs a warning and has no effect

**Immutable keys** (require a daemon restart; changing them logs a warning and the old value is kept):
- `websub_callback_url`, `websub_secret`, `websub_daemon_port` — the receiver is already bound to the port, and the hub holds the secret and callback from the subscribe handshake
- `content_dir`, `state_dir` — resolved into `STORAGE_ROOT` / `STATE_ROOT` at import, so accepting a change would report one that did not happen

Keys the daemon never reads (`port`, `tubenews_key`, `admin_users`) are the web app's concern and are picked up when it restarts.

**Note:** In single-run mode (`python3 TubeNews.py --single-run`), `config.json` is loaded once at startup. To pick up config changes, restart the process.

---

## Helper Scripts

| Script | Purpose | When to Use |
|---|---|---|
| `helpers/catchup.py` | Marks all visible videos as ignored | Before first run on a channel with existing videos |
| `helpers/check_quota.py` | Tests Gemini API key quota across models | When AI calls fail with 429 errors |
| `helpers/dump_channel_html.py` | Dumps raw `ytInitialData` JSON for a channel tab (legacy diagnostic tool — no longer used by the main pipeline, which now uses the RSS feed) | Kept for historical reference; not needed for normal operation |
| `helpers/reset_password.py` | Resets a user's password from the CLI | When the admin is locked out and can't log in to use the admin panel |

---

## Running Tests

```bash
pytest tests/ -v
pylint $(git ls-files '*.py')
mypy TubeNews.py web/app.py --ignore-missing-imports
```

The last two are what `.github/workflows/pylint.yml` runs, verbatim —
`test_documented_gate_matches_ci` enforces that. Pylint passes on **exit
code 0**, not on a good score: it exits non-zero for any message at all, so
9.99/10 is a failure. Do not add `--max-line-length`; `.pylintrc` sets it,
and overriding it on the command line masks the rest of that file. Mypy runs
only if pylint succeeded, in the same CI job, so a lint failure hides every
type error behind it. Both baselines are zero.

| File | Covers |
|---|---|
| `tests/test_tubenews.py` | `slugify`, `parse_story_file` (including `topics`, `user_ids`, and HTML escaping in `body_html`), `_story_matches_focus`, `write_story_files` (including `**Users:**` output), `_collect_channel_focuses` (tuple return type, user-id merging), `discover_videos` (RSS parse, HTTP error, malformed XML, network retry, empty feed warning, no `is_live` field), `fetch_transcript` (success path, language mismatch, live-stream skip, quota exhaustion + event flag), the JSON extraction regex in `call_gemini_api`, `rebuild_feed`, `rebuild_aggregate_feed`, `build_user_feed_xml`, lock/unlock helpers, config resolution, `_recover_orphaned_videos` (queues dirs without metadata, skips dirs with metadata, skips already-queued, skips missing channel.json, returns count), `_cleanup_stale_unverified_users` (removes expired, keeps recent, keeps verified, keeps legacy no-key accounts, falls back to created_at, drops index entry, no-op on missing dir, skips corrupt json), `_iter_all_users` (yields user data, skips malformed), `_scan_stories_since` (returns recent stories, excludes old/unsubscribed), `_build_digest_html` (anchor links, HTML escaping), `_send_daily_digests` (skips no api key, skips no base_url, skips opted-out, sends to opted-in, filters old stories) |
| `tests/test_web.py` | `web/app.py` URL helpers (`_rss_url`, `_feed_url`), user preferences |
| `tests/test_webapp.py` | Flask routes: login guards, rate-limit (429 after 10 attempts), locked-account rejection, unverified-account rejection (explicit flash + no session), dashboard subscription save, admin guards, public token routes, lock-file detection, run-now trigger, channel browse YouTube link, admin runs channel links, `digest_email_enabled` preference save (checked and unchecked), registration honeypot (no account/email/ntfy on a filled field), new-user ntfy timing (silent on register, fires on verify), admin bulk-delete (removes selected, skips own account, requires admin/login, no-op on empty selection), per-user API keys and the `POST /mcp` endpoint (auth, revocation, subscription scoping, admin scope), and `test_documented_gate_matches_ci`, which pins CLAUDE.md's gate to the CI workflow |
| `tests/test_search.py` | `tubenews_search`: query parsing (phrases vs terms, AND semantics), story and transcript search, transcript hits timestamped to the matching segment rather than the window start, phrases split across segments, `meeting_has_stories`, channel and date filters, `get_story`, `list_channels`, and a missing archive returning empty rather than raising |
| `tests/test_mcp.py` | `tubenews_apikeys` (hashing, prefix, uniqueness, revocation, per-account cap, scope defaulting) and the MCP endpoint (JSON-RPC shape, 401 on missing/unknown/revoked keys, results limited to subscribed channels, attribution respected, admin `scope=all` reaching the whole archive, a demoted admin's key narrowing, limit clamping, parse errors) |

All tests use `tmp_path` fixtures — no network calls and no real archive needed. For functions that hit external APIs (`fetch_transcript`, `call_gemini_api`), use `monkeypatch` or `unittest.mock.patch`.

---

## Development Notes

### External Dependencies and Fragility

- **YouTube RSS feed** (`discover_videos`) fetches `https://www.youtube.com/feeds/videos.xml?channel_id=CHANNEL_ID` — YouTube's official, stable Atom feed. It returns up to 15 most-recent videos with exact ISO 8601 publication dates. No API key, no HTML parsing, no bot-detection concerns. If video discovery stops working entirely, verify the channel ID is correct and the feed URL returns valid XML. The `helpers/dump_channel_html.py` script is kept as a legacy diagnostic tool but is no longer part of the normal workflow.
- **Live stream handling:** The RSS feed includes in-progress livestreams with no indication they are live. When `fetch_transcript` is called for such a video, Supadata raises an exception whose message contains `"live streaming"`; `fetch_transcript` catches this and returns `None` (transient failure) with `livestream_error` set. The WebSub processor re-queues the entry roughly an hour out rather than retrying immediately. Each check costs one Supadata credit, so `livestream_attempts` caps the total at `_LIVESTREAM_MAX_ATTEMPTS`; past that the video is written off as `no_transcript_available` with `skip_reason="livestream_never_ended"`.
- **RSS video limit:** The YouTube Atom feed returns at most 15 entries. This is sufficient for incremental processing (new videos since the last run). `helpers/catchup.py` uses the same RSS feed, so on a first-time setup it marks the 15 most-recent videos as already processed; for channels with a deeper backlog, older stubs must be created manually or the operator must run `catchup.py` before the 16th new video is posted.
- **Supadata API** is a paid proxy service. Check account quota if transcripts stop working. The `Transcript` object returned by `supadata_client.transcript()` exposes only `content`, `lang`, and `available_langs`.
- **Gemini API** has rate limits per project. Use `helpers/check_quota.py` to test. If one project is exhausted, create a new Google Cloud project and generate a fresh key.

### SSL on FreeBSD

`TubeNews.py` sets a FreeBSD-specific SSL cert path near the top. The assignment is guarded by `os.path.exists()` so it is a no-op on Linux and macOS.

### AI Prompt Engineering

The Gemini prompt is in `call_gemini_api()`. It instructs the model to:
- Identify stories relevant to the configured `focus`
- Use AP-style inverted pyramid structure
- Format a dateline (e.g., `CITY, State — Month DD, YYYY`)
- Return a raw JSON list (no markdown code fences) where each object has keys: `title`, `dateline`, `content`, `start_time_seconds`, `topics`
- `topics` must be a list of 2–6 short lowercase keyword strings categorising the story (used for per-user filtering)

The JSON is extracted with a regex `re.search(r'\[\s*{.*}\s*\]', raw, re.DOTALL)` to handle any extra prose the model may prepend. If the model starts returning malformed JSON, add debug logging inside `call_gemini_api()` to inspect `raw_text` before parsing.

---

## Web Application (`web/app.py`)

The Flask web UI sits on top of `TubeNews.py` and provides user accounts,
subscriptions, and a dashboard for sharing feeds. It imports
`build_user_feed_xml`, `parse_story_file`, `slugify`,
and `STORAGE_ROOT` directly from `TubeNews.py`.

### User Storage

Each user is stored as a UUID-named directory under `state/users/`:

```
state/users/
└── <uuid>/
    ├── user.json      # account data (see schema below)
    ├── rss.xml        # personal RSS feed (pre-built by CLI; not used by web app)
    └── index.html     # personal feed page (built by rebuild_user_feed_page; not used by web app)
```

**`user.json` schema:**

```json
{
  "name": "Alice",
  "email": "alice@example.com",
  "password_hash": "scrypt:...",
  "channels": {
    "UCxxxxxxx": ["housing, zoning, permits", "transportation, roads, transit"],
    "UCyyyyyyy": []
  },
  "feed_token": "550e8400-e29b-41d4-a716-446655440000",
  "created_at": "2026-04-07T00:14:36Z",
  "last_accessed": "2026-04-07T00:14:36Z",
  "email_verified": true,
  "locked": false,
  "feed_name": "Alice's Local News",
  "preferences": {"dark_mode": false, "font_size": "normal", "timezone": "America/Los_Angeles", "digest_email_enabled": true},
  "last_digest_sent": "2026-04-09T07:00:00Z",
  "seen_channel_ids": ["UCxxxxxxx", "UCyyyyyyy"],
  "read_articles": ["abc123hash", "def456hash"],
  "starred_articles": ["abc123hash"],
  "bundles": [{"name": "City Government", "channel_ids": ["UCxxxxxxx", "UCyyyyyyy"]}]
}
```

- `channels` — merged subscription + focus dict. Keys are subscribed channel IDs; values are **lists of focus strings** (one per focus line, up to 3). An empty list means no filter (show all stories from that channel). Every subscribed channel must appear as a key, even with an empty focus list. `_collect_channel_focuses` reads this at processing time to determine which Gemini calls to make for each channel.
- `created_at` — ISO 8601 UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ` format (e.g., `"2026-04-07T00:14:36Z"`) when the user account was created. Supports backward compatibility with legacy Unix timestamp format.
- `last_accessed` — ISO 8601 UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ` format of the user's most recent authenticated page view. Updated by the `inject_body_classes` context processor with a 5-minute debounce (at most one disk write per 5 minutes per user). Key absent on accounts created before this field was added. Supports backward compatibility with legacy Unix timestamp format.
- `email_verified` — boolean; when `false` the `login` route rejects the attempt with an explicit "verify your email" flash before ever calling `login_user()` (which would also reject it silently via `is_active`, since `is_active = not is_locked and is_verified`). Set to `true` when the user clicks the verification link in their signup email. Key absent defaults to `true` for backward compatibility with existing accounts. Generated during `POST /register` as `false` and verification tokens are created; marked `true` by `GET /verify-email/<token>` after token validation, which is also where the admin's "new user" ntfy notification fires (not at registration — see `_web_ntfy` below). An account left unverified for more than `_UNVERIFIED_USER_MAX_AGE_HOURS` (72h, in TubeNews.py) is deleted by `_cleanup_stale_unverified_users()`.
- `feed_token` — UUID generated at registration; authenticates all public (no-login) URLs for that user. Rotating it invalidates both the RSS feed URL and the feed page URL simultaneously.
- `locked` — boolean; when `true` the account fails `is_active` and is rejected by flask-login on every request without needing to log out. Admin-toggled via `/admin/user/<uid>/lock`.
- `feed_name` — optional custom title shown on the user's `/feed` page (e.g. `"Alice's Local News"`). Key absent means the default `"<name>'s TubeNews"` title is used.
- `preferences` — display settings dict with keys `dark_mode` (bool), `font_size` (`"normal"` | `"large"` | `"larger"`), `timezone` (IANA timezone string, optional), and `digest_email_enabled` (bool, optional). `dark_mode` and `font_size` converted to CSS classes by `_prefs_to_classes()` and applied to `<html>` via the `inject_body_classes` context processor. `timezone` controls display of timestamps in the web UI (admin pages, story published times). Defaults to UTC if not set (since all stored data is in UTC). `digest_email_enabled` opts the user into daily email digests via Resend (requires `resend_api_key` and `base_url` in `config.json`). Key absent means all defaults (light mode, normal font, UTC display, no digest).
- `last_digest_sent` — ISO 8601 UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ` format of the most recent successful digest email send. Written atomically by `_send_daily_digests` immediately after `resend.Emails.send()` succeeds. Key absent means no digest has been sent yet (first send uses `now - 24h` as the cutoff).
- `seen_channel_ids` — list of channel IDs the user has "seen" on the dashboard. The `inject_body_classes` context processor diffs this against the current feed list to compute `unseen_channel_count`, which drives the red badge on the "Settings" nav link. Key absent means not yet initialised (pre-feature users); treated as 0 unseen so existing users aren't badged on upgrade. Written (covering all current channels) whenever the user loads or saves the dashboard.
- `read_articles` — sorted list of `content_hash` strings for articles the user has marked as read. `/feed` (Unread tab) hides stories whose hash is in this list; `/read` (Read tab) shows only those stories. Key absent means no articles have been read. Written by the `account_mark_read`, `account_mark_unread`, `account_mark_all_read`, and `account_mark_all_unread` routes. Growth is bounded (~117 KB/year at 10 stories/day × 32 bytes/hash) and individual unread is preserved.
- `starred_articles` — sorted list of `content_hash` strings for articles the user has starred. `/starred` shows only these stories. Key absent means no starred articles. Written by the `account_mark_starred` and `account_mark_unstarred` routes. Independent of read/unread state.
- `bundles` — list of `{name: str, channel_ids: [str]}` dicts defining user-created channel bundles. Bundles appear in the sidebar between "All Channels" and the individual channel list. Clicking a bundle filters the view to stories from those channels via `?bundle=<slug>`. The slug is `slugify(name).lower()`, computed at runtime. Key absent means no bundles. Written by `POST /account/bundles`.

### Token Model

One `feed_token` per user covers two public URLs:

| URL | Content |
|---|---|
| `/feed/<token>.xml` | Personal RSS feed |
| `/feed/<token>.html` | Personal feed page |

Both `/feed/<token>.xml` and `/feed/<token>.html` are generated **dynamically
on every request** — no static file is read or written by the web app.
The extension-less variant `/feed/<token>` also works for backwards
compatibility (serves the RSS feed).

### On-request Generation Flow

Both the feed and feed page are generated fresh on each request from the live archive:

**RSS feed** (`/feed/<token>.xml`):
1. Token matched to a user in `state/users/`
2. `build_user_feed_xml()` scans `content/` and builds feedgen XML in memory
3. XML bytes returned directly as the HTTP response — nothing written to disk

**Feed page** (`/feed/<token>.html` and logged-in `/feed`):
1. `_get_user_stories()` scans `content/` and returns all stories from the user's
   subscribed channels
2. Flask renders `feed.html` with the story list and returns HTML

Because both read the content directory on every request, they always reflect the
latest stories without any explicit rebuild step.

`rebuild_user_feed()` and `rebuild_user_feed_page()` exist in `TubeNews.py` as
standalone utilities (used by the CLI, or for generating static snapshots) but
the web app does **not** call either — the web UI uses dynamic generation only.

### Key Helpers

| Function | Description |
|---|---|
| `_load_config()` | Reads `config.json`; returns `{}` on failure |
| `_save_channels(channels)` | Atomically writes the channel list to `state/channels.json` (write-then-rename) |
| `_load_channels()` | Returns the channel list from `state/channels.json`; falls back to `feeds[]` in `config.json` when `channels.json` does not exist (migration compatibility) |
| `_base_url()` | Returns `base_url` from config (empty string if not set) |
| `_rss_url(token)` | Builds the full `/feed/<token>.xml` URL using `base_url` or `url_for` |
| `_feed_url(token)` | Builds the full `/feed/<token>.html` URL using `base_url` or `url_for` |
| `_find_archive_dir_for_channel(channel_id)` | Scans `content/*/channel.json` and returns the `Path` whose `channel_id` matches; used by `admin_feed_edit` to locate the channel dir regardless of historical directory naming |
| `_read_email_index()` | Returns the email→UUID dict from `state/users/index.json`; returns `{}` on any error |
| `_write_email_index(index)` | Atomically writes the email→UUID dict to `state/users/index.json` (write-then-rename) |
| `_index_add(email, uid)` | Adds or updates an entry in the email index |
| `_index_remove(email)` | Removes an entry from the email index |
| `_find_user_by_email(email)` | O(1) lookup via `index.json`; falls back to a glob scan and repairs the index if the entry is missing or stale |
| `_find_user_by_id(uid)` | Loads a user by their UUID directory name |
| `_all_users()` | Returns all users sorted by name |
| `_web_ntfy(title, message, priority)` | Sends a best-effort ntfy.sh notification from web events (email verification, manual run trigger, admin user delete/bulk-delete). No-op when `ntfy_topic` is not configured; exceptions are silently swallowed so a notification failure never breaks a request. The "new user" notification fires from `verify_email()`, not `register()` — anyone can POST to `/register` with an address they don't control, so notifying at that point would just relay spam-bot noise. |
| `_is_running()` | Returns `True` if a TubeNews.py process currently holds the lock file (PID is live). Used by `admin_runs` to show a "currently running" indicator and by `admin_run_log` to decide when to stop auto-refreshing. |
| `_sanitize_focus(text)` | Strips characters outside `[\w\s,\-]`, collapses whitespace, and truncates to 100 characters. Applied to every focus line before saving to `user.json`. Security-relevant: prevents prompt injection via the focus field. |
| `_prefs_to_classes(prefs)` | Converts a user preferences dict (`dark_mode`, `font_size`) to a CSS class string applied to `<html>` by the base template. |
| `_safe_next(url)` | Returns `url` only when it is a safe same-site relative path (starts with `/`, not `//`). Used by the login route to prevent open-redirect attacks after authentication. |
| `_channel_info_for_dir(channel_dir)` | Reads `channel.json` from a content directory and returns `ChannelInfo`. Returns `None` if the file is absent or unparseable. Used by all archive scanners. |
| `_archive_channel_stats()` | Scans all channel directories and returns `list[ChannelStat]` with per-channel counts of processed, ignored, no-stories, and story files. Used by `admin_feeds`. |
| `_get_channel_stories(channel_id)` | Returns `(channel_name | None, list[StoryDict])` for a single channel. Used by `channel_feed`. |
| `_get_user_stories(user_data, user_id)` | Scans all subscribed channel directories and returns `list[StoryDict]` filtered by the user's `user_ids` attribution. Used by `serve_feed`, `serve_read`, `serve_all`, and the public feed route. |
| `_channel_counts(stories)` | Takes a `list[StoryDict]` and returns `list[dict]` with `channel_id`, `channel_name`, and `count` keys, sorted by count descending. Used by all four feed routes to populate the channel sidebar. |
| `_user_bundles(user_data)` | Returns the user's `bundles` list with a `slug` field added to each entry (`slugify(name).lower()`). Returns `[]` when `bundles` key is absent. |
| `_bundle_counts(stories, bundles)` | Annotates each bundle dict with a `count` of matching stories from *stories*. Used by all four feed routes to populate bundle sidebar entries. |
| `_get_supadata_balance()` | Reads the cached Supadata credit data from `state/supadata_balance.json`; returns `None` if absent. Used by `admin_feeds` to show the credit balance without a live API call. |

### Route Map

**No authentication required:**

| Method | Route | Handler | Description |
|---|---|---|---|
| GET | `/` | `index` | Redirects to dashboard or login |
| GET/POST | `/login` | `login` | Login form (rate-limited: 10/min) |
| GET/POST | `/register` | `register` | Registration form (rate-limited: 5/hour). Includes a hidden honeypot field (`website`); a filled value pretends success without creating an account, writing to disk, or sending email. |
| GET | `/content/<path>` | `serve_content` | Serves files from `content/` directory; blocks any path starting with `_` (covers `_users/`, `_run_logs/`, etc.) |
| GET | `/feed/<token>.xml` | `serve_rss` | Personal RSS feed by token |
| GET | `/feed/<token>.html` | `serve_feed_public` | Personal feed page by token |
| GET | `/transcript/<channel_slug>/<meeting_id>` | `serve_transcript` | Renders a transcript as an HTML page with per-segment anchors; URL fragment `#t<seconds>` scrolls to and highlights that segment. Path-traversal guarded. No auth required — transcripts are public content. |

**Login required:**

| Method | Route | Handler | Description |
|---|---|---|---|
| GET/POST | `/dashboard` | `dashboard` | Subscribe to channels; shows feed URLs |
| POST | `/logout` | `logout` | Clears session (POST + CSRF to prevent logout CSRF) |
| GET | `/feed` | `serve_feed` | Serves the logged-in user's unread (inbox) stories; accepts `?channel=<channel_id>` to filter to a single channel |
| GET | `/starred` | `serve_starred` | Serves the logged-in user's starred stories; accepts `?channel=<channel_id>` to filter to a single channel |
| GET | `/read` | `serve_read` | Serves the logged-in user's read stories (the "Read" tab); accepts `?channel=<channel_id>` to filter to a single channel |
| GET | `/all` | `serve_all` | Serves all of the logged-in user's stories regardless of read status; accepts `?channel=<channel_id>` to filter to a single channel (applied after any `?q=` search) |
| GET | `/channel/<channel_id>` | `channel_feed` | Browse all stories for one channel (no time cutoff); passes `channel_id` to `feed.html` so the sub-header can link to the YouTube channel page |
| GET/POST | `/account` | `account` | Self-service account settings: change name/email (requires current password) |
| POST | `/account/password` | `account_password` | Change own password (requires current password; new password min 10 chars) |
| POST | `/account/rotate-token` | `account_rotate_token` | Issue a new feed token; invalidates old RSS/feed URLs |
| POST | `/account/delete` | `account_delete` | Delete own account (requires current password + email confirmation) |
| POST | `/account/mark-read` | `account_mark_read` | Add a `content_hash` to the user's `read_articles`; returns JSON `{"ok": true}` |
| POST | `/account/mark-unread` | `account_mark_unread` | Remove a `content_hash` from `read_articles`; returns JSON `{"ok": true}` |
| POST | `/account/mark-all-read` | `account_mark_all_read` | Mark all current stories as read; redirects to `/feed` |
| POST | `/account/mark-all-unread` | `account_mark_all_unread` | Clear all read articles (mark everything unread); redirects to `/feed` |
| POST | `/account/bundles` | `account_bundles` | Save user-defined channel bundles (list of `{name, channel_ids}` parsed from indexed form fields); key absent or empty name = delete bundle |
| POST | `/account/mark-starred` | `account_mark_starred` | Add a `content_hash` to the user's `starred_articles`; returns JSON `{"ok": true}` |
| POST | `/account/mark-unstarred` | `account_mark_unstarred` | Remove a `content_hash` from `starred_articles`; returns JSON `{"ok": true}` |

**Admin required (`admin_users` in config):**

| Method | Route | Handler | Description |
|---|---|---|---|
| GET | `/admin` | `admin_users` | User list |
| POST | `/admin/users/add` | `admin_user_add` | Create a new user account (name, email, password); validates input and uniqueness |
| GET | `/admin/user/<uid>` | `admin_user` | User detail / edit |
| POST | `/admin/user/<uid>/info` | `admin_user_info` | Update name and email |
| POST | `/admin/user/<uid>/subscriptions` | `admin_user_subscriptions` | Update channel subscriptions |
| POST | `/admin/user/<uid>/password` | `admin_user_password` | Reset password |
| POST | `/admin/user/<uid>/lock` | `admin_user_lock` | Toggle account lock |
| POST | `/admin/user/<uid>/prefs` | `admin_user_prefs` | Update display preferences (font size, dark mode) for the target user |
| POST | `/admin/user/<uid>/promote` | `admin_user_promote` | Toggle admin status for the target user (adds/removes email from `admin_users` in `config.json`); self-promotion is blocked |
| POST | `/admin/user/<uid>/rotate-token` | `admin_rotate_token` | Issue new feed token (invalidates old URLs) |
| POST | `/admin/user/<uid>/delete` | `admin_user_delete` | Delete account (requires email confirmation) |
| POST | `/admin/users/bulk-delete` | `admin_users_bulk_delete` | Delete several accounts at once (form field `uids`, one per checkbox) — e.g. clearing out a batch of spam/bot registrations. No per-account email confirmation (only the browser-side `confirm()` before submit); silently skips the acting admin's own account if selected. |
| GET | `/admin/feeds` | `admin_feeds` | Feed (channel) list |
| GET/POST | `/admin/feeds/add` | `admin_feed_add` | Add a channel to config; calls `_wsb_subscribe` after saving when WebSub is configured |
| GET/POST | `/admin/feeds/<channel_id>/edit` | `admin_feed_edit` | Edit a channel in config; renames the archive directory when `channel_name` changes so the back catalog is preserved |
| POST | `/admin/feeds/<channel_id>/delete` | `admin_feed_delete` | Remove a channel from config; calls `_wsb_unsubscribe` after saving when WebSub is configured. Answers JSON when the request carries `X-Requested-With: XMLHttpRequest` so the page can drop the row in place; a plain form POST still redirects. |
| POST | `/admin/feeds/<channel_id>/toggle` | `admin_feed_toggle` | Enable/disable a channel, subscribing or unsubscribing from WebSub to match. Answers JSON (`{ok, disabled, channel_name}`) for an `X-Requested-With: XMLHttpRequest` request so the row updates without a reload; a plain form POST still redirects. Do **not** fetch this with `redirect: "manual"` — a redirect returns an opaque response with `status === 0`, indistinguishable from a failure. |
| GET | `/admin/runs` | `admin_runs` | Run history; shows per-run log links and a "View log" link for the currently-running process |
| POST | `/admin/run-now` | `admin_run_now` | Launch a manual TubeNews.py run; stdout/stderr redirected to `state/run_logs/run-<pid>.log` |
| GET | `/admin/run-log/<int:pid>` | `admin_run_log` | Stream the captured log for the run with the given PID; auto-refreshes while that PID holds the lock |
| GET | `/admin/feed` | `admin_all_stories` | Feed view of all stories from all channels — the HTML counterpart to `content/rss.xml`; links to that aggregate feed in the sub-header |
| POST | `/admin/story/delete` | `admin_story_delete` | Delete a single story `.md` file; rebuilds the per-channel and aggregate feeds; only accepts numbered `.md` filenames (path traversal guarded) |

### Sticky Sub-Header Row

`base.html` exposes a `header_sub` Jinja block. When a child template overrides the block with content, a 36 px sticky band (`position: sticky; top: 52px; z-index: 190`) appears immediately below the main navigation header and stays visible while scrolling. When the block is left empty (the default), nothing is rendered and no space is reserved.

**Current uses:**
- `feed.html` always renders a sub-header with the feed/page name, three navigation tabs (Unread / Read / All), optional bulk-action buttons, and an RSS pill link on the right.
  - **Tabs** are shown only for authenticated users not on a channel page. The active tab is highlighted. On channel pages, the tabs appear but All is always active.
  - **Bulk-action buttons** (Mark All Read, Mark All Unread) appear in a centered `hs-center` zone between the tabs and the RSS link. Unread tab shows Mark All Read; Read tab shows Mark All Unread; All tab shows both. Hidden when the story list is empty. Rendered as `<button class="btn-sm">` inside `<form style="display:contents">` to bypass the global `button[type="submit"]` style rule.
  - **RSS link** (`hs-rss` pill) appears on the right for authenticated personal pages and channel pages.
  - When the template receives a `channel_id` variable (set only by `channel_feed()`), a "▶ YouTube channel" link is also added to the right.

**Sizing note:** The sub-header's `top: 52px` assumes the main header is exactly 52 px tall (set by `header { height: 52px }` in `style.css`). The transcript banner uses the same `top: 52px` on a page that has no sub-header, so there is no conflict. If the main header height ever changes, update both `top` values together.

### Security Notes

- All state-changing routes use CSRF tokens (flask-wtf).
- Login and register routes are rate-limited (flask-limiter). Rate limiting uses per-worker in-memory storage; with 4 gunicorn workers the effective limit is 4× the configured value. Upgrading to Redis storage would enforce a true global limit.
- `ProxyFix` middleware (`werkzeug.middleware.proxy_fix.ProxyFix`) is applied with `x_for=1, x_proto=1, x_host=1` so rate limiting and IP logging see real client IPs when running behind nginx/Caddy. Only one proxy level is trusted — do not increase `x_for` unless there are multiple proxy hops.
- `/logout` is POST-only with CSRF protection to prevent logout CSRF attacks.
- `serve_content` blocks any path starting with `_`. This rule was historically needed to guard `_users/` and `_run_logs/`; those directories have moved to `state/` (which is never under `content/` and never web-served), but the guard is kept for defence-in-depth.
- `SESSION_COOKIE_SECURE` is only set when `TUBENEWS_HTTPS=true` is in the
  environment, so local dev works without HTTPS.
- Admins are determined solely by email match against `admin_users` in
  `config.json` — there is no `is_admin` flag stored in `user.json`.
- Locked accounts (`"locked": true`) fail `is_active` and are rejected by
  flask-login on every request without needing to log out.
- Changing account name or email (the `/account` info action) requires the current password, just like the password-change and delete flows.
- `body_html` in `ParsedStory` contains HTML-escaped text joined with `<br>` tags. HTML special characters are escaped in `parse_story_file()` so the `{{ story.body_html | safe }}` in templates is safe to render.
- User directories are deleted with `shutil.rmtree()` (not a manual file loop) so deletion works even when subdirectories are present.
- `_save_channels()` writes `state/channels.json` atomically via write-then-rename (same pattern as `_write_email_index`). `admin_user_promote()` writes `config.json` by the same pattern, preventing partial writes from corrupting either file.

---

## Testing Policy

**Writing tests is an ongoing responsibility, not a one-time task.**

- **Tests ship with the code change.** Any new or modified function must have corresponding tests in the same commit. Do not defer tests to a follow-up.
- **Run the full suite before every commit.** `pytest tests/ -v` must pass before pushing. A commit that breaks existing tests must not be pushed.
- **Bug fixes require a regression test.** Add a test that would have caught the original bug before closing the fix. If the same class of bug appears twice, the suite was insufficient — expand it.

---

## Documentation Policy

**Documentation must be kept in sync with the code. Outdated docs are worse than no docs.**

- **Update docs in the same commit as the code change.** Adding a function means adding it to the Function Reference. Changing a file format means updating the schema example. Changing behaviour means updating the description.
- **Files to maintain:**
  - `CLAUDE.md` — developer quick reference (architecture, conventions, testing policy)
  - `DEVREF.md` — full developer reference (function signatures, data formats, design decisions)
  - `SERVING.md` — operator/deployment guide (URLs, config, infrastructure)
  - `TODO.md` — known issues, deferred work, and completed items
  - `README.md` — user-facing overview and quick-start
- **Completed work belongs in `TODO.md`.** When a deferred item is implemented, move it to a Completed section rather than deleting it — this preserves the design rationale.
- **Do not document hypothetical features.** Only document what actually exists in the codebase.

---

## URL Generation Rules

**Never use `_external=True` with `url_for()`** in the web UI. The deployment does not yet have HTTPS configured, and `_external=True` produces absolute URLs (with scheme and host) that break when the scheme or host is wrong.

- `_rss_url(token)` returns `/feed/<token>.xml` and `_feed_url(token)` returns `/feed/<token>.html` when `base_url` is not set in `config.json`. They only prepend an absolute base when the operator has explicitly configured `base_url`.
- All links rendered in HTML templates must be relative (use `url_for()` without `_external=True`, or hardcoded root-relative paths like `/feed/...`).
- The only place absolute URLs are appropriate is inside generated RSS/Atom XML, and only when `base_url` is configured.

---

## Commit & Branch Conventions

This project uses descriptive commit messages. When working on this repo as an AI assistant, push to the branch specified in the task instructions.

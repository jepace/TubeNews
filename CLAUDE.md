# TubeNews — Developer Quick Reference

> Full reference (function signatures, TypedDicts, route map, schema details): **`DEVREF.md`**

---

## What It Is

Daemon that turns YouTube channels into per-user AI-written news feeds.
Pipeline: YouTube RSS → Supadata transcripts → Gemini stories (`.md`) → RSS + web UI.

---

## Critical Files

| File | Role |
|---|---|
| `TubeNews.py` | Everything: discovery, transcripts, AI, feeds, WebSub daemon |
| `web/app.py` | Flask UI: accounts, subscriptions, dashboard, admin |
| `tubenews_utils.py` | `slugify`, `resolve_roots`, `sanitize_focus` — shared between main + helpers |
| `web/templates/` | Jinja2 templates; `base.html` → `feed.html`, `account.html`, etc. |
| `web/static/style.css` | All CSS; CSS vars for dark/light mode |
| `state/channels.json` | Channel list (managed via admin UI or directly; replaces `feeds[]` in JSON) |
| `state/users/<uuid>/user.json` | Per-user account, prefs, subscriptions, digest + podcast state |
| `config.json` | Runtime config (gitignored; copy from `.sample`) |

---

## Architecture

- **Filesystem as database.** `content/` holds stories; `state/` holds users, queue, logs, lock. No SQL.
- **Incremental.** Any video directory with a `metadata.json` is skipped permanently.
- **Meeting dirs are named by video ID only** — e.g. `content/channel_slug/dQw4w9WgXcQ/`. No date prefix.
- **Per-user attribution.** Stories get a `**Users:**` line listing whose focus triggered them. `_get_user_stories()` filters by UUID at serve time. Stories without `**Users:**` are shown to all subscribers.
- **WebSub daemon (default mode).** YouTube pushes new video notifications; processor thread wakes every ~1 min and works through `state/queue/push_queue.json`. Use `--single-run` for cron-style use. **The receiver thread must start before any subscribe POST** — the hub confirms a subscription by calling `hub.callback` back with `hub.challenge`, so subscribing while the listener is down means nothing can answer and every request waits out its timeout. `_wait_for_receiver()` gates this. **The hub is shared and rate-limits**: it answers 429/503 with a `Retry-After` and can take ~20s to do so. `_wsb_note_hub_throttle()` records that hub-wide and `_wsb_subscribe`/`_wsb_unsubscribe` skip until it clears — walking a list of 22 channels after being throttled only deepens it. `websub_post_timeout` defaults to 30s for the same reason: at 10s the client hung up before the 503 arrived, so throttling looked like a network hang.
- **Every outbound call needs its own timeout.** `socket.setdefaulttimeout()` does **not** bound `requests`: with no explicit timeout it blocks indefinitely regardless (verified in `test_socket_default_timeout_does_not_bound_requests`). The Supadata SDK passes no timeout, so clients are built via `_make_supadata_client()`, which wraps the session to inject `supadata_http_timeout` (default 120s). One unbounded transcript call once stalled the processor thread for ~54 minutes with no queue work at all.
- **Liveness is reported by a dedicated thread** (`_heartbeat_thread`), not from inside the work loop. The processor records what it is doing via `_set_cycle_phase()`, and the heartbeat names that phase and its age every 5 min, escalating to WARNING past `_CYCLE_PHASE_SLOW_SECONDS`. Putting the heartbeat at the bottom of the loop meant it only fired *between* cycles, so a blocked cycle produced total silence — the signal disappeared exactly when it was needed. Never move liveness reporting back into the loop it is meant to observe.
- **AI backoff.** Gemini errors map to different backoffs: 429 RPM → 2 min, 429 RPD → 12 h, 503 → 5 min. `retry_count` is NOT incremented during backoff (only genuine per-video Gemini failures count).
- **Transcript caching.** `transcript.txt` existence skips Supadata. Delete it to re-fetch. A cached transcript costs nothing, so running out of Supadata budget must never stop a cached video from reaching the Gemini phase — the quota paths `continue`, never `break`, or one unfetchable video starves every cached one behind it in the queue.
- **Supadata cost depends on `supadata_transcript_mode`.** In `native` (the default here) a request is ~1 credit, including one that answers "no transcript". In `auto`/`generate` — the SDK's own default is `auto` — it falls back to speech-to-text billed **by video duration**; a multi-hour meeting has cost 1430 credits. Never call `client.transcript()` without passing `mode`. See "Supadata Credit Budget" below.
- **Config hot-reload.** Every `config.json` key reloads each processor cycle **except** a short denylist: `websub_callback_url`, `websub_secret`, `websub_daemon_port` (the receiver is bound and the hub already holds these), plus `content_dir` / `state_dir` (resolved into `STORAGE_ROOT` / `STATE_ROOT` at import, so accepting a change would report one that did not happen). Changing an immutable key logs a warning. This was an **allowlist** of mutable keys, which silently dropped every key added after it was written — they appeared to hot-reload because each getter reads `_daemon_config`, but the reloader never put the new value there, so edits only took effect on restart with nothing logged. Do not reintroduce an allowlist: it fails by forgetting.

---

## Key Conventions

- **`sanitize_focus()`** is in `tubenews_utils.py`; `_sanitize_focus` in `web/app.py` is an alias. ASCII-only regex — Unicode homoglyphs are stripped intentionally.
- **`url_for()` — never `_external=True`** in web templates or routes. Use `_rss_url(token)` / `_feed_url(token)` helpers which use `base_url` from config when set.
- **Atomic writes.** `_write_email_index` and `_save_channels` use write-then-rename. `_index_add`/`_index_remove` use `fcntl.flock(LOCK_EX)` for multi-worker safety.
- **`call_gemini_api` return values:** `list[GeminiStory]` (success), `False` (429 RPM — short backoff), `"quota_exhausted_daily"` (429 RPD — 12 h backoff), `"service_unavailable"` (503 — 5 min backoff), `None` (transient — retry later).
- **`process_video` return values:** `("content_written", n)`, `("ai_rate_limited", 0)`, `("transcript_quota_exhausted", 0)`, `("skipped", 0)`.
- **`fetch_transcript` return values:** `str` (success), `None` (transient), `False` (permanent — no captions, 403, 404).
- **`metadata.json` `processed_at`** is an ISO 8601 string (`"2026-04-07T00:14:36Z"`), not a float.
- **Web app generates feeds dynamically** — `build_user_feed_xml()` and `_get_user_stories()` scan `content/` on every request. It returns `(stories, has_more)` and takes `offset`/`limit`/`lookback_days`; pass `limit=None` for a full scan. `rebuild_user_feed*` functions are CLI-only.
- **A `metadata.json` with any status is final.** `_needs_processing()` returns False for it — including `no_transcript_available`. Retry scheduling belongs to the queue, never to a second age-based window layered on top.
- **Admin fetch() routes answer JSON.** `/admin/feeds/<id>/toggle` and `/delete` return JSON when the request sends `X-Requested-With: XMLHttpRequest`, and redirect otherwise. Never fetch a redirecting route with `redirect: 'manual'` — the response comes back opaque with `status === 0`, which reads as a failure even when the change succeeded, leaving the UI stale.
- **TTS input is capped per request by every vendor**, well below the size of a podcast script. A 1300-word script (`_PODCAST_TARGET_WORDS`) is ~7.5 KB against Google's 5000-**byte** limit, OpenAI's 4096 chars, Deepgram's 2000 and ElevenLabs' 5000 — so `_split_text_for_tts()` + `_tts_chunked()` run on every episode; chunking is the normal path, not an edge case. The split is byte-measured, not character-measured, because Gemini writes curly quotes and em dashes that a character count under-measures. Any failing chunk abandons the whole episode rather than emit audio missing its middle. Originally every provider posted the whole script in one request, which would have failed HTTP 400 on the first real episode and logged a one-line warning while writing no audio.

- **The feed's native share sends the whole story, not a link.** `navigator.share()` gets `{title, text: plainText(bar)}` and deliberately **no `url` field**: sharing a story is usually forwarding it to someone who should read it, and a bare URL makes them go and fetch it. `plainText()` already ends with `Feed: <article url>`, so the link rides inside the text — passing `text` and `url` together is unreliable, because a share target may use one and discard the other, and the ones that take the `url` drop the story silently. One field means no target can lose half of it. The share sheet therefore replaces Email and Mastodon but **not Copy Link**, which stays on the toolbar as the only way to get just the URL.

- **The daily digest email carries full story bodies**, grouped by channel, not a teaser list — it was titles only, which made it a table of contents for a site you then had to visit. The stories are already Gemini's inverted-pyramid condensation of a transcript, so trimming one cuts the "why it matters" framing that is the useful part, and the form already lets a reader stop where they like. Length is bounded by `_DIGEST_MAX_HTML_BYTES` (60 KB) rather than a story count, because **Gmail clips a message past ~102 KB** and hides the remainder behind "[Message clipped]" — a silent truncation no log would show; transport encoding inflates the body on the way out, hence the margin. `_DIGEST_INDEX_RESERVE_BYTES` (15 KB) of that is held back for a **one-line index of every story at the top** — readers triage by headline to see whether anything concerns them, and full bodies with no index forced them to read the prose to find out; past the reserve the tail collapses to "… and N more in your feed", and under `_DIGEST_INDEX_MIN_STORIES` (3) the index is omitted as redundant. **Every story shows its channel and AP dateline** under the title, and the same row of links the web feed gives it: *Watch source* (the video at that moment), *Read transcript* and *Discuss on TubeNews* (the public `/article/` page, where comments live). The dateline is the only place the city and state reliably appear — an expanded story without it can discuss a road for two paragraphs without naming the town — and the channel is repeated per story rather than left to the group heading, because a reader scrolling mid-email or forwarding one story has no heading in view. The transcript URL is keyed by `channel_slug`/`meeting_id`, not `video_id`, so `_scan_stories_since` carries both; when either is missing the link is simply omitted. The feed's copy/share/vote toolbar cannot travel — email has no JavaScript — but the destinations can. Budgeting happens **before** grouping, or the first channel would take the whole allowance and a quiet channel's old story would outrank today's news. A plain-text part is sent alongside and is deliberately *not* budgeted — it is the fallback when the HTML part is unusable. **The digest and the podcast share one window**, `last_daily_run` (`_daily_window_start()`), so the episode is an audio version of the email rather than a parallel selection: they had separate cutoffs and separate filters, and neither set was a subset of the other, so a listener could hear a story the email never mentioned. `_select_podcast_stories` is now just the digest's selection truncated at `_PODCAST_TARGET_WORDS`. The podcast runs an hour first and **must not advance the shared marker** — doing so would leave the digest nothing newer to send — so it advances it only when `digest_email_enabled` is off and nothing else will. The older `last_digest_sent` / `last_podcast_generated` keys are still read as a fallback so an upgrade does not replay the backlog; the earlier of the two wins, because a duplicate is a nuisance and a gap is a failure. When today's MP3 exists the email opens with a link to it (`_todays_episode()`, which requires the audio, not just the sidecar a failed synthesis leaves behind).

- **The Lobotomize button is server to server.** The page posts only `{video_id, start_seconds}`; `api_lobotomy_push` reads the story itself and POSTs it to the user's Lobotomy `/api/push` with the key in a Bearer header. It used to redirect the browser to Lobotomy's `GET /save?key=…`, which discarded the story text, put the key in history and access logs, and never worked anyway because the fetch sent no CSRF token. The key must never appear in a URL, a response or a log. Because any registered user picks the URL the *server* then calls, non-public addresses are refused unless `lobotomy_allow_private_hosts` is set, redirects are not followed, and Lobotomy's error text is never relayed.

- **Archive search + MCP.** `tubenews_search.py` searches `content/` and has **no MCP or Flask dependency**, so `mcp_server.py` (stdio, MCP SDK v2 `MCPServer`) wraps it for an AI client and a web search page could use the same functions. It scans rather than indexing — an index is another thing to keep in step with the filesystem, and the archive is small. Two corpora, and the distinction is the point: **stories exist only where some subscriber's focus matched**, so a topic nobody subscribed to was read and discarded; **transcripts hold everything that was said**, so `search_transcripts` reaches what the feed never wrote up and flags `meeting_has_stories: false`. Queries are AND over bare words and `"quoted phrases"`. Transcript matching runs over a **window** of segments so a phrase split by the transcriber is still found, but the hit is timestamped to the segment the words are actually in — timestamping the window's first segment once reported a 20:00 match as 0:00, which defeats the point of a timestamped hit. Two ways in, and they are for different people.

  **`POST /mcp` in the Flask app** is the multiuser one (`web/mcp_api.py`): JSON-RPC, authenticated per request by a **per-user API key** (`Authorization: Bearer tnk_…`), and **scoped to that user's subscriptions and story attribution** exactly as their web feed is — a key grants no more than the account it belongs to. Keys live under `api_keys` in `user.json` (`tubenews_apikeys.py`), **hashed, never stored in plaintext**, shown once at creation; a store that can redisplay a key hands over every key at once if it is read. The secret is 32 random bytes, so one unsalted SHA-256 is right — nothing to brute-force, and a slow KDF would be paid on every request; that reasoning does **not** extend to passwords. Revoked keys are kept, not deleted: the record is the evidence of what the key was and when it last ran. Rate limits key off the **key**, not the IP — limiting by address punishes everyone behind one NAT and does not restrain an agent that moves. Each call logs user, key id and tool, so abuse is attributable, and admins revoke any key from the admin UI. A key records a **scope**: `subscribed` (the default) or `all`. An `all` key searches the entire archive and ignores `**Users:**` attribution — applying attribution to it would hide most of the archive from the one key meant to see all of it. Only an admin can create one, and the scope is **re-checked on every request against the live `admin_users` list**, not trusted from the grant: a key that kept its reach after its owner left that list would be a standing way back in. A demoted admin's key silently narrows to their own channels (logged) rather than failing, so their tooling keeps working. An unrecognised scope reads as `subscribed` — a scope that cannot be understood must not be the privileged one. Discovery (`initialize`, `tools/list`) needs no key; only `tools/call` touches data. Validate the tool name **before** its arguments, or an unknown tool reports "query is required" and sends the client to fix the wrong thing. The route is CSRF-exempt because it is a bearer API — no cookie is read, so there is no ambient authority to borrow.

  **`GET /search` in the web UI** (`serve_search`, `search.html`) runs the same engine for a logged-in user, scoped the same way. It is not the box on the feed pages: that one substring-matches stories **already in the feed** within a 365-day window, so it can never reach a subject no story was written about. The page defaults to stories and offers transcripts, and when a story search finds nothing it says why and links the same query at the transcripts.

  **`mcp_server.py` over stdio** is the admin one, reached over SSH, and is **unscoped** — it searches the whole archive. That is only safe because SSH access already implies read access to `content/`. Do not expose it to users; that is what the keyed endpoint is for.

- **Know what is deployed.** The jail gets no `.git` (deploy.sh excludes it), so nothing on the server could say which commit it ran, and a deploy that restarted the web service but not the daemon looked identical to a healthy one from outside. `deploy.sh` now writes `deployed_version.json` **after** rsync (`--delete` would remove it) and into `$DEST`, never the repo; the daemon logs its build at startup and the heartbeat publishes `state/daemon_status.json`; `GET /health` serves both and returns **503** unless the daemon is reporting *and* on the same commit as the web app. Public and unauthenticated on purpose — a deploy check you have to log in for is not a deploy check. Every reader in `tubenews_version.py` degrades to "unknown" rather than raising: an advisory file must never take the site down. The heartbeat **reports before it sleeps**: sleeping first left no status file for the first five minutes after a restart, so `/health` said the daemon had not started about one that had — the exact confusion the endpoint exists to remove. `deployed_version.json` is also excluded from the rsync, or `--delete` removes the previous stamp on every deploy and leaves a window reporting an unknown build.

- **Page CSS must be scoped.** `web/static/style.css` is one global sheet, and the feed header's search box already owns `.search-input`. An unscoped `.search-input` added for `/search` overrode it with `flex: 1 1 18rem` and stretched the header box into a large empty rectangle across the toolbar on every feed page. Every search-page rule is now prefixed `.search-page`, and `test_search_page_styles_do_not_leak_into_the_rest_of_the_ui` fails on an unscoped selector in that block.

- **Registration abuse controls.** `/register` has a honeypot field (`website`, hidden via CSS not `display:none`), a tightened rate limit (5/hour/IP), and the "new user" ntfy notification fires on **verification** (`verify_email()`), not on the raw `POST /register` — anyone can hit that route with an address they don't own. Unverified accounts older than `_UNVERIFIED_USER_MAX_AGE_HOURS` (72h) are swept up by `_cleanup_stale_unverified_users()` once a day. Admin UI has a bulk-delete for clearing out an existing spam wave (`/admin/users/bulk-delete`, checkboxes + "Select unverified").

---

## Supadata Credit Budget

Supadata bills **one credit per transcript request** — *but only in `native` mode*. This is the single most important thing to know about this integration.

**`supadata_transcript_mode` (default `native`) is the difference between 1 credit and 1400.** The SDK's own default is `"auto"`, which silently falls back to speech-to-text when a video has no captions, and generation is **billed by video duration, not per request**. Two multi-hour council meetings cost 1430 credits each against a 300/month plan. Always pass `mode` explicitly; never rely on the SDK default.

Because of this, the request caps below are only a budget in `native` mode — they count *requests*, and a request is only ~1 credit when generation is off. If you ever set `auto`/`generate`, these caps stop bounding spend. A response carrying a `job_id` (HTTP 202) means a generation job was billed; `fetch_transcript` treats that as permanent and never retries, since each retry starts another paid job.

The plan is small (e.g. 300/month), so an unbounded retry loop can also drain a month in a day.

Bounds, outermost last:

| Bound | Constant | Applies to |
|---|---|---|
| Caption retries | `_NO_CAPTIONS_MAX_ATTEMPTS` (5) | Supadata says the video has no captions — a definitive answer, so a short leash (~T+4h) |
| Transient retries | `_TRANSCRIPT_MAX_ATTEMPTS` (len of `_TRANSCRIPT_RETRY_OFFSETS`) | Network/service failures only — no answer received, worth waiting out |
| Livestream re-queues | `_LIVESTREAM_MAX_ATTEMPTS` (12) | Stream still broadcasting. Counted in `livestream_attempts`, which survives the `transcript_attempts` reset in `_requeue_video` |
| Stale backlog | `max_video_age_days` (config, default 14) | Costs **no** credit — decided from the queue entry's date. A queue that built up while the daemon was down would otherwise spend the whole fresh allowance on stale videos before reaching today's uploads. Written off as `ignored_too_old`. `0` disables. |
| **Daily pace** | `supadata_dynamic_daily` (default on) | Remaining cycle budget ÷ days left × `supadata_pace_safety_factor` (0.9), then × `supadata_daily_burst_factor` (2.0). This *is* the enforced daily cap. Measured from the start of today, so today's allowance does not shrink as it is used. Floors at 1/day while credits remain; 0 once the cycle is spent. |
| Absolute override | `supadata_daily_limit` (optional) | A last-resort "never more than this". **Normally leave it unset** — a fixed number cannot be both a budget and an anomaly bound, and setting it near the nominal daily spend (300/30 ≈ 10) makes it bind every day so a late-cycle surplus can never be reached. Unset means no absolute cap while pacing is on, and `_SUPADATA_DAILY_LIMIT_DEFAULT` when pacing is off. |
| **Hard cycle cap** | the plan size Supadata reports (`maxCredits`), overridable by `supadata_monthly_limit` | *Every* call. The number the vendor actually bills against. |

**Why the daily bound scales rather than being fixed.** The burst factor lets a busy day run above its fair share; that borrowing is self-correcting, because the spend lowers tomorrow's pace, and the cycle cap bounds the total absolutely — a maximally greedy daemon still lands on exactly the plan (`test_a_greedy_daemon_cannot_outspend_the_cycle`). It also guards *better* than a fixed ceiling: on day one of a 300/30 cycle the pace knows only 9 is affordable, so it permits 18, where a fixed ceiling of 40 would have permitted 40.

**The local counter is an estimate; Supadata's is the truth.** It counts *requests this daemon made*, which drifts from credits actually billed — observed at 250 local against 27 reported. `_reconcile_supadata_usage()` fetches `https://api.supadata.ai/v1/me` and adopts its `usedCredits` as `cycle_count`, on daemon start and every `supadata_balance_refresh_hours` (default 24) thereafter. Its `resetDate` also drives `_supadata_cycle_end()`, so the pace uses the vendor's real cycle boundary and `supadata_billing_cycle_day` need not be correct. **Its `maxCredits` is adopted as the cycle budget** and persisted as `cycle_limit`, so a plan upgrade or downgrade is picked up without a config edit. `supadata_monthly_limit` is an *optional* override meaning "spend no more than this much of my plan"; when it is set below the plan the reconcile logs a WARNING naming the credits it makes unreachable. It used to carry a default of 300, which made it the only thing that ever bound: when the plan grew to 1300 the daemon went on pacing against 300 — with 219 spent it believed 81 credits remained rather than 1081 and throttled to 24/day instead of 324, leaving a thousand credits unspent. A number hardcoded in config cannot track a plan that changes on the vendor's side. Restarting the daemon therefore forces a re-sync. Do not hand-edit `state/supadata_usage.json` to correct drift; it will be overwritten at the next reconcile.

`fetch_transcript` reserves a credit via `_supadata_budget_reserve()` before each request; when either cap is spent it logs *which one*, sets the quota event, and returns `None`. Counters live in `state/supadata_usage.json` (`date`/`count` for the day, `cycle_start`/`cycle_count` for the billing cycle).

**When Supadata itself refuses a request** (no credits, or rate limited), the reserved credit is refunded — the vendor served nothing and does not bill a refusal — and a persisted backoff (`backoff_until` in the same file) stops further calls for `_SUPADATA_QUOTA_BACKOFF_SECONDS` (6 h) or `_SUPADATA_RATE_BACKOFF_SECONDS` (5 min). Without that backoff the processor retried every cycle, and because the credit was reserved *before* the call, a single unfetchable video walked the daily counter to its cap and blocked every other video for the rest of the day. The backoff applies even when metering is disabled: it is about the vendor refusing, not about the local budget.

A per-minute rate limit (`rate` in the error code, or HTTP 429) is **not** an exhausted plan — both once matched the same broad `"limit"` keyword. Vendor error codes are now logged verbatim, so the two can be told apart from the logs.

**A daily cap alone cannot honour a monthly plan** — 10/day over a 31-day cycle is 310 requests against a 300-credit plan. That is why the cycle bound exists. Vendors bill from the signup date, not the 1st, so set `supadata_billing_cycle_day` to match the plan's reset day.

The hard caps are the backstop: they hold even if a future retry path is added without a bound of its own. Tests must not meter against them — `tests/conftest.py` disables metering suite-wide.

Current usage appears in the daemon heartbeat log every 5 minutes, and the effective mode plus both caps are logged once at startup (`_log_supadata_cost_posture`) — a non-native mode logs a WARNING, because the caps count requests and cannot bound spend when generation is on.

**The SDK's response models are not forward-compatible.** It builds results with
`Transcript(**response)`, so the moment Supadata adds a field the installed version
does not know, every call raises `TypeError: __init__() got an unexpected keyword
argument` — and it raises **after** the vendor served and billed the response. That
happened with `source` in December 2026; the generic handler logged "Call failed" and
returned transient, so each video retried and paid again, and no SDK release had the
field yet (1.6.0 was the newest). `_tolerate_unknown_supadata_fields()` wraps
`Transcript` and `TranscriptChunk` to drop unknown keys and warn once per field, so the
transcript already paid for still arrives. If a parse failure gets past the shim,
`fetch_transcript` sets `_SUPADATA_SDK_MISMATCH_BACKOFF_SECONDS` (1 h) rather than
retrying into the same billed failure, and stays transient so the video is retried once
the client is fixed instead of being written off. `supadata` is **pinned** in
`requirements.txt` for this reason: the tolerated field set is derived from the
installed version, so the version moves deliberately and gets re-vetted.

### Rule for any paid API

**Pass every cost-relevant argument explicitly; never inherit an SDK default.**
A default you did not choose is a spending decision made for you. `tests/test_tubenews.py`
enforces this for Supadata: `test_supadata_sdk_has_no_unreviewed_parameters` fails if
`Supadata.transcript()` gains a parameter this code neither passes nor has vetted, so a
new knob cannot reach production without someone checking what it costs. Apply the same
pattern to any future metered dependency.

---

## Storage Layout (brief)

```
content/<channel_slug>/<video_id>/   ← stories, transcript.txt, metadata.json
content/<channel_slug>/rss.xml
content/rss.xml                      ← aggregate feed

state/channels.json
state/queue/push_queue.json
state/users/index.json               ← email→UUID index
state/users/<uuid>/user.json
state/users/<uuid>/podcast/          ← MP3 episodes + JSON sidecars
state/users/<uuid>/podcast.xml       ← per-user iTunes podcast RSS
state/run_logs/
```

---

## Testing Policy

- **Tests ship with the code.** New/modified functions need tests in the same commit.
- **Bug fixes need a regression test.**
- **Run the full gate before pushing.** Not a subset of it.

```bash
pytest tests/ -v
pylint $(git ls-files '*.py')
mypy TubeNews.py web/app.py --ignore-missing-imports
```

**These are exactly the commands `.github/workflows/pylint.yml` runs**, and
`test_documented_gate_matches_ci` fails if they ever stop matching. Run them
verbatim; a narrower local check is how CI goes red without anyone noticing.

**Pylint passes on exit code 0, not on a good score.** It exits non-zero for
*any* message, and the workflow sets no `--fail-under`, so 9.99/10 is a
failure. Check `echo $?`, or just look for `10.00/10`. Do not pass
`--max-line-length`: `.pylintrc` already sets 120, and overriding it on the
command line hides whatever else the file configures.

**Lint every tracked file, not the two main modules.** `git ls-files '*.py'`
covers helpers, tests and one-off scripts, and CI will lint them whether or
not you did.

**Mypy runs only after pylint succeeds**, in the same job, so a pylint
failure hides every type error behind it.

These three points are not hypothetical: a documented gate that checked two
files at a lenient threshold reported clean while CI failed **345 times
between 2026-04-16 and 2026-11-25**, and the mypy step did not execute once
in that window.

Baselines are zero. Both tools are clean as of `b416b2d`, so anything either
one reports is from the change in hand.

---

## Documentation Policy

Update in the same commit: `DEVREF.md` (function/schema details), `README.md` (user-facing), `SERVING.md` (ops), `TODO.md` (completed items).

---

## Commit & Branch

Push to the branch specified in session instructions. Descriptive commit messages.

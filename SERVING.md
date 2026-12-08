# Serving TubeNews

TubeNews is served via gunicorn. The `web/app.py` Flask app handles user
accounts, subscriptions, the admin panel, and serves the generated feeds and
stories. Set `base_url` in `config.json` to the public root URL so RSS
feed links resolve correctly.

---

## Deploying with gunicorn

`serve.sh` wraps gunicorn with the right settings and reads the port from
`config.json` automatically.

### 1. Install dependencies

> **FreeBSD note:** `feedgen` depends on `lxml`, a C extension that requires
> libxml2/libxslt and is too large to compile inside a minimal jail.
> Install the pre-built package first, then run pip:
>
> ```bash
> pkg install py311-lxml   # adjust py311 to match your Python version
> pip install --no-cache-dir -r requirements.txt
> ```
>
> If your Python version is different, check with `python3 --version` and use
> the matching package name (e.g. `py312-lxml`).

All other platforms:

```bash
pip install -r requirements.txt
```

All packages install globally — no virtual environment needed.

### 2. Generate a secret key

```bash
python3 -c 'import secrets; print(secrets.token_hex(32))'
```

Copy the output into `config.json` as `tubenews_key`:

```json
{
  "tubenews_key": "paste-your-generated-key-here",
  ...
}
```

This key signs login sessions. Generate it once and leave it alone — changing it
logs everyone out.

### 3. Make yourself an admin

Add your email to `config.json`:

```json
{
  "admin_users": ["you@example.com"],
  ...
}
```

### 4. Start the server

```bash
./serve.sh
```

Open `http://your-server:8000` in a browser (default port; change with `"port"`
in `config.json`). Register an account — your email matches `admin_users` so
you will have admin access automatically.

To keep it running after logout:

```bash
nohup ./serve.sh > /var/log/tubenews-web.log 2>&1 &
```

For a proper service that survives reboots, see the FreeBSD rc.d section below.

### 5. Set base_url

Set `base_url` in `config.json` to the public root of your server
(no trailing slash):

```json
{
  "base_url": "http://your-server:8000",
  ...
}
```

### URL layout

| URL | What you get |
|---|---|
| `/` | Login / dashboard |
| `/dashboard` | Subscribe to channels, copy your feed URLs |
| `/admin` | Manage users and channels |
| `/content/rss.xml` | Regional aggregate feed |
| `/content/<channel>/rss.xml` | Per-channel feed |
| `/feed/<token>.xml` | Your personal RSS feed (token shown on dashboard) |
| `/feed/<token>.html` | Your personal feed page (shareable, no login required) |

---

## Adding HTTPS with nginx + Certbot

Certbot handles certificates; nginx handles TLS termination on the host;
gunicorn handles requests inside the jail. Traffic flow:

```
Browser → nginx :443 (host) → gunicorn :8000 (jail at 10.0.0.1)
```

nginx proxies all requests to gunicorn — Flask's `serve_content` route already
handles `/content/` with the appropriate security checks, so no direct
filesystem access from nginx is needed.

A ready-to-use config is included at `contrib/nginx/tubenews.org.conf`.

### 1. Install nginx and certbot on the host (not in the jail)

```sh
pkg install nginx py311-certbot-nginx
```

### 2. Install the nginx config

```sh
cp contrib/nginx/tubenews.org.conf /usr/local/etc/nginx/conf.d/tubenews.org.conf
```

If nginx uses the default single-file config, add an include to
`/usr/local/etc/nginx/nginx.conf` inside the `http {}` block:

```nginx
include /usr/local/etc/nginx/conf.d/*.conf;
```

### 3. Enable and start nginx

```sh
sysrc nginx_enable=YES
service nginx start
```

Verify: `curl -I http://tubenews.org` should return a 200 proxied from gunicorn
(or a connection-refused error if gunicorn isn't running yet — that's fine,
nginx is working).

### 4. Obtain a TLS certificate

```sh
certbot --nginx -d tubenews.org -d www.tubenews.org
```

Certbot rewrites the nginx config to add HTTPS server blocks and redirects
HTTP → HTTPS automatically. After this, both `http://` and `https://` work,
and `www.tubenews.org` redirects to `https://tubenews.org`.

### 5. Tell Flask it's behind HTTPS

In the jail's `config.json`:

```json
{
  "base_url": "https://tubenews.org"
}
```

And start gunicorn with the HTTPS flag so session cookies are marked `Secure`:

```sh
TUBENEWS_HTTPS=true ./serve.sh
```

### 6. Verify end-to-end

```sh
curl -I http://tubenews.org        # → 301 https://tubenews.org
curl -I http://www.tubenews.org    # → 301 https://tubenews.org
curl -I https://tubenews.org       # → 200
curl -I https://www.tubenews.org   # → 301 https://tubenews.org
```

---

## Running on a Schedule (cron)

Add a crontab entry to run TubeNews automatically. Every 30 minutes is
reasonable; YouTube channels typically publish a few videos per week.

```cron
*/30 * * * * cd /path/to/TubeNews && python3 TubeNews.py >> /var/log/tubenews.log 2>&1
```

Edit your crontab with `crontab -e`.

> **Tip:** Run `helpers/catchup.py` once before the first scheduled run on any
> channel that already has videos, or TubeNews will process the entire backlog.

---

## Keeping the Server Running: System Service

### FreeBSD (rc.d)

Create `/usr/local/etc/rc.d/tubenews` with mode `0555`:

```sh
#!/bin/sh
# PROVIDE: tubenews
# REQUIRE: NETWORKING
# KEYWORD: shutdown

. /etc/rc.subr

name="tubenews"
rcvar="tubenews_enable"
tubenews_user="${tubenews_user:-www}"
tubenews_dir="${tubenews_dir:-/var/www/TubeNews}"
pidfile="/var/run/${name}.pid"
command="/usr/sbin/daemon"
command_args="-P ${pidfile} -r -f ${tubenews_dir}/serve.sh"

load_rc_config $name
run_rc_command "$1"
```

Enable and start:

```sh
sysrc tubenews_enable=YES
sysrc tubenews_dir=/var/www/TubeNews   # adjust to your install path
service tubenews start
```

### Linux (systemd)

Create `/etc/systemd/system/tubenews.service`:

```ini
[Unit]
Description=TubeNews web server
After=network.target

[Service]
Type=simple
User=www-data
WorkingDirectory=/var/www/TubeNews
ExecStart=/var/www/TubeNews/serve.sh
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Enable and start:

```sh
systemctl daemon-reload
systemctl enable --now tubenews
```

For the scraper on a schedule, add a systemd timer or use cron (see above).

---

## User Feeds

Each registered user gets a personal RSS feed and feed page served at
token-based URLs shown on the dashboard:

| URL | What it serves |
|---|---|
| `/feed/<token>.xml` | Personal RSS feed — add to any feed reader |
| `/feed/<token>.html` | Personal feed page — shareable, no login required |

Both URLs use the same token and are safe to share. The token is shown on the
dashboard and can be reset by an admin if needed (resetting invalidates the
old URLs immediately).

**Both are generated dynamically on every request** — the web app reads the
live archive each time and returns fresh content. No static files are
pre-built; there is nothing to invalidate or manually rebuild after a new
TubeNews run.

---

## state_dir

By default TubeNews creates a `state/` directory next to `TubeNews.py` to hold
all internal state (user accounts, run logs, channel config, lock file, Supadata
balance cache, WebSub queue and subscription data). This directory is **never
web-served** — it should live outside your web server's document root.

To override the location, set `state_dir` in `config.json` (absolute path or
relative to `TubeNews.py`):

```json
{
  "content_dir": "/var/www/html/tubenews",
  "state_dir": "/var/lib/tubenews/state"
}
```

The `content_dir` and `state_dir` keys are resolved by `resolve_roots()` in
`tubenews_utils.py` and used by both `TubeNews.py` and `web/app.py`.

---

## WebSub Integration

TubeNews supports YouTube's PubSubHubbub (WebSub) push feed so new videos
trigger processing within minutes instead of waiting for the next cron run.

### Enable

Add these keys to `config.json`:

```json
{
  "websub_callback_url": "https://yourdomain.com/youtube/push",
  "websub_secret":       "generate-with-token-hex-32",
  "websub_daemon_port":  8675
}
```

Generate a secret:

```bash
python3 -c 'import secrets; print(secrets.token_hex(32))'
```

### Run

Start the daemon instead of a one-shot run:

```bash
python3 TubeNews.py --daemon
```

The daemon runs indefinitely. It starts two threads:

- **`_wsb_receiver_thread`** — HTTP server on `websub_daemon_port`; receives
  and verifies push notifications from YouTube's hub, writes them to
  `state/queue/push_queue.json`.
- **`_wsb_processor_thread`** — wakes every `websub_check_interval_minutes`
  (default 10) and processes queued notifications that have aged past
  `websub_min_age_minutes` (default 360, i.e. 6 hours — avoids processing
  livestreams before they end).

Keep the daemon alive with the same systemd unit or rc.d service used for
`serve.sh` (run each as a separate service), or use a process supervisor.

### Reverse proxy

Expose `websub_daemon_port` via nginx so YouTube's hub can reach it over HTTPS.
Add a location block to your existing TubeNews nginx config:

```nginx
location /youtube/push {
    proxy_pass         http://10.0.0.1:8675;
    proxy_set_header   Host              $host;
    proxy_set_header   X-Real-IP         $remote_addr;
    proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header   X-Forwarded-Proto $scheme;
    proxy_read_timeout 30s;
}
```

Replace `10.0.0.1` with the jail IP if yours differs. The path in the
`location` block must match the path component of `websub_callback_url` in
`config.json`. The block is already included in
`contrib/nginx/tubenews.org.conf`.

### Subscriptions

- **Subscribe** happens automatically when a channel is added via the web UI
  admin panel (`/admin/feeds/add`).
- **Unsubscribe** happens automatically when a channel is removed
  (`/admin/feeds/<idx>/delete`).
- **Renewal** is handled internally — the daemon re-subscribes all channels on
  startup and re-subscribes any subscription expiring within 24 hours on each
  processor cycle. No cron job is needed.

Subscription state is stored in `state/subscriptions.json` (keyed by
`channel_id`). The WebSub lease is 604 800 s (7 days); the hub is
`https://pubsubhubbub.appspot.com/subscribe`.

---

## Migration from feeds[] to channels.json

Channel configuration has moved from the `feeds[]` array in `config.json` to
`state/channels.json`. The old location is still read as a fallback so existing
installs continue to work without any manual step.

### Automatic migration

TubeNews reads `state/channels.json` on startup. If that file does not exist, it
falls back to `feeds[]` in `config.json`. No action is required for existing
deployments — channels appear correctly in the web UI and the scraper runs
normally.

### Manual migration

The easiest path is to use the admin panel: visit `/admin/feeds`, verify the
channel list, make any edit (or add/remove a channel), and save. The web UI
writes to `state/channels.json`; after the first save the fallback is no longer
needed.

Alternatively, copy the array from `config.json`:

```bash
# extract feeds[] and write to state/channels.json
python3 -c "
import json, pathlib
cfg = json.loads(pathlib.Path('config.json').read_text())
pathlib.Path('state').mkdir(exist_ok=True)
pathlib.Path('state/channels.json').write_text(json.dumps(cfg.get('feeds', []), indent=2))
"
```

Once `state/channels.json` exists, the `feeds[]` key in `config.json` is
ignored. It can be removed from the file but does not need to be.

---

## Upgrading an Existing Install

### Renaming `archive/` to `content/`

The content directory was renamed from `archive/` to `content/`. If you have an
existing install, move the directory once:

```bash
mv archive content
```

Then restart the server. If you have `"archive_dir"` set in `config.json`,
rename the key to `"content_dir"`.

---

## Per-Channel Focus Filtering

By default a user's feed and feed page show all stories from their subscribed
channels. Each user can optionally narrow what they see on a per-channel basis:

1. Go to `/dashboard`
2. For each subscribed channel, type focus keywords into the **Your focus**
   field (e.g. `housing, zoning, permits`)
3. Click **Subscribe** to save

Stories whose AI-assigned topics overlap with the user's focus keywords are
shown; the rest are filtered out. Two people subscribing to the same channel
can have completely different feeds.

**Notes:**
- Leaving the focus field blank shows all stories from that channel (the default).
- Stories written before topic tagging was introduced always appear regardless
  of focus — there is no need to re-process old content.
- Topic matching is substring-tolerant: focus keyword `housing` matches a story
  tagged `affordable housing`.

---

## Checking what is deployed

```sh
curl -s https://tubenews.org/health | python3 -m json.tool
```

`ok: true` means the daemon is reporting and both services are on the same
commit. Anything else returns **503** and says why:

- *no status file* — the daemon has not started since this was deployed.
  It publishes its status within a second or two of starting, so if this
  persists after a restart the daemon is genuinely not running: check
  `service tubenews_daemon status` and the log for a startup failure.
- *last reported Ns ago* — it stopped. Check `service tubenews_daemon status`.
- `services_in_step: false` — the web service restarted and the daemon did
  not, so the daemon is still running the previous code. Restart it.

`dirty: true` means the deploy was made from a working tree with uncommitted
changes, so the commit does not fully describe what is running.

## Searching the archive from an AI client (MCP)

There are two ways in, for two different people.

### For users: `POST /mcp` with a personal API key

This is the one to give anyone who is not you. It runs inside the existing
web app, so there is no extra service and no extra port — nginx already
proxies it.

A user creates a key on their account page under **API keys (MCP)**. The key
is shown once, at creation, and never again; it is stored only as a hash.
Their client then sends it as a bearer token:

```json
{
  "mcpServers": {
    "tubenews": {
      "type": "http",
      "url": "https://tubenews.org/mcp",
      "headers": { "Authorization": "Bearer tnk_…" }
    }
  }
}
```

**A key sees exactly what its owner sees** — only the channels that account
subscribes to, and only stories attributed to them or to everyone. It is not
a back door around the feed.

Abuse controls, which is the point of keys at all:

- **Rate limits are per key** (60/minute, 2000/day), not per IP, so one
  runaway agent cannot spend anyone else's budget and cannot escape the
  limit by changing address.
- **Every call is logged** with the user, the key id and the tool, so a bad
  actor is identifiable: `grep 'MCP:' /var/log/tubenews/web.log`.
- **Revocation is immediate.** The user can revoke their own key from the
  account page; you can revoke anyone's from the admin users page. The
  record stays visible afterwards, with its last-used time, so you can see
  what it had been doing.
- Each account is capped at 10 active keys.

### Admin keys: searching the entire archive

If your account is in `admin_users`, the key form offers **"Search the
entire archive, not just my subscriptions."** A key created that way reaches
every channel and ignores per-user story attribution, so it sees the archive
whole — useful for answering questions across channels you do not personally
subscribe to.

Three things make that safe to have around:

- **Only an admin can create one.** The form field is refused rather than
  trusted, so a hand-crafted POST from a normal account gets an ordinary key.
- **It is re-checked on every request.** Admin status comes from
  `admin_users` in the config, which you can change. If an account is
  removed from that list, its archive-wide key immediately drops to that
  account's own subscriptions and logs a warning. The grant on the key is
  never trusted on its own.
- **It is visible.** The account page and the admin users page both mark
  such keys, and every call logs `scope=all`, so wide-reaching use stands
  out in the log: `grep 'scope=all' /var/log/tubenews/web.log`.

Keep a narrow key for day-to-day use and a wide one only for when you need
it; they are separate keys, so revoking the wide one leaves the other
working.

### For you: stdio over SSH



`mcp_server.py` exposes the same four tools over stdio, but **unscoped** — it
searches the whole archive, not one account's slice. That is only safe
because it is reached over SSH, which already implies read access to
`content/`. Do not hand it to users; give them a key instead.

It reads `content/` straight off disk, so it has to run on the machine that
holds the archive — inside the jail, or on the host with `content_dir`
pointing at it.

Install the SDK where the server will run (the daemon itself does not need it,
so it is deliberately absent from `requirements.txt`):

```sh
pip install 'mcp>=2'
```

Then point the client at it. In Claude Desktop's `claude_desktop_config.json`,
or `.mcp.json` for Claude Code:

```json
{
  "mcpServers": {
    "tubenews": {
      "command": "ssh",
      "args": ["tubenews-host", "python3 /var/www/tubenews/mcp_server.py"]
    }
  }
}
```

`tubenews-host` is an entry in your `~/.ssh/config` with the user, hostname and
key. Use a key with no passphrase, or an agent: the client starts the server
without a terminal, so it cannot prompt you.

Check it by hand first — this should print a JSON-RPC response rather than hang:

```sh
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}' \
  | ssh tubenews-host python3 /var/www/tubenews/mcp_server.py
```

If it reports `no archive at …`, the path resolved somewhere without
`content/`: run it from the install directory, or set `content_dir` in
`TubeNews.json` to an absolute path.

### Stories vs transcripts

Worth knowing when you ask it things. **Stories only exist where some
subscriber's focus matched** — if nobody subscribed to a topic, the transcript
was read and the topic discarded, so it is not in the story archive at all.
`search_transcripts` searches what was actually said in every meeting, returns
a timestamp into the video, and marks hits in meetings that produced no story
with `meeting_has_stories: false`. That is the one to use for "did anyone ever
bring up X", and the reason this is worth more than a site search box.

Queries are AND: every bare word and every `"quoted phrase"` must appear.
These are meeting transcripts, so prefer distinctive words — common civic
vocabulary matches nearly everything.

"""TubeNews web UI — account management and feed subscription.

Start the server (always use gunicorn — never python web/app.py):
    ./serve.sh

With HTTPS (behind nginx/Caddy):
    TUBENEWS_HTTPS=true ./serve.sh

The secret key is read from the "tubenews_key" field in config.json.
Generate one with: python -c 'import secrets; print(secrets.token_hex(32))'
"""

import fcntl
import html
import json
import logging
import os
import re
import requests
import secrets
import shutil
import subprocess
import sys
import time
import uuid

from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, TypedDict

import pytz

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_wtf.csrf import CSRFProtect
from werkzeug.datastructures import MultiDict
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------------------
# Path setup — import from TubeNews.py in the parent directory
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import tubenews_apikeys as apikeys  # noqa: E402
import tubenews_search as tn_search  # noqa: E402
from tubenews_version import (  # noqa: E402
    deployed_version, read_daemon_status,
)
from TubeNews import (  # noqa: E402
    STORAGE_ROOT,
    STATE_ROOT,
    FeedConfig,
    ParsedStory,
    parse_story_file,
    build_user_feed_xml,
    slugify,
    sanitize_focus,
    rebuild_feed,
    rebuild_aggregate_feed,
    _wsb_subscribe,
    _wsb_unsubscribe,
    now_utc_iso,
    _get_timestamp_as_float,
    _fmt_no_leading_zeros,
)

CONFIG_FILE = BASE_DIR / "config.json"
USERS_ROOT = STATE_ROOT / "users"
LOCK_FILE = STATE_ROOT / ".tubenews.lock"
TUBENEWS_PY = BASE_DIR / "TubeNews.py"

# Path-component validation for comment routes.
_SAFE_SLUG_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]*$')
# YouTube video IDs can start with hyphens or underscores
_VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]+$')
_STORY_FILE_RE = re.compile(r'^\d{2}_[A-Za-z0-9_]+\.md$')

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = Flask(__name__)
# Trust one level of X-Forwarded-For / X-Forwarded-Proto from the reverse
# proxy (nginx/Caddy) so rate limiting and IP logging see real client IPs.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # type: ignore[method-assign]
logger = logging.getLogger(__name__)

try:
    _cfg = json.loads(CONFIG_FILE.read_text())
    secret_key = _cfg.get("tubenews_key") or os.environ.get("TUBENEWS_SECRET_KEY")
    _port = int(_cfg.get("port", 8000))
except Exception:
    secret_key = os.environ.get("TUBENEWS_SECRET_KEY")
    _port = 8000
if not secret_key:
    raise RuntimeError(
        "'tubenews_key' is not set in config.json. "
        "Generate one with: python -c 'import secrets; print(secrets.token_hex(32))'"
    )
app.config["SECRET_KEY"] = secret_key
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("TUBENEWS_HTTPS", "").lower() in ("1", "true", "yes")
app.config["REMEMBER_COOKIE_DURATION"] = 60 * 60 * 24 * 30  # 30 days

csrf = CSRFProtect(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please log in to access that page."

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)

# ---------------------------------------------------------------------------
# User model
# ---------------------------------------------------------------------------


class User(UserMixin):
    """Thin wrapper around user.json so flask-login can work with it."""

    def __init__(self, user_dir: Path, data: dict):
        self._dir = user_dir
        self._data = data

    def get_id(self) -> str:
        return self._dir.name  # UUID directory name

    @property
    def email(self) -> str:
        return self._data["email"]

    @property
    def name(self) -> str:
        return self._data.get("name", self._data["email"].split("@")[0])

    @property
    def channel_ids(self) -> list[str]:
        return list(self._data.get("channels", {}).keys())

    @property
    def feed_token(self) -> str:
        return self._data["feed_token"]

    @property
    def is_locked(self) -> bool:
        return bool(self._data.get("locked", False))

    @property
    def is_verified(self) -> bool:
        """Email verification status. Defaults to True for backward compatibility."""
        return self._data.get("email_verified", True)

    @property
    def is_admin(self) -> bool:
        try:
            cfg = json.loads(CONFIG_FILE.read_text())
            return self.email in [e.strip().lower() for e in cfg.get("admin_users", [])]
        except Exception:
            return False

    # flask-login: inactive if locked OR email not verified
    @property
    def is_active(self) -> bool:
        return not self.is_locked and self.is_verified

    def _save(self) -> None:
        tmp = self._dir / "user.json.tmp"
        tmp.write_text(json.dumps(self._data, indent=2))
        tmp.rename(self._dir / "user.json")


# ---------------------------------------------------------------------------
# Data contracts (TypedDicts)
# ---------------------------------------------------------------------------


class ChannelInfo(TypedDict):
    """Minimal channel descriptor returned by :func:`_channel_info_for_dir`."""
    channel_id: str
    channel_name: str


class ChannelStat(TypedDict):
    """Per-channel archive statistics returned by :func:`_archive_channel_stats`."""
    channel_id: str
    channel_name: str
    processed: int
    ignored: int
    no_stories: int
    story_count: int
    last_processed: float


class StoryDict(TypedDict, total=False):
    """Fully-resolved story dict served to Flask templates and the feed builders."""
    title: str
    dateline: str
    body_html: str
    start_seconds: int
    video_id: str
    video_title: str
    channel_name: str
    channel_slug: str
    meeting_id: str
    story_filename: str
    processed_at: float
    content_hash: str
    channel_id: str
    published: str
    comment_count: int
    user_ids: list[str]


# ---------------------------------------------------------------------------
# User lookup helpers
# ---------------------------------------------------------------------------


def _read_email_index() -> dict[str, str]:
    """Return the email→uuid mapping from USERS_ROOT/index.json, or {} on failure."""
    try:
        return json.loads((USERS_ROOT / "index.json").read_text())
    except Exception:
        return {}


def _write_email_index(index: dict[str, str]) -> None:
    """Atomically write *index* (email→uuid) to USERS_ROOT/index.json."""
    USERS_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = USERS_ROOT / "index.json.tmp"
    tmp.write_text(json.dumps(index, indent=2))
    tmp.replace(USERS_ROOT / "index.json")


def _index_add(email: str, uid: str) -> None:
    USERS_ROOT.mkdir(parents=True, exist_ok=True)
    lock_path = USERS_ROOT / "index.lock"
    with open(lock_path, "w", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        index = _read_email_index()
        index[email.strip().lower()] = uid
        _write_email_index(index)


def _index_remove(email: str) -> None:
    USERS_ROOT.mkdir(parents=True, exist_ok=True)
    lock_path = USERS_ROOT / "index.lock"
    with open(lock_path, "w", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        index = _read_email_index()
        index.pop(email.strip().lower(), None)
        _write_email_index(index)


def _find_user_by_email(email: str) -> User | None:
    if not USERS_ROOT.is_dir():
        return None
    needle = email.strip().lower()

    # Fast path: O(1) index lookup.
    index = _read_email_index()
    if needle in index:
        user = _find_user_by_id(index[needle])
        if user and user.email.lower() == needle:
            return user
        # Index entry is stale — fall through to glob scan.

    # Slow path: glob scan (first run after upgrade, or index corruption recovery).
    for user_json in USERS_ROOT.glob("*/user.json"):
        try:
            data = json.loads(user_json.read_text())
            if data.get("email", "").lower() == needle:
                user = User(user_json.parent, data)
                _index_add(needle, user_json.parent.name)  # repair index
                return user
        except Exception as exc:
            logger.debug(f"Skipping {user_json.parent.name}: {exc}")
            continue
    return None


def _find_user_by_id(user_id: str) -> User | None:
    user_json = USERS_ROOT / user_id / "user.json"
    if not user_json.exists():
        return None
    try:
        return User(user_json.parent, json.loads(user_json.read_text()))
    except Exception:
        return None


def _send_verification_email(email: str, token: str, base_url: str) -> bool:
    """Send email verification link via Resend. Returns True on success, False on failure."""
    try:
        import resend
        cfg = json.loads(CONFIG_FILE.read_text())
        api_key = cfg.get("resend_api_key")
        from_email = cfg.get("resend_from_email", "noreply@tubenews.local")

        if not api_key:
            logger.error("resend_api_key not configured")
            return False

        resend.api_key = api_key
        verify_url = f"{base_url.rstrip('/')}/verify-email/{token}"

        html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family:Georgia,serif;max-width:600px;margin:0 auto;padding:1.5em;color:#111">
  <h2>Verify your TubeNews email</h2>
  <p>Thanks for signing up! Click the button below to verify your email address and activate your account.</p>
  <p>
    <a href="{verify_url}" style="display:inline-block;background-color:#1a73e8;color:white;
padding:0.75em 1.5em;text-decoration:none;border-radius:4px;font-weight:bold">Verify Email</a>
  </p>
  <p style="color:#666;font-size:0.9em">Or copy this link: <a href="{verify_url}">{verify_url}</a></p>
  <p style="color:#999;font-size:0.85em;margin-top:2em">This link expires in 24 hours. If you didn't create a TubeNews account, you can ignore this email.</p>
</body>
</html>"""

        resend.Emails.send({
            "from": from_email,
            "to": [email],
            "subject": "Verify your TubeNews email",
            "html": html_body,
        })
        return True
    except Exception as exc:
        logger.error(f"Failed to send verification email to {email}: {exc}")
        return False


def _all_users() -> list[User]:
    if not USERS_ROOT.is_dir():
        return []
    users = []
    for user_json in sorted(USERS_ROOT.glob("*/user.json")):
        try:
            users.append(User(user_json.parent, json.loads(user_json.read_text())))
        except Exception as exc:
            logger.debug(f"Skipping {user_json.parent.name}: {exc}")
            continue
    return sorted(users, key=lambda u: u.name.lower())


@login_manager.user_loader
def load_user(user_id: str) -> User | None:
    return _find_user_by_id(user_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _web_ntfy(title: str, message: str, priority: str = "default") -> None:
    """Send a web-event notification to ntfy.sh if ntfy_topic is configured.

    Uses the same topic as the CLI run-summary notifications.  Failures are
    silently swallowed — notifications are best-effort and must never break
    a web request.
    """
    topic = _load_config().get("ntfy_topic")
    if not topic:
        return
    import urllib.request as _ur
    req = _ur.Request(
        f"https://ntfy.sh/{topic}",
        data=message.encode(),
        method="POST",
        headers={"Title": title, "Priority": priority},
    )
    try:
        _ur.urlopen(req, timeout=5)
    except Exception:
        pass


def _is_running() -> bool:
    """Return True if a TubeNews.py process currently holds the lock file."""
    if not LOCK_FILE.exists():
        return False
    try:
        pid = int(LOCK_FILE.read_text().strip())
        os.kill(pid, 0)   # signal 0 = existence check only
        return True
    except (ValueError, ProcessLookupError, PermissionError):
        return False


def _load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text())
    except Exception:
        return {}


def _save_channels(feeds: list[FeedConfig]) -> None:
    """Atomically write the channel list to ``state/channels.json``."""
    STATE_ROOT.mkdir(parents=True, exist_ok=True)
    sorted_feeds = sorted(feeds, key=lambda ch: ch.get("channel_name", "").lower())
    tmp = STATE_ROOT / "channels.json.tmp"
    tmp.write_text(json.dumps(sorted_feeds, indent=2))
    tmp.replace(STATE_ROOT / "channels.json")


def _load_channels() -> list[FeedConfig]:
    """Return configured channels, reading from ``state/channels.json``.

    Falls back to ``feeds[]`` in ``config.json`` for backward compatibility
    with installs that have not yet been migrated.
    """
    channels_file = STATE_ROOT / "channels.json"
    if channels_file.exists():
        try:
            return json.loads(channels_file.read_text())
        except Exception:
            pass
    try:
        return json.loads(CONFIG_FILE.read_text()).get("feeds", [])
    except Exception:
        return []


def _base_url() -> str:
    try:
        return json.loads(CONFIG_FILE.read_text()).get("base_url", "").rstrip("/")
    except Exception:
        return ""


def _wants_json() -> bool:
    """True when the caller is a fetch()/XHR rather than a form navigation.

    Routes that update a page in place answer JSON so the browser never has to
    follow a redirect. Fetching with ``redirect: 'manual'`` returns an *opaque*
    response (``status === 0``), which is indistinguishable from a failure — so
    the client-side success check treated a working request as an error and left
    the UI stale. Returning JSON avoids the redirect entirely, while a plain
    form POST (no JS) still gets the redirect-and-flash behaviour.
    """
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
    )


def _get_user_timezone(user) -> str:
    """Get user's timezone, fallback to UTC."""
    if user and user._data.get("preferences", {}).get("timezone"):
        return user._data["preferences"]["timezone"]
    return "UTC"


def _fmt_video_date(date_str: str, published_at: str = "", user_tz: str = "UTC") -> str:
    """Format the 'Video published' display string.

    Uses *published_at* (full ISO 8601 timestamp) for date+time when available,
    converted to *user_tz*.  Falls back to *date_str* (YYYY-MM-DD) for date-only.
    """
    if not date_str and not published_at:
        return ""

    if published_at:
        try:
            dt_utc = datetime.fromisoformat(
                published_at.replace("Z", "+00:00")
            ).astimezone(timezone.utc)
            hour12 = dt_utc.hour % 12 or 12
            ampm = "AM" if dt_utc.hour < 12 else "PM"
            utc_str = (
                f"{dt_utc.strftime('%B')} {dt_utc.day}, {dt_utc.year} at "
                f"{hour12}:{dt_utc.strftime('%M')} {ampm} UTC"
            )
            return "Video published " + _reformat_published_timestamp(utc_str, user_tz, "UTC")
        except Exception:
            pass  # fall through to date-only

    if not date_str:
        return ""
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        return f"Video published {dt.strftime('%B')} {dt.day}, {dt.year}"
    except (ValueError, TypeError):
        return date_str


def _reformat_published_timestamp(published_str: str, user_timezone: str, server_timezone: str = "") -> str:
    """Parse published timestamp string and reformat to user's timezone.

    Input format: "April 5, 2026 at 3:15 PM EST"
    Output format: "April 5, 2026 at 12:15 PM PDT" (reformatted to user TZ)

    Falls back to original string if parsing fails.

    Args:
        published_str: The published timestamp string to convert.
        user_timezone: Target IANA timezone (e.g., "America/Los_Angeles").
        server_timezone: Original IANA timezone the timestamp was written in.
                        Defaults to system timezone if not provided.
    """
    if not published_str or not user_timezone:
        return published_str

    try:
        import re
        # Parse: "April 5, 2026 at 3:15 PM EST"
        match = re.match(
            r"(\w+)\s+(\d+),\s+(\d+)\s+at\s+(\d+):(\d+)\s+(AM|PM)\s+(\w+)$",
            published_str
        )
        if not match:
            return published_str

        month_str, day_str, year_str, hour_str, min_str, ampm_str, _ = match.groups()

        # Use provided server timezone or fall back to configured timezone
        orig_tz_name = server_timezone or "UTC"
        try:
            orig_tz = pytz.timezone(orig_tz_name)
        except Exception:
            return published_str

        # Convert month name to number
        from datetime import datetime as dt_class
        month_num = dt_class.strptime(month_str, "%B").month

        # Build datetime in original timezone
        hour = int(hour_str)
        if ampm_str == "PM" and hour != 12:
            hour += 12
        elif ampm_str == "AM" and hour == 12:
            hour = 0

        orig_dt = orig_tz.localize(
            dt_class(int(year_str), month_num, int(day_str), hour, int(min_str), 0)
        )

        # Convert to user's timezone
        user_tz = pytz.timezone(user_timezone)
        user_dt = orig_dt.astimezone(user_tz)

        # Format with _fmt_no_leading_zeros
        formatted_date = _fmt_no_leading_zeros(user_dt, "%B %d, %Y")
        formatted_time = _fmt_no_leading_zeros(user_dt, "%I:%M %p")
        tz_abbr = user_dt.strftime("%Z")

        return f"{formatted_date} at {formatted_time} {tz_abbr}"
    except Exception:
        return published_str


def _rss_url(token: str) -> str:
    base = _base_url()
    if base:
        return f"{base}/feed/{token}.xml"
    return f"/feed/{token}.xml"


def _feed_url(token: str) -> str:
    base = _base_url()
    if base:
        return f"{base}/feed/{token}.html"
    return f"/feed/{token}.html"


def _prefs_to_classes(prefs: dict) -> str:
    """Convert a user preferences dict to an HTML class string for <html>."""
    classes = []
    if prefs.get("dark_mode"):
        classes.append("dark")
    fs = prefs.get("font_size", "normal")
    if fs in ("large", "larger"):
        classes.append(f"font-{fs}")
    return " ".join(classes)


@app.context_processor
def inject_body_classes():
    """Make body_classes and unseen_channel_count available in every template."""
    if current_user.is_authenticated:
        classes = _prefs_to_classes(current_user._data.get("preferences", {}))
        # Only compute unseen count when seen_channel_ids has been initialised;
        # absent key means existing user pre-deploy — show nothing to avoid noise.
        if "seen_channel_ids" in current_user._data:
            all_ids = {ch["channel_id"] for ch in _load_channels()}
            seen_ids = set(current_user._data["seen_channel_ids"])
            unseen_count = len(all_ids - seen_ids)
        else:
            unseen_count = 0
        # Debounced last_accessed update — at most one disk write per 5 minutes.
        # Update on first access (key absent) or if 5+ minutes have passed since last update.
        now = time.time()
        if "last_accessed" not in current_user._data:
            # First access: set the timestamp immediately
            current_user._data["last_accessed"] = now_utc_iso()
            current_user._save()
        else:
            # Subsequent accesses: update only if 5+ minutes have passed
            last_accessed_ts = _get_timestamp_as_float(current_user._data.get("last_accessed"))
            if now - last_accessed_ts > 300:
                current_user._data["last_accessed"] = now_utc_iso()
                current_user._save()
        feed_name = current_user._data.get("feed_name") or f"{current_user.name}'s TubeNews"
    else:
        classes = ""
        unseen_count = 0
        feed_name = "TubeNews"
    return {"body_classes": classes, "unseen_channel_count": unseen_count, "feed_name": feed_name}


@app.template_filter("format_ts")
def format_ts(ts: int | str | None) -> str:
    if not ts:
        return "—"
    ts_float = _get_timestamp_as_float(ts)
    tz_name = _get_user_timezone(current_user)
    try:
        tz = pytz.timezone(tz_name)
        dt = datetime.fromtimestamp(ts_float, tz=timezone.utc).astimezone(tz)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        # Fallback to UTC if timezone is invalid
        return datetime.fromtimestamp(ts_float, tz=timezone.utc).strftime("%Y-%m-%d")


@app.template_filter("format_datetime")
def format_datetime(ts: int | str | None) -> str:
    if not ts:
        return "—"
    ts_float = _get_timestamp_as_float(ts)
    tz_name = _get_user_timezone(current_user)
    try:
        tz = pytz.timezone(tz_name)
        dt = datetime.fromtimestamp(ts_float, tz=timezone.utc).astimezone(tz)
        tz_abbr = dt.strftime("%Z")
        return dt.strftime("%Y-%m-%d %H:%M") + f" {tz_abbr}"
    except Exception:
        # Fallback to UTC if timezone is invalid
        return datetime.fromtimestamp(ts_float, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _get_cached_today():
    """Get today's date for the current user, cached in g for the request."""
    if 'relative_date_today' not in g:
        tz_name = "UTC"
        if current_user and current_user.is_authenticated:
            tz_name = _get_user_timezone(current_user)
        tz = pytz.timezone(tz_name)
        g.relative_date_today = datetime.now(tz=tz).date()
    return g.relative_date_today


@app.template_filter("relative_date")
def relative_date(date_str: str | None) -> str:
    """Convert date to 'Today', 'Yesterday', or original string.

    Handles both raw YYYY-MM-DD dates and already-formatted strings
    (e.g. "Video published April 21, 2026").
    """
    if not date_str:
        return "—"

    try:
        today = _get_cached_today()

        # Try parsing as YYYY-MM-DD first
        try:
            date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            # If that fails, try to extract date from formatted string
            # e.g. "Video published April 21, 2026 at 09:36 AM UTC"
            # Use regex to find "Month Day, Year" pattern
            match = re.search(r'(\w+)\s+(\d+),\s+(\d{4})', date_str)
            if match:
                month_str, day_str, year_str = match.groups()
                date_str_clean = f"{year_str}-{month_str} {day_str}"
                date_obj = datetime.strptime(date_str_clean, "%Y-%B %d").date()
            else:
                return date_str

        if date_obj == today:
            # Replace the date part with "Today" (preserves time if present)
            return re.sub(r'\w+\s+\d+,\s+\d{4}', 'Today', date_str)
        if date_obj == today - timedelta(days=1):
            # Replace the date part with "Yesterday" (preserves time if present)
            return re.sub(r'\w+\s+\d+,\s+\d{4}', 'Yesterday', date_str)
        return date_str
    except Exception as exc:
        logger.debug(f"Failed to format relative date {date_str}: {exc}")
        return date_str



# Canonical implementation lives in tubenews_utils.sanitize_focus (imported
# via TubeNews).  Alias preserves private naming used throughout this file and
# in existing test imports (from web.app import _sanitize_focus).
_sanitize_focus = sanitize_focus


@app.template_filter("focuses_text")
def focuses_text(val) -> str:
    """Render a channel_focus list[str] as newline-separated text."""
    if not val:
        return ""
    return "\n".join(val)


@app.template_filter("highlight")
def highlight_filter(text: str, query: str) -> str:
    """HTML-escape *text* and wrap each occurrence of *query* in <mark>."""
    escaped = html.escape(text)
    if not query:
        return escaped
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    return pattern.sub(lambda m: f"<mark>{html.escape(m.group())}</mark>", escaped)


def admin_required(f):
    """Decorator: 403 unless the logged-in user is an admin."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            abort(403)
        return f(*args, **kwargs)
    return decorated


def _safe_next(url: str | None) -> str:
    """Return *url* only when it is a safe same-site relative path.

    Blocks absolute URLs (http://evil.com) and protocol-relative URLs
    (//evil.com) that would cause an open redirect after login.
    """
    if url and url.startswith("/") and not url.startswith("//"):
        return url
    return url_for("serve_feed")


def _channel_info_for_dir(channel_dir: Path) -> ChannelInfo | None:
    """Return ``{channel_id, channel_name}`` for *channel_dir*, or None."""
    channel_json = channel_dir / "channel.json"
    try:
        return json.loads(channel_json.read_text())
    except Exception:
        return None


def _find_archive_dir_for_channel(channel_id: str) -> Path | None:
    """Return the archive directory whose channel.json matches *channel_id*, or None."""
    if not STORAGE_ROOT.is_dir():
        return None
    for d in STORAGE_ROOT.iterdir():
        if not d.is_dir() or d.name == "users" or d.name.startswith("_"):
            continue
        cj = d / "channel.json"
        if cj.exists():
            try:
                if json.loads(cj.read_text()).get("channel_id") == channel_id:
                    return d
            except Exception as exc:
                logger.debug(f"Skipping {d}: {exc}")
    return None


def _archive_channel_stats() -> list[ChannelStat]:
    """Scan archive dirs and return per-channel processing stats."""
    stats: list[ChannelStat] = []
    if not STORAGE_ROOT.is_dir():
        return stats
    for channel_dir in STORAGE_ROOT.iterdir():
        if not channel_dir.is_dir() or channel_dir.name == "users" or channel_dir.name.startswith("_"):
            continue
        info = _channel_info_for_dir(channel_dir)
        if not info:
            continue
        processed = ignored = no_stories = story_count = 0
        last_processed: float = 0.0
        for meta_file in channel_dir.glob("*/metadata.json"):
            try:
                meta = json.loads(meta_file.read_text())
                status = meta.get("status")
                if status == "processed":
                    processed += 1
                    story_count += len(list(meta_file.parent.glob("[0-9]*.md")))
                    last_processed = max(last_processed, _get_timestamp_as_float(meta.get("processed_at")))
                elif status == "ignored_too_old":
                    ignored += 1
                elif status == "no_stories":
                    no_stories += 1
            except Exception as exc:
                logger.debug(f"Skipping {meta_file}: {exc}")
                continue
        stats.append({
            "channel_id": info.get("channel_id", ""),
            "channel_name": info.get("channel_name", channel_dir.name),
            "processed": processed,
            "ignored": ignored,
            "no_stories": no_stories,
            "story_count": story_count,
            "last_processed": last_processed,
        })
    return sorted(stats, key=lambda s: s["channel_name"].lower())  # type: ignore[arg-type]


def _channel_counts(stories: list[StoryDict]) -> list[dict]:
    """Return [{channel_id, channel_name, count}] sorted by count descending."""
    mapping: dict[str, dict] = {}
    for s in stories:
        cid = s["channel_id"]
        if cid not in mapping:
            mapping[cid] = {"channel_id": cid, "channel_name": s["channel_name"], "count": 0}
        mapping[cid]["count"] += 1
    return sorted(mapping.values(), key=lambda c: c["channel_name"].lower())


def _user_bundles(user_data: dict) -> list[dict]:
    """Return the user's bundles with a 'slug' field added (computed from name, lowercased)."""
    return [
        {"name": b["name"], "slug": slugify(b["name"]).lower(), "channel_ids": b.get("channel_ids", [])}
        for b in user_data.get("bundles", [])
        if b.get("name", "").strip()
    ]


def _bundle_counts(stories: list[StoryDict], bundles: list[dict]) -> list[dict]:
    """Add a 'count' of matching stories to each bundle dict."""
    result = []
    for b in bundles:
        cids = set(b["channel_ids"])
        count = sum(1 for s in stories if s["channel_id"] in cids)
        result.append({**b, "count": count})
    return result


def _story_comment_count(story_file: Path) -> int:
    """Return the number of comments for a story file, or 0 if none."""
    comment_file = story_file.with_name(story_file.stem + "_comments.json")
    if not comment_file.exists():
        return 0
    try:
        return len(json.loads(comment_file.read_text(encoding="utf-8")))
    except Exception:
        return 0


# ── Unified user edit helpers (for both /account and /admin/user) ──

def _save_user_preferences(user: User, form_data: dict) -> str | None:
    """Save user display preferences. Returns None on success, or error message."""
    font_size = form_data.get("font_size", "normal")
    if font_size not in ("normal", "large", "larger"):
        font_size = "normal"
    dark_mode = "dark_mode" in form_data
    digest_email_enabled = "digest_email_enabled" in form_data
    podcast_enabled = "podcast_enabled" in form_data
    timezone = form_data.get("timezone", "").strip()
    lobotomy_api_url = form_data.get("lobotomy_api_url", "").strip()
    lobotomy_api_key = form_data.get("lobotomy_api_key", "").strip()

    if timezone and timezone not in pytz.all_timezones:
        return "Invalid timezone."

    user._data["preferences"] = {
        "font_size": font_size,
        "dark_mode": dark_mode,
        "digest_email_enabled": digest_email_enabled,
        "podcast_enabled": podcast_enabled,
    }
    if timezone:
        user._data["preferences"]["timezone"] = timezone
    if lobotomy_api_url or lobotomy_api_key:
        user._data["preferences"]["lobotomy_api_url"] = lobotomy_api_url
        user._data["preferences"]["lobotomy_api_key"] = lobotomy_api_key
    elif "lobotomy_api_url" in user._data["preferences"]:
        del user._data["preferences"]["lobotomy_api_url"]
        del user._data["preferences"]["lobotomy_api_key"]
    user._save()
    return None


def _save_user_info(user: User, form_data: dict, require_password: bool = False,
                    current_pw_from_form: str | None = None) -> str | None:
    """Save user name/email. Returns None on success, or error message.
    If require_password is True, current_pw_from_form must be verified against current_user's hash."""
    if require_password and current_pw_from_form is not None:
        if not check_password_hash(current_user._data["password_hash"], current_pw_from_form):
            return "Current password is incorrect."

    new_name = form_data.get("name", "").strip()
    new_email = form_data.get("email", "").strip().lower()
    if not new_name or not new_email or "@" not in new_email:
        return "Name and a valid email are required."

    # Check email uniqueness (ignore if unchanged)
    if new_email != user.email:
        existing = _find_user_by_email(new_email)
        if existing:
            return "That email is already in use by another account."

    old_email = user.email
    user._data["name"] = new_name
    user._data["email"] = new_email
    user._save()
    if new_email != old_email:
        _index_remove(old_email)
        _index_add(new_email, user.get_id())
    return None


def _save_user_subscriptions(user: User, form_data: MultiDict,
                             channels: list[FeedConfig]) -> None:
    """Save user channel subscriptions and preferences."""
    selected = set(form_data.getlist("channel_ids"))
    valid_ids = {ch["channel_id"] for ch in channels}
    new_ids = sorted(selected & valid_ids)
    channels_data = {}
    for ch_id in new_ids:
        raw = form_data.get(f"focus_{ch_id}", "")
        lines = [_sanitize_focus(ln) for ln in raw.splitlines() if ln.strip()][:3]
        lines = [ln for ln in lines if ln]
        channels_data[ch_id] = lines
    user._data["channels"] = channels_data
    feed_name = form_data.get("feed_name", "").strip()
    user._data["feed_name"] = feed_name
    user._data["seen_channel_ids"] = [ch["channel_id"] for ch in channels]
    user._save()


def _get_channel_stories(channel_id: str, user_timezone: str = "") -> tuple[str | None, list[StoryDict]]:
    """Return (channel_name, stories) for a single channel, newest-first.

    All processed stories are returned with no time cutoff — this is a full
    archive browse, not a recency-filtered feed view.  Returns (None, []) if
    no matching channel archive is found.

    Args:
        channel_id: The channel ID to fetch stories for.
        user_timezone: User's timezone preference (IANA format). Falls back to
                       system timezone if not provided.
    """
    if not STORAGE_ROOT.is_dir():
        return None, []
    for channel_dir in STORAGE_ROOT.iterdir():
        if not channel_dir.is_dir() or channel_dir.name == "users" or channel_dir.name.startswith("_"):
            continue
        channel_info = _channel_info_for_dir(channel_dir)
        if not channel_info or channel_info.get("channel_id") != channel_id:
            continue
        channel_name = channel_info.get("channel_name", channel_dir.name.replace("_", " "))
        raw = []
        for meeting_dir in [d for d in channel_dir.iterdir() if d.is_dir()]:
            meta_path = meeting_dir / "metadata.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text())
                if meta.get("status") != "processed":
                    continue
                for story_file in meeting_dir.glob("[0-9]*.md"):
                    raw.append({"file": story_file, "meta": meta, "channel_name": channel_name,
                                "channel_id": channel_id,
                                "channel_slug": channel_dir.name, "meeting_id": meeting_dir.name})
            except Exception as exc:
                logger.warning(f"Skipping {meeting_dir}: {exc}")
                continue
        raw.sort(key=lambda e: _get_timestamp_as_float(e["meta"].get("processed_at")), reverse=True)
        stories = []
        for entry in raw:
            try:
                s = parse_story_file(entry["file"])
                vid = entry["meta"]["video_id"]
                vt = entry["meta"].get("video_title", "")
                published = s.get("published", "")
                # Reformat published timestamp to user's timezone if present
                if published:
                    tz = user_timezone or "UTC"
                    published = _reformat_published_timestamp(published, tz, "UTC")
                stories.append({
                    "title": s["title"],
                    "dateline": s["dateline"],
                    "video_date": _fmt_video_date(
                        entry["meta"].get("video_date", ""),
                        published_at=entry["meta"].get("video_published_at", ""),
                        user_tz=user_timezone or "UTC",
                    ),
                    "body_html": s["body_html"],
                    "start_seconds": s["start_seconds"],
                    "video_id": vid,
                    "video_title": vt if vt != vid else "",
                    "channel_name": entry["channel_name"],
                    "channel_slug": entry.get("channel_slug", ""),
                    "meeting_id": entry.get("meeting_id", ""),
                    "story_filename": entry["file"].name,
                    "processed_at": _get_timestamp_as_float(entry["meta"].get("processed_at")),
                    "channel_id": channel_id,
                    "published": published,
                    "comment_count": _story_comment_count(entry["file"]),
                })
            except Exception as exc:
                logger.debug(f"Skipping {entry['file']}: {exc}")
                continue
        return channel_name, stories  # type: ignore[return-value]
    return None, []  # type: ignore[return-value]


def _get_user_stories(user_data: dict, user_id: str = "", offset: int = 0,
                      limit: int | None = 200, lookback_days: int = 90) -> tuple[list[StoryDict], bool]:
    """Return (stories, has_more) for a user's subscribed channels, newest-first.

    Stories are filtered by ``user_id``: if a story's ``**Users:**`` line is
    present, it is shown only to the listed users.  Stories without a
    ``**Users:**`` line (feed-level or legacy) are shown to everyone.

    Only video directories whose mtime falls within ``lookback_days`` are
    scanned. ``limit`` controls how many story files are actually read and
    parsed; ``offset`` skips that many entries first. ``has_more`` is True
    when additional stories exist beyond the current page. Pass ``limit=None``
    to read everything in the lookback window (e.g. for mark-all-read).
    """
    subscribed = set(user_data.get("channels", {}).keys())
    cutoff_mtime = time.time() - lookback_days * 86400
    raw: list[dict] = []
    for channel_dir in [d for d in STORAGE_ROOT.iterdir()
                        if d.is_dir() and d.name != "users" and not d.name.startswith("_")]:
        channel_info = _channel_info_for_dir(channel_dir)
        if not channel_info or channel_info.get("channel_id") not in subscribed:
            continue
        channel_id = channel_info.get("channel_id", "")
        channel_name = channel_info.get("channel_name", channel_dir.name.replace("_", " "))
        for meeting_dir in [d for d in channel_dir.iterdir() if d.is_dir()]:
            try:
                if meeting_dir.stat().st_mtime < cutoff_mtime:
                    continue
            except OSError:
                continue
            meta_path = meeting_dir / "metadata.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text())
                if meta.get("status") == "ignored_too_old":
                    continue
                for story_file in meeting_dir.glob("[0-9]*.md"):
                    raw.append({"file": story_file, "meta": meta, "channel_name": channel_name,
                                "channel_id": channel_id,
                                "channel_slug": channel_dir.name, "meeting_id": meeting_dir.name})
            except Exception as exc:
                logger.warning(f"Skipping {meeting_dir}: {exc}")
                continue
    raw.sort(key=lambda e: _get_timestamp_as_float(e["meta"].get("processed_at")), reverse=True)
    if limit is not None:
        has_more = len(raw) > offset + limit
        raw = raw[offset:offset + limit]
    else:
        has_more = False
    stories = []
    for entry in raw:
        try:
            s = parse_story_file(entry["file"])
            story_user_ids = s.get("user_ids", [])
            if story_user_ids and user_id not in story_user_ids:
                continue
            vid = entry["meta"]["video_id"]
            vt = entry["meta"].get("video_title", "")
            # Reformat published timestamp to user's timezone if present
            published = s.get("published", "")
            user_tz = user_data.get("preferences", {}).get("timezone", "UTC")
            if published:
                published = _reformat_published_timestamp(published, user_tz, "UTC")
            stories.append({
                "title": s["title"],
                "dateline": s["dateline"],
                "video_date": _fmt_video_date(
                    entry["meta"].get("video_date", ""),
                    published_at=entry["meta"].get("video_published_at", ""),
                    user_tz=user_tz,
                ),
                "body_html": s["body_html"],
                "start_seconds": s["start_seconds"],
                "video_id": vid,
                "video_title": vt if vt != vid else "",
                "channel_name": entry["channel_name"],
                "channel_slug": entry.get("channel_slug", ""),
                "meeting_id": entry.get("meeting_id", ""),
                "story_filename": entry["file"].name,
                "processed_at": _get_timestamp_as_float(entry["meta"].get("processed_at")),
                "content_hash": s.get("content_hash", ""),
                "channel_id": entry["channel_id"],
                "published": published,
                "comment_count": _story_comment_count(entry["file"]),
            })
        except Exception as exc:
            logger.warning(f"Skipping corrupted story file {entry['file']}: {exc}")
            continue
    return stories, has_more  # type: ignore[return-value]


def _get_popular_stories(user_data: dict, user_id: str = "") -> list[StoryDict]:
    """Return all stories (across all channels) with vote counts, sorted by upvotes then date.

    Filters to stories with at least 1 upvote; read status is not filtered.
    """
    raw: list[dict] = []

    for channel_dir in [d for d in STORAGE_ROOT.iterdir()
                        if d.is_dir() and d.name != "users" and not d.name.startswith("_")]:
        channel_info = _channel_info_for_dir(channel_dir)
        if not channel_info:
            continue
        channel_id = channel_info.get("channel_id", "")
        channel_name = channel_info.get("channel_name", channel_dir.name.replace("_", " "))
        for meeting_dir in [d for d in channel_dir.iterdir() if d.is_dir()]:
            meta_path = meeting_dir / "metadata.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text())
                if meta.get("status") == "ignored_too_old":
                    continue
                for story_file in meeting_dir.glob("[0-9]*.md"):
                    # Get vote count
                    votes_file = story_file.parent / (story_file.stem + ".votes.json")
                    upvotes = 0
                    if votes_file.exists():
                        try:
                            votes_data = json.loads(votes_file.read_text())
                            upvotes = votes_data.get("counts", {}).get("up", 0)
                        except Exception:
                            pass
                    if upvotes > 0:
                        raw.append({"file": story_file, "meta": meta, "channel_name": channel_name,
                                    "channel_id": channel_id, "channel_slug": channel_dir.name,
                                    "meeting_id": meeting_dir.name, "upvotes": upvotes})
            except Exception as exc:
                logger.warning(f"Skipping {meeting_dir}: {exc}")
                continue

    # Sort by upvotes (descending), then by date (descending)
    raw.sort(key=lambda e: (-e["upvotes"], -_get_timestamp_as_float(e["meta"].get("processed_at"))))

    stories = []
    for entry in raw:
        try:
            s = parse_story_file(entry["file"])
            story_user_ids = s.get("user_ids", [])
            # Apply user filter
            if story_user_ids and user_id not in story_user_ids:
                continue
            vid = entry["meta"]["video_id"]
            vt = entry["meta"].get("video_title", "")
            published = s.get("published", "")
            user_tz = user_data.get("preferences", {}).get("timezone", "UTC")
            if published:
                published = _reformat_published_timestamp(published, user_tz, "UTC")
            stories.append({
                "title": s["title"],
                "dateline": s["dateline"],
                "video_date": _fmt_video_date(
                    entry["meta"].get("video_date", ""),
                    published_at=entry["meta"].get("video_published_at", ""),
                    user_tz=user_tz,
                ),
                "body_html": s["body_html"],
                "start_seconds": s["start_seconds"],
                "video_id": vid,
                "video_title": vt if vt != vid else "",
                "channel_name": entry["channel_name"],
                "channel_slug": entry.get("channel_slug", ""),
                "meeting_id": entry.get("meeting_id", ""),
                "story_filename": entry["file"].name,
                "processed_at": _get_timestamp_as_float(entry["meta"].get("processed_at")),
                "content_hash": s.get("content_hash", ""),
                "channel_id": entry["channel_id"],
                "published": published,
                "comment_count": _story_comment_count(entry["file"]),
                "upvotes": entry["upvotes"],
            })
        except Exception as exc:
            logger.warning(f"Skipping corrupted story file {entry['file']}: {exc}")
            continue
    return stories  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Public routes
# ---------------------------------------------------------------------------


@app.route("/")
def index():
    if current_user.is_authenticated:
        return redirect(url_for("serve_feed"))
    return redirect(url_for("login"))


@app.route("/content/")
@app.route("/content/<path:filename>")
def serve_content(filename=""):
    """Serve static files from the content directory (feeds, stories, etc.)."""
    if not filename:
        abort(404)
    # Never expose internal reserved directories (including _users/).
    if filename.startswith("_"):
        abort(404)
    # Guard against path traversal: ensure the resolved target stays inside STORAGE_ROOT.
    safe_root = STORAGE_ROOT.resolve()
    target = (STORAGE_ROOT / filename).resolve()
    if not str(target).startswith(str(safe_root) + os.sep) and target != safe_root:
        abort(404)
    mimetype = "application/rss+xml" if filename.endswith(".xml") else None
    return send_from_directory(STORAGE_ROOT, filename, mimetype=mimetype)


@app.route("/transcript/<channel_slug>/<meeting_id>")
def serve_transcript(channel_slug, meeting_id):
    """Render a transcript as a readable HTML page with per-segment anchors.

    URL fragment ``#t<seconds>`` scrolls to (and highlights) the matching
    segment, e.g. ``/transcript/my_channel/2026-03-14_abc123#t120``.
    """
    import re as _re
    # Guard against path traversal: verify the resolved path stays inside STORAGE_ROOT
    try:
        meeting_dir = (STORAGE_ROOT / channel_slug / meeting_id).resolve()
        meeting_dir.relative_to(STORAGE_ROOT.resolve())
    except (ValueError, OSError):
        abort(404)
    transcript_path = meeting_dir / "transcript.txt"
    if not transcript_path.exists():
        abort(404)

    raw = transcript_path.read_text(encoding="utf-8")
    segments = []
    for line in raw.splitlines():
        m = _re.match(r"^(\d+)s\s+-->\s+(.*)", line)
        if m:
            segments.append({"seconds": int(m.group(1)), "text": m.group(2)})

    # Read video title and ID from metadata.json
    video_title = None
    video_id = None
    meta_path = meeting_dir / "metadata.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
            video_title = meta.get("video_title") or None
            video_id = meta.get("video_id") or None
        except Exception:
            pass
    # Fall back to using meeting_id as video_id (the directory name IS the video_id now)
    if not video_id:
        video_id = meeting_id

    # Read channel name from channel.json written by rebuild_feed
    channel_name = None
    channel_json = STORAGE_ROOT / channel_slug / "channel.json"
    if channel_json.exists():
        try:
            channel_name = json.loads(channel_json.read_text()).get("channel_name")
        except Exception:
            pass

    return render_template(
        "transcript.html",
        channel_slug=channel_slug,
        meeting_id=meeting_id,
        channel_name=channel_name or channel_slug.replace("_", " "),
        video_title=video_title or meeting_id,
        video_id=video_id,
        segments=segments,
    )


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def login():
    if current_user.is_authenticated:
        return redirect(url_for("account"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        remember = bool(request.form.get("remember"))

        user = _find_user_by_email(email)
        if user and check_password_hash(user._data["password_hash"], password):
            if user.is_locked:
                flash("This account has been locked. Contact an administrator.", "error")
            elif not user.is_verified:
                # login_user() below would also refuse an inactive user, but
                # silently — surface why instead of leaving them wondering.
                flash("Please verify your email before logging in. Check your inbox for the link.", "error")
            else:
                login_user(user, remember=remember)
                if not user.channel_ids:
                    flash("Welcome! Choose the channels you'd like to follow below.", "success")
                    return redirect(url_for("account"))
                return redirect(_safe_next(request.args.get("next")))
        else:
            flash("Invalid email or password.", "error")

    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
@limiter.limit("5 per hour")
def register():
    if current_user.is_authenticated:
        return redirect(url_for("account"))

    if request.method == "POST":
        # Honeypot: a field hidden from real users via CSS. Bots that
        # auto-fill every form field trip it. Pretend success without
        # creating an account, writing to disk, or sending email — the
        # goal is to make the bot think it worked and move on, not to
        # burn a real registration's worth of resources confirming it didn't.
        if request.form.get("website", "").strip():
            logger.info("Registration blocked: honeypot field filled")
            return redirect(url_for("verify_email_pending"))

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        name = request.form.get("name", "").strip() or email.split("@")[0]

        if not email or "@" not in email or "." not in email.split("@")[-1]:
            flash("Please enter a valid email address.", "error")
        elif len(password) < 10:
            flash("Password must be at least 10 characters.", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        elif _find_user_by_email(email):
            flash("An account with that email already exists.", "error")
        else:
            # Load config to get base_url for verification emails
            cfg = json.loads(CONFIG_FILE.read_text())
            base_url = cfg.get("base_url", "").strip()
            resend_api_key = cfg.get("resend_api_key", "").strip()

            if not base_url or not resend_api_key:
                flash("Email configuration incomplete. Contact administrator.", "error")
            else:
                user_uuid = str(uuid.uuid4())
                user_dir = USERS_ROOT / user_uuid
                user_dir.mkdir(parents=True, exist_ok=True)

                # Generate verification token
                verification_token = secrets.token_hex(16)

                data = {
                    "name": name,
                    "email": email,
                    "password_hash": generate_password_hash(password),
                    "channels": {},
                    "feed_token": str(uuid.uuid4()),
                    "created_at": now_utc_iso(),
                    "last_accessed": now_utc_iso(),
                    "email_verified": False,
                    "email_verification_token": verification_token,
                    "email_verification_sent_at": now_utc_iso(),
                }
                (user_dir / "user.json").write_text(json.dumps(data, indent=2))
                _index_add(email, user_uuid)

                # Send verification email. The "new user" notification fires
                # on successful *verification* (see verify_email()), not here —
                # anyone can POST to this route with a throwaway address, so
                # notifying at this point just relays spam-bot noise straight
                # to the admin's phone.
                if _send_verification_email(email, verification_token, base_url):
                    flash("Account created! Check your email to verify and activate your account.", "success")
                    return redirect(url_for("verify_email_pending"))
                # Email send failed; delete the account
                shutil.rmtree(user_dir, ignore_errors=True)
                _index_remove(email)
                flash("Failed to send verification email. Please try again.", "error")

    return render_template("register.html")


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


@app.route("/verify-email/pending")
def verify_email_pending():
    """Show pending verification page after registration."""
    return render_template("verify_email_pending.html")


@app.route("/verify-email/expired")
def verify_email_expired():
    """Show expired token page."""
    return render_template("verify_email_expired.html")


@app.route("/verify-email/<token>")
def verify_email(token: str):
    """Verify email address via token link."""
    if not USERS_ROOT.is_dir():
        abort(404)

    # Find user with matching verification token
    user = None
    for user_json in USERS_ROOT.glob("*/user.json"):
        try:
            data = json.loads(user_json.read_text())
            if data.get("email_verification_token") == token:
                user = User(user_json.parent, data)
                break
        except Exception:
            continue

    if not user:
        abort(404)

    # Check if token is expired (24 hours)
    sent_at_str = user._data.get("email_verification_sent_at")
    if sent_at_str:
        try:
            sent_at = datetime.fromisoformat(sent_at_str.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            elapsed = now - sent_at
            if elapsed.total_seconds() > 86400:  # 24 hours
                return redirect(url_for("verify_email_expired"))
        except Exception as exc:
            logger.error(f"Failed to check token expiry: {exc}")

    # Token is valid; mark email as verified
    user._data["email_verified"] = True
    user._data.pop("email_verification_token", None)
    user._data.pop("email_verification_sent_at", None)
    user._save()

    _web_ntfy("TubeNews: new user", f"{user.name} ({user.email}) verified their email.")
    flash("Email verified! Log in to continue.", "success")
    return redirect(url_for("login"))


@app.route("/resend-verification-email", methods=["POST"])
@limiter.limit("3 per hour")
def resend_verification_email():
    """Resend verification email for unverified accounts."""
    email = request.form.get("email", "").strip().lower()

    if not email:
        flash("Please enter your email address.", "error")
        return redirect(url_for("verify_email_expired"))

    # Find user with this email and unverified status
    user = _find_user_by_email(email)
    if not user or user.is_verified:
        # Be vague for security
        flash("If that account exists and is unverified, we've sent a new verification email.", "success")
        return redirect(url_for("verify_email_pending"))

    # Load config
    cfg = json.loads(CONFIG_FILE.read_text())
    base_url = cfg.get("base_url", "").strip()

    if not base_url:
        flash("Email configuration incomplete. Contact administrator.", "error")
        return redirect(url_for("verify_email_expired"))

    # Generate new token and send
    verification_token = secrets.token_hex(16)
    user._data["email_verification_token"] = verification_token
    user._data["email_verification_sent_at"] = now_utc_iso()
    user._save()

    if _send_verification_email(email, verification_token, base_url):
        flash("Verification email sent! Check your inbox.", "success")
        return redirect(url_for("verify_email_pending"))
    flash("Failed to send verification email. Please try again.", "error")
    return redirect(url_for("verify_email_expired"))


@app.route("/feed/<token>.xml")
@app.route("/feed/<token>")
def serve_rss(token: str):
    """Generate and serve a user's RSS feed by secret token — no login required."""
    if not USERS_ROOT.is_dir():
        abort(404)
    for user_json in USERS_ROOT.glob("*/user.json"):
        try:
            data = json.loads(user_json.read_text())
            if data.get("feed_token") == token:
                uid = user_json.parent.name
                xml_bytes = build_user_feed_xml(data, base_url=_base_url(), user_id=uid)
                return Response(xml_bytes, mimetype="application/rss+xml")
        except Exception as exc:
            logger.debug(f"Skipping {user_json.parent.name}: {exc}")
            continue
    abort(404)


@app.route("/feed/<token>.html")
def serve_feed_public(token: str):
    """Render a user's feed page by secret token — no login required."""
    if not USERS_ROOT.is_dir():
        abort(404)
    for user_json in USERS_ROOT.glob("*/user.json"):
        try:
            data = json.loads(user_json.read_text())
            if data.get("feed_token") == token:
                uid = user_json.parent.name
                stories, _ = _get_user_stories(data, uid)
                feed_name = data.get("feed_name") or f"{data['name']}'s TubeNews"
                return render_template("feed.html", stories=stories, feed_name=feed_name,
                                       feed_path=f"/feed/{token}.xml",
                                       body_classes=_prefs_to_classes(data.get("preferences", {})),
                                       page=0, has_more=False)
        except Exception as exc:
            logger.debug(f"Skipping {user_json.parent.name}: {exc}")
            continue
    abort(404)


def _find_story(video_id: str, start_seconds: int) -> dict[str, Any] | None:
    """Locate one story by video ID and segment start, or None.

    Shared by the public article page and the Lobotomy push, so both describe
    the same story the same way. A full scan of ``content/``, like every other
    reader here: the filesystem is the database.
    """
    if not STORAGE_ROOT.is_dir():
        return None
    for channel_dir in [d for d in STORAGE_ROOT.iterdir()
                        if d.is_dir() and d.name != "users" and not d.name.startswith("_")]:
        for meeting_dir in [d for d in channel_dir.iterdir() if d.is_dir()]:
            meta_path = meeting_dir / "metadata.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text())
                if meta.get("video_id") != video_id:
                    continue
                for story_file in meeting_dir.glob("[0-9]*.md"):
                    s = parse_story_file(story_file)
                    if s.get("start_seconds") != start_seconds:
                        continue
                    # A plain dict, not the ParsedStory itself: the channel
                    # fields below belong to serving, not to what
                    # parse_story_file promises to return.
                    story: dict[str, Any] = dict(s)
                    channel_info = _channel_info_for_dir(channel_dir)
                    if channel_info:
                        story["channel_name"] = channel_info.get(
                            "channel_name", channel_dir.name.replace("_", " "))
                        story["channel_id"] = channel_info.get("channel_id", "")
                    story["channel_slug"] = channel_dir.name
                    story["meeting_id"] = meeting_dir.name
                    story["story_filename"] = story_file.name
                    story["story_path"] = story_file
                    story["video_id"] = video_id
                    story["video_title"] = meta.get("video_title", "")
                    return story
            except Exception as exc:
                logger.warning(f"Skipping {meeting_dir}: {exc}")
                continue
    return None


@app.route("/article/<video_id>/<int:start_seconds>")
def serve_article(video_id: str, start_seconds: int):
    """Render a public article page by video_id and start_seconds — no login required."""
    if not STORAGE_ROOT.is_dir():
        abort(404)

    story = _find_story(video_id, start_seconds)
    if story is None:
        abort(404)

    # Load comment count
    comment_file = story["story_path"].parent / f"{story['story_path'].stem}_comments.json"
    story["comment_count"] = 0
    if comment_file.exists():
        try:
            story["comment_count"] = len(json.loads(comment_file.read_text()))
        except Exception:
            story["comment_count"] = 0

    # Render the article template
    return render_template("article.html", story=story)


@app.route("/feed/<token>/podcast.xml")
def serve_podcast_feed(token: str) -> Response:
    """Serve a user's podcast RSS feed by feed token — no login required."""
    if not USERS_ROOT.is_dir():
        abort(404)
    for user_json in USERS_ROOT.glob("*/user.json"):
        try:
            data = json.loads(user_json.read_text(encoding="utf-8"))
            if data.get("feed_token") == token:
                podcast_xml = user_json.parent / "podcast.xml"
                if not podcast_xml.exists():
                    abort(404)
                return Response(podcast_xml.read_bytes(), mimetype="application/rss+xml")
        except Exception:
            continue
    abort(404)


@app.route("/feed/<token>/podcast/<date>.mp3")
def serve_podcast_episode(token: str, date: str) -> Response:
    """Serve a single podcast episode MP3 by feed token and YYYY-MM-DD date."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        abort(400)
    if not USERS_ROOT.is_dir():
        abort(404)
    for user_json in USERS_ROOT.glob("*/user.json"):
        try:
            data = json.loads(user_json.read_text(encoding="utf-8"))
            if data.get("feed_token") == token:
                mp3_path = user_json.parent / "podcast" / f"{date}.mp3"
                if not mp3_path.exists():
                    abort(404)
                return send_file(mp3_path, mimetype="audio/mpeg")
        except Exception:
            continue
    abort(404)


@app.route("/feed")
@login_required
def serve_feed():
    """Render the logged-in user's unread (inbox) stories."""
    if not current_user.channel_ids:
        flash("Subscribe to channels to start reading your feed.", "info")
        return redirect(url_for("account"))
    page = max(0, int(request.args.get("page", 0)))
    read_set = set(current_user._data.get("read_articles", []))
    all_stories, has_more = _get_user_stories(current_user._data, current_user.get_id(),
                                               offset=page * 100, limit=100, lookback_days=365)
    stories = [s for s in all_stories if s.get("content_hash", "") not in read_set]
    read_count = len(all_stories) - len(stories)
    starred_hashes = set(current_user._data.get("starred_articles", []))
    feed_name = current_user._data.get("feed_name") or f"{current_user.name}'s TubeNews"
    counts = _channel_counts(stories)
    user_bundles = _user_bundles(current_user._data)
    bundle_counts = _bundle_counts(stories, user_bundles)
    active_bundle_slug = request.args.get("bundle", "")
    active_channel_id = "" if active_bundle_slug else request.args.get("channel", "")
    if active_bundle_slug:
        bundle_cids = next((set(b["channel_ids"]) for b in user_bundles if b["slug"] == active_bundle_slug), None)
        if bundle_cids is None:
            abort(404)
        stories = [s for s in stories if s["channel_id"] in bundle_cids]
    elif active_channel_id:
        # Show empty (not 404) when the channel exists but has no unread stories
        if active_channel_id not in current_user.channel_ids:
            abort(404)
        stories = [s for s in stories if s["channel_id"] == active_channel_id]
    prefs = current_user._data.get("preferences", {})
    lobotomy_enabled = bool(prefs.get("lobotomy_api_url"))
    return render_template("feed.html", stories=stories, feed_name=feed_name,
                           feed_path=f"/feed/{current_user.feed_token}.xml",
                           read_count=read_count, starred_hashes=starred_hashes,
                           channel_counts=counts, active_channel_id=active_channel_id,
                           bundles=bundle_counts, active_bundle_slug=active_bundle_slug,
                           current_view_url=url_for("serve_feed"),
                           lobotomy_enabled=lobotomy_enabled,
                           page=page, has_more=has_more)


@app.route("/read")
@login_required
def serve_read():
    """Render the logged-in user's read (archived) stories."""
    if not current_user.channel_ids:
        return redirect(url_for("account"))
    page = max(0, int(request.args.get("page", 0)))
    query = request.args.get("q", "").strip()[:200]
    read_set = set(current_user._data.get("read_articles", []))
    if query:
        # Search scans full window without pagination so results aren't split across pages
        all_stories, _ = _get_user_stories(current_user._data, current_user.get_id(),
                                           limit=None, lookback_days=365)
        stories = [s for s in all_stories if s.get("content_hash", "") in read_set]
        q = query.lower()
        stories = [s for s in stories if
                   q in s["title"].lower() or
                   q in s["body_html"].lower() or
                   q in s["channel_name"].lower() or
                   q in s["dateline"].lower()]
        has_more = False
    else:
        all_stories, has_more = _get_user_stories(current_user._data, current_user.get_id(),
                                                   offset=page * 100, limit=100, lookback_days=365)
        stories = [s for s in all_stories if s.get("content_hash", "") in read_set]
    starred_hashes = set(current_user._data.get("starred_articles", []))
    feed_name = current_user._data.get("feed_name") or f"{current_user.name}'s TubeNews"
    counts = _channel_counts(stories)
    user_bundles = _user_bundles(current_user._data)
    bundle_counts = _bundle_counts(stories, user_bundles)
    active_bundle_slug = request.args.get("bundle", "")
    active_channel_id = "" if active_bundle_slug else request.args.get("channel", "")
    if active_bundle_slug:
        bundle_cids = next((set(b["channel_ids"]) for b in user_bundles if b["slug"] == active_bundle_slug), None)
        if bundle_cids is None:
            abort(404)
        stories = [s for s in stories if s["channel_id"] in bundle_cids]
    elif active_channel_id:
        if active_channel_id not in current_user.channel_ids:
            abort(404)
        stories = [s for s in stories if s["channel_id"] == active_channel_id]
    prefs = current_user._data.get("preferences", {})
    lobotomy_enabled = bool(prefs.get("lobotomy_api_url"))
    return render_template("feed.html", stories=stories, feed_name=feed_name,
                           feed_path=f"/feed/{current_user.feed_token}.xml",
                           is_archive=True, query=query, starred_hashes=starred_hashes,
                           channel_counts=counts, active_channel_id=active_channel_id,
                           bundles=bundle_counts, active_bundle_slug=active_bundle_slug,
                           current_view_url=url_for("serve_read"),
                           lobotomy_enabled=lobotomy_enabled,
                           page=page, has_more=has_more)


@app.route("/all")
@login_required
def serve_all():
    """Render all of the logged-in user's stories regardless of read status."""
    if not current_user.channel_ids:
        return redirect(url_for("account"))
    page = max(0, int(request.args.get("page", 0)))
    query = request.args.get("q", "").strip()[:200]
    if query:
        stories, _ = _get_user_stories(current_user._data, current_user.get_id(),
                                        limit=None, lookback_days=365)
        q = query.lower()
        stories = [s for s in stories if
                   q in s["title"].lower() or
                   q in s["body_html"].lower() or
                   q in s["channel_name"].lower() or
                   q in s["dateline"].lower()]
        has_more = False
    else:
        stories, has_more = _get_user_stories(current_user._data, current_user.get_id(),
                                               offset=page * 100, limit=100, lookback_days=365)
    starred_hashes = set(current_user._data.get("starred_articles", []))
    feed_name = current_user._data.get("feed_name") or f"{current_user.name}'s TubeNews"
    counts = _channel_counts(stories)
    user_bundles = _user_bundles(current_user._data)
    bundle_counts = _bundle_counts(stories, user_bundles)
    active_bundle_slug = request.args.get("bundle", "")
    active_channel_id = "" if active_bundle_slug else request.args.get("channel", "")
    if active_bundle_slug:
        bundle_cids = next((set(b["channel_ids"]) for b in user_bundles if b["slug"] == active_bundle_slug), None)
        if bundle_cids is None:
            abort(404)
        stories = [s for s in stories if s["channel_id"] in bundle_cids]
    elif active_channel_id:
        if active_channel_id not in current_user.channel_ids:
            abort(404)
        stories = [s for s in stories if s["channel_id"] == active_channel_id]
    current_view = url_for("serve_all", q=query) if query else url_for("serve_all")
    prefs = current_user._data.get("preferences", {})
    lobotomy_enabled = bool(prefs.get("lobotomy_api_url"))
    return render_template("feed.html", stories=stories, feed_name=feed_name,
                           feed_path=f"/feed/{current_user.feed_token}.xml",
                           is_all=True, query=query, starred_hashes=starred_hashes,
                           channel_counts=counts, active_channel_id=active_channel_id,
                           bundles=bundle_counts, active_bundle_slug=active_bundle_slug,
                           current_view_url=current_view,
                           lobotomy_enabled=lobotomy_enabled,
                           page=page, has_more=has_more)


@app.route("/health")
def health():
    """Report what is deployed and whether the daemon is running it.

    Public and unauthenticated: it exposes a short commit hash and liveness,
    nothing about users or content, and it is only useful if it can be
    reached from outside — checking a deploy by first logging in defeats the
    point. It is the answer to "did both services pick up the new code?",
    which a partial deploy otherwise hides completely.
    """
    web_build = deployed_version()
    daemon = read_daemon_status(STATE_ROOT)
    daemon_build = (daemon.get("version") or {}).get("commit", "unknown")
    # A daemon on a different commit from the web app is the signature of a
    # deploy where only one service was restarted.
    in_step = daemon_build == web_build["commit"] != "unknown"
    healthy = bool(daemon.get("running")) and in_step
    return Response(
        json.dumps({
            "ok": healthy,
            "web": web_build,
            "daemon": daemon,
            "services_in_step": in_step,
        }, indent=2),
        status=200 if healthy else 503,
        mimetype="application/json",
    )


@app.route("/search")
@login_required
def serve_search():
    """Search the archive, including transcripts of meetings with no story.

    Distinct from the box on the feed pages, which substring-matches stories
    already in your feed within a 365-day window. This runs the same engine
    the MCP endpoint uses: AND over bare words and "quoted phrases", the
    whole archive of your subscribed channels, and — the part the feed
    cannot do — the transcripts themselves. A story only exists where your
    focus matched, so anything nobody subscribed to was read and discarded;
    transcript search is the only way back to it.

    Scoped exactly as the feed is: subscribed channels, and stories
    attributed to this user or to nobody in particular.
    """
    query = request.args.get("q", "").strip()[:200]
    corpus = request.args.get("in", "stories")
    if corpus not in ("stories", "transcripts"):
        corpus = "stories"
    allowed = set(current_user.channel_ids)

    story_hits: list = []
    transcript_hits: list = []
    if query and allowed:
        if corpus == "transcripts":
            transcript_hits = tn_search.search_transcripts(
                STORAGE_ROOT, query, limit=50, allowed_channel_ids=allowed)
        else:
            story_hits = tn_search.search_stories(
                STORAGE_ROOT, query, limit=50, allowed_channel_ids=allowed,
                user_id=current_user.get_id())

    # Relative URLs: these links stay inside the site, so no base_url.
    return render_template(
        "search.html",
        query=query,
        corpus=corpus,
        stories=[h.as_dict("") for h in story_hits],
        transcripts=[h.as_dict("") for h in transcript_hits],
        has_channels=bool(allowed),
        body_classes=_prefs_to_classes(current_user._data.get("preferences", {})),
    )


@app.route("/starred")
@login_required
def serve_starred():
    """Render the logged-in user's starred stories."""
    if not current_user.channel_ids:
        return redirect(url_for("account"))
    starred_set = set(current_user._data.get("starred_articles", []))
    all_stories, _ = _get_user_stories(current_user._data, current_user.get_id(),
                                        limit=None, lookback_days=365)
    stories = [s for s in all_stories if s.get("content_hash", "") in starred_set]
    feed_name = current_user._data.get("feed_name") or f"{current_user.name}'s TubeNews"
    counts = _channel_counts(stories)
    user_bundles = _user_bundles(current_user._data)
    bundle_counts = _bundle_counts(stories, user_bundles)
    active_bundle_slug = request.args.get("bundle", "")
    active_channel_id = "" if active_bundle_slug else request.args.get("channel", "")
    if active_bundle_slug:
        bundle_cids = next((set(b["channel_ids"]) for b in user_bundles if b["slug"] == active_bundle_slug), None)
        if bundle_cids is None:
            abort(404)
        stories = [s for s in stories if s["channel_id"] in bundle_cids]
    elif active_channel_id:
        if not any(s["channel_id"] == active_channel_id for s in stories):
            abort(404)
        stories = [s for s in stories if s["channel_id"] == active_channel_id]
    prefs = current_user._data.get("preferences", {})
    lobotomy_enabled = bool(prefs.get("lobotomy_api_url"))
    return render_template("feed.html", stories=stories, feed_name=feed_name,
                           feed_path=f"/feed/{current_user.feed_token}.xml",
                           is_starred=True, starred_hashes=starred_set,
                           channel_counts=counts, active_channel_id=active_channel_id,
                           bundles=bundle_counts, active_bundle_slug=active_bundle_slug,
                           current_view_url=url_for("serve_starred"),
                           lobotomy_enabled=lobotomy_enabled,
                           page=0, has_more=False)


@app.route("/popular")
@login_required
def serve_popular():
    """Render the most upvoted stories across all channels (unread only)."""
    stories = _get_popular_stories(current_user._data, current_user.get_id())
    starred_hashes = set(current_user._data.get("starred_articles", []))
    counts = _channel_counts(stories)
    active_channel_id = request.args.get("channel", "")
    if active_channel_id:
        stories = [s for s in stories if s["channel_id"] == active_channel_id]
        if not stories:
            abort(404)
    prefs = current_user._data.get("preferences", {})
    lobotomy_enabled = bool(prefs.get("lobotomy_api_url"))
    return render_template("feed.html", stories=stories, feed_name="Popular",
                           read_count=0, starred_hashes=starred_hashes,
                           channel_counts=counts, active_channel_id=active_channel_id,
                           is_popular=True, current_view_url=url_for("serve_popular"),
                           hide_subscribe_on_current_channel=False,
                           lobotomy_enabled=lobotomy_enabled,
                           page=0, has_more=False)


@app.route("/channel/<channel_id>")
@login_required
def channel_feed(channel_id: str):
    """Browse all stories for a single configured channel — no time cutoff."""
    channels = _load_channels()
    if not any(ch["channel_id"] == channel_id for ch in channels):
        abort(404)
    user_tz = current_user.preferences.get("timezone", "UTC") if hasattr(current_user, "preferences") else "UTC"
    channel_name, stories = _get_channel_stories(channel_id, user_tz)
    display_name = channel_name or next(
        (ch["channel_name"] for ch in channels if ch["channel_id"] == channel_id), channel_id
    )
    archive_dir = _find_archive_dir_for_channel(channel_id)
    feed_path = f"/content/{archive_dir.name}/rss.xml" if archive_dir else None
    return render_template("feed.html", stories=stories, feed_name=display_name,
                           feed_path=feed_path, channel_id=channel_id,
                           page=0, has_more=False)


# ---------------------------------------------------------------------------
# Account self-service routes
# ---------------------------------------------------------------------------


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    """User profile: subscriptions, display preferences, account info, and credentials."""
    channels = sorted(_load_channels(), key=lambda ch: ch.get("channel_name", "").lower())

    if request.method == "POST":
        action = request.form.get("action", "")

        if action == "prefs":
            error = _save_user_preferences(current_user, request.form)
            if error:
                flash(error, "error")
            else:
                flash("Display preferences saved.", "success")
            return redirect(url_for("account"))

        if action == "info":
            current_pw = request.form.get("current_password", "")
            error = _save_user_info(current_user, request.form, require_password=True,
                                    current_pw_from_form=current_pw)
            if error:
                flash(error, "error")
            else:
                flash("Account info updated.", "success")
            return redirect(url_for("account"))

        # Default: subscription save
        _save_user_subscriptions(current_user, request.form, channels)
        flash("Subscriptions updated.", "success")
        return redirect(url_for("account"))

    # GET: mark all channels as seen so the nav badge clears on this page load.
    current_user._data["seen_channel_ids"] = [ch["channel_id"] for ch in channels]
    current_user._save()

    prefs = current_user._data.get("preferences", {})
    return render_template(
        "user_edit.html",
        is_own_profile=True,
        user=current_user,
        channels=channels,
        subscribed=set(current_user.channel_ids),
        channel_focus=current_user._data.get("channels", {}),
        rss_url=_rss_url(current_user.feed_token),
        feed_url=_feed_url(current_user.feed_token) if current_user.channel_ids else None,
        prefs=prefs,
        bundles=_user_bundles(current_user._data),
        info_action=url_for("account"),
        subscriptions_action=url_for("account"),
        bundles_action=url_for("account_bundles"),
        prefs_action=url_for("account"),
        password_action=url_for("account_password"),
        rotate_token_action=url_for("account_rotate_token"),
        delete_action=url_for("account_delete"),
        api_keys=apikeys.list_keys(current_user._data),
        api_key_scope_all=apikeys.SCOPE_ALL,
        mcp_url=(_base_url() or "") + "/mcp",
    )


@app.route("/account/bundles", methods=["POST"])
@login_required
def account_bundles():
    """Save the user's channel bundles from the account page form."""
    bundle_count = int(request.form.get("bundle_count", "0") or "0")
    valid_ids = set(current_user.channel_ids)
    bundles: list[dict] = []
    for i in range(min(bundle_count, 20)):
        name = request.form.get(f"bundle_name_{i}", "").strip()[:100]
        if not name:
            continue  # empty name = delete this bundle
        channel_ids = [cid for cid in request.form.getlist(f"bundle_channels_{i}") if cid in valid_ids]
        bundles.append({"name": name, "channel_ids": channel_ids})
    new_name = request.form.get("new_bundle_name", "").strip()[:100]
    if new_name:
        new_channels = [cid for cid in request.form.getlist("new_bundle_channels") if cid in valid_ids]
        bundles.append({"name": new_name, "channel_ids": new_channels})
    current_user._data["bundles"] = bundles
    current_user._save()
    flash("Bundles saved.", "success")
    return redirect(url_for("account"))


@app.route("/account/password", methods=["POST"])
@login_required
def account_password():
    """Change the logged-in user's own password."""
    current_pw = request.form.get("current_password", "")
    new_pw = request.form.get("new_password", "")
    if not current_pw or not new_pw:
        flash("Both current and new passwords are required.", "error")
        return redirect(url_for("account"))
    if not check_password_hash(current_user._data["password_hash"], current_pw):
        flash("Current password is incorrect.", "error")
        return redirect(url_for("account"))
    if len(new_pw) < 10:
        flash("New password must be at least 10 characters.", "error")
        return redirect(url_for("account"))
    current_user._data["password_hash"] = generate_password_hash(new_pw)
    current_user._save()
    flash("Password updated.", "success")
    return redirect(url_for("account"))


@app.route("/account/rotate-token", methods=["POST"])
@login_required
def account_rotate_token():
    """Issue a new feed token for the logged-in user; invalidates old RSS/feed URLs."""
    current_user._data["feed_token"] = str(uuid.uuid4())
    current_user._save()
    flash("Feed token rotated. Your old RSS and feed URLs are now invalid.", "success")
    return redirect(url_for("account"))


@app.route("/account/api-keys", methods=["POST"])
@login_required
@limiter.limit("20 per hour")
def account_create_api_key():
    """Mint an MCP API key for the logged-in user.

    The plaintext is flashed once and never stored, so it cannot be shown
    again. That is the point: a store able to redisplay a key is one that
    hands over every key at once if it is ever read.
    """
    # The wide scope is admin-only at creation, and re-checked on every
    # request, so neither a crafted form post nor a later demotion grants it.
    scope = (apikeys.SCOPE_ALL
             if request.form.get("scope") == apikeys.SCOPE_ALL and current_user.is_admin
             else apikeys.SCOPE_SUBSCRIBED)
    created = apikeys.add_key(current_user._data, request.form.get("label", ""), scope)
    if created is None:
        flash(f"You already have {apikeys._MAX_KEYS_PER_USER} active keys — "
              "revoke one before creating another.", "error")
        return redirect(url_for("account"))
    record, secret = created
    current_user._save()
    logger.info("API key %s created for %s (scope=%s)",
                record["id"], current_user.email, apikeys.key_scope(record))
    flash(f"New API key \u201c{record['label']}\u201d: {secret} — copy it now, "
          "it will not be shown again.", "success")
    return redirect(url_for("account"))


@app.route("/account/api-keys/<key_id>/revoke", methods=["POST"])
@login_required
def account_revoke_api_key(key_id: str):
    """Revoke one of the logged-in user's own keys."""
    if apikeys.revoke_key(current_user._data, key_id):
        current_user._save()
        flash("API key revoked.", "success")
    else:
        flash("No such active API key.", "error")
    return redirect(url_for("account"))


@app.route("/admin/users/<user_id>/api-keys/<key_id>/revoke", methods=["POST"])
@login_required
@admin_required
def admin_revoke_api_key(user_id: str, key_id: str):
    """Revoke any user's key — the lever for shutting down a misbehaving agent."""
    user = _find_user_by_id(user_id)
    if user is None:
        abort(404)
    if apikeys.revoke_key(user._data, key_id):
        user._save()
        logger.warning("Admin revoked API key %s for user %s (%s)",
                       key_id, user_id, user.email)
        flash(f"Revoked an API key for {user.email}.", "success")
    else:
        flash("No such active API key.", "error")
    return redirect(request.referrer or url_for("admin_users"))


@app.route("/account/delete", methods=["POST"])
@login_required
def account_delete():
    """Delete the logged-in user's own account."""
    current_pw = request.form.get("current_password", "")
    confirm_email = request.form.get("confirm_email", "").strip().lower()
    if not check_password_hash(current_user._data["password_hash"], current_pw):
        flash("Current password is incorrect.", "error")
        return redirect(url_for("account"))
    if confirm_email != current_user.email:
        flash("Email confirmation did not match — account not deleted.", "error")
        return redirect(url_for("account"))
    deleted_email = current_user.email
    uid = current_user.get_id()
    user_dir = USERS_ROOT / uid
    logout_user()
    _index_remove(deleted_email)
    shutil.rmtree(user_dir, ignore_errors=True)
    flash("Your account has been deleted.", "success")
    return redirect(url_for("login"))


@app.route("/account/mark-read", methods=["POST"])
@login_required
def account_mark_read():
    """Mark a story as read (add content_hash to read_articles). Returns JSON."""
    content_hash = request.form.get("content_hash", "").strip()
    if not content_hash:
        return jsonify({"ok": False, "error": "missing content_hash"}), 400
    read_set = set(current_user._data.get("read_articles", []))
    read_set.add(content_hash)
    current_user._data["read_articles"] = sorted(read_set)
    current_user._save()
    return jsonify({"ok": True})


@app.route("/account/mark-unread", methods=["POST"])
@login_required
def account_mark_unread():
    """Mark a story as unread (remove content_hash from read_articles). Returns JSON."""
    content_hash = request.form.get("content_hash", "").strip()
    if not content_hash:
        return jsonify({"ok": False, "error": "missing content_hash"}), 400
    read_set = set(current_user._data.get("read_articles", []))
    read_set.discard(content_hash)
    current_user._data["read_articles"] = sorted(read_set)
    current_user._save()
    return jsonify({"ok": True})


@app.route("/account/mark-all-read", methods=["POST"])
@login_required
def account_mark_all_read():
    """Mark all of the user's current stories as read, then redirect to /feed.

    If a ``bundle_slug`` form field is present, only stories from that bundle's
    channels are marked.  If a ``channel_id`` form field is present, only
    stories from that channel are marked.  The redirect preserves the filter.
    """
    bundle_slug = request.form.get("bundle_slug", "").strip()
    channel_id = request.form.get("channel_id", "").strip()
    all_stories, _ = _get_user_stories(current_user._data, current_user.get_id(), limit=None)
    if bundle_slug:
        bundle_cids = next(
            (set(b["channel_ids"]) for b in _user_bundles(current_user._data) if b["slug"] == bundle_slug), set()
        )
        all_stories = [s for s in all_stories if s.get("channel_id") in bundle_cids]
    elif channel_id:
        all_stories = [s for s in all_stories if s.get("channel_id") == channel_id]
    read_set = set(current_user._data.get("read_articles", []))
    for s in all_stories:
        h = s.get("content_hash", "")
        if h:
            read_set.add(h)
    current_user._data["read_articles"] = sorted(read_set)
    current_user._save()
    if bundle_slug:
        return redirect(url_for("serve_feed") + f"?bundle={bundle_slug}")
    if channel_id:
        return redirect(url_for("serve_feed") + f"?channel={channel_id}")
    return redirect(url_for("serve_feed"))


@app.route("/account/mark-all-unread", methods=["POST"])
@login_required
def account_mark_all_unread():
    """Clear all read articles, then redirect to the inbox.

    If a ``bundle_slug`` form field is present, only stories from that bundle's
    channels are unmarked.  If a ``channel_id`` form field is present, only
    stories from that channel are unmarked.  The redirect preserves the filter.
    """
    bundle_slug = request.form.get("bundle_slug", "").strip()
    channel_id = request.form.get("channel_id", "").strip()
    if bundle_slug:
        bundle_cids = next(
            (set(b["channel_ids"]) for b in _user_bundles(current_user._data) if b["slug"] == bundle_slug), set()
        )
        bundle_hashes = {
            s["content_hash"]
            for s in _get_user_stories(current_user._data, current_user.get_id(), limit=None)[0]
            if s.get("channel_id") in bundle_cids and s.get("content_hash")
        }
        read_set = set(current_user._data.get("read_articles", []))
        read_set -= bundle_hashes
        current_user._data["read_articles"] = sorted(read_set)
    elif channel_id:
        channel_hashes = {
            s["content_hash"]
            for s in _get_user_stories(current_user._data, current_user.get_id(), limit=None)[0]
            if s.get("channel_id") == channel_id and s.get("content_hash")
        }
        read_set = set(current_user._data.get("read_articles", []))
        read_set -= channel_hashes
        current_user._data["read_articles"] = sorted(read_set)
    else:
        current_user._data["read_articles"] = []
    current_user._save()
    if bundle_slug:
        return redirect(url_for("serve_feed") + f"?bundle={bundle_slug}")
    if channel_id:
        return redirect(url_for("serve_feed") + f"?channel={channel_id}")
    return redirect(url_for("serve_feed"))


@app.route("/account/mark-starred", methods=["POST"])
@login_required
def account_mark_starred():
    """Star a story (add content_hash to starred_articles). Returns JSON."""
    content_hash = request.form.get("content_hash", "").strip()
    if not content_hash:
        return jsonify({"ok": False, "error": "missing content_hash"}), 400
    starred_set = set(current_user._data.get("starred_articles", []))
    starred_set.add(content_hash)
    current_user._data["starred_articles"] = sorted(starred_set)
    current_user._save()
    return jsonify({"ok": True})


@app.route("/account/mark-unstarred", methods=["POST"])
@login_required
def account_mark_unstarred():
    """Unstar a story (remove content_hash from starred_articles). Returns JSON."""
    content_hash = request.form.get("content_hash", "").strip()
    if not content_hash:
        return jsonify({"ok": False, "error": "missing content_hash"}), 400
    starred_set = set(current_user._data.get("starred_articles", []))
    starred_set.discard(content_hash)
    current_user._data["starred_articles"] = sorted(starred_set)
    current_user._save()
    return jsonify({"ok": True})


@app.route("/account/subscribe", methods=["POST"])
@csrf.exempt
@login_required
def subscribe_channel():
    """Subscribe user to a channel (AJAX endpoint for Popular view)."""
    channel_id = request.form.get("channel_id", "").strip()
    if not channel_id:
        return jsonify({"ok": False, "error": "missing channel_id"}), 400

    # Check if channel exists
    channels = _load_channels()
    channel = next((ch for ch in channels if ch.get("channel_id") == channel_id), None)
    if not channel:
        return jsonify({"ok": False, "error": "channel not found"}), 404

    # Check if already subscribed
    if channel_id in current_user.channel_ids:
        return jsonify({"ok": True})  # Already subscribed, treat as success

    # Add to subscriptions
    current_user._data.setdefault("channels", {})[channel_id] = {"focus": ""}
    current_user._save()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Comment routes
# ---------------------------------------------------------------------------


@app.route("/comments/<channel_slug>/<meeting_id>/<basename>")
@login_required
def get_story_comments(channel_slug: str, meeting_id: str, basename: str):
    """Return the comment list for a story as JSON.

    User names are resolved lazily: if a commenter's account has been deleted,
    their stored user_id will no longer resolve and the name shows as
    'Deleted User' without any modification to the comment file.
    """
    if (not _SAFE_SLUG_RE.match(channel_slug) or
            not _SAFE_SLUG_RE.match(meeting_id) or
            not _SAFE_SLUG_RE.match(basename)):
        abort(400)
    comment_path = STORAGE_ROOT / channel_slug / meeting_id / f"{basename}_comments.json"
    if not comment_path.exists():
        return jsonify([])
    try:
        comments = json.loads(comment_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error(f"Failed to read comment file {comment_path}: {exc}")
        return jsonify([])
    name_cache: dict[str, str] = {}
    my_id = current_user.get_id()
    result = []
    for i, c in enumerate(comments):
        uid = c.get("user_id", "")
        if uid not in name_cache:
            try:
                upath = USERS_ROOT / uid / "user.json"
                name_cache[uid] = (json.loads(upath.read_text()).get("name", "Deleted User")
                                   if upath.exists() else "Deleted User")
            except Exception:
                name_cache[uid] = "Deleted User"
        entry: dict = {
            "idx": i,
            "user_name": name_cache[uid],
            "is_mine": uid == my_id,
            "posted_at": c.get("posted_at", 0.0),
            "body": c.get("body", ""),
        }
        if "edited_at" in c:
            entry["edited_at"] = c["edited_at"]
        result.append(entry)
    return jsonify(result)


@app.route("/comment", methods=["POST"])
@login_required
@limiter.limit("10 per minute")
def post_comment():
    """Append a comment to a story's comment file. Returns JSON."""
    channel_slug = request.form.get("channel_slug", "").strip()
    meeting_id = request.form.get("meeting_id", "").strip()
    filename = request.form.get("filename", "").strip()
    body = request.form.get("body", "").strip()[:2000]
    if (not _SAFE_SLUG_RE.match(channel_slug) or
            not _SAFE_SLUG_RE.match(meeting_id) or
            not _STORY_FILE_RE.match(filename)):
        abort(400)
    if not body:
        return jsonify({"ok": False, "error": "Comment cannot be empty."}), 400
    basename = filename[:-3]
    comment_path = STORAGE_ROOT / channel_slug / meeting_id / f"{basename}_comments.json"
    if not comment_path.parent.is_dir():
        abort(404)
    new_comment = {
        "user_id": current_user.get_id(),
        "user_name": current_user.name,
        "posted_at": time.time(),
        "body": body,
    }
    try:
        existing = json.loads(comment_path.read_text(encoding="utf-8")) if comment_path.exists() else []
    except Exception as exc:
        logger.error(f"Failed to read comment file {comment_path}: {exc}")
        return jsonify({"ok": False, "error": "Failed to read comments. Please try again."}), 500
    existing.append(new_comment)
    tmp = comment_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    tmp.rename(comment_path)
    return jsonify({"ok": True, "count": len(existing)})


@app.route("/comment/delete", methods=["POST"])
@login_required
def comment_delete():
    """Delete a comment. Allowed for the comment owner or any admin."""
    channel_slug = request.form.get("channel_slug", "").strip()
    meeting_id   = request.form.get("meeting_id",   "").strip()
    filename     = request.form.get("filename",      "").strip()
    try:
        idx = int(request.form.get("idx", ""))
    except (ValueError, TypeError):
        abort(400)
    if (not _SAFE_SLUG_RE.match(channel_slug) or
            not _SAFE_SLUG_RE.match(meeting_id) or
            not _STORY_FILE_RE.match(filename)):
        abort(400)
    basename = filename[:-3]
    comment_path = STORAGE_ROOT / channel_slug / meeting_id / f"{basename}_comments.json"
    if not comment_path.exists():
        abort(404)
    try:
        comments = json.loads(comment_path.read_text(encoding="utf-8"))
    except Exception:
        abort(500)
    if idx < 0 or idx >= len(comments):
        abort(400)
    my_id = current_user.get_id()
    if comments[idx].get("user_id") != my_id and not current_user.is_admin:
        abort(403)
    del comments[idx]
    tmp = comment_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(comments, indent=2), encoding="utf-8")
    tmp.rename(comment_path)
    return jsonify({"ok": True})


@app.route("/comment/edit", methods=["POST"])
@login_required
def comment_edit():
    """Edit a comment body. Allowed only for the comment owner."""
    channel_slug = request.form.get("channel_slug", "").strip()
    meeting_id   = request.form.get("meeting_id",   "").strip()
    filename     = request.form.get("filename",      "").strip()
    body         = request.form.get("body",          "").strip()[:2000]
    try:
        idx = int(request.form.get("idx", ""))
    except (ValueError, TypeError):
        abort(400)
    if (not _SAFE_SLUG_RE.match(channel_slug) or
            not _SAFE_SLUG_RE.match(meeting_id) or
            not _STORY_FILE_RE.match(filename)):
        abort(400)
    if not body:
        return jsonify({"ok": False, "error": "Comment cannot be empty."}), 400
    basename = filename[:-3]
    comment_path = STORAGE_ROOT / channel_slug / meeting_id / f"{basename}_comments.json"
    if not comment_path.exists():
        abort(404)
    try:
        comments = json.loads(comment_path.read_text(encoding="utf-8"))
    except Exception:
        abort(500)
    if idx < 0 or idx >= len(comments):
        abort(400)
    if comments[idx].get("user_id") != current_user.get_id():
        abort(403)
    comments[idx]["body"] = body
    comments[idx]["edited_at"] = time.time()
    tmp = comment_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(comments, indent=2), encoding="utf-8")
    tmp.rename(comment_path)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Voting system (thumbs up/down)
# ---------------------------------------------------------------------------


def _get_story_votes(story_path: Path) -> dict:
    """Load vote data for a story. Returns {counts: {up: int, down: int}, votes: {up: [...], down: [...]}}."""
    votes_path = story_path.with_suffix(".votes.json")
    if not votes_path.exists():
        return {"counts": {"up": 0, "down": 0}, "votes": {"up": [], "down": []}}
    try:
        return json.loads(votes_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error(f"Failed to read votes {votes_path}: {exc}")
        return {"counts": {"up": 0, "down": 0}, "votes": {"up": [], "down": []}}


def _save_story_votes(story_path: Path, votes: dict) -> None:
    """Save vote data for a story. Uses atomic write."""
    votes_path = story_path.with_suffix(".votes.json")
    tmp = votes_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(votes, indent=2), encoding="utf-8")
    tmp.rename(votes_path)


def _get_voter_id() -> str:
    """Get voter identifier: user_id if logged in, else session-based cookie."""
    if current_user.is_authenticated:
        return current_user.get_id()
    # For anonymous users, use session cookie as voter ID
    voter_id = session.get("vote_session_id")
    if not voter_id:
        voter_id = f"anon-{uuid.uuid4().hex[:16]}"
        session["vote_session_id"] = voter_id
    return voter_id


@app.route("/votes/<channel_slug>/<meeting_id>/<basename>")
@csrf.exempt
def get_votes(channel_slug: str, meeting_id: str, basename: str):
    """Get vote counts and current user's vote for a story."""
    # Validate slugs are safe (basic sanity check)
    # Channel slug must start with alphanumeric; meeting_id (video ID) can start with hyphen
    if not (_SAFE_SLUG_RE.match(channel_slug) and _VIDEO_ID_RE.match(meeting_id)):
        abort(400)

    # The real validation: the story file must actually exist
    story_path = STORAGE_ROOT / channel_slug / meeting_id / f"{basename}.md"
    if not story_path.exists():
        abort(404)

    votes = _get_story_votes(story_path)
    voter_id = _get_voter_id()

    # Determine this user's vote (if any)
    user_vote = None
    if voter_id in votes["votes"].get("up", []):
        user_vote = "up"
    elif voter_id in votes["votes"].get("down", []):
        user_vote = "down"

    return jsonify({
        "up": votes["counts"]["up"],
        "down": votes["counts"]["down"],
        "user_vote": user_vote
    })


@app.route("/vote/<channel_slug>/<meeting_id>/<basename>/<direction>", methods=["POST"])
@csrf.exempt
def post_vote(channel_slug: str, meeting_id: str, basename: str, direction: str):
    """Cast or toggle a vote (up or down) on a story."""
    if direction not in ["up", "down"]:
        abort(400)

    # Validate slugs are safe (basic sanity check)
    # Channel slug must start with alphanumeric; meeting_id (video ID) can start with hyphen
    if not (_SAFE_SLUG_RE.match(channel_slug) and _VIDEO_ID_RE.match(meeting_id)):
        abort(400)

    # The real validation: the story file must actually exist
    story_path = STORAGE_ROOT / channel_slug / meeting_id / f"{basename}.md"
    if not story_path.exists():
        abort(404)

    voter_id = _get_voter_id()
    votes = _get_story_votes(story_path)

    # Ensure vote lists exist
    if "up" not in votes["votes"]:
        votes["votes"]["up"] = []
    if "down" not in votes["votes"]:
        votes["votes"]["down"] = []

    # Determine new vote state
    other_direction = "down" if direction == "up" else "up"

    if voter_id in votes["votes"][direction]:
        # Already voted this way: toggle OFF
        votes["votes"][direction].remove(voter_id)
    else:
        # Not voted this way yet
        # Remove from opposite direction if present
        if voter_id in votes["votes"][other_direction]:
            votes["votes"][other_direction].remove(voter_id)
        # Add to requested direction
        votes["votes"][direction].append(voter_id)

    # Recalculate counts
    votes["counts"]["up"] = len(votes["votes"]["up"])
    votes["counts"]["down"] = len(votes["votes"]["down"])

    # Save
    _save_story_votes(story_path, votes)

    # Determine user's current vote
    user_vote = None
    if voter_id in votes["votes"]["up"]:
        user_vote = "up"
    elif voter_id in votes["votes"]["down"]:
        user_vote = "down"

    return jsonify({
        "ok": True,
        "up": votes["counts"]["up"],
        "down": votes["counts"]["down"],
        "user_vote": user_vote
    })


# ---------------------------------------------------------------------------
# Admin routes
# ---------------------------------------------------------------------------


@app.route("/admin")
@login_required
@admin_required
def admin_users():
    channels = _load_channels()
    channel_names = {ch["channel_id"]: ch["channel_name"] for ch in channels}
    return render_template("admin_users.html", users=_all_users(),
                           channel_names=channel_names,
                           active_api_keys=apikeys.active_keys)


@app.route("/admin/user/<uid>")
@login_required
@admin_required
def admin_user(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    channels = sorted(_load_channels(), key=lambda ch: ch.get("channel_name", "").lower())
    # Clear the unseen-channel nav badge when an admin views their own profile,
    # since the subscriptions section shows all configured channels.
    if user.get_id() == current_user.get_id():
        user._data["seen_channel_ids"] = [ch["channel_id"] for ch in channels]
        user._save()
    return render_template(
        "user_edit.html",
        is_own_profile=False,
        user=user,
        channels=channels,
        subscribed=set(user.channel_ids),
        channel_focus=user._data.get("channels", {}),
        rss_url=_rss_url(user.feed_token),
        feed_url=_feed_url(user.feed_token),
        bundles=_user_bundles(user._data),
        info_action=url_for("admin_user_info", uid=user.get_id()),
        subscriptions_action=url_for("admin_user_subscriptions", uid=user.get_id()),
        bundles_action=url_for("admin_user_bundles", uid=user.get_id()),
        prefs_action=url_for("admin_user_prefs", uid=user.get_id()),
        password_action=url_for("admin_user_password", uid=user.get_id()),
        delete_action=url_for("admin_user_delete", uid=user.get_id()),
    )


@app.route("/admin/user/<uid>/info", methods=["POST"])
@login_required
@admin_required
def admin_user_info(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    error = _save_user_info(user, request.form, require_password=False)
    if error:
        flash(error, "error")
    else:
        user._data["feed_name"] = request.form.get("feed_name", "").strip()
        user._save()
        flash("User info updated.", "success")
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/subscriptions", methods=["POST"])
@login_required
@admin_required
def admin_user_subscriptions(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    channels = _load_channels()
    _save_user_subscriptions(user, request.form, channels)
    flash("Subscriptions updated.", "success")
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/password", methods=["POST"])
@login_required
@admin_required
def admin_user_password(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    new_pw = request.form.get("new_password", "")
    if len(new_pw) < 10:
        flash("Password must be at least 10 characters.", "error")
        return redirect(url_for("admin_user", uid=uid))
    user._data["password_hash"] = generate_password_hash(new_pw)
    user._save()
    flash("Password updated.", "success")
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/prefs", methods=["POST"])
@login_required
@admin_required
def admin_user_prefs(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    error = _save_user_preferences(user, request.form)
    if error:
        flash(error, "error")
    else:
        flash("Display preferences updated.", "success")
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/lock", methods=["POST"])
@login_required
@admin_required
def admin_user_lock(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    if user.email == current_user.email:
        flash("You cannot lock your own account.", "error")
        return redirect(url_for("admin_user", uid=uid))
    user._data["locked"] = not user.is_locked
    user._save()
    flash(f"Account {'locked' if user._data['locked'] else 'unlocked'}.", "success")
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/promote", methods=["POST"])
@login_required
@admin_required
def admin_user_promote(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    if user.email == current_user.email:
        flash("You cannot change your own admin status.", "error")
        return redirect(url_for("admin_user", uid=uid))
    cfg = _load_config()
    admin_users = [e.strip().lower() for e in cfg.get("admin_users", [])]
    if user.email in admin_users:
        admin_users.remove(user.email)
        flash(f"Admin access revoked for {user.email}.", "success")
    else:
        admin_users.append(user.email)
        flash(f"{user.email} is now an admin.", "success")
    cfg["admin_users"] = admin_users
    tmp = CONFIG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    tmp.replace(CONFIG_FILE)
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/rotate-token", methods=["POST"])
@login_required
@admin_required
def admin_rotate_token(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    user._data["feed_token"] = str(uuid.uuid4())
    user._save()
    flash("Feed token rotated. The old RSS URL is now invalid.", "success")
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/bundles", methods=["POST"])
@login_required
@admin_required
def admin_user_bundles(uid: str):
    """Save channel bundles for the target user."""
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    bundle_count = int(request.form.get("bundle_count", "0") or "0")
    valid_ids = set(user.channel_ids)
    bundles: list[dict] = []
    for i in range(min(bundle_count, 20)):
        name = request.form.get(f"bundle_name_{i}", "").strip()[:100]
        if not name:
            continue
        channel_ids = [cid for cid in request.form.getlist(f"bundle_channels_{i}") if cid in valid_ids]
        bundles.append({"name": name, "channel_ids": channel_ids})
    new_name = request.form.get("new_bundle_name", "").strip()[:100]
    if new_name:
        new_channels = [cid for cid in request.form.getlist("new_bundle_channels") if cid in valid_ids]
        bundles.append({"name": new_name, "channel_ids": new_channels})
    user._data["bundles"] = bundles
    user._save()
    flash("Bundles saved.", "success")
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/delete", methods=["POST"])
@login_required
@admin_required
def admin_user_delete(uid: str):
    user = _find_user_by_id(uid)
    if not user:
        abort(404)
    if user.email == current_user.email:
        flash("You cannot delete your own account.", "error")
        return redirect(url_for("admin_user", uid=uid))
    confirm = request.form.get("confirm_email", "").strip().lower()
    if confirm != user.email:
        flash("Email confirmation did not match — account not deleted.", "error")
        return redirect(url_for("admin_user", uid=uid))
    deleted_email = user.email
    _index_remove(deleted_email)
    shutil.rmtree(user._dir, ignore_errors=True)
    _web_ntfy("TubeNews: user deleted", f"{current_user.email} deleted account for {deleted_email}.")
    flash(f"Account for {deleted_email} deleted.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/bulk-delete", methods=["POST"])
@login_required
@admin_required
def admin_users_bulk_delete():
    """Delete several accounts at once — e.g. a batch of spam/bot registrations.

    Unlike the single-account delete route this has no per-account email
    confirmation (typing dozens of addresses defeats the point of "bulk"); the
    guard instead is that only admins can reach this route at all, plus the
    browser-side confirm() dialog before the form submits.
    """
    uids = request.form.getlist("uids")
    deleted: list[str] = []
    skipped_self = False
    for uid in uids:
        user = _find_user_by_id(uid)
        if not user:
            continue
        if user.email == current_user.email:
            skipped_self = True
            continue
        deleted_email = user.email
        _index_remove(deleted_email)
        shutil.rmtree(user._dir, ignore_errors=True)
        deleted.append(deleted_email)

    if deleted:
        _web_ntfy(
            "TubeNews: bulk user delete",
            f"{current_user.email} deleted {len(deleted)} account(s): {', '.join(deleted[:20])}"
            + (f" (+{len(deleted) - 20} more)" if len(deleted) > 20 else ""),
        )
        flash(f"Deleted {len(deleted)} account(s).", "success")
    elif not skipped_self:
        flash("No accounts selected.", "error")
    if skipped_self:
        flash("Skipped your own account.", "info")
    return redirect(url_for("admin_users"))


# ---------------------------------------------------------------------------
# Admin feed routes
# ---------------------------------------------------------------------------


@app.route("/admin/users/add", methods=["POST"])
@login_required
@admin_required
def admin_user_add():
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")

    if not name:
        flash("Name is required.", "error")
    elif not email or "@" not in email or "." not in email.split("@")[-1]:
        flash("Please enter a valid email address.", "error")
    elif len(password) < 10:
        flash("Password must be at least 10 characters.", "error")
    elif _find_user_by_email(email):
        flash(f"An account with {email} already exists.", "error")
    else:
        user_uuid = str(uuid.uuid4())
        user_dir = USERS_ROOT / user_uuid
        user_dir.mkdir(parents=True, exist_ok=True)
        data = {
            "name": name,
            "email": email,
            "password_hash": generate_password_hash(password),
            "channels": {},
            "feed_token": str(uuid.uuid4()),
            "created_at": now_utc_iso(),
            "last_accessed": now_utc_iso(),
        }
        (user_dir / "user.json").write_text(json.dumps(data, indent=2))
        _index_add(email, user_uuid)
        flash(f"Account created for {name} ({email}).", "success")

    return redirect(url_for("admin_users"))


_LOG_TAIL_LINES = 500


@app.route("/admin/runs")
@login_required
@admin_required
def admin_runs():
    is_running = _is_running()
    log_path = STATE_ROOT / "run_logs" / "tubenews_daemon.log"
    log_content = ""
    if log_path.exists():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            log_content = "\n".join(lines[-_LOG_TAIL_LINES:])
        except Exception:
            pass
    return render_template(
        "admin_runs.html",
        channel_stats=_archive_channel_stats(),
        is_running=is_running,
        supadata=_get_supadata_balance(),
        log_content=log_content,
        log_tail_lines=_LOG_TAIL_LINES,
    )


@app.route("/admin/run-now", methods=["POST"])
@login_required
@admin_required
def admin_run_now():
    if _is_running():
        flash("TubeNews is already running.", "info")
        return redirect(url_for("admin_runs"))
    cmd = [sys.executable, str(TUBENEWS_PY)]
    if request.form.get("debug"):
        cmd.append("--debug")
    # TubeNews.py writes its own run-<pid>.log via a FileHandler added after
    # lock acquisition, so no stdout/stderr redirect is needed here.
    subprocess.Popen(cmd, start_new_session=True)  # fire-and-forget; start_new_session detaches the process
    _web_ntfy("TubeNews: run started", f"Manual run triggered by {current_user.email}.")
    flash("TubeNews run started.", "success")
    return redirect(url_for("admin_runs") + "?starting=1")


@app.route("/admin/run-log/<int:pid>")
@login_required
@admin_required
def admin_run_log(pid: int):
    log_path = STATE_ROOT / "run_logs" / f"run-{pid}.log"
    content = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    # Show the live indicator only when this specific PID is the running process.
    try:
        running_pid = int(LOCK_FILE.read_text().strip()) if LOCK_FILE.exists() else None
    except Exception:
        running_pid = None
    is_running = running_pid == pid
    return render_template("admin_run_log.html", content=content, is_running=is_running, pid=pid)


def _get_supadata_balance() -> dict | None:
    """Read cached Supadata credit usage from ``state/supadata_balance.json``.

    The file is written by ``TubeNews._cache_supadata_balance()`` at the end of
    each scraper run, so the web UI never blocks on a live API call.
    Returns ``None`` if the file does not exist or cannot be parsed.
    """
    balance_path = STATE_ROOT / "supadata_balance.json"
    if not balance_path.exists():
        return None
    try:
        return json.loads(balance_path.read_text())
    except Exception:
        return None


@app.route("/admin/story/delete", methods=["POST"])
@login_required
@admin_required
def admin_story_delete():
    """Delete a single story .md file and rebuild the affected feeds."""
    channel_slug = request.form.get("channel_slug", "").strip()
    meeting_id   = request.form.get("meeting_id",   "").strip()
    filename     = request.form.get("filename",      "").strip()

    if not channel_slug or not meeting_id or not filename:
        abort(400)
    if not filename.endswith(".md") or not filename[0].isdigit():
        abort(400)

    # Path traversal guard — resolved path must stay inside STORAGE_ROOT.
    try:
        story_path = (STORAGE_ROOT / channel_slug / meeting_id / filename).resolve()
        story_path.relative_to(STORAGE_ROOT.resolve())
    except ValueError:
        abort(400)

    if not story_path.exists():
        abort(404)

    try:
        story_title = parse_story_file(story_path).get("title", filename)
    except Exception:
        story_title = filename

    story_path.unlink()

    # Rebuild the per-channel feed and the aggregate feed.
    channel_dir  = STORAGE_ROOT / channel_slug
    channels_cfg = _load_channels()
    channel_info = _channel_info_for_dir(channel_dir)
    if channel_info:
        feed_cfg = next(
            (ch for ch in channels_cfg if ch["channel_id"] == channel_info.get("channel_id")),
            None,
        )
        if feed_cfg:
            try:
                rebuild_feed(channel_dir, feed_cfg)
            except Exception:
                pass
    try:
        rebuild_aggregate_feed(base_url=_base_url())
    except Exception:
        pass

    flash(f'Story deleted: \u201c{story_title}\u201d', "info")
    return redirect(url_for("admin_all_stories"))


@app.route("/admin/comment/delete", methods=["POST"])
@login_required
@admin_required
def admin_comment_delete():
    """Delete a single comment by index from a story's comment file. Returns JSON."""
    channel_slug = request.form.get("channel_slug", "").strip()
    meeting_id   = request.form.get("meeting_id",   "").strip()
    filename     = request.form.get("filename",      "").strip()
    try:
        idx = int(request.form.get("idx", ""))
    except (ValueError, TypeError):
        abort(400)
    if (not _SAFE_SLUG_RE.match(channel_slug) or
            not _SAFE_SLUG_RE.match(meeting_id) or
            not _STORY_FILE_RE.match(filename)):
        abort(400)
    basename = filename[:-3]
    comment_path = STORAGE_ROOT / channel_slug / meeting_id / f"{basename}_comments.json"
    if not comment_path.exists():
        abort(404)
    try:
        comments = json.loads(comment_path.read_text(encoding="utf-8"))
    except Exception:
        abort(500)
    if idx < 0 or idx >= len(comments):
        abort(400)
    del comments[idx]
    tmp = comment_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(comments, indent=2), encoding="utf-8")
    tmp.rename(comment_path)
    return jsonify({"ok": True})


@app.route("/admin/feeds")
@login_required
@admin_required
def admin_feeds():
    channels = sorted(_load_channels(), key=lambda ch: ch.get("channel_name", "").lower())
    balance = _get_supadata_balance()
    return render_template("admin_feeds.html", channels=channels, supadata=balance)


@app.route("/admin/feed")
@login_required
@admin_required
def admin_all_stories():
    """Browse all stories from all channels — the feed counterpart to archive/rss.xml."""
    stories = []
    if STORAGE_ROOT.is_dir():
        for channel_dir in STORAGE_ROOT.iterdir():
            if not channel_dir.is_dir() or channel_dir.name == "users" or channel_dir.name.startswith("_"):
                continue
            channel_info = _channel_info_for_dir(channel_dir)
            if not channel_info:
                continue
            channel_name = channel_info.get("channel_name", channel_dir.name.replace("_", " "))
            for meeting_dir in channel_dir.iterdir():
                if not meeting_dir.is_dir():
                    continue
                meta_path = meeting_dir / "metadata.json"
                if not meta_path.exists():
                    continue
                try:
                    meta = json.loads(meta_path.read_text())
                    if meta.get("status") != "processed":
                        continue
                    for story_file in meeting_dir.glob("[0-9]*.md"):
                        s = parse_story_file(story_file)
                        vid = meta["video_id"]
                        vt = meta.get("video_title", "")
                        stories.append({
                            "title": s["title"],
                            "dateline": s["dateline"],
                            "body_html": s["body_html"],
                            "start_seconds": s["start_seconds"],
                            "video_id": vid,
                            "video_title": vt if vt != vid else "",
                            "channel_name": channel_name,
                            "channel_slug": channel_dir.name,
                            "meeting_id": meeting_dir.name,
                            "story_filename": story_file.name,
                            "processed_at": _get_timestamp_as_float(meta.get("processed_at")),
                            "published": s.get("published", ""),
                        })
                except Exception as exc:
                    logger.debug(f"Skipping {meeting_dir}: {exc}")
                    continue
    stories.sort(key=lambda s: s["processed_at"], reverse=True)
    return render_template("feed.html", stories=stories, feed_name="All Channels",
                           feed_path="/content/rss.xml", page=0, has_more=False)


@app.route("/admin/feeds/add", methods=["GET", "POST"])
@login_required
@admin_required
def admin_feed_add():
    if request.method == "POST":
        channel_id = request.form.get("channel_id", "").strip()
        channel_name = request.form.get("channel_name", "").strip()
        focus = _sanitize_focus(request.form.get("focus", ""))
        if not channel_id or not channel_name:
            flash("Channel ID and name are required.", "error")
        elif not channel_id.startswith("UC"):
            flash("Channel ID must start with 'UC'.", "error")
        else:
            channels = _load_channels()
            if any(ch["channel_id"] == channel_id for ch in channels):
                flash("A feed with that channel ID already exists.", "error")
            else:
                channels.append({
                    "channel_id": channel_id, "channel_name": channel_name,
                    "focus": focus, "added_at": now_utc_iso(),
                })
                _save_channels(channels)
                config = _load_config()
                if _wsb_subscribe(channel_id, config):
                    flash(f"Feed '{channel_name}' added and subscribed to WebSub.", "success")
                else:
                    flash(f"Feed '{channel_name}' added. (WebSub not configured — skipped.)", "success")
                return redirect(url_for("admin_feeds"))
    return render_template("admin_feed.html", feed=None, channel_id=None)


@app.route("/admin/feeds/<channel_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def admin_feed_edit(channel_id: str):
    channels = _load_channels()
    idx = next((i for i, ch in enumerate(channels) if ch["channel_id"] == channel_id), None)
    if idx is None:
        abort(404)
    feed = channels[idx]
    if request.method == "POST":
        new_channel_id = request.form.get("channel_id", "").strip()
        channel_name = request.form.get("channel_name", "").strip()
        focus = _sanitize_focus(request.form.get("focus", ""))
        if not new_channel_id or not channel_name:
            flash("Channel ID and name are required.", "error")
        elif not new_channel_id.startswith("UC"):
            flash("Channel ID must start with 'UC'.", "error")
        else:
            if any(ch["channel_id"] == new_channel_id and i != idx for i, ch in enumerate(channels)):
                flash("Another feed already uses that channel ID.", "error")
            else:
                new_slug = slugify(channel_name)
                rename_error = None
                old_dir = _find_archive_dir_for_channel(channel_id)
                if old_dir is not None and old_dir.name != new_slug:
                    new_dir = STORAGE_ROOT / new_slug
                    if old_dir.exists():
                        # Check if target already exists (rename() may not fail on some systems)
                        if new_dir.exists():
                            rename_error = (
                                f"Archive directory '{new_slug}' already exists — "
                                "rename the existing directory manually before saving."
                            )
                        else:
                            try:
                                old_dir.rename(new_dir)
                            except FileExistsError:
                                rename_error = (
                                    f"Archive directory '{new_slug}' already exists — "
                                    "rename the existing directory manually before saving."
                                )
                            except OSError as exc:
                                rename_error = f"Could not rename archive directory: {exc}"
                elif old_dir is None:
                    # Channel has no channel.json yet; check whether new_slug collides
                    # with an existing directory that belongs to a different channel.
                    candidate = STORAGE_ROOT / new_slug
                    if candidate.is_dir():
                        cj = candidate / "channel.json"
                        if cj.exists():
                            try:
                                existing = json.loads(cj.read_text())
                                if existing.get("channel_id") != channel_id:
                                    rename_error = (
                                        f"Archive directory '{new_slug}' already belongs to "
                                        f"another channel — choose a different channel name."
                                    )
                            except Exception:
                                pass  # corrupt channel.json; safe to overwrite
                if rename_error:
                    flash(rename_error, "error")
                else:
                    # Update channel.json in the (possibly renamed) archive dir.
                    # Guard: only write if the directory either has no channel.json
                    # or the existing channel.json already belongs to this channel.
                    archive_dir = STORAGE_ROOT / new_slug
                    if archive_dir.is_dir():
                        try:
                            existing_cj = archive_dir / "channel.json"
                            safe_to_write = True
                            if existing_cj.exists():
                                try:
                                    existing = json.loads(existing_cj.read_text())
                                    if existing.get("channel_id") not in (channel_id, new_channel_id):
                                        safe_to_write = False
                                except Exception:
                                    pass  # corrupt; overwrite is fine
                            if safe_to_write:
                                existing_cj.write_text(
                                    json.dumps({"channel_id": new_channel_id, "channel_name": channel_name})
                                )
                        except OSError:
                            pass  # non-fatal; next rebuild_feed will overwrite it
                    channels[idx] = {"channel_id": new_channel_id, "channel_name": channel_name, "focus": focus}
                    _save_channels(channels)
                    # If channel_id changed, update WebSub subscription
                    if new_channel_id != channel_id:
                        config = _load_config()
                        _wsb_unsubscribe(channel_id, config)  # unsubscribe from old channel
                        _wsb_subscribe(new_channel_id, config)  # subscribe to new channel
                    flash(f"Feed '{channel_name}' updated.", "success")
                    return redirect(url_for("admin_feeds"))
        feed = {"channel_id": new_channel_id, "channel_name": channel_name, "focus": focus}
        channel_id = new_channel_id
    return render_template("admin_feed.html", feed=feed, channel_id=channel_id)


@app.route("/admin/feeds/<channel_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_feed_delete(channel_id: str):
    channels = _load_channels()
    idx = next((i for i, ch in enumerate(channels) if ch["channel_id"] == channel_id), None)
    if idx is None:
        abort(404)
    removed = channels.pop(idx)
    config = _load_config()
    _wsb_unsubscribe(removed["channel_id"], config)
    _save_channels(channels)
    if _wants_json():
        return jsonify({"ok": True, "channel_name": removed["channel_name"]})
    flash(f"Feed '{removed['channel_name']}' removed.", "success")
    return redirect(url_for("admin_feeds"))


@app.route("/admin/feeds/<channel_id>/toggle", methods=["POST"])
@login_required
@admin_required
def admin_feed_toggle(channel_id: str):
    channels = _load_channels()
    idx = next((i for i, ch in enumerate(channels) if ch["channel_id"] == channel_id), None)
    if idx is None:
        abort(404)
    feed = channels[idx]
    is_disabled = feed.get("disabled", False)
    config = _load_config()
    if is_disabled:
        feed["disabled"] = False
        ok = _wsb_subscribe(channel_id, config)
        status = "enabled"
        logger.info(f"Feed '{feed['channel_name']}' ({channel_id}) enabled; "
                    f"WebSub subscribe {'ok' if ok else 'failed'}")
    else:
        feed["disabled"] = True
        _wsb_unsubscribe(channel_id, config)
        status = "disabled"
        logger.info(f"Feed '{feed['channel_name']}' ({channel_id}) disabled; WebSub unsubscribe requested")
    _save_channels(channels)
    if _wants_json():
        # The page updates the row in place from this response, so return the
        # authoritative new state rather than letting the client infer it.
        return jsonify({
            "ok": True,
            "disabled": status == "disabled",
            "channel_name": feed["channel_name"],
        })
    flash(f"Feed '{feed['channel_name']}' {status}.", "success")
    return redirect(url_for("admin_feeds"))


#: Seconds to wait on the user's Lobotomy server. Its /api/push answers in
#: milliseconds when idle and ~1s under a running ingest; past this it is down.
_LOBOTOMY_PUSH_TIMEOUT = 15


def _lobotomy_tag(channel_name: str) -> str:
    """The channel as a Lobotomy tag: lowercase, hyphenated, as its schema wants."""
    return re.sub(r"[^a-z0-9]+", "-", channel_name.lower()).strip("-")


def _story_plain_body(story: dict[str, Any]) -> str:
    """The story body as plain text, one paragraph per line.

    ``body_html`` is escaped lines joined by ``<br>``; undo exactly that.
    """
    lines = story.get("body_html", "").split("<br>")
    return "\n".join(html.unescape(line) for line in lines).strip()


def _lobotomy_payload(story: dict[str, Any], article_url: str) -> dict[str, Any]:
    """What TubeNews sends to Lobotomy's POST /api/push for one story.

    ``content`` carries the story itself, so Lobotomy stores the text rather
    than fetching a YouTube page. ``url`` is the public article page when
    ``base_url`` is configured (it is the link back, and Lobotomy dedupes on
    it); without one there is no absolute address for the story, so the video
    at that moment stands in.
    """
    video_id = story.get("video_id", "")
    start = story.get("start_seconds", 0)
    youtube = f"https://youtu.be/{video_id}?t={start}"
    channel = story.get("channel_name") or story.get("channel_slug", "").replace("_", " ")
    parts = []
    if story.get("dateline"):
        parts.append(f"*{story['dateline']}*")
    parts.append(_story_plain_body(story))
    source = channel
    if story.get("video_title"):
        source = f"{channel} — {story['video_title']}" if channel else story["video_title"]
    footer = ["---"]
    if source:
        footer.append(f"Source: {source}")
    footer.append(f"Watch: {youtube}")
    if article_url:
        footer.append(f"TubeNews story: {article_url}")
    parts.append("\n".join(footer))
    payload: dict[str, Any] = {
        "url": article_url or youtube,
        "title": story.get("title", "") or "Untitled",
        "content": "\n\n".join(parts) + "\n",
        "source": "tubenews",
    }
    tag = _lobotomy_tag(channel)
    if tag:
        payload["tags"] = [tag]
    if channel:
        payload["author"] = channel
    return payload


def _lobotomy_host_allowed(host: str) -> bool:
    """False when *host* resolves to a non-public address.

    This route makes the TubeNews server POST to a URL any registered user
    types in, so without this it would reach the server's own loopback and
    LAN. ``lobotomy_allow_private_hosts: true`` in config.json lifts it for a
    deployment whose Lobotomy genuinely lives on a private network.
    """
    import ipaddress  # pylint: disable=import-outside-toplevel
    import socket  # pylint: disable=import-outside-toplevel
    try:
        if json.loads(CONFIG_FILE.read_text()).get("lobotomy_allow_private_hosts"):
            return True
    except Exception:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        return False
    if not infos:
        return False
    for info in infos:
        addr = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        if not addr.is_global:
            return False
    return True


@app.route("/api/lobotomy-push", methods=["POST"])
@login_required
@limiter.limit("20 per minute")
def api_lobotomy_push():
    """Send one story to the user's Lobotomy reading list, server to server.

    The browser names the story (``video_id`` + ``start_seconds``); the text is
    read here from ``content/`` rather than trusted from the page. The key goes
    in an ``Authorization`` header and never into a URL, a response or a log,
    and the user stays on the feed.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON"}), 400
    video_id = str(data.get("video_id", "")).strip()
    try:
        start_seconds = int(data.get("start_seconds", ""))
    except (TypeError, ValueError):
        return jsonify({"error": "start_seconds is required"}), 400
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
        return jsonify({"error": "video_id is required"}), 400

    prefs = current_user._data.get("preferences", {})
    lobotomy_url = str(prefs.get("lobotomy_api_url", "")).strip().rstrip("/")
    lobotomy_key = str(prefs.get("lobotomy_api_key", "")).strip()
    if not lobotomy_url or not lobotomy_key:
        return jsonify({"error": "Lobotomy not configured for this account"}), 400

    from urllib.parse import urlsplit  # pylint: disable=import-outside-toplevel
    parsed = urlsplit(lobotomy_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return jsonify({"error": "Invalid Lobotomy URL (must start with http/https)"}), 400
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return jsonify({"error": "Invalid Lobotomy URL (give just the server address)"}), 400
    if not _lobotomy_host_allowed(parsed.hostname):
        return jsonify({"error": "Lobotomy URL must be a public address"}), 400

    story = _find_story(video_id, start_seconds)
    if story is None:
        return jsonify({"error": "Story not found"}), 404

    base = _base_url()
    article_url = f"{base}/article/{video_id}/{start_seconds}" if base else ""
    payload = _lobotomy_payload(story, article_url)

    who = current_user.get_id()
    try:
        resp = requests.post(
            f"{lobotomy_url}/api/push",
            json=payload,
            headers={"Authorization": f"Bearer {lobotomy_key}"},
            timeout=_LOBOTOMY_PUSH_TIMEOUT,
            allow_redirects=False,
        )
    except requests.Timeout:
        logger.warning(f"Lobotomy push for user {who} to {parsed.hostname} timed out")
        return jsonify({"error": "Timeout — is Lobotomy running?"}), 504
    except requests.RequestException as exc:
        # The exception names the URL, never the header, so it is safe to log.
        logger.warning(f"Lobotomy push for user {who} to {parsed.hostname} failed: "
                       f"{type(exc).__name__}")
        return jsonify({"error": "Could not reach Lobotomy"}), 502

    status = resp.status_code
    logger.info(f"Lobotomy push for user {who}: {video_id}/{start_seconds} -> "
                f"{parsed.hostname} HTTP {status}")
    if status in (200, 201):
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        return jsonify({"ok": True, "duplicate": bool(body.get("duplicate"))})
    # Lobotomy's own error text is not relayed: the response of an arbitrary
    # server is not ours to echo, and these cover every answer /api/push gives.
    messages = {
        401: "Lobotomy rejected the API key",
        403: "Lobotomy rejected the API key",
        404: "No push API at that Lobotomy URL",
        501: "Lobotomy has no push key set up",
    }
    return jsonify({"error": messages.get(status, f"Lobotomy answered HTTP {status}")}), 502


# ---------------------------------------------------------------------------
# MCP endpoint (per-user API keys)
# ---------------------------------------------------------------------------

from web.mcp_api import (  # noqa: E402
    handle_rpc as _mcp_handle_rpc,
    mcp_bp as _mcp_bp,
    rate_limit_key as _mcp_rate_limit_key,
)

app.register_blueprint(_mcp_bp)


def _mcp_authenticate() -> tuple[dict, str, dict, bool] | None:
    """Resolve the bearer key to ``(user_data, user_id, key_record, archive_wide)``.

    Walks the user records rather than keeping a key index. An index would
    be a second source of truth to keep in step with user.json, and the
    rate limiter already bounds how often this runs; the walk is bounded by
    the number of accounts, which is small. Revisit if either stops holding.

    ``archive_wide`` is true only when the key was granted ``SCOPE_ALL``
    **and** its owner is an admin *right now*. The grant on the key is not
    enough: ``admin_users`` lives in config and can change, and a key that
    kept its reach after its owner was removed from that list would be a
    standing way back into the whole archive. Dropping to the narrow scope
    rather than refusing the call keeps a demoted admin's tooling working on
    their own channels, and the narrowing is logged.
    """
    from web.mcp_api import bearer_token
    token = bearer_token()
    if not token:
        return None
    for user in _all_users():
        record = apikeys.find_key(user._data, token)
        if record is None:
            continue
        apikeys.note_use(record)
        try:
            user._save()
        except Exception as exc:  # last_used is bookkeeping, never block on it
            logger.warning("MCP: could not record key use for %s: %s",
                           user.get_id(), exc)
        wants_all = apikeys.key_scope(record) == apikeys.SCOPE_ALL
        is_admin = bool(user.is_admin)
        if wants_all and not is_admin:
            logger.warning(
                "MCP: key %s for %s carries archive-wide scope but the account "
                "is no longer an admin - restricting to its subscriptions",
                record.get("id", "?"), user.email)
        return user._data, user.get_id(), record, (wants_all and is_admin)
    return None


@app.route("/mcp", methods=["POST"])
@csrf.exempt
@limiter.limit("60 per minute", key_func=_mcp_rate_limit_key)
@limiter.limit("2000 per day", key_func=_mcp_rate_limit_key)
def mcp_endpoint():
    """MCP JSON-RPC endpoint. Authenticated per call by a user's API key.

    CSRF-exempt because this is a bearer-token API, not a browser form: no
    cookie is consulted, so there is no ambient authority for a cross-site
    request to borrow.

    Rate limits are per key (see ``rate_limit_key``) so one runaway agent
    cannot spend anyone else's budget, and so limiting it does not also
    limit everybody sharing its IP address.
    """
    try:
        message = request.get_json(force=True, silent=False)
    except Exception:
        return Response(
            json.dumps({"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "Parse error"}}),
            status=400, mimetype="application/json")

    if isinstance(message, list):
        # A batch: answer only the messages that are requests.
        replies = []
        for item in message:
            if not isinstance(item, dict):
                continue
            reply = _mcp_handle_rpc(
                item, authenticate=_mcp_authenticate,
                storage_root=STORAGE_ROOT, base_url=_base_url())
            if reply is not None:
                replies.append(json.loads(reply.get_data(as_text=True)))
        if not replies:
            return Response("", status=202)
        return Response(json.dumps(replies), mimetype="application/json")

    if not isinstance(message, dict):
        return Response(
            json.dumps({"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"}}),
            status=400, mimetype="application/json")

    reply = _mcp_handle_rpc(message, authenticate=_mcp_authenticate,
                            storage_root=STORAGE_ROOT, base_url=_base_url())
    # A notification gets no body, only an acknowledgement.
    return reply if reply is not None else Response("", status=202)


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------


@app.errorhandler(403)
def forbidden(e):
    return render_template("error.html", code=403, message="You don't have permission to access this page."), 403


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, message="Page not found."), 404


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app.run(host="0.0.0.0", debug=False, port=_port)

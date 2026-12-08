"""What version is actually running, and is the daemon actually running it.

The jail gets no ``.git`` (deploy.sh excludes it), so nothing on the server
could answer "which commit is this?" — and a deploy that updated the web
service but not the daemon, or failed halfway, looked identical to a healthy
one from outside. ``deploy.sh`` writes ``deployed_version.json`` beside the
code; the daemon records what it is doing in ``state/daemon_status.json``;
``/health`` serves both.

Both files are advisory. Every reader here degrades to "unknown" rather than
raising, because a missing stamp must not take the site down.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

_VERSION_FILENAME = "deployed_version.json"
DAEMON_STATUS_FILENAME = "daemon_status.json"

# Past this, the daemon has not reported in long enough to call it stale.
# The heartbeat runs every 5 minutes, so this allows two missed beats before
# complaining — a slow cycle should not look like a dead process.
DAEMON_STALE_AFTER_SECONDS = 15 * 60


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def deployed_version(base_dir: Path | None = None) -> dict:
    """Read the stamp deploy.sh wrote. Never raises."""
    root = base_dir or Path(__file__).resolve().parent
    try:
        data = json.loads((root / _VERSION_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"commit": "unknown", "deployed_at": "", "branch": "", "dirty": None}
    return {
        "commit": str(data.get("commit", "unknown")),
        "deployed_at": str(data.get("deployed_at", "")),
        "branch": str(data.get("branch", "")),
        # True means the working tree had uncommitted changes at deploy time,
        # so the commit alone does not describe what is running.
        "dirty": data.get("dirty"),
    }


def write_daemon_status(state_root: Path, phase: str, phase_age_seconds: float,
                        extra: dict | None = None) -> None:
    """Record what the daemon is doing. Called from the heartbeat; never raises."""
    payload = {
        "updated_at": _utc_now_iso(),
        "pid": os.getpid(),
        "phase": phase,
        "phase_age_seconds": round(phase_age_seconds, 1),
        "version": deployed_version(),
    }
    payload.update(extra or {})
    path = state_root / DAEMON_STATUS_FILENAME
    try:
        state_root.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        # Status reporting must never be the thing that breaks the daemon.
        pass


def read_daemon_status(state_root: Path) -> dict:
    """Return the daemon's last report, with staleness worked out. Never raises."""
    try:
        data = json.loads(
            (state_root / DAEMON_STATUS_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"running": False,
                "reason": "no status file — the daemon has not started since "
                          "this was deployed, or has not finished starting"}
    updated = data.get("updated_at", "")
    age: float | None = None
    try:
        age = (datetime.now(timezone.utc)
               - datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
               ).total_seconds()
    except (TypeError, ValueError):
        pass
    data["age_seconds"] = round(age, 1) if age is not None else None
    data["running"] = age is not None and age <= DAEMON_STALE_AFTER_SECONDS
    if not data["running"]:
        data["reason"] = (f"last reported {int(age)}s ago" if age is not None
                          else "unreadable timestamp")
    return data

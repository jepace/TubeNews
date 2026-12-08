#!/bin/sh
# deploy.sh — copy TubeNews runtime files into the Bastille jail
#
# Run this from the project root after git pull:
#   ./deploy.sh
#
# Preserves config.json, content/, and anything else already in the
# destination that isn't part of the codebase.
#
# On FreeBSD: also installs rc.d scripts and fixes state directory ownership.

SRC="$(cd "$(dirname "$0")" && pwd)"
JAIL="tubenews"
DEST="/usr/local/bastille/jails/$JAIL/root/var/www/tubenews"

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

if [ ! -d "$SRC" ]; then
    echo "ERROR: source directory not found: $SRC" >&2
    exit 1
fi

if [ ! -d "$DEST" ]; then
    echo "ERROR: destination directory not found: $DEST" >&2
    echo "       Create it first: mkdir -p $DEST" >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# Sync — skips data/config that must be preserved in the jail
# ---------------------------------------------------------------------------

echo "Deploying $SRC → $DEST"

sudo rsync -av --delete \
    --exclude='config.json' \
    --exclude='content/' \
    --exclude='state/' \
    --exclude='deploy.sh' \
    --exclude='.git/' \
    --exclude='.gitignore' \
    --exclude='.claude/' \
    --exclude='.pytest_cache/' \
    --exclude='__pycache__/' \
    --exclude='*.pyc' \
    --exclude='tests/' \
    --exclude='requirements-dev.txt' \
    --exclude='README.md' \
    --exclude='CLAUDE.md' \
    --exclude='SERVING.md' \
    --exclude='TODO.md' \
    --exclude='contrib/' \
    --exclude='deployed_version.json' \
    "$SRC/" "$DEST/"

# ---------------------------------------------------------------------------
# Stamp what was deployed
# ---------------------------------------------------------------------------
# .git is excluded above, so nothing in the jail can work out which commit it
# is running. Without this, a deploy that updated the web service but not the
# daemon, or failed halfway, looks exactly like a healthy one from outside.
# Written after rsync, and into DEST rather than SRC so the stamp never lands
# in the repo. It is also excluded from rsync above: --delete would otherwise
# remove the previous stamp on every run, leaving a window where /health
# reports an unknown build.

VERSION_COMMIT="$(git -C "$SRC" rev-parse --short HEAD 2>/dev/null || echo unknown)"
VERSION_BRANCH="$(git -C "$SRC" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
if [ -n "$(git -C "$SRC" status --porcelain 2>/dev/null)" ]; then
    VERSION_DIRTY=true
    echo "WARNING: deploying with uncommitted changes — the commit below does"
    echo "         not fully describe what is now running."
else
    VERSION_DIRTY=false
fi

sudo sh -c "cat > '$DEST/deployed_version.json'" <<VERSION_JSON
{
  "commit": "$VERSION_COMMIT",
  "branch": "$VERSION_BRANCH",
  "dirty": $VERSION_DIRTY,
  "deployed_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
VERSION_JSON

echo "Deployed $VERSION_COMMIT ($VERSION_BRANCH)"

echo ""

# ---------------------------------------------------------------------------
# FreeBSD/Bastille: install rc.d scripts and fix permissions
# ---------------------------------------------------------------------------

if uname -s | grep -q FreeBSD; then
    echo "Installing FreeBSD rc.d scripts..."

    # Copy rc.d files into the jail
    sudo bastille cp "$JAIL" "$SRC/contrib/freebsd/tubenews_daemon" /usr/local/etc/rc.d/tubenews_daemon
    sudo bastille cp "$JAIL" "$SRC/contrib/freebsd/tubenews_web" /usr/local/etc/rc.d/tubenews_web

    # Make executable
    sudo bastille cmd "$JAIL" chmod +x /usr/local/etc/rc.d/tubenews_daemon /usr/local/etc/rc.d/tubenews_web

    # Fix state and content directory ownership (www user needs to write to both)
    # Note: must use jail-relative path, not host path
    echo "Fixing state and content directory ownership to www:www..."
    DEST_IN_JAIL="/var/www/tubenews"
    sudo bastille cmd "$JAIL" chown -R www:www "$DEST_IN_JAIL/state"
    sudo bastille cmd "$JAIL" chmod 755 "$DEST_IN_JAIL/state"
    sudo bastille cmd "$JAIL" mkdir -p "$DEST_IN_JAIL/content"
    sudo bastille cmd "$JAIL" chown -R www:www "$DEST_IN_JAIL/content"

    echo ""
    echo "Next steps (if first install):"
    echo "  sudo bastille console $JAIL"
    echo "  sysrc tubenews_daemon_enable=YES tubenews_daemon_dir=/var/www/tubenews"
    echo "  sysrc tubenews_web_enable=YES    tubenews_web_dir=/var/www/tubenews"
    echo "  exit"
fi

echo "Done."
echo ""
echo "Confirm both services picked it up:"
echo "  curl -s https://tubenews.org/health | python3 -m json.tool"
echo "A daemon still on the old code shows a stale or mismatched commit there."

# Remind operator to create config.json if this is a first deploy
if [ ! -f "$DEST/config.json" ]; then
    echo ""
    echo "NOTE: config.json not found in destination."
    echo "      Copy and edit the sample to get started:"
    echo "        cp $DEST/config.json.sample $DEST/config.json"
fi

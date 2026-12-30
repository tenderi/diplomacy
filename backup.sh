#!/bin/bash
#
# backup.sh — dump the game database to a dated, gzipped file, keep the last
# BACKUP_KEEP_DAYS days of them locally, and copy them off the host with
# rclone (to the remote BACKUP_RCLONE_REMOTE names; default offsite:).
#
#   ./backup.sh            take a backup now (the nightly cron job runs this)
#   ./backup.sh --install  (root) install rclone >= 1.64 and the nightly cron
#                          job for THIS copy (a missing or older rclone is
#                          replaced by the pinned release below); idempotent.
#                          install.sh runs the
#                          toolkit's copy, so the job never runs the checkout's
#                          code as root (rclone's config holds the backup
#                          account's login)
#
# Off-host copy: BACKUP_RCLONE_REMOTE (default offsite:diplomacy-backups; may be
# set in .env). Until that remote exists in rclone's config the upload is
# skipped with a note, so the local backup still happens. Once it exists, a
# failed upload makes the run exit non-zero with an ERROR line in the log.
# Remote copies older than BACKUP_REMOTE_KEEP_DAYS (60) are deleted; with an
# append-only remote (docs/DEPLOYMENT.md, Backups) the store's own expiry runs
# first and this finds nothing.
# One-time remote setup: `rclone config` (docs/DEPLOYMENT.md, Backups).
#
# Restore:  gunzip -c <file> | docker compose exec -T postgres psql -U diplomacy diplomacy_db
# (into an empty database; see docs/DEPLOYMENT.md).
#
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# Installed in the host toolkit (/usr/local/lib/diplomacy, install.sh --toolkit),
# toolkit.env names the checkout; run from the checkout, it is this directory.
# shellcheck source=/dev/null
[ -f "$HERE/toolkit.env" ] && . "$HERE/toolkit.env"
cd "${DIPLOMACY_DIR:-$HERE}"

# EU-C1: name the compose files; never let Compose choose them. Left to itself
# Compose prefers a compose.yaml over docker-compose.yml and merges any
# *.override.y(a)ml, and deploy_hook.sh reviews docker-compose.yml alone: such a
# file from the repository could otherwise widen what the containers may touch
# on the host. The host's own additions (none in the repository) live in the
# root-owned toolkit as docker-compose.host.yml; a copy in the checkout is ignored.
COMPOSE_FILE="$PWD/docker-compose.yml"
if [ "$HERE" != "$PWD" ] && [ -f "$HERE/docker-compose.host.yml" ]; then
    COMPOSE_FILE="$COMPOSE_FILE:$HERE/docker-compose.host.yml"
fi
# Fixed too: a COMPOSE_PATH_SEPARATOR from .env would split the list differently.
export COMPOSE_FILE COMPOSE_PATH_SEPARATOR=:

env_var() { [ -f .env ] && grep -E "^$1=" .env | tail -n1 | cut -d= -f2- || true; }
BACKUP_DIR="${BACKUP_DIR:-/var/backups/diplomacy}"
BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
BACKUP_REMOTE_KEEP_DAYS="${BACKUP_REMOTE_KEEP_DAYS:-60}"
BACKUP_RCLONE_REMOTE="${BACKUP_RCLONE_REMOTE:-$(env_var BACKUP_RCLONE_REMOTE)}"
BACKUP_RCLONE_REMOTE="${BACKUP_RCLONE_REMOTE:-offsite:diplomacy-backups}"
CRON_FILE=/etc/cron.d/diplomacy-backup
# EU-L10: the one rclone this script will download, pinned by version and by the
# sha256 of each .deb. Nothing the download server says about its own files is
# trusted. To bump it (newest release at least 7 days old):
#   1. curl -O https://downloads.rclone.org/vX.Y.Z/SHA256SUMS
#   2. gpg --verify SHA256SUMS, with a key from https://rclone.org/KEYS whose
#      fingerprint is FBF7 37EC E9F8 AB18 604B  D2AC 9393 5E02 FF3B 54FA
#      (cross-check it: https://rclone.org/release_signing/, `dig key.rclone.org txt`)
#   3. download both .deb files and check `sha256sum` agrees with the signed list
#   4. set the three constants below
RCLONE_VERSION=1.76.1
RCLONE_SHA256_AMD64=4518e2fe43af85d241153f03e85e0fc16f52d89c07425fc500cfa23b8b59d108
RCLONE_SHA256_ARM64=9265560cfed1f2aad3f1db645cc807df1d635e7d0db276343f1f5d3dd94b9163

RCLONE_MIN_MINOR=64   # a floor: Ubuntu's own rclone package is years older

rclone_ok() {
    command -v rclone >/dev/null 2>&1 || return 1
    local minor
    minor="$(rclone version 2>/dev/null | sed -nE '1s/^rclone v1\.([0-9]+).*/\1/p')"
    [ -n "$minor" ] && [ "$minor" -ge "$RCLONE_MIN_MINOR" ]
}

# Distro packages lag (Ubuntu 26.04 ships 1.60), so take the official .deb. A
# subshell, so that the EXIT trap removes the download however this ends.
install_rclone() (
    arch="$(dpkg --print-architecture)"
    case "$arch" in
        amd64) sha="$RCLONE_SHA256_AMD64" ;;
        arm64) sha="$RCLONE_SHA256_ARM64" ;;
        *)
            echo "ERROR: no pinned rclone for architecture '$arch' (amd64 and arm64 only);" \
                "install rclone >= 1.$RCLONE_MIN_MINOR by hand" >&2
            exit 1
            ;;
    esac
    deb="rclone-v$RCLONE_VERSION-linux-$arch.deb"
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    curl -fsS -o "$tmp/$deb" "https://downloads.rclone.org/v$RCLONE_VERSION/$deb"
    if ! printf '%s  %s\n' "$sha" "$tmp/$deb" | sha256sum -c --status; then
        echo "ERROR: $deb does not match its pinned sha256; nothing was installed" >&2
        exit 1
    fi
    dpkg -i "$tmp/$deb" >/dev/null
    echo "==> Installed $(rclone version | head -n1)"
)

if [ "${1:-}" = "--install" ]; then
    if [ "$(id -u)" -ne 0 ] || [ ! -d /etc/cron.d ]; then
        echo "==> Not root or no /etc/cron.d; skipping the backup cron job and rclone."
        exit 0
    fi
    rclone_ok || install_rclone
    line="17 3 * * * root $HERE/backup.sh >> /var/log/diplomacy-backup.log 2>&1"
    if [ "$(cat "$CRON_FILE" 2>/dev/null)" != "$line" ]; then
        printf '%s\n' "$line" > "$CRON_FILE"
        chmod 644 "$CRON_FILE"
        echo "==> Installed nightly backup: $CRON_FILE"
    fi
    exit 0
fi

stamp() { date -u +%FT%TZ; }

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
out="$BACKUP_DIR/diplomacy-$(date -u +%Y%m%dT%H%M%SZ).sql.gz"
# Write to a temp name first so a failed dump never looks like a good backup.
docker compose exec -T postgres pg_dump -U diplomacy --no-owner diplomacy_db | gzip > "$out.part"
mv "$out.part" "$out"
find "$BACKUP_DIR" -name 'diplomacy-*.sql.gz' -mtime +"$BACKUP_KEEP_DAYS" -delete
echo "$(stamp) backup written: $out ($(du -h "$out" | cut -f1))"

remote_name="${BACKUP_RCLONE_REMOTE%%:*}:"
if ! rclone_ok; then
    echo "$(stamp) off-host copy skipped: rclone >= 1.$RCLONE_MIN_MINOR not installed (./backup.sh --install)"
    exit 0
fi
if ! rclone listremotes | grep -qx "$remote_name"; then
    echo "$(stamp) off-host copy skipped: rclone remote '$remote_name' not configured (docs/DEPLOYMENT.md, Backups)"
    exit 0
fi
# copy, not sync: a local file pruned after 14 days must not vanish remotely.
if ! rclone copy "$BACKUP_DIR" "$BACKUP_RCLONE_REMOTE" --include 'diplomacy-*.sql.gz'; then
    echo "$(stamp) ERROR: off-host copy to $BACKUP_RCLONE_REMOTE failed; the local backup is kept" >&2
    exit 1
fi
rclone delete "$BACKUP_RCLONE_REMOTE" --include 'diplomacy-*.sql.gz' --min-age "${BACKUP_REMOTE_KEEP_DAYS}d" \
    || echo "$(stamp) WARNING: pruning old copies in $BACKUP_RCLONE_REMOTE failed" >&2
echo "$(stamp) off-host copy done: $BACKUP_RCLONE_REMOTE"

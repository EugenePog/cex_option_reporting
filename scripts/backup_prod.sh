#!/usr/bin/env bash
# Back up the PRODUCTION database to this Mac.
#
# Streams `pg_dump -Fc` from the cex_pg container on the prod server over SSH straight into
# ~/backups/cex_option_reporting/ — nothing is written to the server's disk.
#
# Usage:
#   scripts/backup_prod.sh <ssh_user> <server_ip>
#   scripts/backup_prod.sh root 203.0.113.10
#
# SSH asks for the user's password once (password login is tried first; if the server only
# accepts keys, your SSH key is used instead without a prompt).
#
# Optional environment variables:
#   SSH_PORT=2222        SSH port (default 22)
#   KEEP=60              keep the newest N dumps (default 30)
#   CEX_BACKUP_DIR=...   destination folder (default ~/backups/cex_option_reporting)
#
# Restore a dump (into a separate database, so your local dev data stays untouched):
#   docker exec cex_pg createdb -U cex cex_prod_copy
#   docker exec -i cex_pg pg_restore -U cex -d cex_prod_copy --no-owner < ~/backups/cex_option_reporting/<file>.dump
set -euo pipefail

usage() {
  echo "Usage: $(basename "$0") <ssh_user> <server_ip>" >&2
  echo "   e.g. $(basename "$0") root 203.0.113.10" >&2
  exit 2
}
[ $# -eq 2 ] || usage
SSH_USER="$1"
SERVER_IP="$2"
[ -n "$SSH_USER" ] && [ -n "$SERVER_IP" ] || usage

SSH_PORT="${SSH_PORT:-22}"
DEST="${CEX_BACKUP_DIR:-$HOME/backups/cex_option_reporting}"
KEEP="${KEEP:-5}"
CONTAINER="${CEX_PG_CONTAINER:-cex_pg}"
DB_USER="${POSTGRES_USER:-cex}"
DB_NAME="${POSTGRES_DB:-cex_option_reporting}"

mkdir -p "$DEST"
STAMP="$(date +%Y-%m-%d_%H%M)"
FINAL="$DEST/cex_prod_${STAMP}.dump"
TMP="$FINAL.part"
trap 'rm -f "$TMP"' EXIT

echo "$(date '+%F %T')  dumping $DB_NAME from $SSH_USER@$SERVER_IP ($CONTAINER) ..."
echo "                     (enter the SSH password for $SSH_USER@$SERVER_IP when asked)"
# The password prompt goes to the terminal; only the dump goes into the file.
# No `-t` on docker exec: a TTY would corrupt the binary dump.
ssh -p "$SSH_PORT" \
    -o PreferredAuthentications=password,keyboard-interactive,publickey \
    -o NumberOfPasswordPrompts=3 \
    -o ConnectTimeout=15 -o ServerAliveInterval=30 \
    "$SSH_USER@$SERVER_IP" \
    "docker exec $CONTAINER pg_dump -U $DB_USER -Fc $DB_NAME" > "$TMP"

# Sanity checks: non-empty and a real custom-format dump (starts with "PGDMP").
SIZE=$(stat -f%z "$TMP" 2>/dev/null || stat -c%s "$TMP")
if [ "$SIZE" -lt 1024 ] || [ "$(head -c 5 "$TMP")" != "PGDMP" ]; then
  echo "ERROR: dump looks invalid ($SIZE bytes) — kept nothing." >&2
  exit 1
fi
mv "$TMP" "$FINAL"
trap - EXIT
echo "$(date '+%F %T')  saved $FINAL ($(du -h "$FINAL" | cut -f1))"

# Retention: keep the newest $KEEP dumps.
ls -1t "$DEST"/cex_prod_*.dump 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do
  rm -f "$old" && echo "removed old $(basename "$old")"
done

#!/usr/bin/env bash
# Restores one backup over the live database. Run inside the reader pod (README.md, "Backups"):
#   restore.sh <dump on the volume>     or     restore.sh - <its sha256> < a copy of your own
# It holds the backups' lock, so it first lets a running backup end and keeps new ones out. The
# restore is one transaction, so it goes through whole or not at all; any failure ends with a nonzero
# status.
set -uo pipefail

fail() {
  echo "restore: $*; the database was not changed" >&2
  exit 1
}

{ [ "$#" -eq 1 ] && [ "$1" != - ]; } || { [ "$#" -eq 2 ] && [ "$1" = - ]; } \
  || fail "name one dump, or - and the sha256 of the one on stdin"
# Opened for reading: the reader pod mounts the volume read-only.
exec 9<.lock || fail "no backup ran on this volume yet, run one first"
flock -w 1800 9 || fail "a backup is still running"
if [ "$1" = - ]; then
  # Checked whole before the database is touched: nothing else says which file arrived.
  file=$(mktemp "$BACKUP_WORK/restore.XXXXXX") && trap 'rm -f "$file"' EXIT && cat > "$file" \
    || fail "no room for the dump"
  sum=$(sha256sum < "$file" | cut -d ' ' -f 1) && [ -n "$sum" ] || fail "cannot read the dump back"
  [ "$sum" = "$2" ] || fail "the dump on stdin is not the one named by its sha256"
else
  file=$1
  [[ $1 =~ ^keycloak-[0-9]{8}T[0-9]{6}Z\.dump$ ]] || fail "not a backup's name"
  for name in "$1" "$1.sha256"; do
    [ -f "$name" ] && [ ! -L "$name" ] || fail "$name is not a file on the volume"
  done
  sum=$(sha256sum < "$1" | cut -d ' ' -f 1) || fail "cannot read $1"
  [ "$(cat "$1.sha256")" = "$sum  $1" ] || fail "$1 fails its checksum"
fi
pg_restore -w -h "$PGHOST" -d keycloak --clean --if-exists --exit-on-error --single-transaction \
  --no-owner "$file" || {
  # A connection lost at the very end can hide a restore that went through.
  echo "restore: pg_restore failed; the database has either all of the dump or none of it, so check it" >&2
  exit 1
}
echo "restore: done"

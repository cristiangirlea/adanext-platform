#!/usr/bin/env bash
# One verified backup of the identity database (decision 0025), run by the CronJob in backup.yaml.
# It dumps the database to a hidden name on the backup volume, restores that file into a throwaway
# PostgreSQL in this pod, and only a dump that came back complete gets its checksum and final name.
# Older dumps are removed after that, never before. Any failure ends with status 1.
# No braces around a variable here: Flux would substitute them when it installs the ConfigMap.
set -uo pipefail
umask 077

fail() {
  echo "backup: $*" >&2
  exit 1
}

remote() {
  psql -XAtqw -v ON_ERROR_STOP=1 -d "$PGDATABASE" -h "$@"
}

digest() {
  sha256sum < "$1" | cut -d ' ' -f 1
}

# Only this script's own files are ever removed or renamed: an exact name, and no link or folder.
own() {
  [ -f "$1" ] && [ ! -L "$1" ]
}

is_dump() {
  [[ $1 =~ ^keycloak-[0-9]{8}T[0-9]{6}Z\.dump$ ]] && own "$1"
}

taken() {
  [ -e "$1" ] || [ -L "$1" ]
}

# The checksum file must hold this dump's digest and name and nothing else: sha256sum -c would
# check whatever file it names.
intact() {
  own "$1.sha256" && actual=$(digest "$1") && [ "$(cat "$1.sha256")" = "$actual  $1" ]
}

cd "$BACKUP_DIR" || fail "cannot open the backup volume"
[ ! -L .lock ] || fail "the lock is a link"
# CronJob's Forbid does not see a Job made by hand, so the volume itself holds the lock. The kernel
# drops it when the pod ends, however it ends.
exec 9>>.lock || fail "cannot write to the backup volume"
flock -n 9 || fail "another backup or a restore is running"

# What a killed run left: unfinished files, and a checksum whose dump was not renamed yet.
for file in .keycloak-*.part .keycloak-*.part.sha256; do
  [[ $file =~ ^\.keycloak-[0-9]{8}T[0-9]{6}Z\.dump\.part(\.sha256)?$ ]] && own "$file" || continue
  rm -f "$file" || fail "cannot remove $file"
done
for sum in keycloak-*.dump.sha256; do
  [[ $sum =~ ^keycloak-[0-9]{8}T[0-9]{6}Z\.dump\.sha256$ ]] && own "$sum" || continue
  dump=$(basename "$sum" .sha256) && [ "$dump.sha256" = "$sum" ] || fail "cannot read the name of $sum"
  taken "$dump" || rm -f "$sum" || fail "cannot remove $sum"
done

name=keycloak-$(date -u +%Y%m%dT%H%M%SZ).dump
[[ $name =~ ^keycloak-[0-9]{8}T[0-9]{6}Z\.dump$ ]] || fail "cannot read the time"
part=.$name.part
for file in "$name" "$name.sha256" "$part" "$part.sha256"; do
  ! taken "$file" || fail "$file already exists"
done
# Not the name: a clock that went back could repeat it.
run=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n') && [ -n "$run" ] || fail "no random run id"
scratch=
cleanup() {
  if [ -n "$scratch" ]; then
    pg_ctl -D "$scratch/data" -m immediate stop >/dev/null 2>&1
    rm -rf "$scratch"
  fi
  rm -f "$part" "$part.sha256"
}
trap cleanup EXIT
trap 'exit 1' TERM INT

# The row names this run before the dump starts. Finding it in the restored copy proves the dump is
# newer than this moment, whichever instance served it. pg_monitor covers the metrics exporter.
remote "$BACKUP_PRIMARY" -v run="$run" <<'SQL' || fail "cannot write the run's row on the primary"
SET client_min_messages = warning;
BEGIN;
CREATE SCHEMA IF NOT EXISTS platform_backup;
CREATE TABLE IF NOT EXISTS platform_backup.status (
  one boolean PRIMARY KEY DEFAULT true CHECK (one),
  run text NOT NULL,
  started_at timestamptz NOT NULL,
  verified_at timestamptz
);
GRANT USAGE ON SCHEMA platform_backup TO pg_monitor;
GRANT SELECT ON platform_backup.status TO pg_monitor;
INSERT INTO platform_backup.status (run, started_at) VALUES (:'run', now())
  ON CONFLICT (one) DO UPDATE SET run = excluded.run, started_at = excluded.started_at;
COMMIT;
SQL

tries=0
until [ "$(remote "$BACKUP_SOURCE" -c 'SELECT run FROM platform_backup.status' 2>/dev/null)" = "$run" ]; do
  tries=$((tries + 1))
  [ "$tries" -lt 30 ] || fail "the read service does not show the primary's current data"
  sleep 1
done

# What the realm mcp must bring back: its clients, its users (service accounts included) and the
# ids of the providers that sign its tokens now, each with a hash of its key. Passive, disabled and
# encryption keys do not count.
facts="SELECT (SELECT count(*) FROM public.client c JOIN public.realm r ON r.id = c.realm_id WHERE r.name = 'mcp'),
  (SELECT count(*) FROM public.user_entity u JOIN public.realm r ON r.id = u.realm_id WHERE r.name = 'mcp'),
  (SELECT string_agg(c.id || ':' || (SELECT string_agg(encode(sha256(convert_to(v.value, 'UTF8')), 'hex'), '+' ORDER BY v.value COLLATE \"C\")
     FROM public.component_config v WHERE v.component_id = c.id AND v.name = 'privateKey'), ',' ORDER BY c.id COLLATE \"C\") FROM public.component c JOIN public.realm r ON r.id = c.realm_id
   WHERE r.name = 'mcp' AND c.provider_type = 'org.keycloak.keys.KeyProvider' AND c.provider_id NOT LIKE 'rsa-enc%'
   AND EXISTS (SELECT FROM public.component_config v WHERE v.component_id = c.id AND v.name = 'privateKey' AND length(v.value) > 0)
   AND NOT EXISTS (SELECT FROM public.component_config v WHERE v.component_id = c.id
     AND (v.name IN ('active', 'enabled') AND lower(v.value) = 'false' OR v.name = 'keyUse' AND lower(v.value) = 'enc')))"

before=$(remote "$BACKUP_SOURCE" -c "$facts") || fail "cannot read the realm at the source"
# platform_copy is about this installation's copies (backup-copy.sh), so a restore must not bring it back.
pg_dump -w -h "$BACKUP_SOURCE" -Fc --exclude-schema=platform_copy -f "$part" "$PGDATABASE" || fail "the dump failed (a full volume, or the database)"
after=$(remote "$BACKUP_SOURCE" -c "$facts") || fail "cannot read the realm at the source"
sync "$part" || fail "the dump did not reach the volume"
sum=$(digest "$part") || fail "cannot read the dump back"

# The throwaway server: a socket in a private folder and no TCP port. Its data is discarded, so it
# does not wait for the disk.
scratch=$(mktemp -d "$BACKUP_WORK/restore.XXXXXX") || fail "no room for the restore check"
initdb -D "$scratch/data" -U postgres --auth-local=trust --auth-host=reject --encoding=UTF8 --locale=C \
  >/dev/null || fail "cannot create the throwaway database"
printf '%s\n' "listen_addresses = ''" "unix_socket_directories = '$scratch'" "fsync = off" \
  "max_wal_size = 128MB" "shared_buffers = 32MB" "max_parallel_maintenance_workers = 0" \
  >> "$scratch/data/postgresql.conf" || fail "cannot configure the throwaway database"
pg_ctl -D "$scratch/data" -l "$scratch/server.log" -w start >/dev/null 9>&- \
  || fail "the throwaway database does not start"

local_sql() {
  psql -XAtqw -v ON_ERROR_STOP=1 -h "$scratch" -U postgres "$@"
}

local_sql -d postgres -c 'CREATE ROLE keycloak' -c 'CREATE DATABASE keycloak OWNER keycloak' \
  || fail "cannot prepare the throwaway database"
# pg_restore's messages can quote a row, so only a table's name reaches the log.
pg_restore -h "$scratch" -U postgres -d keycloak --exit-on-error --single-transaction --no-owner \
  --role=keycloak "$part" 2>"$scratch/restore.log" \
  || fail "the dump does not restore $(grep -om 1 'for table "[a-z_]*"' "$scratch/restore.log")"

[ "$(local_sql -d keycloak -c "SELECT run FROM platform_backup.status" 2>/dev/null)" = "$run" ] \
  || fail "the restored dump has no row of this run: it is older than the run"
restored=$(local_sql -d keycloak -c "$facts" 2>/dev/null) || fail "the restored dump lacks Keycloak's tables"
IFS='|' read -r clients users keys <<< "$restored"
[ "$clients" -gt 0 ] || fail "the restored dump has no realm mcp with its clients"
[ "$users" -gt 0 ] || fail "the restored dump has no users in the realm mcp"
[ -n "$keys" ] || fail "the restored dump has no active signing key for the realm mcp"
# The source is read before and after the dump, since people sign in meanwhile. A change that still
# falls between the two readings fails this run, and the job tries again.
IFS='|' read -r _ users_before keys_before <<< "$before"
IFS='|' read -r _ users_after keys_after <<< "$after"
[ "$keys" = "$keys_before" ] || [ "$keys" = "$keys_after" ] || fail "the restored signing keys are not the source's"
{ [ "$users" -ge "$users_before" ] || [ "$users" -ge "$users_after" ]; } \
  && { [ "$users" -le "$users_before" ] || [ "$users" -le "$users_after" ]; } \
  || fail "the restored realm has not as many users as the source"

[ "$(digest "$part")" = "$sum" ] || fail "the dump changed on the volume while it was checked"

# The checksum gets its name first, so a visible dump always has one.
printf '%s  %s\n' "$sum" "$name" > "$part.sha256" && sync "$part.sha256" \
  && mv "$part.sha256" "$name.sha256" && mv "$part" "$name" && sync . \
  && rm -f .latest.part && (set -C && printf '%s\n' "$name" > .latest.part) && sync .latest.part \
  && mv -T .latest.part latest && sync . \
  || fail "cannot publish the dump on the volume"
echo "backup: $name verified"

# The new dump counts as the first kept and is never looked at here, even if the clock went back.
# A dump that no longer matches its checksum does not count, and is set aside rather than deleted.
status=0
kept=1
set --
for dump in keycloak-*.dump; do
  # Newest first.
  is_dump "$dump" && [ "$dump" != "$name" ] && set -- "$dump" "$@"
done
for dump; do
  if ! intact "$dump"; then
    aside=$dump.damaged
    n=1
    while taken "$aside"; do
      aside=$dump.damaged.$n
      n=$((n + 1))
    done
    echo "backup: $dump fails its checksum, renamed to $aside" >&2
    mv "$dump" "$aside" || status=1
  elif [ "$kept" -lt "$BACKUP_KEEP" ]; then
    kept=$((kept + 1))
  elif rm -f "$dump" && rm -f "$dump.sha256"; then
    echo "backup: $dump expired"
  else
    status=1
  fi
done

# The alert reads this row: the time of the data, not of the check.
recorded=$(remote "$BACKUP_PRIMARY" -v run="$run" <<'SQL'
UPDATE platform_backup.status SET verified_at = started_at WHERE run = :'run' RETURNING 'recorded';
SQL
) || fail "$name is kept, but the primary did not record it"
[ "$recorded" = recorded ] || fail "$name is kept, but the primary lost this run's row"
[ "$status" = 0 ] || fail "$name is kept, but an older dump could not be removed or set aside"

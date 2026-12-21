#!/bin/sh
# The newest verified backup, encrypted and copied outside the cluster (decision 0028). Each step
# runs in a container of its own (backup-copy.yaml): only `seal` sees a dump, only `copy` sees the
# destination's credentials, only `want` and `record` have the database's password.
# No braces around a variable here: Flux would substitute them when it installs the ConfigMap.
set -u
umask 077

fail() {
  echo "copy: $*" >&2
  exit 1
}

# The Secret is optional. This container's keys are its arguments: none there means copying was not
# asked for, and an empty one, or some without the others, is a mistake.
configured() {
  there=0
  found=0
  for key; do
    [ -e "$COPY_CONFIG/$key" ] && there=1
    [ -s "$COPY_CONFIG/$key" ] && found=$((found + 1))
  done
  [ "$there" = 0 ] && return 1
  [ "$found" = "$#" ] || fail "the Secret keycloak-backup-copy lacks one of: $*"
}

database() {
  psql -XAtqw -v ON_ERROR_STOP=1 -d "$PGDATABASE" -h "$PGHOST" "$@"
}

sealed() {
  set -- "$COPY_SEALED"/keycloak-*.cms
  [ -f "$1" ] && [ "$#" = 1 ] && file=$1 && name=$(basename "$1")
}

store() {
  command=$1
  shift
  rclone "$command" --config "$COPY_CONFIG/rclone.conf" --retries 3 --low-level-retries 3 --contimeout 20s \
    --timeout 2m "$@"
}

# Whether a whole copy of this dump for this certificate is at the destination. Its size is the same
# at every encryption, though its bytes are not.
arrived() {
  list=$(store lsf --files-only --format sp --include "$copy_of.*.cms" "$destination")
  status=$?
  # 3: the folder is not there yet.
  [ "$status" = 0 ] || [ "$status" = 3 ] || fail "cannot read the destination"
  printf '%s\n' "$list" | grep -q "^$(stat -c %s "$file");"
}

case "$1" in
want)
  if ! [ -e "$COPY_CONFIG/recipient.pem" ] && ! [ -e "$COPY_CONFIG/destination" ]; then
    echo "copy: no Secret keycloak-backup-copy, so no copy is made"
    exit 0
  fi
  # From here on the alert expects copies. Until the first one, it counts from this moment. The row is
  # about this installation, not its data: backup.sh leaves the schema out, so no restore touches it.
  database <<'SQL' || fail "cannot write on the primary"
SET client_min_messages = warning;
BEGIN;
CREATE SCHEMA IF NOT EXISTS platform_copy;
CREATE TABLE IF NOT EXISTS platform_copy.status (
  one boolean PRIMARY KEY DEFAULT true CHECK (one),
  wanted_at timestamptz NOT NULL DEFAULT now(),
  copied_data_at timestamptz
);
GRANT USAGE ON SCHEMA platform_copy TO pg_monitor;
GRANT SELECT ON platform_copy.status TO pg_monitor;
INSERT INTO platform_copy.status DEFAULT VALUES ON CONFLICT (one) DO NOTHING;
COMMIT;
SQL
  ;;

seal)
  configured recipient.pem destination || exit 0
  # Read once: the Secret may change while this runs, and the name must say which certificate it was.
  text=$(cat "$COPY_CONFIG/recipient.pem") || fail "cannot read recipient.pem"
  case "$text" in
    *PRIVATE*) fail "recipient.pem holds a private key: replace that key, it is not secret any more" ;;
  esac
  recipient=$COPY_SEALED/recipient.pem
  printf '%s\n' "$text" > "$recipient" || fail "no room for the copy"
  bits=$(openssl x509 -in "$recipient" -noout -pubkey 2>/dev/null | openssl rsa -pubin -noout -text 2>/dev/null \
    | sed -n 's/^.*Public-Key: (\([0-9]*\) bit).*$/\1/p')
  [ -n "$bits" ] && [ "$bits" -ge 3072 ] || fail "recipient.pem is not a certificate with an RSA key of 3072 bits or more"
  key=$(openssl x509 -in "$recipient" -outform DER | sha256sum | cut -c 1-16) && [ "$(printf %s "$key" | wc -c)" -eq 16 ] \
    || fail "cannot read recipient.pem"
  cd "$COPY_BACKUPS" || fail "cannot open the backup volume"
  dump=
  if [ -f latest ] && [ ! -L latest ]; then
    dump=$(cat latest)
  else
    # Backups made before backup.sh kept that file: the names sort by time.
    for file in keycloak-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z.dump; do
      [ -f "$file" ] && [ ! -L "$file" ] && dump=$file
    done
    [ -n "$dump" ] || fail "there is no verified backup yet"
  fi
  case "$dump" in
    keycloak-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z.dump) ;;
    *) fail "the newest backup's name is not one" ;;
  esac
  [ -f "$dump" ] && [ ! -L "$dump" ] || fail "$dump is not a file on the volume"
  sum=$(sha256sum < "$dump" | cut -d ' ' -f 1) && [ "$(cat "$dump.sha256")" = "$sum  $dump" ] \
    || fail "$dump fails its checksum"
  part=$COPY_SEALED/part
  openssl cms -encrypt -binary -stream -aes-256-gcm -outform DER -recip "$recipient" \
    -keyopt rsa_padding_mode:oaep -keyopt rsa_oaep_md:sha256 -in "$dump" -out "$part" \
    || fail "cannot encrypt $dump"
  # Read again, so a file that changed after the first sum does not leave as the one that was checked.
  [ "$(sha256sum < "$dump" | cut -d ' ' -f 1)" = "$sum" ] || fail "$dump changed while it was encrypted"
  # The name carries the certificate, so a new one gets a copy of its own, and the encrypted bytes,
  # which differ each time, so no two runs ever write one name.
  own=$(sha256sum < "$part" | cut -c 1-16) && [ "$(printf %s "$own" | wc -c)" -eq 16 ] \
    && mv "$part" "$COPY_SEALED/$dump.$key.$own.cms" || fail "cannot keep the encrypted $dump"
  echo "copy: $dump sealed for certificate $key, its sha256 is $sum"
  ;;

copy)
  # This container sees every key of the Secret, so one that does not belong shows here, also one that
  # starts with a dot. Two dots are the volume's own files.
  keys=$(ls -A "$COPY_CONFIG" | grep -v '^\.\.')
  for key in $keys; do
    case "$key" in
      recipient.pem | rclone.conf | destination) ;;
      *) fail "the Secret keycloak-backup-copy holds $key, which this job does not use: remove it, and if it is a private key, replace that key" ;;
    esac
  done
  if [ -z "$keys" ]; then
    ! sealed || fail "the Secret keycloak-backup-copy is gone, so $name was not copied"
    exit 0
  fi
  configured rclone.conf destination || fail "the Secret keycloak-backup-copy lacks one of: rclone.conf destination"
  sealed || fail "nothing was sealed"
  destination=$(cat "$COPY_CONFIG/destination")
  case "$destination" in
    :* | -* | *:) fail "destination must be <remote in rclone.conf>:<bucket or folder>" ;;
    *:*) ;;
    *) fail "destination must be <remote in rclone.conf>:<bucket or folder>" ;;
  esac
  copy_of=$(printf %s "$name" | cut -d . -f 1-3)
  # One that was cut short does not count and stays; this run then sends another beside it.
  if ! arrived; then
    store copyto --ignore-existing --s3-chunk-size 8M --s3-upload-concurrency 2 \
      "$file" "$destination/$name" || fail "cannot copy $name to the destination"
    arrived || fail "$name at the destination is not the whole copy"
  fi
  echo "copy: $copy_of is at the destination"
  ;;

record)
  sealed || exit 0
  # The time of the data, from the name: keycloak-YYYYMMDDTHHMMSSZ.dump.
  at=$(printf %s "$name" | sed -n 's/^keycloak-\(....\)\(..\)\(..\)T\(..\)\(..\)\(..\)Z\.dump\..*$/\1-\2-\3T\4:\5:\6Z/p')
  # An earlier run that ends late must not take the time back; a time from a wrong clock may go back.
  recorded=$(database -v at="$at" <<'SQL'
UPDATE platform_copy.status SET copied_data_at = CASE WHEN copied_data_at > now() THEN :'at'::timestamptz
  ELSE greatest(copied_data_at, :'at'::timestamptz) END RETURNING 'recorded';
SQL
  ) && [ "$recorded" = recorded ] || fail "$name is at the destination, but the primary did not record it"
  ;;

*)
  fail "unknown step"
  ;;
esac

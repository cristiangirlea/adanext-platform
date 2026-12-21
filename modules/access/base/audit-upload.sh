#!/bin/sh
# The upload step of the audit copies (audit-copy.yaml): the encrypted files in COPY_SEALED go to the
# operator's destination, one folder for each replica, and count only once all are there whole.
# No braces around a variable here: Flux would substitute them when it installs the ConfigMap.
set -u

fail() {
  echo "copy: $*" >&2
  exit 1
}

# This container sees every key of the Secret, so one that does not belong shows here, also one that
# starts with a dot. Two dots are the volume's own files.
keys=$(ls -A "$COPY_CONFIG" | grep -v '^\.\.')
for key in $keys; do
  case "$key" in
    recipient.pem | rclone.conf | destination) ;;
    *) fail "the Secret access-audit-copy holds $key, which this job does not use: remove it, and if it is a private key, replace that key" ;;
  esac
done
if [ -z "$keys" ]; then
  [ ! -f "$COPY_SEALED/pending.json" ] || fail "the Secret access-audit-copy is gone, so nothing was copied"
  exit 0
fi
[ -s "$COPY_CONFIG/rclone.conf" ] && [ -s "$COPY_CONFIG/destination" ] \
  || fail "the Secret access-audit-copy lacks one of: rclone.conf destination"
[ -f "$COPY_SEALED/pending.json" ] || fail "nothing was sealed"
destination=$(cat "$COPY_CONFIG/destination")
[ "$destination" = "$(cat "$COPY_SEALED/destination")" ] || fail "the destination changed during this run; the next one uses it"
case "$destination" in
  :* | -* | *:) fail "destination must be <remote in rclone.conf>:<bucket or folder>" ;;
  *:*) ;;
  *) fail "destination must be <remote in rclone.conf>:<bucket or folder>" ;;
esac

# Name and size of every copy still to come, in this pod's order.
set -- "$COPY_SEALED"/*.cms
[ -f "$1" ] || { echo "copy: no new records"; exit 0; }
store() {
  command=$1
  shift
  rclone "$command" --config "$COPY_CONFIG/rclone.conf" --retries 3 --low-level-retries 3 --contimeout 20s \
    --timeout 2m "$@"
}
for file; do
  name=$(basename "$file")
  there="$destination/$COPY_REPLICA/$(printf %s "$name" | cut -c 1-10)"
  # No other run ever writes this name. One that was cut short stays, and the next run sends another.
  store copyto --ignore-existing --s3-chunk-size 8M --s3-upload-concurrency 2 \
    "$file" "$there/$name" || fail "cannot copy $name to the destination"
  size=$(store lsf --files-only --format s "$there/$name") || fail "cannot read $name back"
  [ "$size" = "$(stat -c %s "$file")" ] || fail "$name at the destination is not the whole copy"
done
echo "copy: $# copies are at the destination"

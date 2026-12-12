#!/bin/sh
# Runs the TLS sidecar's nginx and reloads it when the mounted certificate files change (decision
# 0020): nginx reads its certificate, key and CA only when it starts or reloads. A reload is
# graceful: open connections finish on the old workers.
set -uo pipefail

# The pod's paths and watch interval. The unit tests pass their own as three arguments. No braces
# around a variable here: Flux would substitute them when it installs the ConfigMap.
dir=/etc/tls
conf=/etc/nginx/mtls/nginx.conf
seconds=30
if [ "$#" -eq 3 ]; then
  dir=$1 conf=$2 seconds=$3
fi
set -- "$dir/tls.crt" "$dir/tls.key" "$dir/ca.crt"

# nginx's worker processes, from /proc: a reload nginx accepts starts new ones, one it refuses
# keeps the old.
workers() {
  for stat in /proc/[0-9]*/stat; do
    read -r child _ _ parent _ 2>/dev/null < "$stat" && [ "$parent" = "$pid" ] && printf '%s ' "$child"
  done
}

pid=
stopping=0
# The runtime stops the container with the image's stop signal (QUIT for this image) or TERM;
# nginx stops gracefully on QUIT, letting open connections finish. Set before nginx starts, so no
# stop is missed.
trap 'stopping=1; [ -z "$pid" ] || kill -QUIT "$pid" 2>/dev/null' QUIT TERM INT

# Taken before nginx reads the files: a change in between is then seen and reloaded.
sum=$(cat "$@" | cksum) || sum=none
nginx -c "$conf" &
pid=$!
while [ "$stopping" = 0 ] && kill -0 "$pid" 2>/dev/null; do
  sleep "$seconds" &
  wait "$!"
  now=$(cat "$@" | cksum) || continue
  [ "$now" != "$sum" ] || continue
  # A set is marked loaded only once a worker that was not there before runs; a set nginx refuses,
  # in its test or in the reload itself, is tried again next time.
  before=$(workers)
  nginx -t -q -c "$conf" && nginx -c "$conf" -s reload || continue
  sleep 1 &
  wait "$!"
  for worker in $(workers); do
    case " $before " in
      *" $worker "*) ;;
      *) sum=$now ;;
    esac
  done
done
# A QUIT that reached nginx before it set its handler is lost: repeat it each second until nginx
# is gone.
while [ "$stopping" = 1 ] && kill -0 "$pid" 2>/dev/null; do
  sleep 1 &
  wait "$!"
  kill -QUIT "$pid" 2>/dev/null
done
# nginx's own exit (a crash) is noticed within one interval and ends the container with its status.
wait "$pid"

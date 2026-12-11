#!/usr/bin/env bash
# Checks every module's alerting rules with the metrics store's own promtool, at its pinned image:
# each rules file parses, and each module's rule unit tests (tests/rules-test.yml) pass.
# Needs Docker. Run from anywhere: `make rules` or `bash scripts/rules-check.sh`.
set -uo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
image="$(grep -ho 'quay.io/prometheus/prometheus:[^ ]*' "$root/modules/metrics/base/prometheus.yaml" | head -n 1)"
if [ -z "$image" ]; then
  echo "rules-check: no Prometheus image found in modules/metrics/base/prometheus.yaml" >&2
  exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "rules-check: docker is needed to run promtool" >&2
  exit 1
fi
# Git Bash hands docker a Windows path for the mount and leaves the container's paths alone.
host="$root"
if pwd -W >/dev/null 2>&1; then host="$(cd "$root" && pwd -W)"; fi
export MSYS_NO_PATHCONV=1

rules=()
tests=()
for dir in "$root"/modules/*/; do
  name="$(basename "$dir")"
  [ -f "$dir/base/rules.json" ] && rules+=("modules/$name/base/rules.json")
  [ -f "$dir/tests/rules-test.yml" ] && tests+=("modules/$name/tests/rules-test.yml")
done
if [ "${#rules[@]}" -eq 0 ]; then
  echo "rules-check: no module has base/rules.json" >&2
  exit 1
fi

run() {
  docker run --rm --network none -v "$host:/repo:ro" -w /repo --entrypoint /bin/promtool "$image" "$@"
}
status=0
run check rules "${rules[@]}" || status=1
for t in "${tests[@]}"; do
  echo "rules-check: $t"
  run test rules "$t" || status=1
done
exit "$status"

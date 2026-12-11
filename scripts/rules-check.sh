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
py=python3
if ! command -v python3 >/dev/null 2>&1 || ! python3 -c 'import sys' 2>/dev/null; then py=python; fi

# Rules read platform values (${PLATFORM_...}), which Flux substitutes on a cluster. promtool checks
# a copy with the committed example settings' values in their place, laid out like the repository
# so each test still finds ../base/rules.json; the rule tests assume those values.
# The copy goes to a folder this run creates (mkdir fails on one that exists) inside a temporary
# one; without it the check stops, so it never writes next to the files it copies. Only that
# folder is removed at exit, and the temporary one with rmdir, which removes an empty folder only.
base="$(mktemp -d)" || base=""
if [ -z "$base" ] || [ ! -d "$base" ] || ! mkdir "$base/rules-check"; then
  echo "rules-check: could not create a temporary folder" >&2
  exit 1
fi
work="$base/rules-check"
trap 'rm -rf "$work"; rmdir "$base" 2>/dev/null' EXIT
if ! "$py" - "$root" "$work" <<'EOF'
import glob, os, sys
root, work = os.path.realpath(sys.argv[1]), os.path.realpath(sys.argv[2])
try:
    inside = os.path.commonpath([root, work]) == root
except ValueError:  # on another drive
    inside = False
if not os.path.isabs(sys.argv[2]) or not os.path.isdir(work) or os.listdir(work) or inside:
    sys.exit(f"rules-check: {sys.argv[2]!r} is not a new, empty folder outside the repository")
sys.path.insert(0, root)
from platformctl import common, settings, values
example = common.load_toml(os.path.join(root, "config", "platform.example.toml"))
settings.check(example, os.path.join(root, "modules"))
for path in glob.glob(os.path.join(root, "modules", "*", "base", "rules.json")) + \
        glob.glob(os.path.join(root, "modules", "*", "tests", "rules-test.yml")):
    target = os.path.join(work, os.path.relpath(path, root))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(path, encoding="utf-8") as f:
        text = f.read()
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(values.substitute(text, example) if path.endswith("rules.json") else text)
EOF
then
  echo "rules-check: could not substitute the example settings' values into the rules" >&2
  exit 1
fi

# Git Bash hands docker a Windows path for the mount and leaves the container's paths alone.
host="$work"
if pwd -W >/dev/null 2>&1; then host="$(cd "$work" && pwd -W)"; fi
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

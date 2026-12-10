#!/usr/bin/env bash
# After an edit to a module, the settings template or platformctl, check the module contract at
# once, so a broken contract is seen in the same step, not at the pull request.
# Exit 2 hands the problems back to the agent: a broken contract, or a hook that could not run (a
# check that cannot run must not look like a pass). An edit to any other file exits 0.
set -uo pipefail
cannot_run() { echo "lint-after-edit: $*; the contract was not checked" >&2; exit 2; }
cd "${CLAUDE_PROJECT_DIR:-.}" || cannot_run "cannot enter the project folder"
py=python3
command -v python3 >/dev/null 2>&1 && python3 -c 'import sys' 2>/dev/null || py=python
"$py" -c 'import sys' 2>/dev/null || cannot_run "no working python3 or python"
# Match on the edited file's path only, never on the edit's text.
path=$("$py" -c 'import json, sys; print(json.load(sys.stdin).get("tool_input", {}).get("file_path", ""))') \
  || cannot_run "the hook input was not the JSON Claude Code sends"
path=${path//\\//}
case "$path" in
  */modules/*|*/platform.example.toml|*/platformctl/*) ;;
  *) exit 0 ;;
esac
out=$("$py" -m platformctl lint 2>&1 && "$py" -m platformctl lint --modules tests/fixtures/modules 2>&1 \
      && "$py" -m platformctl check-settings config/platform.example.toml 2>&1)
if [ $? -ne 0 ]; then
  echo "platformctl lint failed after editing $path:" >&2
  echo "$out" >&2
  exit 2
fi
exit 0

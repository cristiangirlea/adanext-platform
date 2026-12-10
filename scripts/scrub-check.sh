#!/usr/bin/env bash
# Fails if a word from the list appears anywhere a push would publish it: a tracked file's content
# or name, a commit message, an author or committer name or email, or the content of any commit
# not yet on the remote (a word added in one commit and removed in the next is still in history).
# One word or name per line, matched case-insensitively as a whole word (so "name" does not match
# "namespace"); blank lines and lines starting with # are skipped. Run it before every push, with a
# list kept outside this repository:
#   scripts/scrub-check.sh ../private/.scrub-words
# Unpushed means not on any branch of the remote you push to: SCRUB_REMOTE, origin by default.
#
# Only a clean "no match" passes. Any other outcome of a search (a crash, an unreadable file) fails
# the check: a check that passes when it cannot run is worse than none.
set -uo pipefail
list=${1:?usage: scrub-check.sh <word list>}
test -r "$list" || { echo "scrub-check: cannot read $list" >&2; exit 2; }
fail() { echo "scrub-check: $*" >&2; exit 2; }
remote=${SCRUB_REMOTE:-origin}
case "$remote" in ''|*[!A-Za-z0-9._-]*) fail "SCRUB_REMOTE must be a remote name" ;; esac
# A folder of our own under the temp root, checked by name before anything removes it.
root=${TMPDIR:-/tmp}
tmp=$(mktemp -d "$root/scrub-check.XXXXXX") || fail "cannot create a temporary folder under $root"
case "$tmp" in "$root"/scrub-check.??????) ;; *) fail "unexpected temporary folder $tmp" ;; esac
[ -d "$tmp" ] && [ ! -L "$tmp" ] || fail "unexpected temporary folder $tmp"
trap 'rm -rf -- "$tmp"' EXIT
# Strip CR and surrounding blanks (with whole-word matching, a stray space would silently turn a
# word off), then drop blank lines and comments. Each step must succeed: a list read halfway must
# not pass as the whole list.
tr -d '\r' < "$list" > "$tmp/raw" || fail "cannot read $list"
sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' "$tmp/raw" > "$tmp/trimmed" || fail "cannot trim $list"
grep -v -e '^$' -e '^#' "$tmp/trimmed" > "$tmp/patterns"
[ $? -le 1 ] || fail "cannot filter $list"
test -s "$tmp/patterns" || fail "$list holds no words"
# Search the whole repository, wherever the script was started from.
top=$(git rev-parse --show-toplevel) || { echo "scrub-check: not inside a git repository" >&2; exit 2; }
cd "$top" || exit 2

# search <description> <directory> <git grep arguments...>: 0 = found, 1 = clean, else = error.
search() {
  local what=$1 dir=$2; shift 2
  git -C "$dir" grep -n -i -w -F -f "$tmp/patterns" "$@"
  case $? in
    0) echo "scrub-check: $what above contain a listed word" >&2; return 0 ;;
    1) return 1 ;;
    *) echo "scrub-check: searching $what failed; treating it as a failure" >&2; exit 2 ;;
  esac
}

# collect <file> <command...>: write the command's output to a file outside the repository, which
# git grep then searches without an index; a failing command fails the check.
collect() {
  local out=$1; shift
  "$@" > "$tmp/$out" || { echo "scrub-check: $* failed" >&2; exit 2; }
}

found=0
# The working copy and the index: what is staged is what the next commit publishes, even when the
# working copy has been cleaned since. Binary files are searched too.
search "tracked files" . -- . && found=1
search "staged files" . --cached -- . && found=1
# Names as they are: NUL-separated output is never quoted or escaped (a tab or a non-ASCII letter
# next to a word would otherwise change it); each name goes on its own line for the search.
collect names-z git ls-files -z
tr '\0' '\n' < "$tmp/names-z" > "$tmp/names" || fail "cannot list file names"
search "file names" "$tmp" --no-index -- names && found=1
if git rev-parse -q --verify HEAD >/dev/null; then
  collect messages git log --format='%H %s%n%b'
  search "commit messages" "$tmp" --no-index -- messages && found=1
  collect people git log --format='%H %an <%ae> %cn <%ce>'
  search "authors and committers" "$tmp" --no-index -- people && found=1
  # Every commit the remote's branches do not have yet: their content, binary files as text, and
  # what merge commits themselves changed (--cc), with names as they are.
  collect history git -c core.quotepath=off log -p --cc --text --format='%H' HEAD --not --remotes="$remote"
  search "unpushed commits' content" "$tmp" --no-index -- history && found=1
fi
test $found -eq 0 || exit 1
echo "scrub-check: no listed word in $(git ls-files | wc -l | tr -d ' ') tracked files, their names, or $(git rev-list --count HEAD 2>/dev/null || echo 0) commits"

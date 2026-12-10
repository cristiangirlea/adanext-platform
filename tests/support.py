"""Helpers shared by the tests that run shell scripts."""
import os
import shutil
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_bash():
    """The bash that runs the repository's scripts.

    On Windows, a bare `bash` from Python can resolve to the WSL launcher in System32, which runs a
    different system; Git's own bash sits next to git. A missing bash fails the test that needs it:
    a check that cannot run must not pass."""
    chosen = os.environ.get("PLATFORM_TEST_BASH") or shutil.which("bash")
    if os.name == "nt" and (not chosen or "system32" in chosen.lower()):
        git = shutil.which("git")
        if git:
            candidate = os.path.join(os.path.dirname(os.path.dirname(git)), "bin", "bash.exe")
            if os.path.isfile(candidate):
                chosen = candidate
    if not chosen:
        raise RuntimeError("no bash found; set PLATFORM_TEST_BASH to one")
    return chosen


def run(args, cwd, stdin="", env=None):
    full_env = dict(os.environ, **(env or {}))
    return subprocess.run(args, cwd=cwd, input=stdin, capture_output=True, text=True,
                          encoding="utf-8", env=full_env, timeout=120)


def git(repo, *args):
    result = run(["git", *args], cwd=repo)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()

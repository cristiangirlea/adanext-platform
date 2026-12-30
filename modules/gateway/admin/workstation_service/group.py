"""Linux child group leader. The supervisor owns the write end of stdin."""
import os
import select
import signal
import subprocess
import sys
import time


def main():
    if os.getpgrp() != os.getpid():
        raise RuntimeError("expected an isolated process group")
    try:
        child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        started = last_alive = time.monotonic()
        print(child.pid, flush=True)
        while True:
            # A delayed poll cannot tell us when a terminated child actually
            # exited. Count only time we observed it alive after creation.
            sample = time.monotonic()
            if child.poll() is not None:
                break
            last_alive = sample
            readable, _, _ = select.select([sys.stdin], [], [], 0.1)
            if readable:  # Parent closed the pipe or requested shutdown.
                break
        # The leader dies with the group. Report the backend result before cleanup.
        if child.returncode == 0:
            print("clean", last_alive - started, flush=True)
    finally:
        # The leader stays alive until the group is reaped, even on a supervisor crash.
        os.killpg(os.getpgrp(), signal.SIGKILL)


if __name__ == "__main__":
    main()

"""Refresh trusted local key snapshots independently of model requests."""
from contextlib import contextmanager
from pathlib import Path
import threading
import time

from .model_identity import _identifier
from .model_route import decode


MAX_BYTES = 256 * 1024
REFRESH_SECONDS = 300
LIFETIME_SECONDS = 900


class SigningKeys:
    """Build a new verifier off the request path, retaining a bounded last good copy."""

    def __init__(self, path, issuer, build, *, clock=time.time, ticks=time.monotonic):
        if not _identifier(issuer) or not callable(build):
            raise ValueError("expected an issuer and verifier builder")
        self.path = Path(path)
        self.issuer = issuer
        self.build = build
        self.clock = clock
        self.ticks = ticks
        self._lock = threading.Lock()
        self._published = 0
        self._deadline = 0
        self._verify = None

    def refresh(self):
        """Return True only for a newer, fully validated snapshot."""
        try:
            with self.path.open("rb") as source:
                raw = source.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                return False
            obj = decode(raw)
            if set(obj) != {"issuer", "refreshed_at", "keys"} or obj["issuer"] != self.issuer:
                return False
            published, keys = obj["refreshed_at"], obj["keys"]
            if (type(published) is not int or not isinstance(keys, list) or not keys
                    or not 0 <= self.clock() - published < LIFETIME_SECONDS):
                return False
            verify = self.build(keys)
            if not callable(verify):
                return False
        except Exception:
            # Loading may include library errors. Never expose the file or
            # diagnostics to clients and never renew a previous deadline.
            return False
        with self._lock:
            age = self.clock() - published
            if published <= self._published or not 0 <= age < LIFETIME_SECONDS:
                return False
            self._published = published
            self._deadline = self.ticks() + LIFETIME_SECONDS - age
            self._verify = verify
            return True

    def _current(self):
        with self._lock:
            if (self.ticks() >= self._deadline
                    or not 0 <= self.clock() - self._published < LIFETIME_SECONDS):
                self._verify = None
            return self._verify

    def ready(self):
        return self._current() is not None

    def __call__(self, credential):
        verify = self._current()
        if verify is None:
            raise RuntimeError("workload signing keys unavailable")
        return verify(credential)

    @contextmanager
    def refreshing(self, *, interval=REFRESH_SECONDS, background=False):
        """Load synchronously by default. A standalone process can bound both waits."""
        if type(interval) not in (int, float) or not 0 < interval <= REFRESH_SECONDS:
            raise ValueError("expected a refresh interval in (0, 300] seconds")
        stop = threading.Event()

        def run():
            if background:
                self.refresh()
            while not stop.wait(interval):
                self.refresh()

        if not background:
            self.refresh()
        worker = threading.Thread(target=run, name="workload-keys",
                                  daemon=True if background else None)
        worker.start()
        try:
            yield self
        finally:
            stop.set()
            worker.join(timeout=1 if background else None)

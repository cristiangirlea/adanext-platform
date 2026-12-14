"""One local outcome per chat POST, using only gateway-owned metadata."""
from dataclasses import dataclass, field
import secrets
import time

from platformctl.registry import SCOPE


def random_id(size):
    value = secrets.token_hex(size)
    while not int(value, 16):
        value = secrets.token_hex(size)
    return value


@dataclass
class Trace:
    started: float = field(default_factory=time.monotonic)
    trace_id: str = field(default_factory=lambda: random_id(16))
    status: int | None = None
    outcome: str | None = None
    scope: dict = field(default_factory=dict)

    def resolved(self, route):
        self.scope = {key: route[key] for key in SCOPE}

    def provider_headers(self):
        return {"Content-Type": "application/json",
                "traceparent": f"00-{self.trace_id}-{random_id(8)}-01"}

    def finish(self, sink):
        if sink is None:
            return
        elapsed = int((time.monotonic() - self.started) * 1000)
        event = {**self.scope, "trace_id": self.trace_id, "status": self.status,
                 "outcome": self.outcome or "internal_error", "elapsed_ms": elapsed}
        try:
            sink(event)
        except Exception:
            return

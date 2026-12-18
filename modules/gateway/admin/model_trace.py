"""One local outcome per chat POST, with scoped metadata and optional token counts."""
from dataclasses import dataclass, field
import secrets
import time

from platformctl.registry import SCOPE
from .model_quota import MAX_COUNT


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
    reserved: dict | None = None
    reported: dict | None = None
    admission_wait_ms: int | None = None
    admission_lost: bool = False

    def usage(self, report):
        if self.reserved is None or not isinstance(report, dict):
            return
        inputs = report.get("prompt_tokens")
        outputs = report.get("completion_tokens")
        if type(inputs) is not int or type(outputs) is not int:
            return
        total = report.get("total_tokens", inputs + outputs)
        if (type(total) is int and total == inputs + outputs and total <= MAX_COUNT
                and inputs > 0 and outputs >= 0):
            self.reported = {"input_tokens": inputs, "output_tokens": outputs}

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
        if self.admission_wait_ms is not None:
            event["admission_wait_ms"] = self.admission_wait_ms
            event["admission_lost"] = self.admission_lost
        if self.reserved is not None:
            event["reserved"] = self.reserved
        if self.outcome == "completed" and self.reported is not None:
            event["reported"] = self.reported
        try:
            sink(event)
        except Exception:
            return

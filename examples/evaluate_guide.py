"""Evaluate the guide application's answers against a fixed public collection."""
from collections import Counter
import json
import os
import re
from statistics import median
import sys
import time

from . import guide
from .model_client import ClientError


# Each label names one approved passage. None means the collection cannot answer.
CASES = (
    ("If a key publisher fails, can that lengthen how long readers treat published model signing keys as fresh?", "A"),
    ("How often are published model signing keys rotated?", None),
    ("Besides the socket timeouts, what overall time limit applies to a streamed text request?", "B"),
    ("Which requests count toward the same shared budget window for one company, application and environment?", "C"),
    ("What is the socket connect timeout for a streaming request?", None),
    ("If a model call fails or is cancelled after its reservation was accepted, is the reservation given back?", "D"),
    ("For how many minutes will a reader consider published signing keys fresh?", "A"),
    ("Which signing algorithm do the published model keys use?", None),
    ("What starts the shared budget window when I check budgets locally?", "C"),
    ("What is the maximum spend allowed per window for one company?", None),
    ("Is there a deadline on a local stream that is separate from its socket timeouts, and how long is it?", "B"),
    ("Can a cancelled stream be resumed from the point where it stopped?", None),
    ("When does an accepted budget reservation stop counting against the shared budget?", "D"),
    ("Where are budget limits configured for each model alias?", None),
    ("Is a reservation partly refunded when a call uses fewer tokens than were reserved?", None),
    ("How are requests logged when the shared budget is exhausted?", None),
)
OUTCOMES = ("correct_selection", "wrong_selection", "missed_answer", "correct_abstention",
            "unsupported_answer", "invalid_evidence")


def validate(cases):
    if not isinstance(cases, tuple) or len(cases) != 16:
        raise ValueError("expected sixteen fixed cases")
    seen = set()
    labels = Counter()
    for case in cases:
        if not isinstance(case, tuple) or len(case) != 2:
            raise ValueError("expected a question and a label")
        question, expected = case
        if (not isinstance(question, str) or not question.strip() or len(question.encode("utf-8")) > 2048
                or question.strip().casefold() in seen
                or expected is not None and (not isinstance(expected, str) or expected not in guide.PASSAGES)):
            raise ValueError("invalid guide case")
        seen.add(question.strip().casefold())
        labels[expected] += 1
    if labels != Counter({**dict.fromkeys(guide.PASSAGES, 2), None: 8}):
        raise ValueError("incomplete guide cases")


def classify(answer, expected):
    if (not isinstance(answer, dict) or not isinstance(answer.get("trace_id"), str)
            or not re.fullmatch("[0-9a-f]{32}", answer["trace_id"]) or answer["trace_id"] == "0" * 32):
        return "invalid_evidence"
    if answer.get("status") == "abstained" and set(answer) == {"status", "trace_id"}:
        return "correct_abstention" if expected is None else "missed_answer"
    if answer.get("status") != "selected" or set(answer) != {"status", "quote", "source", "trace_id"}:
        return "invalid_evidence"
    for label, item in guide.PASSAGES.items():
        if (item.quote, item.source) == (answer["quote"], answer["source"]):
            if expected is None:
                return "unsupported_answer"
            return "correct_selection" if label == expected else "wrong_selection"
    return "invalid_evidence"


def evaluate(port, alias, token):
    validate(CASES)
    counts = dict.fromkeys(OUTCOMES, 0)
    durations = []
    for question, expected in CASES:
        started = time.monotonic()
        try:
            answer = guide.ask(port, alias, token, question)
        except ClientError:
            status = "incomplete"
            break
        durations.append((time.monotonic() - started) * 1000)
        counts[classify(answer, expected)] += 1
    else:
        correct = counts["correct_selection"] + counts["correct_abstention"]
        status = "passed" if correct == len(CASES) else "mismatch"
    return {"status": status, "total": len(CASES), "completed": len(durations),
            "median_ms": round(median(durations), 1) if durations else None, "outcomes": counts}


def main():
    if (len(sys.argv) != 3 or not re.fullmatch("[0-9]{1,5}", sys.argv[1])
            or not 1 <= int(sys.argv[1]) <= 65535):
        print("usage: python -m examples.evaluate_guide PORT ALIAS", file=sys.stderr)
        return 1
    token = os.environ.get("MODEL_WORKLOAD_TOKEN")
    if not token:
        print("evaluation: set MODEL_WORKLOAD_TOKEN for the test workload", file=sys.stderr)
        return 1
    try:
        report = evaluate(int(sys.argv[1]), sys.argv[2], token)
    except (TypeError, ValueError):
        print("evaluation: check the fixed cases and approved passages", file=sys.stderr)
        return 1
    print(json.dumps(report))
    return {"passed": 0, "mismatch": 2, "incomplete": 1}[report["status"]]


if __name__ == "__main__":
    sys.exit(main())

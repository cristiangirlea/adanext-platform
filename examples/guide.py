"""Answer a question by selecting one approved passage from the gateway guide."""
from dataclasses import dataclass
import json
import os
import sys

from .model_client import ClientError, complete


@dataclass(frozen=True)
class Passage:
    section: str
    quote: str

    @property
    def source(self):
        return "modules/gateway/README.md#" + self.section.lower().replace(" ", "-")


PASSAGES = {
    "A": Passage("Publish model signing keys from a realm",
                 "A failed publisher cannot extend the reader's 15-minute freshness window."),
    "B": Passage("Stream text and cancel a local request",
                 "A stream has a 120-second deadline in addition to the socket timeouts."),
    "C": Passage("Check shared model budgets locally",
                 "The first accepted request opens a 60-second window shared by both modes and all aliases of "
                 "one company, application and environment."),
    "D": Passage("Check shared model budgets locally",
                 "An accepted reservation lasts until the window expires, including on a failed or cancelled call."),
}
SYSTEM = ("Choose the single passage whose facts answer the question, even when the wording differs. "
          "For a yes or no question, choose the passage that establishes the answer. "
          "Return only the letter. If no passage supports an answer, return NONE.\n" +
          "\n".join(f"{key}: {item.quote}" for key, item in PASSAGES.items()))


def ask(port, alias, token, question):
    result = complete(port, alias, token, SYSTEM, question)
    passage = PASSAGES.get(result.text.strip())
    if passage is None:
        return {"status": "abstained", "trace_id": result.trace_id}
    return {"status": "selected", "quote": passage.quote, "source": passage.source,
            "trace_id": result.trace_id}


def main():
    if len(sys.argv) != 3 or not sys.argv[1].isascii() or not sys.argv[1].isdigit() or len(sys.argv[1]) > 5:
        print("usage: python -m examples.guide PORT ALIAS < question.txt", file=sys.stderr)
        return 1
    try:
        raw = sys.stdin.buffer.read(2049)
        if len(raw) > 2048 or not raw.strip():
            raise ValueError
        question = raw.decode("utf-8").strip()
        if not question:
            raise ValueError
    except (OSError, ValueError):
        print("guide: supply a UTF-8 question of up to 2048 bytes on stdin", file=sys.stderr)
        return 1
    try:
        answer = ask(int(sys.argv[1]), sys.argv[2], os.environ.get("MODEL_WORKLOAD_TOKEN"), question)
    except ClientError as error:
        print(f"guide: {error}", file=sys.stderr)
        return 1
    print(json.dumps(answer))
    return 0 if answer["status"] == "selected" else 3


if __name__ == "__main__":
    sys.exit(main())

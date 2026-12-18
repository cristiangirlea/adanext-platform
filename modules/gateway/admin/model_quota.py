"""Reserve a request and its token allowance together in a shared Valkey window."""
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Callable


# Lua numbers represent every integer in this range exactly.
MAX_COUNT = (1 << 53) - 1
WINDOW_SECONDS = 60

# One key per registration. A refusal never increments a counter or moves the expiry.
# Use one write so a failed update cannot leave the two budgets out of sync.
RESERVE = """
local previous = redis.call('GET', KEYS[1])
local requests, tokens = 0, 0
if previous then
    local r, t = string.match(previous, '^(%d+):(%d+)$')
    if not r or redis.call('PTTL', KEYS[1]) < 0 then return -1 end
    requests, tokens = tonumber(r), tonumber(t)
    if requests < 1 or tokens < 1 or requests > 9007199254740991 or tokens > 9007199254740991 then
        return -1
    end
end
local cost = tonumber(ARGV[3])
if requests >= tonumber(ARGV[1]) then return 1 end
if cost > tonumber(ARGV[2]) - tokens then return 2 end
local updated = string.format('%.0f:%.0f', requests + 1, tokens + cost)
if previous then
    redis.call('SET', KEYS[1], updated, 'KEEPTTL')
else
    redis.call('SET', KEYS[1], updated, 'EX', ARGV[4])
end
return 0
"""


def registration_key(route):
    scope = [route[field] for field in ("company", "application", "environment")]
    digest = sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
    return f"model-quota:v1:{digest}"


def count(value):
    if type(value) is not int or not 1 <= value <= MAX_COUNT:
        raise ValueError("expected a positive, exact quota count")
    return value


@dataclass(frozen=True)
class ValkeyQuota:
    """Supply a bounded Valkey EVAL callable and a trusted model-specific input counter."""
    evaluate: Callable
    count_input: Callable
    output_tokens: int

    def __post_init__(self):
        if not callable(self.evaluate) or not callable(self.count_input):
            raise ValueError("expected a store and an input counter")
        count(self.output_tokens)

    def admit(self, route, messages):
        refusal, _ = self.reserve(route, messages)
        return refusal

    def reserve(self, route, messages, *, before_reserve=None):
        """Return the decision and the input count used for that single attempt."""
        requests = count(route["requests_per_minute"])
        tokens = count(route["tokens_per_minute"])
        inputs = count(self.count_input(route["provider"], route["deployment"], messages))
        cost = inputs + self.output_tokens
        if cost > tokens:
            return "token_limit", inputs
        if before_reserve is not None:
            before_reserve()
        result = self.evaluate(RESERVE, 1, registration_key(route), requests, tokens, cost, WINDOW_SECONDS)
        if type(result) is not int or result not in (0, 1, 2):
            raise ValueError("invalid quota response")
        return (None, "request_limit", "token_limit")[result], inputs

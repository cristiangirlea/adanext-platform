"""Coordinate one local deployment slot without storing prompts or reserving tokens."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import secrets
import threading
import time

from platformctl.registry import SCOPE, identifier, scope
from .model_quota import registration_key
from .model_store import QuotaStore, _command


MAX_WAIT_MS = 10000
POLL_SECONDS = 0.1
RENEW_SECONDS = 3
CLEANUP_SECONDS = 0.25
LEASE_MS = 15000
MAX_WAITERS = 32
PER_SCOPE = 4
QUEUED, GRANTED, FULL, GONE, REMOVED = range(5)
REPLIES = {b":%d\r\n" % code: code for code in (QUEUED, GRANTED, FULL, GONE, REMOVED)}

# One bounded queue. After a turn, move that registration's remaining work to
# the back, preserving FIFO within each registration. Only the head may claim.
ADMIT = """
local op, app, id = ARGV[1], ARGV[2], ARGV[3]
local wait, lease, total, per_app = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local saved = redis.call('GET', KEYS[1])
local owner, queue, tail = false, {}, {}
local function mine(entry)
    return entry.app == app and entry.id == id
end
local matched, same, relinquished = false, 0, false
if saved then
    if #saved > 8192 or redis.call('PTTL', KEYS[1]) < 0 then return -1 end
    local state = cjson.decode(saved)
    owner = state.owner
    if owner == nil or #state.queue > total then return -1 end
    if owner then
        if owner.expires <= now or (op == 'leave' and mine(owner)) then
            relinquished = owner.app
            matched = owner.expires > now and mine(owner)
            owner = false
        elseif mine(owner) then
            if op ~= 'renew' then return -1 end
            owner.expires = now + lease
            matched = true
        end
    end
    for _, entry in ipairs(state.queue) do
        if entry.expires > now then
            if mine(entry) then
                if op == 'join' then return -1 end
                matched = true
            end
            if op ~= 'leave' or not mine(entry) then
                if entry.app == app then same = same + 1 end
                table.insert(entry.app == relinquished and tail or queue, entry)
            end
        end
    end
    for _, entry in ipairs(tail) do table.insert(queue, entry) end
end
local result
if op == 'leave' then
    result = matched and 4 or 3
elseif op == 'renew' then
    if not owner or not mine(owner) then return 3 end
    result = 1
else
    if op == 'join' then
        if #queue >= total or same >= per_app then return 2 end
        table.insert(queue, {app=app, id=id, expires=now + wait})
    elseif not matched then
        return 3
    end
    result = 0
    if not owner and mine(queue[1]) then
        owner = table.remove(queue, 1)
        owner.expires = now + lease
        result = 1
    end
end
local encoded = cjson.encode({owner=owner, queue=queue})
redis.call('SET', KEYS[1], encoded, 'PX', math.max(lease, wait))
return result
"""


class AdmissionError(Exception):
    """Coordination failed or the lease is no longer confirmed."""
    cleanup_uncertain = False


class QueueFull(AdmissionError):
    """One of the deployment or registration waiting limits was reached."""


class WaitExpired(AdmissionError):
    """No slot became available before the waiting deadline."""


class Cancelled(AdmissionError):
    """The caller stopped waiting."""


@dataclass(frozen=True)
class Ticket:
    deployment: str
    registration: str
    nonce: str

    @classmethod
    def create(cls, route):
        scope(*(route[field] for field in SCOPE))
        destination = [identifier(route[name], name) for name in ("provider", "deployment")]
        digest = sha256(json.dumps(destination, separators=(",", ":")).encode()).hexdigest()
        return cls(digest, registration_key(route).split(":")[-1], secrets.token_hex(16))


class AdmissionStore(QuotaStore):
    """Use a separate, fixed operation on the dedicated mutual TLS store."""

    def change(self, action, ticket, wait_ms, timeout):
        if (action not in ("join", "poll", "leave", "renew") or not isinstance(ticket, Ticket)
                or not all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
                           for value in (ticket.deployment, ticket.registration))
                or not isinstance(ticket.nonce, str) or not re.fullmatch(r"[a-f0-9]{32}", ticket.nonce)
                or type(wait_ms) is not int or not 1 <= wait_ms <= MAX_WAIT_MS
                or type(timeout) not in (int, float) or not 0 < timeout <= min(self.timeout, 5)):
            raise ValueError("invalid admission operation")
        payload = _command(("EVAL", ADMIT, 1, "model-admission:v1:" + ticket.deployment,
                            action, ticket.registration, ticket.nonce, wait_ms, LEASE_MS, MAX_WAITERS, PER_SCOPE))
        return self._exchange(payload, REPLIES, timeout=timeout)


@dataclass(frozen=True)
class Admission:
    store: AdmissionStore
    wait_ms: int

    def __post_init__(self):
        if (not isinstance(self.store, AdmissionStore) or self.store.timeout > 5
                or type(self.wait_ms) is not int or not 1 <= self.wait_ms <= MAX_WAIT_MS):
            raise ValueError("expected an admission store and a bounded wait")

    def _change(self, action, ticket, seconds, *, deadline=None):
        try:
            return self.store.change(action, ticket, self.wait_ms, min(seconds, self.store.timeout))
        except TimeoutError:
            if deadline is not None and time.monotonic() >= deadline:
                raise WaitExpired from None
            raise AdmissionError("admission store unavailable") from None
        except (OSError, ValueError):
            raise AdmissionError("admission store unavailable") from None

    def release(self, ticket):
        result = self._change("leave", ticket, CLEANUP_SECONDS)
        if result not in (REMOVED, GONE):
            raise AdmissionError("unexpected release reply")
        return result == REMOVED

    def renew(self, ticket):
        if self._change("renew", ticket, self.store.timeout) != GRANTED:
            raise AdmissionError("grant not confirmed")

    def acquire(self, route, cancelled):
        return self._acquire(route, cancelled)[0]

    def grant(self, route, cancelled):
        ticket, started = self._acquire(route, cancelled)
        return Grant(self, ticket, started)

    def _acquire(self, route, cancelled):
        ticket = Ticket.create(route)
        deadline = time.monotonic() + self.wait_ms / 1000
        action = "join"
        pending = False
        try:
            while True:
                if cancelled():
                    raise Cancelled
                started = time.monotonic()
                left = deadline - started
                if left <= 0:
                    raise WaitExpired
                pending = True
                result = self._change(action, ticket, left, deadline=deadline)
                if result == FULL and action == "join":
                    pending = False
                    raise QueueFull
                if result == GONE and action == "poll":
                    pending = False
                    raise WaitExpired
                if result == GRANTED:
                    if cancelled():
                        raise Cancelled
                    if time.monotonic() >= deadline:
                        raise WaitExpired
                    pending = False
                    return ticket, started
                if result != QUEUED:
                    raise AdmissionError("unexpected admission reply")
                action = "poll"
                time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))
        except BaseException as error:
            if pending:
                # A lost reply can also mean the grant succeeded. Drop only
                # this ticket without changing the original failure.
                try:
                    self.release(ticket)
                except AdmissionError:
                    if isinstance(error, AdmissionError):
                        error.cleanup_uncertain = True
                    error.add_note("Ticket cleanup was not confirmed. Store expiry still applies.")
            raise


class Grant:
    """Maintain one ticket while a handler owns the provider slot."""

    def __init__(self, admission, ticket, started):
        self.admission = admission
        self.ticket = ticket
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.until = started + LEASE_MS / 1000
        self.worker = threading.Thread(target=self._refresh, name="model-grant", daemon=True)

    def check(self):
        if self.lost.is_set() or time.monotonic() >= self.until:
            self.lost.set()
            raise AdmissionError("provider grant lost")

    def _refresh(self):
        try:
            while not self.stop.wait(RENEW_SECONDS):
                self.check()
                started = time.monotonic()
                self.admission.renew(self.ticket)
                self.check()
                self.until = started + LEASE_MS / 1000
        except Exception:
            self.lost.set()

    def __enter__(self):
        try:
            self.worker.start()
        except RuntimeError:
            self.close()
            raise AdmissionError("renewal unavailable") from None
        return self

    def close(self):
        self.stop.set()
        if self.worker.ident is not None:
            self.worker.join()
        try:
            if not self.admission.release(self.ticket):
                self.lost.set()
        except AdmissionError:
            self.lost.set()

    def __exit__(self, *exc):
        self.close()

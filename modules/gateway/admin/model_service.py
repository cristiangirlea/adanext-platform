"""Run one workload-authenticated model deployment on loopback."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import signal
import socket
import sys
import threading

from platformctl.common import load_toml
from platformctl.registry import SCOPE, check_table, load
from .model_admission import Admission, AdmissionStore
from .model_identity import Binding, WorkloadBindings
from .model_quota import ValkeyQuota, count
from .model_route import ChatHandler, LOOPBACK, LlamaCppCounter, LocalRoute, Scope
from .model_store import QuotaStore


DRAIN_SECONDS = 10
STORE_FILES = ("ca_file", "cert_file", "key_file")


@contextmanager
def output():
    """Serialize events without holding handlers or shutdown on a slow consumer."""
    events = queue.Queue(maxsize=256)
    closing = threading.Event()

    def send(event):
        try:
            events.put_nowait(event)
        except queue.Full:
            # Telemetry is best effort. Never retain an unbounded backlog.
            pass

    def write():
        try:
            while not closing.is_set() or not events.empty():
                try:
                    event = events.get(timeout=0.1)
                except queue.Empty:
                    continue
                line = memoryview((json.dumps(event) + "\n").encode("ascii"))
                while line:
                    written = os.write(sys.stdout.fileno(), line)
                    if not written:
                        return
                    line = line[written:]
        except (OSError, ValueError):
            return

    worker = threading.Thread(target=write, name="model-events", daemon=True)
    worker.start()
    try:
        yield send
    finally:
        closing.set()
        worker.join(timeout=1)


class Handler(ChatHandler):
    def do_GET(self):
        if self.path == "/livez":
            status = 200
        elif self.path == "/readyz":
            status = 200 if self.server.ready() else 503
        else:
            status = 404
        self.begin_reply(status, "text/plain", 0)


class Service(LocalRoute):
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, registry, auth, counter, keys, quota, port, admission=None):
        self.keys = keys
        self.counter = counter
        self.pending = set()
        self.condition = threading.Condition()
        super().__init__(registry, auth, {counter.provider: counter.port}, timeout=counter.timeout,
                         quota=quota, port=port, admission=admission)
        self.RequestHandlerClass = Handler

    def server_bind(self):
        super().server_bind()
        if self.server_port == self.counter.port:
            raise ValueError("the provider needs a separate port")
        address, port = self.quota.evaluate.endpoint
        if address == LOOPBACK and port in (self.server_port, self.counter.port):
            raise ValueError("the local store needs a separate port")

    def ready(self):
        if not self.keys.ready():
            return False
        try:
            socket.create_connection((LOOPBACK, self.counter.port), timeout=1).close()
            self.quota.evaluate.ping()
            return self.keys.ready()
        except (OSError, ValueError):
            return False

    def handle_error(self, request, client_address):
        # A handler exception can include private request data.
        if self.sink is not None:
            self.sink({"outcome": "handler_error"})

    def process_request(self, request, client_address):
        with self.condition:
            self.pending.add(request)
            self.condition.notify_all()
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self.condition:
                self.pending.discard(request)
                self.condition.notify_all()

    def run(self, stopping, *, grace=DRAIN_SECONDS):
        with output() as self.sink, self.keys.refreshing(background=True):
            with self:
                self.timeout = 0.2
                self.sink({"listening": self.server_port})
                while not stopping():
                    self.handle_request()
            with self.condition:
                if not self.condition.wait_for(lambda: not self.pending, grace):
                    self.sink({"outcome": "drain_timeout"})


def deployment(registry, bindings, output):
    scopes = {binding.scope for binding in bindings}
    destinations = set()
    for row in registry.inventory():
        fields = tuple(row[name] for name in SCOPE)
        if Scope(*fields) in scopes:
            count(row["requests_per_minute"])
            if count(row["tokens_per_minute"]) <= count(output):
                raise ValueError("leave room for input tokens")
            for alias in row["allowed_aliases"]:
                route = registry.resolve(*fields, alias)
                destinations.add((route["provider"], route["deployment"]))
    if len(destinations) != 1:
        raise ValueError("expected one provider and deployment")
    return destinations.pop()


def configure(path, verifier):
    config = load_toml(path)
    wait = config.pop("admission_wait_ms", None)
    check_table(config, ("registry", "listen_port", "provider_port", "timeout", "output_tokens",
                         "identity", "binding", "store"), "service")

    def local(value):
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError("expected a local file name")
        return path.parent / value

    registry = load(local(config["registry"]))
    identity = config["identity"]
    check_table(identity, ("snapshot", "issuer", "audience"), "identity")
    options = dict(issuer=identity["issuer"], audience=identity["audience"])
    keys = verifier(local(identity["snapshot"]), **options)
    if not isinstance(config["binding"], list):
        raise ValueError("expected workload bindings")
    bindings = []
    for row in config["binding"]:
        check_table(row, ("subject", "client", *SCOPE), "binding")
        bindings.append(Binding(row["subject"], row["client"], Scope(*(row[name] for name in SCOPE))))
    auth = WorkloadBindings(registry, bindings, verify=keys, **options)
    output = config["output_tokens"]
    counter = LlamaCppCounter(*deployment(registry, bindings, output),
                              config["provider_port"], config["timeout"])
    store = config["store"]
    check_table(store, ("address", "port", "server_name", *STORE_FILES), "store")
    for field in STORE_FILES:
        store[field] = local(store[field])
    client = QuotaStore(**store) if wait is None else AdmissionStore(**store)
    admission = None if wait is None else Admission(client, wait)
    quota = ValkeyQuota(client, counter, output)
    return Service(registry, auth, counter, keys, quota, config["listen_port"], admission)


def main():
    if len(sys.argv) != 2:
        print("usage: python -m modules.gateway.admin.model_service FILE.toml", file=sys.stderr)
        return 2
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    try:
        from .model_verifier import workload_verifier
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), stop)
        with configure(Path(sys.argv[1]), workload_verifier) as service:
            service.run(lambda: stopping)
    except Exception:
        print("Model service failed. Check dependencies, configuration and ports.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

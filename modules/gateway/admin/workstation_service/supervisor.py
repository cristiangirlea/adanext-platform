"""Supervise the gateway and exactly one loopback listener per service."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import signal
import time
from urllib.parse import urlsplit

from platformctl.common import Invalid
from . import processes, state
from .config import BINARY

TICK = 0.25
START_TIMEOUT = 30
MIN_CLEAN_RUNTIME = 10
MAX_DELAY = 60
MAX_LOG_BYTES = 256 * 1024
GATEWAY = "@gateway"


def event(folder, name, message):
    # Lifecycle only. Never copy backend output, arguments or request data into the log.
    path = folder / "service.log"
    if path.exists() and path.stat().st_size >= MAX_LOG_BYTES:
        state.put(path, b"")
    with open(path, "a", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        stream.write(f"{int(time.time())} {name} {message}\n")


def environment():
    return {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "LANG")
            if key in os.environ}


class Worker:
    def __init__(self, name, argv, ports):
        self.name, self.argv, self.ports = name, argv, ports
        self.child = None
        self.retry_at = self.started = self.failures = 0
        self.status = "waiting"
        self.listening_since = None

    def stop(self, reason):
        if self.child:
            self.child.close()
            self.child = None
        self.status = reason
        self.listening_since = None

    def failure(self, folder, reason, now):
        self.stop(reason)
        self.retry_at = now + min(2 ** self.failures, MAX_DELAY)
        self.failures = min(self.failures + 1, 6)
        event(folder, self.name, reason)

    def advance(self, folder, owners, now):
        if self.child:
            if not self.child.alive():
                if (self.name != GATEWAY and self.listening_since is not None
                        and now - self.started >= MIN_CLEAN_RUNTIME
                        and self.child.exited_cleanly(MIN_CLEAN_RUNTIME)):
                    self.stop("clean exit")
                    self.retry_at = 0
                    event(folder, self.name, self.status)
                else:
                    self.failure(folder, "exited", now)
                return False
            if any(owners[p] and owners[p] != [self.child.pid] for p in self.ports):
                self.failure(folder, "unexpected listener", now)
                return False
            if all(owners[p] == [self.child.pid] for p in self.ports):
                if self.listening_since is None:
                    self.listening_since = now
                if now - self.listening_since >= START_TIMEOUT:
                    self.failures = 0
                self.status = "listening"
                return True
            # A socket may close before the OS or group leader reports the exit.
            # Take the gateway down now, then classify the exit on the next tick.
            if (self.name != GATEWAY and self.status == "listening" and self.listening_since is not None
                    and now - self.started >= MIN_CLEAN_RUNTIME):
                self.status = "checking exit"
                return False
            if self.listening_since is not None or self.status == "listening" or now - self.started >= START_TIMEOUT:
                self.failure(folder, "listener missing", now)
            return False
        if any(owners[p] for p in self.ports):
            self.status = "port occupied"
            return False
        if now < self.retry_at:
            return False
        env = environment()
        if self.name == GATEWAY:
            try:
                state.verify(folder / BINARY)
            except (Invalid, OSError):
                self.failure(folder, "binary verification failed", now)
                return False
        else:
            env.update(WORKSTATION_HOST="127.0.0.1", WORKSTATION_PORT=str(self.ports[0]),
                       WORKSTATION_TOKEN_FILE=str(folder / f"{self.name}.token"))
        try:
            self.child = processes.Child(self.argv, env, folder)
        except OSError:
            self.failure(folder, "start failed", now)
            return False
        self.status, self.started = "starting", now
        event(folder, self.name, "started")
        return False

    def report(self):
        return {"pid": self.child.pid if self.child else None, "status": self.status}


def workers(folder, services):
    route = next(iter(services.values()))[0]
    ports = [urlsplit(route["client_url"]).port]
    ports.extend(int(value.rsplit(":", 1)[1]) for value in route["listeners"].values())
    gateway = Worker(GATEWAY, [folder / BINARY, "-f", folder / "gateway.json"], ports)
    backends = {name: Worker(name, argv, [port]) for name, (_, port, argv) in services.items()}
    return gateway, backends


def pause_gateway(folder, gateway, reason):
    # Do not discard an independent crash on a tick that also loses a backend.
    if gateway.child and not gateway.child.program_alive():
        gateway.failure(folder, "exited", time.monotonic())
    else:
        gateway.stop(reason)


def tick(folder, gateway, backends):
    all_workers = [gateway, *backends.values()]
    ports = [p for worker in all_workers for p in worker.ports]
    pids = [worker.child.pid for worker in all_workers if worker.child]
    try:
        owners = processes.listeners(ports, pids)
    except OSError:
        pause_gateway(folder, gateway, "listener ownership unavailable")
        return
    # Close the route before any backend teardown or restart can block.
    if gateway.child and any(not worker.child or owners[port] != [worker.child.pid]
                             for worker in backends.values() for port in worker.ports):
        pause_gateway(folder, gateway, "waiting for backends")
    now = time.monotonic()
    ready = True
    for worker in backends.values():
        if not worker.advance(folder, owners, now):
            pause_gateway(folder, gateway, "waiting for backends")
            ready = False
    if ready:
        gateway.advance(folder, owners, now)


def serve(folder):
    state.checked(folder)
    if not (folder / "profile.toml").is_file():
        raise Invalid("no installation in this folder")
    with ExitStack() as lifetime:
        # Readers must not pair a newly held service lock with a previous
        # generation's report, even while Windows delays removal of the file.
        with state.locked(folder, publication=True), ExitStack() as startup:
            startup.enter_context(state.locked(folder, startup=True))
            services = state.prepare(folder)
            status = folder / "status.json"
            state.retry_sharing(lambda: status.unlink(missing_ok=True))
            # On failure, drop the service lock before readers can resume.
            lifetime.enter_context(startup.pop_all())
        gateway, backends = workers(folder, services)
        if os.name == "nt":
            processes.windows_job()
        generation = secrets.token_hex(16)
        request = folder / "control.json"
        request.unlink(missing_ok=True)
        previous = None
        pending = None
        stopping = False

        def shutdown(*_):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        try:
            while not stopping:
                if request.exists():
                    action = json.loads(request.read_bytes())
                    request.unlink()
                    if action["generation"] == generation:
                        if action["command"] == "stop":
                            break
                        worker = backends[action["service"]]
                        pause_gateway(folder, gateway, "restarting backend")
                        worker.stop("restart requested")
                        worker.retry_at = 0
                        pending = action
                tick(folder, gateway, backends)
                report = {"generation": generation, "pid": os.getpid(), "gateway": gateway.report(),
                          "restarted": None,
                          "services": {name: w.report() for name, w in backends.items()}}
                if pending and report["services"][pending["service"]]["status"] == "listening":
                    # Older controllers have no request ID and observe the PID change.
                    report["restarted"] = pending.get("id")
                if report != previous:
                    state.put(status, json.dumps(report).encode())
                    previous = report
                time.sleep(TICK)
        finally:
            gateway.stop("stopped")
            for worker in backends.values():
                worker.stop("stopped")
            state.retry_sharing(lambda: status.unlink(missing_ok=True))
            request.unlink(missing_ok=True)
            event(folder, GATEWAY, "stopped")


def running(folder):
    with state.locked(folder, publication=True):
        try:
            with state.locked(folder):
                return None
        except Invalid:
            path = folder / "status.json"
            try:
                return json.loads(state.retry_sharing(path.read_bytes))
            except FileNotFoundError:
                raise Invalid("service is starting or stopping, retry shortly") from None


def control(folder, command, name=None):
    state.checked(folder)
    if not (folder / "profile.toml").is_file():
        raise Invalid("no installation in this folder")
    if command == "status":
        report = running(folder)
        if not report:
            return {"status": "stopped"}
        return {k: report[k] for k in ("pid", "gateway", "services")}
    # Hold the single writer lock until the request is acknowledged or times out.
    with state.locked(folder, control=True):
        return send_control(folder, command, name)


def send_control(folder, command, name):
    report = running(folder)
    if not report:
        if command == "stop":
            return {"status": "stopped"}
        raise Invalid("start the supervisor first")
    if command == "restart" and name not in report["services"]:
        raise Invalid("choose an installed backend")
    if command == "restart" and "restarted" not in report:
        raise Invalid("this supervisor lacks restart acknowledgement, use its matching controller")
    request = folder / "control.json"
    if request.exists():
        raise Invalid("another control request is pending")
    action = {"generation": report["generation"], "command": command, "service": name,
              "id": secrets.token_hex(16)}
    state.put(request, json.dumps(action).encode())
    end = time.monotonic() + START_TIMEOUT
    while time.monotonic() < end:
        time.sleep(TICK)
        try:
            current = running(folder)
        except Invalid:
            if command == "stop":
                continue  # Status removal precedes release of the supervisor lock.
            raise
        if command == "stop" and not current:
            return {"status": "stopped"}
        if not current or current["generation"] != report["generation"]:
            raise Invalid("supervisor changed during the request")
        if command == "restart" and current.get("restarted") == action["id"]:
            backend = current["services"][name]
            if backend["status"] == "listening":
                return {"service": name, "status": "restarted"}
    raise Invalid("control request timed out, check status")

"""Local-only acceptance for two synthetic services. Always runs in new temporary state."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPConnection
import locale
import os
import secrets
import shutil
import signal
import threading
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import workstation_probe as probe
sys.path.insert(0, str(HERE.parents[2]))
from modules.gateway.admin.workstation_service import state
from platformctl.common import Invalid

CLI = [sys.executable, "-IB", str(HERE.parent / "admin/workstation_service/__main__.py")]
SERVICES = ("inventory", "catalog")


def command(*args, expect=0, refusal=None):
    result = subprocess.run([*CLI, *args], capture_output=True, timeout=45)
    if result.returncode != expect:
        # CLI failures never echo arguments, config, child output or key material.
        raise RuntimeError(f"{args[0]} returned {result.returncode}: {result.stderr.decode()[:250]}")
    if refusal is not None:
        encoding = "utf-8" if sys.flags.utf8_mode else locale.getencoding()
        expected = f"workstation: {refusal}".encode(encoding, errors="backslashreplace")
        probe.require(result.stderr.strip() == expected, f"{args[0]} refusal diagnostic")
    return result.stdout


def ready(folder, runner, previous=None):
    until = time.monotonic() + 40
    while time.monotonic() < until:
        if runner.poll() is not None:
            raise RuntimeError("supervisor exited")
        if (folder / "status.json").exists():
            result = subprocess.run([*CLI, "status", folder], timeout=45, capture_output=True)
            if result.returncode:
                probe.require(b"starting or stopping" in result.stderr, "startup status")
                time.sleep(0.25)
                continue
            report = json.loads(result.stdout)
            if report.get("gateway", {}).get("status") == "listening":
                if previous is None or report["gateway"]["pid"] != previous:
                    return report
        time.sleep(0.25)
    raise RuntimeError("listeners did not become ready")


@contextmanager
def serve(folder):
    runner = subprocess.Popen([*CLI, "serve", folder], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        yield runner
    finally:
        try:
            if runner.poll() is None:
                command("stop", folder)
            if runner.wait(timeout=12) != 0:
                raise RuntimeError(f"supervisor failed: {runner.stderr.read(250).decode()}")
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.wait(timeout=10)
            runner.stderr.close()


def profile(path):
    with closing(socket.socket()) as first:
        sockets = [first]
        try:
            sockets.extend(socket.socket() for _ in range(5))
            for sock in sockets:
                sock.bind((probe.HOST, 0))
            ports = [s.getsockname()[1] for s in sockets]
        finally:
            for sock in sockets:
                sock.close()
    argv = json.dumps([sys.executable, "-IB", str(HERE / "workstation_backend.py"), "--allow-fixture-exit"])
    data = "".join(f"{key} = {port}\n" for key, port in zip(("gateway", "admin", "metrics", "readiness"), ports))
    for name, port in zip(SERVICES, ports[4:]):
        data += f'[[service]]\nname = "{name}"\nbackend = {port}\ncommand = {argv}\n'
    path.write_text(data, encoding="utf-8")
    return ports


def check_status(endpoint, headers, expected):
    with closing(HTTPConnection(probe.HOST, endpoint.port, timeout=5)) as client:
        client.request("POST", endpoint.path, b"{}", {"Content-Type": "application/json", **headers})
        with client.getresponse() as reply:
            if reply.status != expected:
                raise RuntimeError(f"expected {expected}, received {reply.status}")


def exercise(folder, report, name, ports):
    key = (folder / "client.key").read_text(encoding="ascii")
    target = urlsplit(f"http://{probe.HOST}:{ports[0]}/{name}/mcp")
    backend = urlsplit(f"http://{probe.HOST}:{ports[4 + SERVICES.index(name)]}/mcp")
    check_status(backend, {}, 401)
    check_status(target, {}, 401)
    for header, value in (("Host", "other.example.invalid"), ("Origin", "https://other.example.invalid")):
        check_status(target, {"Authorization": "Bearer " + key, header: value}, 403)
    clients = [probe.Client(key, target) for _ in range(2)]
    instance = str(report["services"][name]["pid"])
    for client, item in zip(clients, ("blue", "green")):
        client.initialize()
        client.call(item, instance)
    probe.require(clients[0].session != clients[1].session, "sessions")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Authorization": "Bearer " + key, "Mcp-Session-Id": clients[0].session,
               "MCP-Protocol-Version": probe.VERSION}
    body = {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": probe.TOOL["name"], "arguments": {"item": "idle"}}}
    with closing(HTTPConnection(probe.HOST, target.port, timeout=8)) as client:
        client.request("POST", target.path, json.dumps(body), headers)
        with client.getresponse() as reply:
            probe.require(reply.status == 200 and reply.headers.get_content_type() == "text/event-stream", "stream")
            data, beats = bytearray(), []
            while line := reply.readline(16384):
                if line.startswith(b":"):
                    beats.append(time.monotonic())
                data.extend(line)
                probe.require(len(data) <= probe.MAX_BODY, "size")
            probe.require(len(beats) >= 2 and beats[-1] - beats[0] >= 3, "keep-alives")
            result = probe.parse("text/event-stream", data, 4)
            probe.require(result["content"][0]["text"] == instance + ":idle", "idle result")


def wait_for(folder, runner, predicate):
    until = time.monotonic() + 20
    while time.monotonic() < until:
        if runner.poll() is not None:
            raise RuntimeError("supervisor exited")
        if (folder / "status.json").exists():
            report = json.loads(command("status", folder))
            if predicate(report):
                return
        time.sleep(0.25)
    raise RuntimeError("service state not observed")


def wait_closed(ports):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        for port in ports:
            with closing(socket.socket()) as test:
                test.settimeout(0.2)
                if test.connect_ex((probe.HOST, port)) == 0:
                    break
        else:
            return
        time.sleep(0.2)
    raise RuntimeError("fixture listener remained after exit")


def exit_inventory(key, port, item):
    target = urlsplit(f"http://{probe.HOST}:{port}/inventory/mcp")
    client = probe.Client(key.decode(), target)
    client.initialize()
    reply = client.post("tools/call", {"name": probe.TOOL["name"], "arguments": {"item": item}}, 5)
    probe.require(reply["content"] == [{"type": "text", "text": "exiting"}], "fixture exit acknowledgement")
    return target


def crash_windows_fixture(folder, runner, pid):
    """Keep the handle for the verified fixture. Never target a PID alone."""
    import ctypes as c
    from ctypes import wintypes as w
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD)]
    kernel.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    handle = kernel.OpenProcess(0x1000 | 1, False, pid)  # Query limited information and terminate.
    probe.require(handle, "open test gateway")
    try:
        image = c.create_unicode_buffer(32768)
        size = w.DWORD(len(image))
        probe.require(kernel.QueryFullProcessImageNameW(handle, 0, image, c.byref(size)), "test image")
        probe.require((folder / "agentgateway.exe").samefile(image.value), "private test binary")
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        query = f'(Get-CimInstance Win32_Process -Filter "ProcessId={int(pid)}").ParentProcessId'
        parent = subprocess.check_output([shell, "-NoProfile", "-NonInteractive", "-Command", query], timeout=15)
        probe.require(int(parent) == runner.pid and runner.poll() is None, "owned test gateway")
        probe.require(kernel.TerminateProcess(handle, 17), "test gateway crash")
    finally:
        kernel.CloseHandle(handle)


def check_gateway_recovery(folder, runner):
    # Only the test supervisor's own gateway is a valid target. Pin its process
    # identity with a pidfd before checking the executable and parent chain.
    pid = ready(folder, runner)["gateway"]["pid"]
    if os.name == "nt":
        crash_windows_fixture(folder, runner, pid)
        ready(folder, runner, pid)
        print("gateway process recovered", flush=True)
        return
    with os.fdopen(os.pidfd_open(pid), "rb", buffering=0) as descriptor:
        proc = Path("/proc") / str(pid)
        leader = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
        parent = int((Path("/proc") / str(leader) / "stat").read_text().rsplit(")", 1)[1].split()[1])
        probe.require(parent == runner.pid and (proc / "exe").samefile(folder / "agentgateway"), "owned test gateway")
        signal.pidfd_send_signal(descriptor.fileno(), signal.SIGKILL)
    ready(folder, runner, pid)
    print("gateway process recovered", flush=True)


def poll_status(folder, done):
    while not done.is_set():
        result = subprocess.run([*CLI, "status", folder], timeout=30, capture_output=True)
        if result.returncode:
            probe.require(b"starting or stopping" in result.stderr, "status polling")
        else:
            report = json.loads(result.stdout)
            probe.require(report.get("status") == "stopped" or "gateway" in report, "status response")
        done.wait(0.1)


@contextmanager
def polling(folder):
    done = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(poll_status, folder, done)
        try:
            yield
        finally:
            done.set()
            future.result()


@contextmanager
def trial_directory(root):
    # Inherit the verified private parent's ACL on Windows. Python 3.13's
    # explicit mode 0700 would add an OWNER RIGHTS grant.
    state.checked(root, create=True)
    parent = root.resolve(strict=True)
    base = root / ("trial-" + secrets.token_hex(16))
    base.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    state.checked(base)
    original = base.lstat()
    try:
        yield base
    finally:
        if (base.resolve(strict=True) != parent / base.name
                or not os.path.samestat(original, base.lstat())):
            raise Invalid("trial directory changed, refusing cleanup")
        shutil.rmtree(base)


def check_entry_refusals(folder):
    nested = folder / "nested"
    nested.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    original, linked = folder / "sample", folder / "linked"
    for entry in (nested, linked):
        if entry == linked:
            state.put(original, b"fixture")
            linked.hardlink_to(original)
        try:
            state.checked(folder)
        except Invalid as error:
            location, account, reason = str(error).split(" - ", 2)
            probe.require(Path(location) in (entry, original) and account and "without links" in reason,
                          "entry diagnostic")
        else:
            raise RuntimeError("unexpected state entry accepted")
        if entry == nested:
            nested.rmdir()
        else:
            linked.unlink()
            original.unlink()


def check_credential_refusals(folder, moved):
    for name in ("client.key", "inventory.token", "catalog.token"):
        path = folder / name
        original = state.credential(path)
        try:
            for bad in (None, b"0" * 63, b"0" * 65, b"?" * 64):
                if bad is None:
                    path.unlink()
                else:
                    state.put(path, bad)
                reason = "cannot read credential" if bad is None else "invalid credential file"
                refusal = f"{path} - {os.getlogin()} - {reason}"
                command("serve", folder, expect=1, refusal=refusal)
                command("migrate", folder, moved, expect=1, refusal=refusal)
                probe.require(not moved.exists() and not (folder / "status.json").exists(), "credential refusal")
        finally:
            state.put(path, original)
    print("missing and malformed credentials blocked startup and migration", flush=True)


def trial(binary, root):
    with trial_directory(root) as base:
        spec, folder, moved = base / "services.toml", base / "original", base / "moved"
        ports = profile(spec)
        folder.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        check_entry_refusals(folder)
        command("migrate", folder, moved, expect=1)
        probe.require(not moved.exists() and not list(folder.iterdir()), "empty source unchanged")
        command("install", folder, spec, binary)
        original = (folder / "client.key").read_bytes()
        config = (folder / "gateway.json").read_bytes()
        probe.require(original not in config and hashlib.sha256(original).hexdigest().encode() in config, "digest")
        for name in SERVICES:
            probe.require((folder / f"{name}.token").read_bytes() not in config, "backend reference")
        probe.require(b"serve" in command("logon", folder), "logon rendering")
        if os.name == "nt":
            check_credential_refusals(folder, moved)
        with closing(socket.socket()) as unrelated:
            unrelated.bind((probe.HOST, ports[4]))
            unrelated.listen()
            with serve(folder) as runner:
                wait_for(folder, runner, lambda m: m["services"]["inventory"]["status"] == "port occupied"
                         and m["gateway"]["pid"] is None)
                wait_closed(ports[:4])
                unrelated.close()
                ready(folder, runner)
        print("occupied port kept gateway down, recovered once available", flush=True)
        with polling(folder), serve(folder) as runner:
            first = ready(folder, runner)
            print("all listeners owned by supervised processes", flush=True)
            for action in ("stop", "restart"):
                request = folder / "control.json"
                state.put(request, json.dumps(dict(generation="previous", command=action,
                                                   service="inventory", id="stale")).encode())
                wait_for(folder, runner, lambda m: not request.exists())
                probe.require(ready(folder, runner) == first, "stale command changed the running service")
            print("stale stop and restart ignored", flush=True)
            # Previous controllers did not attach a request ID.
            live = json.loads((folder / "status.json").read_bytes())
            state.put(request, json.dumps(dict(generation=live["generation"], command="restart",
                                               service="inventory")).encode())
            replaced = ready(folder, runner, first["gateway"]["pid"])
            probe.require(replaced["pid"] == first["pid"] and
                          replaced["services"]["catalog"] == first["services"]["catalog"] and
                          replaced["services"]["inventory"] != first["services"]["inventory"], "legacy restart")
            first = replaced
            print("previous controller restarted one service", flush=True)
            with ThreadPoolExecutor(2) as pool:
                tasks = [pool.submit(exercise, folder, first, name, ports) for name in SERVICES]
                for task in tasks:
                    task.result()
            print("two services, four sessions, 401 and 403 refusals, six calls and idle keep-alives", flush=True)
            # The idle stream lasts 12 seconds, past the clean-exit threshold.
            exit_inventory(original, ports[0], "fixture-clean")
            recovered = ready(folder, runner, first["gateway"]["pid"])
            probe.require(recovered["services"]["inventory"] != first["services"]["inventory"], "clean restart")
            probe.require(recovered["services"]["catalog"] == first["services"]["catalog"], "other backend restarted")
            probe.require("inventory clean exit" in (folder / "service.log").read_text(), "clean exit counted as failure")
            print("healthy exit with code zero restarted without a failure", flush=True)
            first = recovered
            command("migrate", folder, moved, expect=1)
            command("restart", folder, SERVICES[0])
            second = ready(folder, runner, first["gateway"]["pid"])
            probe.require(second["services"]["catalog"] == first["services"]["catalog"], "other backend restarted")
            probe.require(second["services"]["inventory"] != first["services"]["inventory"], "target restart")
            print("active migration refused, targeted restart preserved the other backend", flush=True)
            target = exit_inventory(original, ports[0], "fixture-exit")
            third = ready(folder, runner, second["gateway"]["pid"])
            probe.require(third["services"]["inventory"] != second["services"]["inventory"], "failed to recover")
            probe.require(third["services"]["catalog"] == second["services"]["catalog"], "other backend restarted")
            client = probe.Client(original.decode(), target)
            client.initialize()
            client.call("green", str(third["services"]["inventory"]["pid"]))
            print("crashed fixture recovered, fresh call passed", flush=True)
            check_gateway_recovery(folder, runner)
        probe.require(json.loads(command("status", folder)) == {"status": "stopped"}, "stop")
        blocked = base / "occupied"
        blocked.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        marker = blocked / "keep"
        state.put(marker, b"fixture")
        command("migrate", folder, blocked, expect=1)
        probe.require(list(blocked.iterdir()) == [marker], "refused migration changed the destination")
        probe.require((folder / "client.key").read_bytes() == original and marker.read_bytes() == b"fixture",
                      "failed migration preserved source and destination")
        with serve(folder) as runner:
            ready(folder, runner)
        if os.name == "nt":
            # A reader without delete sharing can keep a single source file
            # open after the destination has been fully installed.
            busy, recovered = base / "busy", base / "recovered"
            command("install", busy, spec, binary)
            with (busy / "client.key").open("rb") as stream:
                key = stream.read()
                try:
                    state.migrate(busy, recovered)
                except Invalid as error:
                    probe.require("cleanup" in str(error) and str(recovered) in str(error), "cleanup diagnostic")
                else:
                    raise RuntimeError("expected locked source cleanup refusal")
            state.verify(recovered / state.BINARY)
            probe.require(state.credential(recovered / "client.key") == key, "verified destination key")
            print("locked source reported the verified destination", flush=True)
        command("migrate", folder, moved)
        probe.require(not folder.exists() and (moved / "client.key").read_bytes() == original, "migration")
        installed = moved / ("agentgateway.exe" if os.name == "nt" else "agentgateway")
        with installed.open("ab") as stream:
            stream.write(b"synthetic change")
        with serve(moved) as runner:
            wait_for(moved, runner, lambda m: m["gateway"]["status"] == "binary verification failed"
                     and m["gateway"]["pid"] is None)
            wait_closed(ports[:4])
        with installed.open("r+b") as stream:
            stream.truncate(binary.stat().st_size)
        with serve(moved) as runner:
            report = ready(moved, runner)
            for name in SERVICES:
                target = urlsplit(f"http://{probe.HOST}:{ports[0]}/{name}/mcp")
                client = probe.Client(original.decode(), target)
                client.initialize()
                client.call("blue", str(report["services"][name]["pid"]))
        print("changed binary refused, original key worked on both migrated routes", flush=True)
        print("stopped, migrated with same client key, started and stopped again", flush=True)
        wait_closed(ports)
        with subprocess.Popen([*CLI, "serve", moved], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as runner:
            try:
                ready(moved, runner)
            finally:
                runner.kill()
                runner.wait(timeout=10)
        wait_closed(ports)
        probe.require(json.loads(command("status", moved)) == {"status": "stopped"}, "stale status")
        with polling(moved), serve(moved) as replacement:
            fresh = ready(moved, replacement)
            probe.require(fresh["pid"] == replacement.pid, "stale supervisor reported during recovery")
        print("supervisor exit closed all listeners despite stale status", flush=True)


if __name__ == "__main__":
    trial(Path(sys.argv[1]), Path(sys.argv[2]))

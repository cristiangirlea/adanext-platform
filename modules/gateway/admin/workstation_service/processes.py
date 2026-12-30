"""Contain children and verify ownership of the configured local TCP listeners."""
import ctypes
import os
from pathlib import Path
import socket
import subprocess
import sys

from platformctl.common import Invalid


def windows_job():
    """Join before spawning anything. Closing the last handle ends the whole job."""
    from ctypes import wintypes as w

    class Limits(ctypes.Structure):
        _fields_ = [("times", ctypes.c_longlong * 2), ("flags", w.DWORD),
                    ("working_set", ctypes.c_size_t * 2), ("active", w.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
                    ("io", ctypes.c_ulonglong * 6), ("memory", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.GetCurrentProcess.restype = w.HANDLE
    handle = kernel.CreateJobObjectW(None, None)
    limits = Limits()
    limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (handle and kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(handle, kernel.GetCurrentProcess())):
        raise Invalid("cannot contain workstation children in a Windows job")
    # Non-inheritable. The OS closes this supervisor's handle on process exit.
    return handle


def windows_listeners(ports):
    from ctypes import wintypes as w
    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    owners = {p: [] for p in ports}
    for family, width, address_size, port_offset in ((socket.AF_INET, 24, 4, 8), (socket.AF_INET6, 56, 16, 20)):
        size = w.DWORD()
        if table(None, ctypes.byref(size), False, family, 3, 0) != 122:
            raise OSError("cannot size local listener table")
        raw = ctypes.create_string_buffer(size.value)
        if table(raw, ctypes.byref(size), False, family, 3, 0):
            raise OSError("cannot read local listener table")
        for i in range(int.from_bytes(raw[:4], "little")):
            row = raw[4 + i * width:4 + (i + 1) * width]
            port = int.from_bytes(row[port_offset:port_offset + 2], "big")
            if port in owners:
                ip = row[4:8] if address_size == 4 else row[:16]
                pid = int.from_bytes(row[-4:], "little")
                owners[port].append(pid if ip == socket.inet_aton("127.0.0.1") else None)
    return owners


def linux_listeners(ports, pids):
    owners = {p: [] for p in ports}
    sockets = {}
    for pid in pids:
        try:
            for fd in Path(f"/proc/{pid}/fd").iterdir():
                try:
                    link = os.readlink(fd)
                except FileNotFoundError:
                    continue
                if link.startswith("socket:["):
                    sockets[link[8:-1]] = pid
        except FileNotFoundError:
            continue
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if table.name == "tcp6" and not table.exists():
            continue
        with table.open(encoding="ascii") as stream:
            next(stream)
            for line in stream:
                fields = line.split()
                if fields[3] != "0A":
                    continue
                address, encoded = fields[1].split(":")
                port = int(encoded, 16)
                if port in owners:
                    owners[port].append(sockets.get(fields[9]) if address == "0100007F" else None)
    return owners


def listeners(ports, pids):
    if os.name == "nt":
        return windows_listeners(ports)
    return linux_listeners(ports, pids)


class Child:
    def __init__(self, argv, env, cwd):
        options = dict(cwd=cwd, env=env, stderr=subprocess.DEVNULL)
        if os.name == "nt":
            self.handle = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           creationflags=subprocess.CREATE_NO_WINDOW, **options)
            self.pid = self.handle.pid
        else:
            runner = Path(__file__).with_name("group.py")
            self.handle = subprocess.Popen([sys.executable, "-IB", runner, *argv], start_new_session=True,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, **options)
            try:
                self.pid = int(self.handle.stdout.readline())
            except ValueError:
                self.close()
                raise OSError("child startup failed") from None

    def exited_cleanly(self, minimum=0):
        """Called only after alive() observed the exit, before close reaps the group."""
        if os.name == "nt":
            if self.handle.returncode != 0:
                return False
            # The Popen handle still identifies this exact process after exit.
            # FILETIME is in 100 ns units. Poll time can be arbitrarily late.
            from ctypes import wintypes
            times = ctypes.WinDLL("kernel32").GetProcessTimes
            stamp = ctypes.c_uint64
            times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(stamp)] * 4
            created, ended, kernel, user = (stamp() for _ in range(4))
            if not times(int(self.handle._handle), created, ended, kernel, user):
                return False
            return ended.value - created.value >= minimum * 10_000_000
        fields = self.handle.stdout.readline().split()
        return len(fields) == 2 and fields[0] == b"clean" and float(fields[1]) >= minimum

    def alive(self):
        if self.handle.returncode is not None:
            return False
        if os.name == "nt":
            return self.handle.poll() is None
        # Leave the group leader waitable until close. Its PID cannot be reused
        # while we still need it to clean up the process group we created.
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        return os.waitid(os.P_PID, self.handle.pid, flags) is None

    def program_alive(self):
        """A Linux group leader can outlive the process it is supervising."""
        if not self.alive():
            return False
        if os.name == "nt":
            return True
        try:
            # Process names can contain spaces and closing parentheses.
            fields = Path(f"/proc/{self.pid}/stat").read_bytes().rpartition(b") ")[2].split()
        except OSError:
            return False
        return (len(fields) >= 2 and fields[0] not in (b"Z", b"X", b"x")
                and fields[1] == str(self.handle.pid).encode())

    def close(self):
        if self.handle.returncode is not None:
            return
        if os.name != "nt":
            import signal
            self.handle.stdout.close()
            try:
                os.killpg(self.handle.pid, signal.SIGKILL)
            except ProcessLookupError:
                # The leader already terminated its entire group.
                self.handle.stdin.close()
                self.handle.wait(timeout=5)
                return
            self.handle.stdin.close()
        elif self.alive():
            self.handle.terminate()
        try:
            self.handle.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.handle.kill()
            self.handle.wait(timeout=5)

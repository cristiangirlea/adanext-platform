"""Run the audit copy job's own steps in their pinned images against a local object store: records of two
days, a refused upload, a second run, a copy opened with the private key and checked by the trail's own
program. No cluster, cloud account or input files."""
from base64 import b64encode
from pathlib import Path
import re
import secrets
import subprocess
import sys

from modules.identity.tests import restore as fixture
from modules.identity.tests.restore import Failed, docker

BASE = Path(__file__).parents[1] / "base"
RCLONE = re.search(r"rclone/rclone:\S+", (BASE / "audit-copy.yaml").read_text(encoding="utf-8")).group()
SMALL = "rw,noexec,nosuid,nodev,mode=0777,size=32m"
PORT = "127.0.0.1:9000"
KEYS = "openssl req -x509 -newkey rsa:3072 -keyout /keys/key.pem -out /keys/recipient.pem -days 1 -noenc -subj /CN=t 2>/dev/null"
WRITE = """
import sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, "/program")
import trail
t = trail.Trail("/audit", 180, lambda **e: None, now=lambda: datetime.now(timezone.utc) + timedelta(days=int(sys.argv[1])), wait=20)
for n in range(int(sys.argv[2])):
    t.write(company="north", subject="synthetic", server="inventory", tool="lookup", decision="allowed")
t.close()
"""


class Pod:
    def __init__(self, tools, store):
        self.tools, self.store, self.host = tools, store, fixture._endpoint.get()

    def sh(self, cid, command, *env, data=b""):
        flags = [f for e in env for f in ("--env", e)]
        try:
            r = subprocess.run(["docker", "--host", self.host, "exec", "-i", *flags, cid, "sh", "-c", command], input=data,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise Failed("check the local Docker engine and time limits") from None
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def done(self, *args, **more):
        code, text = self.sh(*args, **more)
        if code:
            raise Failed(f"a step failed: {text.strip()[-400:]}")
        return text

    def calls(self, days, count):
        self.done(self.tools, f"python -IB - {days} {count}", data=WRITE.encode())

    def job(self):
        """The pod: seal, upload, record. What was sealed goes across to the store's container."""
        env = ("COPY_AUDIT=/audit", "COPY_STATE=/audit/copied", "COPY_CONFIG=/recipient", "COPY_SEALED=/sealed")
        code, text = self.sh(self.tools, "rm -f /sealed/*; python -IB /program/audit_copy.py seal", *env)
        if code:
            return code, text
        packed = docker("exec", self.tools, "sh", "-c", "cd /sealed && tar -c -f - .")
        self.done(self.store, "rm -f /sealed/*; tar -x -f - -C /sealed ", data=packed)
        code, more = self.sh(self.store, "sh /program/audit-upload.sh", "COPY_CONFIG=/destination", "COPY_SEALED=/sealed",
                             "COPY_REPLICA=access-0", "HOME=/nowhere")
        text += more
        if code == 0:
            code, more = self.sh(self.tools, "python -IB /program/audit_copy.py record", *env)
            text += more
        return code, text


def passed(good, what):
    if not good:
        raise Failed(what)


def run():
    print("audit copy: preparing a trail and an object store", flush=True)
    access, key = secrets.token_hex(10), secrets.token_hex(20)
    mounts = [f for name in ("audit_copy.py", "audit-upload.sh", "trail.py")
              for f in ("--mount", f"type=bind,src={BASE / name},dst=/program/{name},readonly")]

    def folders(*paths):
        return [f for p in paths for f in ("--tmpfs", f"{p}:{SMALL}")]

    with fixture.container("none", "--read-only", "--memory", "512m", "--user", "65532:65532", *mounts,
                           *folders("/audit", "/recipient", "/sealed", "/keys", "/tmp"), fixture.PYTHON, "sleep", "600") as tools:
        docker("start", tools)
        with fixture.container("container:" + tools, "--read-only", "--memory", "256m", "--user", "65532:65532", *mounts,
                               *folders("/destination", "/sealed", "/store", "/tmp"),
                               "--env", f'RCLONE_AUTH_KEY="{access},{key}"', "--entrypoint", "sh", RCLONE, "-c",
                               f"mkdir /store/audit /store/other && exec rclone serve s3 --addr {PORT} --config /tmp/none /store") as store:
            docker("start", store)
            check(Pod(tools, store), access, key)


def check(pod, access, key):
    def credentials(secret):
        text = (f"[offsite]\ntype = s3\nprovider = Rclone\nendpoint = http://{PORT}\naccess_key_id = {access}\n"
                f"secret_access_key = {secret}\nno_check_bucket = true\n")
        pod.done(pod.store, f"echo {b64encode(text.encode()).decode()} | base64 -d > /destination/rclone.conf")

    pod.done(pod.tools, KEYS + " && mkdir /audit/copied")
    pod.calls(0, 3)
    code, text = pod.job()
    passed(code == 0 and "no copy is made" in text, "copied without a Secret")
    pod.done(pod.tools, "[ ! -e /audit/copied/state.json ]")
    pod.done(pod.tools, "cp /keys/recipient.pem /recipient/ && echo offsite:audit > /recipient/destination")
    pod.done(pod.store, "echo offsite:audit > /destination/destination")

    print("audit copy: a refused upload, then the same records and a new day", flush=True)
    refused = secrets.token_hex(20)
    credentials(refused)
    code, text = pod.job()
    passed(code == 1 and "cannot copy" in text and refused not in text and access not in text, f"a refused upload: {text[-400:]}")
    passed('"days": {}' in pod.done(pod.tools, "cat /audit/copied/state.json"), "a refused upload counted")
    credentials(key)
    pod.calls(1, 2)
    code, text = pod.job()
    passed(code == 0 and "every record up to 5" in text and key not in text, f"the first copies: {text[-400:]}")
    first = pod.done(pod.store, "cd /store/audit/access-0 && find . -type f | sort | xargs sha256sum")
    passed(len(first.splitlines()) == 2, "expected a copy for each day")
    code, text = pod.job()
    passed(code == 0 and "no new records" in text, f"a run with nothing new: {text[-400:]}")
    pod.calls(1, 4)
    code, text = pod.job()
    passed(code == 0 and "every record up to 9" in text, f"the second copies: {text[-400:]}")
    second = pod.done(pod.store, "cd /store/audit/access-0 && find . -type f | sort | xargs sha256sum")
    passed(set(first.splitlines()) < set(second.splitlines()), "an existing copy changed")

    print("audit copy: opening the copies with the private key", flush=True)
    passed(pod.sh(pod.store, "grep -rq synthetic /store")[0] == 1, "a copy is readable")
    copies = docker("exec", pod.store, "sh", "-c", "cd /store/audit && tar -c -f - access-0")
    pod.done(pod.tools, "tar -x -f - -C /tmp", data=copies)
    pod.done(pod.tools, "python -IB /program/audit_copy.py open --key /keys/key.pem --out /tmp/opened /tmp/access-0")
    there = pod.done(pod.tools, "python -IB /program/trail.py /tmp/opened verify")
    passed("whole up to record 9" in there and there == pod.done(pod.tools, "python -IB /program/trail.py /audit verify"),
           "the joined copies are not the trail")

    print("audit copy: another destination gets the whole trail", flush=True)
    pod.done(pod.tools, "echo offsite:other > /recipient/destination")
    code, text = pod.job()
    passed(code == 1 and "the destination changed" in text, f"two destinations in one run: {text[-400:]}")
    pod.done(pod.store, "echo offsite:other > /destination/destination")
    code, text = pod.job()
    passed(code == 0 and "every record up to 9" in text, f"another destination: {text[-400:]}")
    copies = docker("exec", pod.store, "sh", "-c", "cd /store/other && tar -c -f - access-0")
    pod.done(pod.tools, "mkdir /tmp/other && tar -x -f - -C /tmp/other", data=copies)
    pod.done(pod.tools, "python -IB /program/audit_copy.py open --key /keys/key.pem --out /tmp/reopened /tmp/other/access-0")
    passed(there == pod.done(pod.tools, "python -IB /program/trail.py /tmp/reopened verify"),
           "the other destination has not the whole trail")


def main(args):
    if args:
        print("audit copy: takes no arguments", file=sys.stderr)
        return 2
    try:
        with fixture.local_engine():
            run()
    except Failed as error:
        print(f"audit copy: {error}", file=sys.stderr)
        return 1
    print("audit copy: every record left encrypted, and the joined copies are the trail")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

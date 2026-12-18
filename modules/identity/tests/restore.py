"""Restore a synthetic realm using only pinned local images. No installed system or input files."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time


DATABASE = ("ghcr.io/cloudnative-pg/postgresql:18.7-minimal-trixie@sha256:"
            "549fb90bb0f5ec531b2e26fb3181f94f616e57d3e9661437522f0532860672c9")
IDENTITY = ("quay.io/keycloak/keycloak:26.8.2@sha256:"
            "b12c63c23040beff917078db3d32acfefae21383dc96362cd4b47dd7a9e3ec43")
PYTHON = ("docker.io/library/python:3.12-slim@sha256:"
          "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016")
ISOLATION = ("--pull", "never", "--platform", "linux/amd64", "--log-driver", "none",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--cpus", "2", "--pids-limit", "256")
INIT = """
initdb -D /work/data --auth-local=peer --auth-host=scram-sha-256 --encoding=UTF8 --locale=C
exec postgres -D /work/data -h 127.0.0.1 -k /work -c shared_buffers=32MB
"""
# Keycloak builds its local distribution at startup. Its generated data stays on tmpfs.
START = """
while [[ ! -f /tmp/ready ]]; do sleep 0.1; done
IFS= read -r KC_DB_PASSWORD < /tmp/ready
export KC_DB_PASSWORD
rm /tmp/ready
exec /opt/keycloak/bin/kc.sh start "$@"
"""
SETUP = r"""
umask 077
IFS= read -r value
if IFS= read -r realm; then
    mkdir -p /opt/keycloak/data/import
    printf '%s\n' "$realm" > "/opt/keycloak/data/import/$1-realm.json"
fi
printf '%s\n' "$value" > /tmp/once
mv /tmp/once /tmp/ready
"""


class Failed(Exception):
    """Only fixed messages may leave the drill."""


def invoke(*args, data=b"", timeout=30):
    try:
        result = subprocess.run(["docker", *args], input=data, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise Failed("check the local Docker engine and time limits") from None
    if result.returncode:
        raise Failed("check the pinned images and fixture commands")
    # pg_dump returns a binary archive. Never strip its trailing bytes.
    return result.stdout


_endpoint = ContextVar("restore_endpoint")


@contextmanager
def local_engine():
    # Resolve once. Context changes must not redirect later commands or cleanup.
    raw = invoke("context", "inspect", "--format", "{{.Endpoints.docker.Host}}").strip()
    if not re.fullmatch(rb"(?:unix:///[^/\\\r\n][^\\\r\n]*|npipe:////\./pipe/[A-Za-z0-9_.-]+)", raw):
        raise Failed("select a local Docker socket or named pipe")
    try:
        endpoint = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Failed("check the local Docker endpoint") from None
    token = _endpoint.set(endpoint)
    try:
        yield
    finally:
        _endpoint.reset(token)


def docker(*args, **kwargs):
    return invoke("--host", _endpoint.get(), *args, **kwargs)


def cleanup(label):
    query = ("ps", "-aq", "--no-trunc", "--filter", "label=" + label)
    try:
        found = docker(*query).strip()
        if not found:
            return
        if not re.fullmatch(b"[a-f0-9]{64}", found):
            raise Failed("ambiguous selection")
        docker("rm", "-f", "-v", found.decode())
        if docker(*query).strip():
            raise Failed("remaining container")
    except Failed:
        raise Failed("could not confirm container cleanup") from None


@contextmanager
def container(network, *args):
    label = "identity-restore=" + secrets.token_hex(16)
    try:
        cid = docker("create", "--label", label, "--network", network, *ISOLATION, *args).strip()
        if not re.fullmatch(b"[a-f0-9]{64}", cid):
            raise Failed("invalid container identifier")
        yield cid.decode()
    finally:
        cleanup(label)


def sql(db, statement, name="postgres"):
    return docker("exec", "-i", db, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                  "-h", "/work", "-d", name, data=statement).strip()


@contextmanager
def database():
    with container("none", "--read-only", "--memory", "768m", "--user", "26:102",
                   "--tmpfs", "/work:rw,noexec,nosuid,nodev,size=384m,uid=26,gid=102,mode=0700",
                   "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m",
                   DATABASE, "sh", "-ec", INIT) as db:
        docker("start", db)
        end = time.monotonic() + 40
        while time.monotonic() < end:
            ready = docker("exec", db, "sh", "-c", "if pg_isready -qh /work; then echo ready; fi")
            if ready.strip() == b"ready":
                break
            time.sleep(0.5)
        else:
            raise Failed("database not ready")
        password = secrets.token_hex(24).encode()
        sql(db, b"CREATE ROLE keycloak LOGIN PASSWORD '" + password + b"';\n"
                b"CREATE DATABASE keycloak OWNER keycloak;\n")
        yield db, password


def observe(db, password, realm, *, seed=False):
    program = Path(__file__).with_name("restore_probe.py").read_text(encoding="utf-8")
    network = "container:" + db
    options = ("--import-realm",) if seed else ()
    with container(network, "--memory", "1536m", "--user", "1000:0",
                   "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m,uid=1000,mode=0700",
                   "--tmpfs", "/opt/keycloak/data:rw,noexec,nosuid,nodev,size=96m,uid=1000,mode=0700",
                   "--env", "KC_DB=postgres", "--env", "KC_DB_USERNAME=keycloak",
                   "--env", "KC_DB_URL=jdbc:postgresql://127.0.0.1:5432/keycloak",
                   "--env", "KC_HOSTNAME=https://identity.example.invalid",
                   "--env", "KC_HTTP_ENABLED=true", "--env", "KC_HTTP_HOST=127.0.0.1",
                   "--env", "KC_CACHE=local", "--entrypoint", "/bin/bash",
                   IDENTITY, "-ec", START, "start", *options) as server:
        docker("start", server)
        data = password + b"\n"
        if seed:
            data += json.dumps({"realm": realm, "enabled": True}).encode() + b"\n"
        docker("exec", "-i", server, "/bin/bash", "-ec", SETUP, "seed", realm, data=data)
        with container(network, "--read-only", "--memory", "128m", "--user", "65532:65532",
                       PYTHON, "python", "-IB", "-c", program, realm) as probe:
            value = docker("start", "-a", probe, timeout=180).strip()
            if docker("inspect", "--format", "{{.State.Status}}:{{.State.ExitCode}}", probe).strip() != b"exited:0":
                raise Failed("could not verify discovery")
            return value


def restore(db, archive):
    docker("exec", "-i", db, "pg_restore", "-h", "/work", "--exit-on-error", "--single-transaction",
           "--no-owner", "--role=keycloak", "-d", "keycloak", data=archive, timeout=90)
    result = sql(db, b"SELECT count(*) > 0 AND bool_and(tableowner = 'keycloak') "
                     b"FROM pg_tables WHERE schemaname = 'public';", "keycloak")
    if result != b"t":
        raise Failed("restored tables lack expected ownership")


def run():
    realm = "check-" + secrets.token_hex(12)
    print("restore: preparing the synthetic realm", flush=True)
    with database() as (db, password):
        witness = observe(db, password, realm, seed=True)
        if not re.fullmatch(b"[0-9a-f]{64}", witness):
            raise Failed("source realm missing")
        archive = docker("exec", db, "pg_dump", "-h", "/work", "-Fc", "keycloak", timeout=90)
        if not archive.startswith(b"PGDMP"):
            raise Failed("expected a custom-format dump")
    print("restore: checking a blank installation", flush=True)
    with database() as (db, password):
        if observe(db, password, realm) != b"absent":
            raise Failed("expected a blank installation")
    print("restore: restoring into a fresh database", flush=True)
    with database() as (db, password):
        restore(db, archive)
        if observe(db, password, realm) != witness:
            raise Failed("restored realm or signing keys differ")


def main(args):
    if args:
        print("restore: takes no arguments", file=sys.stderr)
        return 2
    try:
        with local_engine():
            run()
    except Failed as error:
        print(f"restore: {error}", file=sys.stderr)
        return 1
    print("restore: blank control passed, ownership, discovery and public RSA signing keys match")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""git gate: git smart HTTP in front of an upstream, with a push policy.

The sandbox talks to this server instead of github.com and holds no
credential. The server keeps one bare mirror for each repository that the
sandbox asks for, refreshes it from the upstream before it advertises refs,
and serves clone, fetch and push with stock git http-backend. A pre-receive
hook in each mirror (hook.py) checks each push and forwards it upstream with
"git push --atomic"; the mirror ref moves only when the upstream took it.

What the sandbox may read and write follows what the upstream lets the
gate's token do, as for the GitHub MCP tools:

- read: any owner/repo. The fetch runs with the credential helper first and,
  when that fails, once more with no credential, so a public repository
  outside the App installation still clones.
- push: the hook's rules (hook.py), then the upstream decides. The forward
  runs with the token only; a repository the token may not push to refuses
  it, and so the push fails.

GATE_ALLOW keeps the old static allow list for both when it is set.

Disk: the mirrors share a budget (GATE_MAX_DATA). After each fetch, when
GATE_DATA holds more than that, the least recently used mirrors whose
repository lock is free are deleted, never the one in use. A mirror that
alone is over the budget serves its request and is deleted after it.

Settings, all from the environment:
  GATE_DATA           directory of the mirrors (<owner>/<repo>.git)
  GATE_UPSTREAM_BASE  e.g. https://github.com (tests: file:///...)
  GATE_ALLOW          optional allow list file, one owner/repo a line,
                      # comments. Unset or empty: no list.
  GATE_DENYLIST       denylist file (required): one term a line, # comments,
                      or the opaque line of bin/privacy-check --encode
                      (hook.py). The server does not start when it does not
                      read or holds no term.
  GATE_TOKEN_FILE     upstream token, read on each upstream call
  GATE_PREFIX         branch prefix that pushes may write (default agent/)
  GATE_MAX_BODY       largest request body in bytes (default 512 MiB)
  GATE_MAX_DATA       disk budget of the mirrors in bytes (default 1.5 GiB)
  GATE_BIND, GATE_PORT
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ["GATE_DATA"])
UPSTREAM = os.environ["GATE_UPSTREAM_BASE"].rstrip("/")
ALLOW = Path(os.environ["GATE_ALLOW"]) if os.environ.get("GATE_ALLOW") else None
MAX_BODY = int(os.environ.get("GATE_MAX_BODY", str(512 * 1024 * 1024)))
MAX_DATA = int(os.environ.get("GATE_MAX_DATA") or str(3 * 512 * 1024 * 1024))
PATH_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)\.git(/.*)$")
SERVICES = ("git-upload-pack", "git-receive-pack")
REFSPECS = ("+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*")
HOOK = "#!/bin/sh\nexec python3 -I {hook}\n"
# Touched on each request; its mtime is the mirror's last use.
LAST_USE = "gate-last-use"
# The largest block of a response that the server holds at a time.
CHUNK = 64 * 1024

_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def credential_args() -> list[str]:
    """Git options that make the upstream token come from the helper only."""
    helper = HERE / "credential-helper"
    return ["-c", "credential.helper=", "-c", f"credential.helper=!sh {helper}"]


def anonymous_args() -> list[str]:
    """Git options with no credential helper at all: a public read."""
    return ["-c", "credential.helper="]


def redact(text: str) -> str:
    try:
        token = Path(os.environ["GATE_TOKEN_FILE"]).read_text().strip()
    except (KeyError, OSError):
        return text
    return text.replace(token, "[token]") if token else text


def allowed(owner: str, repo: str) -> bool:
    """True when there is no allow list, or owner/repo is on it."""
    if ALLOW is None:
        return True
    lines = ALLOW.read_text().splitlines()
    names = {x.strip().lower() for x in lines if x.strip() and not x.lstrip().startswith("#")}
    return f"{owner}/{repo}".lower() in names


def valid_name(owner: str, repo: str) -> bool:
    """PATH_RE also matches "." and ".."; those would leave GATE_DATA."""
    return all(name.strip(".") for name in (owner, repo))


def repo_lock(key: str) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(key, threading.RLock())


def git(*args: str, cwd: Path | None = None, creds: list[str] | None = None) -> subprocess.CompletedProcess:
    """git with the given credential options (default: the token helper).
    No upstream call may prompt: the server has no terminal."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    cred = credential_args() if creds is None else creds
    return subprocess.run(["git", *cred, *args], cwd=cwd, capture_output=True, text=True, env=env)


def mirror_path(owner: str, repo: str) -> Path:
    return DATA / owner / f"{repo}.git"


def ensure_mirror(owner: str, repo: str) -> Path:
    """Create the mirror if needed and fetch the upstream. The caller holds the repo lock."""
    path = mirror_path(owner, repo)
    url = f"{UPSTREAM}/{owner}/{repo}.git"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
        # No named remote: the hook pushes to the upstream URL, and a remote
        # with that URL and a refs/heads/* refspec lets newer git (2.56 in
        # CI, not 2.47) move or delete the mirror's own branch during the
        # forward, so receive-pack then refuses the update it is making.
        for key, value in (
            ("http.receivepack", "true"),
            ("receive.fsckObjects", "true"),
        ):
            subprocess.run(["git", "config", key, value], cwd=path, check=True)
        hook = path / "hooks" / "pre-receive"
        hook.write_text(HOOK.format(hook=HERE / "hook.py"))
        hook.chmod(0o755)
    # The token first: it reads the private repositories of the installation.
    # Then once with no credential, for a public repository that the token
    # may not read. git sends a credential only when the upstream asks for
    # one (HTTP 401), so a public repository mostly needs no second try.
    errors = []
    for creds in (credential_args(), anonymous_args()):
        r = git("fetch", "-q", "--prune", url, *REFSPECS, cwd=path, creds=creds)
        if r.returncode == 0:
            break
        errors.append(redact(r.stderr.strip())[-300:])
    else:
        raise RuntimeError(f"upstream fetch of {owner}/{repo} failed: " + " | ".join(errors))
    if errors:
        sys.stderr.write(f"gate fetched {owner}/{repo} with no credential after: {errors[0]}\n")
    # HEAD follows the upstream's default branch, so a clone checks it out.
    r = git("ls-remote", "--symref", url, "HEAD", cwd=path, creds=creds)
    for line in r.stdout.splitlines():
        if line.startswith("ref: ") and line.endswith("\tHEAD"):
            subprocess.run(["git", "symbolic-ref", "HEAD", line[5:].split("\t")[0]], cwd=path, check=True)
    return path


def disk_usage(path: Path) -> int:
    """Bytes on disk under path, as du counts them (allocated blocks)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_blocks * 512
            except OSError:
                pass
    return total


def last_use(mirror: Path) -> float:
    for p in (mirror / LAST_USE, mirror):
        try:
            return p.stat().st_mtime
        except OSError:
            pass
    return 0.0


def mirror_key(mirror: Path) -> str:
    return f"{mirror.parent.name}/{mirror.name.removesuffix('.git')}".lower()


def evict(mirror: Path, why: str) -> int:
    """Delete a mirror; the caller holds its lock. Returns the bytes freed."""
    size = disk_usage(mirror)
    shutil.rmtree(mirror, ignore_errors=True)
    sys.stderr.write(f"gate evicted {mirror_key(mirror)} ({size} bytes): {why}\n")
    return size


def enforce_budget(active: Path) -> None:
    """Delete least recently used mirrors until GATE_DATA fits MAX_DATA.
    Never the active mirror, and never one whose lock another request holds."""
    total = disk_usage(DATA)
    if total <= MAX_DATA:
        return
    for mirror in sorted((p for p in DATA.glob("*/*.git") if p.is_dir()), key=last_use):
        if total <= MAX_DATA:
            break
        if mirror == active:
            continue
        lock = repo_lock(mirror_key(mirror))
        if not lock.acquire(blocking=False):
            continue
        try:
            if mirror.exists():
                total -= evict(mirror, f"over the budget of {MAX_DATA} bytes, least recently used")
        finally:
            lock.release()


def ends_a_read(rest: str, body: bytes, encoding: str) -> bool:
    """Whether this request may be the last of a clone, fetch or push, so an
    oversized mirror can go after it. The ref advertisement and the protocol
    v2 ls-refs come before the request that sends the objects."""
    if rest == "/info/refs":
        return False
    return not (rest == "/git-upload-pack" and not encoding and body[4:].startswith(b"command=ls-refs"))


def parse_cgi_head(stream) -> tuple[int, list[tuple[str, str]]] | None:
    """Status and headers of a CGI response, read up to the blank line.
    None when the stream ends before it."""
    status, headers = 200, []
    while True:
        line = stream.readline()
        if not line:
            return None
        text = line.decode("latin-1").rstrip("\r\n")
        if not text:
            return status, headers
        key, _, value = text.partition(":")
        if key.lower() == "status":
            status = int(value.split()[0])
        elif key and key.lower() != "content-length":
            headers.append((key, value.strip()))


def copy_stream(src, dst) -> int:
    """Copy src to dst in blocks of at most CHUNK bytes; returns the bytes copied."""
    total = 0
    while block := src.read1(CHUNK):
        dst.write(block)
        total += len(block)
    return total


def _feed(stream, body: bytes) -> None:
    try:
        stream.write(body)
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _tail(stream, keep: int, out: list) -> None:
    buf = b""
    while block := stream.read1(CHUNK):
        buf = (buf + block)[-keep:]
    out.append(buf)


class Handler(BaseHTTPRequestHandler):
    server_version = "git-gate"

    def log_message(self, fmt, *args):
        sys.stderr.write("gate " + redact(fmt % args) + "\n")

    def do_GET(self):
        self.handle_git()

    def do_POST(self):
        self.handle_git()

    def reply(self, code: int, text: str) -> None:
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self) -> bytes:
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            parts, total = [], 0
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return b"".join(parts)
                total += size
                if total > MAX_BODY:
                    raise ValueError("request body too large")
                parts.append(self.rfile.read(size))
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request body too large")
        return self.rfile.read(length)

    def handle_git(self):
        path, _, query = self.path.partition("?")
        m = PATH_RE.match(path)
        if not m or not valid_name(*m.groups()[:2]):
            return self.reply(404, "not found\n")
        owner, repo, rest = m.groups()
        if not allowed(owner, repo):
            return self.reply(403, "repository not on the gate allow list\n")
        if rest == "/info/refs" and self.command == "GET":
            service = parse_qs(query).get("service", [""])[0]
        elif rest in ("/git-upload-pack", "/git-receive-pack") and self.command == "POST":
            service = rest[1:]
        else:
            return self.reply(404, "only the smart HTTP protocol is served\n")
        if service not in SERVICES:
            return self.reply(403, "unknown service\n")
        try:
            body = self.read_body() if self.command == "POST" else b""
        except ValueError as e:
            return self.reply(413, f"{e}\n")
        lock = repo_lock(f"{owner}/{repo}".lower())
        mirror = mirror_path(owner, repo)
        # A push holds the lock for its whole run, so no fetch moves the
        # mirror refs while receive-pack and the hook use them, and no
        # eviction deletes a mirror that a request is using.
        with lock:
            fetched = False
            try:
                if rest == "/info/refs" or not mirror.exists():
                    ensure_mirror(owner, repo)
                    fetched = True
            except RuntimeError as e:
                self.log_message("%s", str(e))
                return self.reply(502, "the gate could not reach the upstream\n")
            (mirror / LAST_USE).touch()
            if fetched:
                enforce_budget(mirror)
            try:
                self.run_backend(owner, repo, rest, query, body)
            finally:
                if ends_a_read(rest, body, self.headers.get("Content-Encoding", "")):
                    size = disk_usage(mirror)
                    if size > MAX_DATA:
                        evict(mirror, f"alone over the budget of {MAX_DATA} bytes, after serving it")

    def run_backend(self, owner, repo, rest, query, body):
        """Run git http-backend and stream its output: the CGI head becomes
        the response head, the rest goes to the socket in blocks of CHUNK,
        so a large pack never sits in this process. The response has no
        Content-Length and ends when the connection closes."""
        env = dict(os.environ)
        env.update(
            GIT_PROJECT_ROOT=str(DATA),
            GIT_HTTP_EXPORT_ALL="1",
            PATH_INFO=f"/{owner}/{repo}.git{rest}",
            QUERY_STRING=query,
            REQUEST_METHOD=self.command,
            CONTENT_TYPE=self.headers.get("Content-Type", ""),
            CONTENT_LENGTH=str(len(body)),
            HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding", ""),
            GIT_PROTOCOL=self.headers.get("Git-Protocol", ""),
            REMOTE_USER="sandbox",
            REMOTE_ADDR=self.client_address[0],
        )
        p = subprocess.Popen(
            ["git", "http-backend"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
        )
        # The body goes in and stderr comes out on threads of their own, so
        # no pipe fills up while this thread reads stdout.
        errors: list[bytes] = []
        feeder = threading.Thread(target=_feed, args=(p.stdin, body), daemon=True)
        drain = threading.Thread(target=_tail, args=(p.stderr, 2000, errors), daemon=True)
        feeder.start()
        drain.start()
        try:
            head = parse_cgi_head(p.stdout)
            if head is None:
                self.reply(502, "git http-backend gave no response\n")
                return
            status, headers = head
            self.send_response(status)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            copy_stream(p.stdout, self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            self.log_message("client went away during %s", rest)
            p.kill()
        finally:
            p.stdout.close()
            p.wait()
            feeder.join()
            drain.join()
            if errors and errors[0]:
                self.log_message("http-backend: %s", errors[0].decode("utf-8", "replace").strip()[-500:])


def load_hook():
    """hook.py as a module. python3 -I puts no script directory on sys.path,
    so it is loaded by its path."""
    spec = importlib.util.spec_from_file_location("gate_hook", HERE / "hook.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    # Fail closed: a gate whose denylist does not read, or holds no term,
    # does not start (the hook refuses each push in that case too).
    hook = load_hook()
    try:
        hook.load_terms()
    except hook.DenylistError as e:
        sys.exit(f"gate: will not start: {e}")
    bind = os.environ.get("GATE_BIND", "0.0.0.0")
    port = int(os.environ.get("GATE_PORT", "8080"))
    ThreadingHTTPServer((bind, port), Handler).serve_forever()


if __name__ == "__main__":
    main()

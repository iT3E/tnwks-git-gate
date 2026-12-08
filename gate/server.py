#!/usr/bin/env python3
"""git gate: git smart HTTP in front of an upstream, with a push policy.

The sandbox talks to this server instead of github.com and holds no
credential. What it may read and write follows what the upstream lets the
gate's token do, as for the GitHub MCP tools.

Reads (clone, fetch: GET info/refs?service=git-upload-pack and POST
git-upload-pack) go straight to the upstream. The server proxies each one to
GATE_UPSTREAM_BASE/<owner>/<repo>.git/...: the request body streams up, the
response streams back in blocks, and Content-Encoding, Accept-Encoding and
Git-Protocol pass through, so protocol v2, --depth and --filter reach the
upstream and a read costs only what the upstream sends for it. A read keeps
no mirror. The credential is the token first; on 401, 403 or 404 the read
runs once more with none, so a public repository outside the App
installation reads too. The server remembers what worked for each
repository, so the POST of a clone starts with it; a POST body that did not
fit REPLAY_MAX is not sent a second time.

Pushes (GET info/refs?service=git-receive-pack and POST git-receive-pack)
keep one bare mirror for each repository, since the pre-receive hook
(hook.py) needs the objects. The server refreshes it from the upstream (its
branches only, no tags) before it advertises refs, and serves the push with
stock git http-backend. The hook checks the push and forwards it upstream
with "git push --atomic", with the token only, so a repository the token
may not push to refuses it; the mirror ref moves only when the upstream took
it.

Disk: the mirrors share a budget, GATE_MAX_DATA. Before it creates a mirror,
the server reads the size of the repository from the API (GATE_API_BASE,
GET /repos/<owner>/<repo>, the token first, then with none) and refuses the
push when that alone is over the budget, or makes room by deleting the
least recently used mirrors whose repository lock is free, never the one in
use. While a fetch runs, a thread watches GATE_DATA: when it passes the
budget and deleting other mirrors does not help, git is killed, the mirror
deleted and the push refused. So one fetch cannot fill the volume, also
when the size is unknown or stale.

GATE_ALLOW keeps the old static allow list for reads and pushes when it is
set.

Settings, all from the environment:
  GATE_DATA           directory of the mirrors (<owner>/<repo>.git)
  GATE_UPSTREAM_BASE  e.g. https://github.com (tests: a local server)
  GATE_API_BASE       the REST API (default https://api.github.com)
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
  GATE_WATCH_INTERVAL seconds between two looks at the disk during a fetch
                      (default 0.2)
  GATE_BIND, GATE_PORT
"""

import base64
import http.client
import importlib.util
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ["GATE_DATA"])
UPSTREAM = os.environ["GATE_UPSTREAM_BASE"].rstrip("/")
API = (os.environ.get("GATE_API_BASE") or "https://api.github.com").rstrip("/")
ALLOW = Path(os.environ["GATE_ALLOW"]) if os.environ.get("GATE_ALLOW") else None
MAX_BODY = int(os.environ.get("GATE_MAX_BODY", str(512 * 1024 * 1024)))
MAX_DATA = int(os.environ.get("GATE_MAX_DATA") or str(3 * 512 * 1024 * 1024))
WATCH_INTERVAL = float(os.environ.get("GATE_WATCH_INTERVAL") or "0.2")
PATH_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)\.git(/.*)$")
SERVICES = ("git-upload-pack", "git-receive-pack")
# A mirror holds the upstream's branches only: the hook needs no tag.
REFSPECS = ("+refs/heads/*:refs/heads/*",)
HOOK = "#!/bin/sh\nexec python3 -I {hook}\n"
# Touched on each push request; its mtime is the mirror's last use.
LAST_USE = "gate-last-use"
# The largest block of a body that the server holds at a time.
CHUNK = 64 * 1024
# A read's POST body up to this size is kept, to send it once more with the
# other credential.
REPLAY_MAX = 1024 * 1024
# Seconds that one upstream socket operation may take.
TIMEOUT = 120
# Upstream answers after which a read tries the other credential.
DENIED = (401, 403, 404)
# Headers that a read passes up to the upstream, and back to the client.
UP_HEADERS = (
    "Content-Type",
    "Content-Encoding",
    "Accept",
    "Accept-Encoding",
    "Accept-Language",
    "Git-Protocol",
    "User-Agent",
)
DOWN_HEADERS = ("Content-Type", "Content-Encoding", "Cache-Control", "Expires", "Pragma", "Location")

_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()
# What last read each repository: "token" or "anonymous".
_read_mode: dict[str, str] = {}


class TooLarge(Exception):
    """A push needs a mirror that does not fit the disk budget."""


def log(text: str) -> None:
    sys.stderr.write("gate " + redact(text) + "\n")


def read_token() -> str:
    try:
        return Path(os.environ["GATE_TOKEN_FILE"]).read_text().strip()
    except (KeyError, OSError):
        return ""


def redact(text: str) -> str:
    token = read_token()
    return text.replace(token, "[token]") if token else text


def credential_args() -> list[str]:
    """Git options that make the upstream token come from the helper only."""
    helper = HERE / "credential-helper"
    return ["-c", "credential.helper=", "-c", f"credential.helper=!sh {helper}"]


def anonymous_args() -> list[str]:
    """Git options with no credential helper at all: a public read."""
    return ["-c", "credential.helper="]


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


def connect(base: str) -> tuple[http.client.HTTPConnection, str]:
    """A connection to the host of base (TLS verified for https) and the
    path of base, which each request path starts with."""
    u = urlsplit(base)
    if u.scheme == "https":
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=TIMEOUT, context=context)
    elif u.scheme == "http":
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=TIMEOUT)
    else:
        raise ValueError(f"{u.scheme}: not an http or https upstream")
    return conn, u.path.rstrip("/")


def basic_auth(token: str) -> dict[str, str]:
    """The header that git's credential helper would make of the token."""
    return {"Authorization": "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()}


def read_modes(key: str, token: str) -> list[str]:
    """The credentials to try for a read, in order: what last worked for
    this repository (the token at first), then the other one."""
    if not token:
        return ["anonymous"]
    first = _read_mode.get(key, "token")
    return [first, "anonymous" if first == "token" else "token"]


def upstream_size(owner: str, repo: str) -> int | None:
    """The size of the upstream repository in bytes, from the "size" (KiB)
    of GET /repos/<owner>/<repo>: with the token, then with none. None when
    the API does not answer it."""
    token = read_token()
    for mode in ("token", "anonymous") if token else ("anonymous",):
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "tnwks-git-gate"}
        if mode == "token":
            headers["Authorization"] = f"Bearer {token}"
        try:
            conn, prefix = connect(API)
            try:
                conn.request("GET", f"{prefix}/repos/{owner}/{repo}", headers=headers)
                resp = conn.getresponse()
                body = resp.read(1024 * 1024)
            finally:
                conn.close()
        except (OSError, http.client.HTTPException, ValueError) as e:
            log(f"size of {owner}/{repo}: the API did not answer ({e.__class__.__name__})")
            return None
        if resp.status in DENIED:
            continue
        try:
            size = json.loads(body)["size"] if resp.status == 200 else None
        except (ValueError, KeyError, TypeError):
            size = None
        if not isinstance(size, int):
            log(f"size of {owner}/{repo}: no size in the API's answer ({resp.status})")
            return None
        return size * 1024
    log(f"size of {owner}/{repo}: the API does not show the repository")
    return None


def mirror_path(owner: str, repo: str) -> Path:
    return DATA / owner / f"{repo}.git"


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
    log(f"evicted {mirror_key(mirror)} ({size} bytes): {why}")
    return size


def enforce_budget(active: Path, reserve: int = 0) -> int:
    """Delete least recently used mirrors until GATE_DATA and reserve fit
    MAX_DATA. Never the active mirror, and never one whose lock another
    request holds. Returns the bytes in GATE_DATA after it."""
    total = disk_usage(DATA)
    if total + reserve <= MAX_DATA:
        return total
    for mirror in sorted((p for p in DATA.glob("*/*.git") if p.is_dir()), key=last_use):
        if total + reserve <= MAX_DATA:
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
    return total


def kill_tree(pid: int) -> None:
    """SIGKILL a process and its descendants. The process group first; where
    that is not permitted (seen in a sandbox: EPERM), each process found in
    /proc, the deepest first, so index-pack stops writing."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError as e:
        log(f"killpg of the fetch failed ({e.__class__.__name__}); killing its processes one by one")
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ppid = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(entry.name))
    order, todo = [], [pid]
    while todo:
        p = todo.pop()
        order.append(p)
        todo.extend(children.get(p, []))
    for p in reversed(order):
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass


def bounded_git(args: list[str], cwd: Path, creds: list[str]) -> tuple[int, str, bool]:
    """git in cwd while a thread watches the disk: when GATE_DATA passes the
    budget and deleting other mirrors does not help, git and its children
    (fetch-pack, index-pack) are killed. Returns the exit code, stderr and
    whether it was killed."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    p = subprocess.Popen(
        ["git", *creds, *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    done, killed = threading.Event(), threading.Event()

    def watch() -> None:
        while not done.wait(WATCH_INTERVAL):
            if enforce_budget(cwd) > MAX_DATA:
                killed.set()
                kill_tree(p.pid)
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    _out, err = p.communicate()
    done.set()
    watcher.join()
    return p.returncode, err, killed.is_set()


def ensure_mirror(owner: str, repo: str) -> Path:
    """The mirror for a push: create it if needed and fetch the upstream's
    branches. The caller holds the repo lock. Raises TooLarge when the
    repository does not fit the budget, RuntimeError when it does not read."""
    path = mirror_path(owner, repo)
    url = f"{UPSTREAM}/{owner}/{repo}.git"
    new = not path.exists()
    if new:
        size = upstream_size(owner, repo)
        if size is not None and size > MAX_DATA:
            raise TooLarge(
                f"{owner}/{repo} is {size} bytes upstream, more than the disk budget of the gate ({MAX_DATA} bytes)"
            )
        enforce_budget(path, reserve=size or 0)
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
    # may not read.
    # fetch.unpackLimit=1 keeps every fetched pack: index-pack writes it to
    # the disk as it comes, where the watch sees it grow. Below the default
    # limit of 100 objects git unpacks loose objects instead, and holds each
    # one whole in memory until it is complete.
    fetch = ["-c", "fetch.unpackLimit=1", "fetch", "-q", "--prune", "--no-tags", url, *REFSPECS]
    errors = []
    for creds in (credential_args(), anonymous_args()):
        code, err, killed = bounded_git(fetch, path, creds)
        if killed:
            evict(path, f"passed the budget of {MAX_DATA} bytes during the fetch")
            raise TooLarge(f"the fetch of {owner}/{repo} passed the disk budget of the gate ({MAX_DATA} bytes)")
        if code == 0:
            break
        errors.append(redact(err.strip())[-300:])
    else:
        if new:
            shutil.rmtree(path, ignore_errors=True)
        raise RuntimeError(f"upstream fetch of {owner}/{repo} failed: " + " | ".join(errors))
    if errors:
        log(f"fetched {owner}/{repo} with no credential after: {errors[0]}")
    if enforce_budget(path) > MAX_DATA and disk_usage(path) > MAX_DATA:
        evict(path, f"alone over the budget of {MAX_DATA} bytes after the fetch")
        raise TooLarge(f"{owner}/{repo} is more than the disk budget of the gate ({MAX_DATA} bytes)")
    # HEAD follows the upstream's default branch.
    r = git("ls-remote", "--symref", url, "HEAD", cwd=path, creds=creds)
    for line in r.stdout.splitlines():
        if line.startswith("ref: ") and line.endswith("\tHEAD"):
            subprocess.run(["git", "symbolic-ref", "HEAD", line[5:].split("\t")[0]], cwd=path, check=True)
    return path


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


class Replay:
    """The blocks of a body, passed on and kept while they fit REPLAY_MAX."""

    def __init__(self, blocks):
        self.blocks, self.data, self.whole = blocks, bytearray(), True

    def __iter__(self):
        for block in self.blocks:
            if self.whole and len(self.data) + len(block) <= REPLAY_MAX:
                self.data += block
            elif self.whole:
                self.whole, self.data = False, bytearray()
            yield block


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
        log(fmt % args)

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

    def body_length(self) -> int | None:
        """The Content-Length of the request, None for a chunked one.
        Raises ValueError when it is over MAX_BODY."""
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            return None
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request body too large")
        return length

    def body_blocks(self, length: int | None):
        """The request body in blocks of at most CHUNK bytes. Raises
        ValueError when a chunked body passes MAX_BODY or a body ends early."""

        def exactly(n: int):
            while n:
                block = self.rfile.read(min(CHUNK, n))
                if not block:
                    raise ValueError("the request body ended early")
                n -= len(block)
                yield block

        if length is not None:
            yield from exactly(length)
            return
        total = 0
        while True:
            size = int(self.rfile.readline().split(b";")[0].strip(), 16)
            if size == 0:
                while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                return
            total += size
            if total > MAX_BODY:
                raise ValueError("request body too large")
            yield from exactly(size)
            self.rfile.readline()

    def read_body(self) -> bytes:
        return b"".join(self.body_blocks(self.body_length()))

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
        if service == "git-upload-pack":
            return self.proxy_read(owner, repo, rest, query)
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
            try:
                if rest == "/info/refs" or not mirror.exists():
                    ensure_mirror(owner, repo)
            except TooLarge as e:
                self.log_message("refused a push: %s", str(e))
                return self.reply(413, f"gate: refused: {e}, so the gate cannot check a push to it\n")
            except RuntimeError as e:
                self.log_message("%s", str(e))
                return self.reply(502, "the gate could not reach the upstream\n")
            (mirror / LAST_USE).touch()
            self.run_backend(owner, repo, rest, query, body)

    def proxy_read(self, owner, repo, rest, query):
        """Send a read to the upstream and stream its answer back (see the
        module docstring). The response has no Content-Length and ends when
        the connection closes."""
        key = f"{owner}/{repo}".lower()
        target = f"/{owner}/{repo}.git{rest}" + (f"?{query}" if query else "")
        headers = {k: self.headers[k] for k in UP_HEADERS if self.headers.get(k)}
        body = None
        if self.command == "POST":
            try:
                length = self.body_length()
            except ValueError as e:
                return self.reply(413, f"{e}\n")
            if length is not None:
                headers["Content-Length"] = str(length)
            body = Replay(self.body_blocks(length))
        token = read_token()
        resp = conn = None
        for attempt, mode in enumerate(read_modes(key, token)):
            send = body
            if attempt and body is not None:
                if not body.whole:
                    self.log_message("read %s%s: the body was too large to send again", key, rest)
                    break
                send = bytes(body.data)
                headers["Content-Length"] = str(len(send))
            auth = basic_auth(token) if mode == "token" else {}
            try:
                conn, prefix = connect(UPSTREAM)
                conn.request(self.command, prefix + target, body=send, headers={**headers, **auth})
                resp = conn.getresponse()
            except ValueError as e:
                self.log_message("read %s%s: %s", key, rest, str(e))
                return self.reply(413, f"{e}\n")
            except (OSError, http.client.HTTPException) as e:
                self.log_message("read %s%s: the upstream did not answer (%s)", key, rest, e.__class__.__name__)
                return self.reply(502, "the gate could not reach the upstream\n")
            self.log_message("read %s%s: %d with %s", key, rest, resp.status, "the token" if auth else "no credential")
            if resp.status not in DENIED:
                break
            conn.close()
            resp = None
        if resp is None:
            return self.reply(404, "repository not found, or the gate may not read it\n")
        _read_mode[key] = mode
        try:
            self.send_response(resp.status)
            for name in DOWN_HEADERS:
                value = resp.getheader(name)
                if value is None:
                    continue
                if name == "Location" and value.startswith(UPSTREAM + "/"):
                    # The client follows a redirect through the gate.
                    value = value[len(UPSTREAM) :]
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            copy_stream(resp, self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            self.log_message("client went away during %s", rest)
        except (OSError, http.client.HTTPException) as e:
            self.log_message("read %s%s: the upstream broke off (%s)", key, rest, e.__class__.__name__)
        finally:
            conn.close()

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

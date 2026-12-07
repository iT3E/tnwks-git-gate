#!/usr/bin/env python3
"""git gate: git smart HTTP in front of an upstream, with a push policy.

The sandbox talks to this server instead of github.com and holds no
credential. The server keeps one bare mirror for each repository on the allow
list, refreshes it from the upstream before it advertises refs, and serves
clone, fetch and push with stock git http-backend. A pre-receive hook in each
mirror (hook.py) checks each push and forwards it upstream with
"git push --atomic"; the mirror ref moves only when the upstream took it.

Settings, all from the environment:
  GATE_DATA           directory of the mirrors (<owner>/<repo>.git)
  GATE_UPSTREAM_BASE  e.g. https://github.com (tests: file:///...)
  GATE_ALLOW          allow list file, one owner/repo a line, # comments
  GATE_DENYLIST       denylist file (required): one term a line, # comments,
                      or the opaque line of bin/privacy-check --encode
                      (hook.py). The server does not start when it does not
                      read or holds no term.
  GATE_TOKEN_FILE     upstream token, read on each upstream call
  GATE_PREFIX         branch prefix that pushes may write (default agent/)
  GATE_BIND, GATE_PORT
"""

import importlib.util
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ["GATE_DATA"])
UPSTREAM = os.environ["GATE_UPSTREAM_BASE"].rstrip("/")
ALLOW = Path(os.environ["GATE_ALLOW"])
MAX_BODY = int(os.environ.get("GATE_MAX_BODY", str(512 * 1024 * 1024)))
PATH_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)\.git(/.*)$")
SERVICES = ("git-upload-pack", "git-receive-pack")
HOOK = "#!/bin/sh\nexec python3 -I {hook}\n"

_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def credential_args() -> list[str]:
    """Git options that make the upstream token come from the helper only."""
    helper = HERE / "credential-helper"
    return ["-c", "credential.helper=", "-c", f"credential.helper=!sh {helper}"]


def redact(text: str) -> str:
    try:
        token = Path(os.environ["GATE_TOKEN_FILE"]).read_text().strip()
    except OSError:
        return text
    return text.replace(token, "[token]") if token else text


def allowed() -> set[str]:
    lines = ALLOW.read_text().splitlines()
    return {x.strip().lower() for x in lines if x.strip() and not x.lstrip().startswith("#")}


def repo_lock(key: str) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(key, threading.RLock())


def git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *credential_args(), *args], cwd=cwd, capture_output=True, text=True)


def ensure_mirror(owner: str, repo: str) -> Path:
    """Create the mirror if needed and fetch the upstream. The caller holds the repo lock."""
    path = DATA / owner / f"{repo}.git"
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
    r = git("fetch", "-q", "--prune", url, "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*", cwd=path)
    if r.returncode:
        raise RuntimeError("upstream fetch failed: " + redact(r.stderr.strip())[-300:])
    # HEAD follows the upstream's default branch, so a clone checks it out.
    r = git("ls-remote", "--symref", url, "HEAD", cwd=path)
    for line in r.stdout.splitlines():
        if line.startswith("ref: ") and line.endswith("	HEAD"):
            subprocess.run(["git", "symbolic-ref", "HEAD", line[5:].split("	")[0]], cwd=path, check=True)
    return path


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
        if not m:
            return self.reply(404, "not found\n")
        owner, repo, rest = m.groups()
        if f"{owner}/{repo}".lower() not in allowed():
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
        # A push holds the lock for its whole run, so no fetch moves the
        # mirror refs while receive-pack and the hook use them.
        with lock:
            try:
                if rest == "/info/refs" or not (DATA / owner / f"{repo}.git").exists():
                    ensure_mirror(owner, repo)
            except RuntimeError as e:
                self.log_message("%s", str(e))
                return self.reply(502, "the gate could not reach the upstream\n")
            self.run_backend(owner, repo, rest, query, body)

    def run_backend(self, owner, repo, rest, query, body):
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
        p = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env=env)
        if p.stderr:
            self.log_message("http-backend: %s", p.stderr.decode("utf-8", "replace").strip()[-500:])
        head, sep, payload = p.stdout.partition(b"\r\n\r\n")
        if not sep:
            head, sep, payload = p.stdout.partition(b"\n\n")
        status, headers = 200, []
        for line in head.decode("latin-1").splitlines():
            key, _, value = line.partition(":")
            if key.lower() == "status":
                status = int(value.split()[0])
            elif key and key.lower() != "content-length":
                headers.append((key, value.strip()))
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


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

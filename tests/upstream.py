"""A stand-in for github.com in the tests: git smart HTTP over the bare
repositories under <root> (stock git http-backend), and GET
/api/repos/<owner>/<repo> of the REST API.

    python3 -I upstream.py <root> <token> <log>

It binds a free port on 127.0.0.1 and prints it on one line. Access goes by
owner, as GitHub's would for an App installation:

- private/*: reads need the token (401 without);
- outside/*: refuses the token (403) and reads with none, as a public
  repository outside the installation might;
- any other owner reads with or without it;
- a wrong credential gets 401 everywhere; a push needs the token.

The API answers {"size": <KiB>}: the value for owner/repo in <root>/sizes.json
when it is there (null: 404), else the size on disk. GET of
/iT3E/renamed.git/... redirects to /iT3E/demo.git/..., as GitHub does for a
renamed repository. A repository named slow-* sends its answer in blocks of
64 KiB, 5 ms apart. Each request adds one JSON line to <log>: method, path,
credential (none, token or wrong), Git-Protocol and Content-Encoding.
"""

import base64
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT, TOKEN, LOG = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
_log_lock = threading.Lock()


def credential(header: str) -> str:
    if not header:
        return "none"
    kind, _, value = header.partition(" ")
    if kind.lower() == "basic":
        try:
            value = base64.b64decode(value).decode().partition(":")[2]
        except ValueError:
            return "wrong"
    return "token" if value == TOKEN else "wrong"


def disk_kib(path: Path) -> int:
    return sum(p.stat().st_blocks * 512 for p in path.rglob("*") if p.is_file()) // 1024


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def note(self, cred):
        entry = {
            "method": self.command,
            "path": self.path,
            "credential": cred,
            "git_protocol": self.headers.get("Git-Protocol", ""),
            "content_encoding": self.headers.get("Content-Encoding", ""),
        }
        with _log_lock, open(LOG, "a") as fh:
            fh.write(json.dumps(entry) + "\n")

    def answer(self, status, body=b"", headers=(), slow=False):
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        pause = threading.Event()
        for i in range(0, len(body), 65536):
            self.wfile.write(body[i : i + 65536])
            if slow:
                pause.wait(0.005)

    def read_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            parts = []
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                if size == 0:
                    self.rfile.readline()
                    return b"".join(parts)
                parts.append(self.rfile.read(size))
                self.rfile.readline()
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self):
        self.serve()

    def do_POST(self):
        self.serve()

    def serve(self):
        cred = credential(self.headers.get("Authorization", ""))
        self.note(cred)
        body = self.read_body() if self.command == "POST" else b""
        path, _, query = self.path.partition("?")
        if path.startswith("/api/repos/"):
            return self.api(path.removeprefix("/api/repos/"), cred)
        parts = path.split("/")
        if len(parts) < 4 or not parts[2].endswith(".git"):
            return self.answer(404)
        owner, repo = parts[1], parts[2]
        if f"{owner}/{repo}" == "iT3E/renamed.git" and self.command == "GET":
            port = self.server.server_address[1]
            target = f"http://127.0.0.1:{port}/iT3E/demo.git/" + "/".join(parts[3:]) + (f"?{query}" if query else "")
            return self.answer(301, headers=[("Location", target)])
        push = "git-receive-pack" in self.path
        challenge = [("WWW-Authenticate", 'Basic realm="upstream"')]
        if cred == "wrong" or ((push or owner == "private") and cred != "token"):
            return self.answer(401, b"credentials needed\n", challenge)
        if owner == "outside" and cred == "token":
            return self.answer(403, b"this token may not read here\n")
        if not (ROOT / owner / repo).is_dir():
            return self.answer(404, b"not found\n")
        env = dict(
            os.environ,
            GIT_PROJECT_ROOT=str(ROOT),
            GIT_HTTP_EXPORT_ALL="1",
            PATH_INFO=path,
            QUERY_STRING=query,
            REQUEST_METHOD=self.command,
            CONTENT_TYPE=self.headers.get("Content-Type", ""),
            CONTENT_LENGTH=str(len(body)),
            HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding", ""),
            GIT_PROTOCOL=self.headers.get("Git-Protocol", ""),
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="uploadpack.allowFilter",
            GIT_CONFIG_VALUE_0="true",
        )
        if cred == "token":
            env["REMOTE_USER"] = "app"
        out = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env=env).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        status, headers = 200, []
        for line in head.decode("latin-1").splitlines():
            key, _, value = line.partition(":")
            if key.lower() == "status":
                status = int(value.split()[0])
            elif key and key.lower() != "content-length":
                headers.append((key, value.strip()))
        self.answer(status, payload, headers, slow=repo.startswith("slow-"))

    def api(self, name, cred):
        owner = name.split("/")[0]
        if cred == "wrong" or (owner == "private" and cred != "token") or (owner == "outside" and cred == "token"):
            return self.answer(404, b'{"message": "Not Found"}')
        sizes_file = ROOT / "sizes.json"
        sizes = json.loads(sizes_file.read_text()) if sizes_file.exists() else {}
        bare = ROOT / f"{name}.git"
        if name in sizes:
            kib = sizes[name]
        elif bare.is_dir():
            kib = disk_kib(bare)
        else:
            kib = None
        if kib is None:
            return self.answer(404, b'{"message": "Not Found"}')
        self.answer(200, json.dumps({"full_name": name, "size": kib}).encode(), [("Content-Type", "application/json")])


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    print(server.server_address[1], flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

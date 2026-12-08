"""Fixtures: a gate on 127.0.0.1 in front of a stand-in for github.com
(upstream.py) that serves the bare repositories in tmp_path over HTTP."""

import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "gate"
TOKEN = "tok-SECRET-9f3a71c2"
TERM = "Zanzibarfamily"


def run(*args, cwd=None, env=None, check=True):
    r = subprocess.run([str(a) for a in args], cwd=cwd, env=env, capture_output=True, text=True)
    if check and r.returncode:
        raise AssertionError(f"{args} failed\n{r.stdout}\n{r.stderr}")
    return r


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Gate:
    url: str
    env: dict
    tmp: Path
    upstream: Path
    data: Path
    log: Path
    outputs: list
    proc: subprocess.Popen | None = None
    seed: Path | None = None
    upstream_proc: subprocess.Popen | None = None
    upstream_log: Path | None = None
    upstream_url: str = ""

    def git(self, *args, cwd=None, check=True):
        r = run("git", *args, cwd=cwd, env=self.env, check=check)
        self.outputs.append(r.stdout + r.stderr)
        return r

    def clone(self, repo="demo", check=True, owner="iT3E"):
        work = self.tmp / f"work-{len(self.outputs)}"
        r = self.git("clone", f"{self.url}/{owner}/{repo}.git", work, check=check)
        return work if r.returncode == 0 else r

    def commit(self, work, path, content, message="change", mode=None):
        p = work / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content if isinstance(content, bytes) else content.encode())
        if mode:
            p.chmod(mode)
        self.git("add", "-A", cwd=work)
        self.git("commit", "-q", "-m", message, cwd=work)
        return self.git("rev-parse", "HEAD", cwd=work).stdout.strip()

    def push(self, work, *args):
        return self.git("push", "origin", *args, cwd=work, check=False)

    def ref(self, ref, where="upstream", repo="demo", owner="iT3E"):
        base = self.upstream if where == "upstream" else self.data
        git_dir = base / owner / f"{repo}.git"
        r = run("git", "--git-dir", git_dir, "rev-parse", "--verify", "-q", ref, env=self.env, check=False)
        return r.stdout.strip() or None

    def requests(self) -> list[dict]:
        """What the upstream received so far, one dict a request (upstream.py)."""
        if not self.upstream_log.exists():
            return []
        return [json.loads(line) for line in self.upstream_log.read_text().splitlines()]

    def set_size(self, name, kib):
        """The size in KiB that the API of the upstream shows for owner/repo (None: 404)."""
        path = self.upstream / "sizes.json"
        sizes = json.loads(path.read_text()) if path.exists() else {}
        sizes[name] = kib
        path.write_text(json.dumps(sizes))

    def mirrors(self) -> set[str]:
        return {f"{p.parent.name}/{p.name}" for p in self.data.glob("*/*.git")}

    def add_upstream(self, repo, files, owner="iT3E"):
        """A new upstream repository with one commit of files {path: bytes}."""
        bare = self.upstream / owner / f"{repo}.git"
        seed = self.tmp / f"seed-{owner}-{repo}"
        run("git", "init", "-q", "--bare", "-b", "main", bare, env=self.env)
        run("git", "init", "-q", "-b", "main", seed, env=self.env)
        for path, content in files.items():
            (seed / path).write_bytes(content)
        run("git", "add", "-A", cwd=seed, env=self.env)
        run("git", "commit", "-q", "-m", "init", cwd=seed, env=self.env)
        run("git", "push", "-q", bare, "main", cwd=seed, env=self.env)
        return bare


def start_gate(tmp_path: Path, allow: bool = True, **settings: str) -> Gate:
    """Upstreams iT3E/demo and iT3E/other and a gate in front of them. allow:
    whether GATE_ALLOW is set (to a list that holds iT3E/demo only).
    settings: more GATE_* variables."""
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Agent",
        "GIT_AUTHOR_EMAIL": "agent@example.invalid",
        "GIT_COMMITTER_NAME": "Agent",
        "GIT_COMMITTER_EMAIL": "agent@example.invalid",
    }
    upstream, data = tmp_path / "upstream", tmp_path / "data"
    data.mkdir()
    demo = upstream / "iT3E" / "demo.git"
    other = upstream / "iT3E" / "other.git"
    seed = tmp_path / "seed"
    run("git", "init", "-q", "--bare", "-b", "main", demo, env=env)
    run("git", "init", "-q", "--bare", "-b", "main", other, env=env)
    run("git", "init", "-q", "-b", "main", seed, env=env)
    (seed / "README.md").write_text("demo\n")
    (seed / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (seed / "run.sh").chmod(0o755)
    run("git", "add", "-A", cwd=seed, env=env)
    run("git", "commit", "-q", "-m", "init", cwd=seed, env=env)
    run("git", "push", "-q", demo, "main", cwd=seed, env=env)
    run("git", "push", "-q", other, "main", cwd=seed, env=env)
    # The upstream refuses one branch, as GitHub refuses a push it rejects.
    hook = demo / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\nwhile read o n r; do\n"
        '  [ "$r" = refs/heads/agent/reject ] && { echo upstream says no >&2; exit 1; }\n'
        "done\nexit 0\n"
    )
    hook.chmod(0o755)
    (tmp_path / "allow").write_text("# repos\niT3E/demo\n")
    (tmp_path / "deny").write_text(f"# terms\n{TERM}\n")
    (tmp_path / "token").write_text(TOKEN)
    upstream_log = tmp_path / "upstream.log"
    with open(tmp_path / "upstream.err", "w") as err:
        cmd = [sys.executable, "-I", Path(__file__).with_name("upstream.py"), upstream, TOKEN, upstream_log]
        upstream_proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=err, text=True)
    upstream_url = f"http://127.0.0.1:{upstream_proc.stdout.readline().strip()}"
    port = free_port()
    log = tmp_path / "gate.log"
    genv = dict(
        env,
        GATE_DATA=str(data),
        GATE_UPSTREAM_BASE=upstream_url,
        GATE_API_BASE=f"{upstream_url}/api",
        GATE_DENYLIST=str(tmp_path / "deny"),
        GATE_TOKEN_FILE=str(tmp_path / "token"),
        GATE_PREFIX="agent/",
        GATE_BIND="127.0.0.1",
        GATE_PORT=str(port),
        **settings,
    )
    if allow:
        genv["GATE_ALLOW"] = str(tmp_path / "allow")
    with open(log, "w") as fh:
        cmd = [sys.executable, "-I", GATE / "server.py"]
        proc = subprocess.Popen(cmd, env=genv, stdout=fh, stderr=subprocess.STDOUT)
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    g = Gate(f"http://127.0.0.1:{port}", env, tmp_path, upstream, data, log, [], proc=proc, seed=seed)
    g.upstream_proc, g.upstream_log, g.upstream_url = upstream_proc, upstream_log, upstream_url
    return g


def stop_gate(g: Gate) -> None:
    for proc in (g.proc, g.upstream_proc):
        proc.terminate()
        proc.wait(5)


@pytest.fixture
def gate(tmp_path):
    """A gate with GATE_ALLOW set: the behaviour before v0.3.0."""
    g = start_gate(tmp_path)
    yield g
    stop_gate(g)


@pytest.fixture
def open_gate(tmp_path):
    """A gate with no GATE_ALLOW: any repository reads, the upstream decides pushes."""
    g = start_gate(tmp_path, allow=False)
    yield g
    stop_gate(g)


@pytest.fixture
def make_gate(tmp_path):
    """start_gate with settings of the test's own; stops what it started."""
    started = []

    def make(**kwargs):
        g = start_gate(tmp_path, **kwargs)
        started.append(g)
        return g

    yield make
    for g in started:
        stop_gate(g)

"""Fixtures: a gate on 127.0.0.1 in front of file:// upstreams in tmp_path."""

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

    def git(self, *args, cwd=None, check=True):
        r = run("git", *args, cwd=cwd, env=self.env, check=check)
        self.outputs.append(r.stdout + r.stderr)
        return r

    def clone(self, repo="demo", check=True):
        work = self.tmp / f"work-{len(self.outputs)}"
        r = self.git("clone", f"{self.url}/iT3E/{repo}.git", work, check=check)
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

    def ref(self, ref, where="upstream"):
        repo = self.upstream / "iT3E" / "demo.git" if where == "upstream" else self.data / "iT3E" / "demo.git"
        r = run("git", "--git-dir", repo, "rev-parse", "--verify", "-q", ref, env=self.env, check=False)
        return r.stdout.strip() or None


@pytest.fixture
def gate(tmp_path):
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
    port = free_port()
    log = tmp_path / "gate.log"
    genv = dict(
        env,
        GATE_DATA=str(data),
        GATE_UPSTREAM_BASE=upstream.as_uri(),
        GATE_ALLOW=str(tmp_path / "allow"),
        GATE_DENYLIST=str(tmp_path / "deny"),
        GATE_TOKEN_FILE=str(tmp_path / "token"),
        GATE_PREFIX="agent/",
        GATE_BIND="127.0.0.1",
        GATE_PORT=str(port),
    )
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
    g = Gate(f"http://127.0.0.1:{port}", env, tmp_path, upstream, data, log, [])
    g.seed = seed
    yield g
    proc.terminate()
    proc.wait(5)

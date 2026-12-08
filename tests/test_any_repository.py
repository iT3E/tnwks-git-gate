"""v0.3.0: reads of any repository, pushes that the upstream decides, a
streamed response and a disk budget for the mirrors."""

import http.client
import importlib.util
import io
import os
import threading
from pathlib import Path

import pytest
from conftest import GATE, TOKEN, run

MiB = 1024 * 1024


def load_server(monkeypatch, gate, **settings):
    """server.py as a module in this process, with the upstream of gate."""
    data = gate.tmp / "unit-data"
    data.mkdir(exist_ok=True)
    monkeypatch.setenv("GATE_DATA", str(data))
    monkeypatch.setenv("GATE_UPSTREAM_BASE", gate.upstream.as_uri())
    monkeypatch.setenv("GATE_TOKEN_FILE", str(gate.tmp / "token"))
    monkeypatch.delenv("GATE_ALLOW", raising=False)
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("gate_server", GATE / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def refuse_all(bare: Path) -> None:
    """The upstream refuses every push, as GitHub refuses a token that may not push."""
    hook = bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho permission denied >&2\nexit 1\n")
    hook.chmod(0o755)


def mirrors(g) -> set[str]:
    return {f"{p.parent.name}/{p.name}" for p in g.data.glob("*/*.git")}


# Reads


def test_unlisted_repository_reads(open_gate):
    work = open_gate.clone("other")
    assert (work / "README.md").read_text() == "demo\n"
    open_gate.add_upstream("public", {"a.txt": b"outside\n"}, owner="someone")
    work = open_gate.clone("public", owner="someone")
    assert (work / "a.txt").read_text() == "outside\n"


def test_allow_list_set_still_refuses_unlisted_repository(gate):
    gate.add_upstream("public", {"a.txt": b"outside\n"}, owner="someone")
    r = gate.clone("public", owner="someone", check=False)
    assert r.returncode != 0
    assert "403" in r.stderr
    assert mirrors(gate) == set()


@pytest.mark.parametrize("path", ["/../demo.git/info/refs", "/iT3E/...git/info/refs", "/./x.git/info/refs"])
def test_dot_names_are_not_found(open_gate, path):
    host, port = open_gate.url.removeprefix("http://").split(":")
    c = http.client.HTTPConnection(host, int(port), timeout=10)
    c.request("GET", path + "?service=git-upload-pack")
    assert c.getresponse().status == 404
    assert sorted(p.name for p in open_gate.tmp.iterdir() if p.name.endswith(".git")) == []


def test_fetch_falls_back_to_no_credential(monkeypatch, gate, capsys):
    server = load_server(monkeypatch, gate)
    # The token attempt fails for real: these options forbid file://.
    monkeypatch.setattr(server, "credential_args", lambda: ["-c", "protocol.file.allow=never"])
    path = server.ensure_mirror("iT3E", "demo")
    assert run("git", "--git-dir", path, "rev-parse", "refs/heads/main").stdout.strip() == gate.ref("refs/heads/main")
    assert "with no credential" in capsys.readouterr().err


def test_fetch_that_fails_both_ways_names_no_token(monkeypatch, gate):
    server = load_server(monkeypatch, gate)
    with pytest.raises(RuntimeError) as e:
        server.ensure_mirror("iT3E", "missing")
    assert "upstream fetch of iT3E/missing failed" in str(e.value)
    assert TOKEN not in str(e.value)


# Pushes


def test_push_to_unlisted_repository_lands(open_gate):
    work = open_gate.clone("other")
    open_gate.git("checkout", "-q", "-b", "agent/x", cwd=work)
    sha = open_gate.commit(work, "notes.txt", "hello\n")
    r = open_gate.push(work, "agent/x")
    assert r.returncode == 0, r.stderr
    assert open_gate.ref("refs/heads/agent/x", repo="other") == sha


def test_push_to_upstream_that_refuses_is_refused(open_gate):
    refuse_all(open_gate.upstream / "iT3E" / "other.git")
    work = open_gate.clone("other")
    open_gate.git("checkout", "-q", "-b", "agent/x", cwd=work)
    open_gate.commit(work, "notes.txt", "hello\n")
    r = open_gate.push(work, "agent/x")
    assert r.returncode != 0
    assert "the upstream refused the push" in r.stderr
    assert open_gate.ref("refs/heads/agent/x", repo="other") is None
    assert open_gate.ref("refs/heads/agent/x", where="mirror", repo="other") is None


def test_push_rules_hold_without_allow_list(open_gate):
    work = open_gate.clone("other")
    open_gate.commit(work, "notes.txt", "hello\n")
    r = open_gate.push(work, "main")
    assert r.returncode != 0
    assert "only refs/heads/agent/* may be pushed" in r.stderr


# Streaming


class Writes:
    def __init__(self):
        self.sizes, self.data = [], b""

    def write(self, block):
        self.sizes.append(len(block))
        self.data += block


def test_copy_stream_holds_one_chunk_at_a_time(monkeypatch, gate):
    server = load_server(monkeypatch, gate)
    payload = os.urandom(3 * server.CHUNK + 17)
    src = io.BufferedReader(io.BytesIO(b"Status: 200 OK\r\nContent-Type: x/y\r\nContent-Length: 9\r\n\r\n" + payload))
    assert server.parse_cgi_head(src) == (200, [("Content-Type", "x/y")])
    out = Writes()
    assert server.copy_stream(src, out) == len(payload)
    assert out.data == payload
    assert len(out.sizes) >= 4
    assert max(out.sizes) <= server.CHUNK


def test_cgi_head_that_never_ends_is_none(monkeypatch, gate):
    server = load_server(monkeypatch, gate)
    assert server.parse_cgi_head(io.BufferedReader(io.BytesIO(b"Status: 200 OK\r\n"))) is None


def high_water_mark(pid: int) -> int:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) * 1024
    raise AssertionError("no VmHWM")


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs /proc")
def test_large_clone_is_streamed(open_gate):
    blob = os.urandom(32 * MiB)
    open_gate.add_upstream("large", {"blob.bin": blob})
    host, port = open_gate.url.removeprefix("http://").split(":")
    c = http.client.HTTPConnection(host, int(port), timeout=30)
    c.request("GET", "/iT3E/large.git/info/refs?service=git-upload-pack")
    resp = c.getresponse()
    assert resp.status == 200
    assert resp.getheader("Content-Length") is None
    assert resp.getheader("Connection") == "close"
    assert b"refs/heads/main" in resp.read()
    before = high_water_mark(open_gate.proc.pid)
    work = open_gate.clone("large")
    assert (work / "blob.bin").read_bytes() == blob
    # A buffered response held the 32 MiB pack at least once.
    assert high_water_mark(open_gate.proc.pid) - before < 8 * MiB


# The disk budget


def test_lru_eviction_keeps_the_active_mirror(make_gate):
    g = make_gate(allow=False, GATE_MAX_DATA=str(int(2.5 * MiB)))
    for name in ("a", "b", "c"):
        g.add_upstream(name, {"blob.bin": os.urandom(MiB)})
    work_a = g.clone("a")
    g.clone("b")
    assert mirrors(g) == {"iT3E/a.git", "iT3E/b.git"}
    g.git("fetch", "-q", cwd=work_a)  # a is now used later than b
    work_c = g.clone("c")
    assert mirrors(g) == {"iT3E/a.git", "iT3E/c.git"}
    assert "gate evicted it3e/b" in g.log.read_text()
    assert len((work_c / "blob.bin").read_bytes()) == MiB
    # An evicted mirror comes back on the next read.
    g.clone("b")
    assert "iT3E/b.git" in mirrors(g)


def test_mirror_alone_over_budget_serves_then_goes(make_gate):
    g = make_gate(allow=False, GATE_MAX_DATA=str(MiB // 2))
    blob = os.urandom(MiB)
    g.add_upstream("big", {"blob.bin": blob})
    work = g.clone("big")
    assert (work / "blob.bin").read_bytes() == blob
    assert mirrors(g) == set()
    assert "alone over the budget" in g.log.read_text()
    g.git("fetch", "-q", cwd=work)


def test_eviction_skips_a_locked_mirror(monkeypatch, gate):
    server = load_server(monkeypatch, gate, GATE_MAX_DATA=str(MiB))
    made = {}
    for i, name in enumerate(("old", "locked", "active")):
        m = server.DATA / "o" / f"{name}.git"
        m.mkdir(parents=True)
        (m / "pack").write_bytes(os.urandom(MiB // 2 + 4096))
        (m / server.LAST_USE).touch()
        os.utime(m / server.LAST_USE, (1000 + i, 1000 + i))
        made[name] = m
    os.utime(made["active"] / server.LAST_USE, (1, 1))  # oldest, still kept
    held, release = threading.Event(), threading.Event()

    def hold():
        with server.repo_lock("o/locked"):
            held.set()
            release.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(10)
    try:
        server.enforce_budget(made["active"])
    finally:
        release.set()
        t.join()
    assert not made["old"].exists()
    assert made["locked"].exists()
    assert made["active"].exists()

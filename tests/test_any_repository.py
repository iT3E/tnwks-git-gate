"""Reads of any repository through a proxy to the upstream, pushes that
the upstream decides, streamed responses, and the disk budget of the
mirrors that pushes need."""

import http.client
import importlib.util
import io
import os
import re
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
    monkeypatch.setenv("GATE_UPSTREAM_BASE", gate.upstream_url)
    monkeypatch.setenv("GATE_API_BASE", f"{gate.upstream_url}/api")
    monkeypatch.setenv("GATE_TOKEN_FILE", str(gate.tmp / "token"))
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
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


def seen(g, name, since=0):
    """The requests that the upstream got for owner/repo (or the API's
    /repos/owner/repo), after the first since."""
    return [r for r in g.requests()[since:] if f"/{name}.git/" in r["path"] or r["path"].endswith(f"/repos/{name}")]


def connection(g):
    host, port = g.url.removeprefix("http://").split(":")
    return http.client.HTTPConnection(host, int(port), timeout=30)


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
    assert seen(gate, "someone/public") == []


@pytest.mark.parametrize("path", ["/../demo.git/info/refs", "/iT3E/...git/info/refs", "/./x.git/info/refs"])
def test_dot_names_are_not_found(open_gate, path):
    c = connection(open_gate)
    c.request("GET", path + "?service=git-upload-pack")
    assert c.getresponse().status == 404
    assert open_gate.requests() == []


def test_reads_keep_no_mirror(open_gate):
    work = open_gate.clone()
    open_gate.git("fetch", "-q", cwd=work)
    assert open_gate.mirrors() == set()
    assert list(open_gate.data.iterdir()) == []
    methods = {(r["method"], r["path"].split("?")[0]) for r in seen(open_gate, "iT3E/demo")}
    assert methods == {("GET", "/iT3E/demo.git/info/refs"), ("POST", "/iT3E/demo.git/git-upload-pack")}


def test_shallow_and_partial_reads_reach_the_upstream(open_gate):
    for i in range(3):
        (open_gate.seed / f"f{i}.txt").write_text(f"{i}\n")
        run("git", "add", "-A", cwd=open_gate.seed, env=open_gate.env)
        run("git", "commit", "-q", "-m", f"c{i}", cwd=open_gate.seed, env=open_gate.env)
    run("git", "push", "-q", open_gate.upstream / "iT3E" / "demo.git", "main", cwd=open_gate.seed, env=open_gate.env)
    shallow = open_gate.tmp / "shallow"
    open_gate.git("clone", "-q", "--depth", "1", f"{open_gate.url}/iT3E/demo.git", shallow)
    assert open_gate.git("rev-parse", "--is-shallow-repository", cwd=shallow).stdout.strip() == "true"
    assert open_gate.git("rev-list", "--count", "HEAD", cwd=shallow).stdout.strip() == "1"
    partial = open_gate.tmp / "partial"
    open_gate.git("clone", "-q", "--filter=blob:none", "--no-checkout", f"{open_gate.url}/iT3E/demo.git", partial)
    objects = open_gate.git("rev-list", "--objects", "--missing=print", "--all", cwd=partial).stdout
    assert any(line.startswith("?") for line in objects.splitlines())
    assert open_gate.mirrors() == set()
    # Git-Protocol went up: protocol v2 is what knows --filter here.
    assert any(r["git_protocol"] == "version=2" for r in seen(open_gate, "iT3E/demo"))


def test_shallow_clone_can_push(open_gate):
    work = open_gate.tmp / "shallow"
    open_gate.git("clone", "-q", "--depth", "1", f"{open_gate.url}/iT3E/demo.git", work)
    open_gate.git("checkout", "-q", "-b", "agent/s", cwd=work)
    sha = open_gate.commit(work, "notes.txt", "from a shallow clone\n")
    r = open_gate.push(work, "agent/s")
    assert r.returncode == 0, r.stderr
    assert open_gate.ref("refs/heads/agent/s") == sha


def test_gzip_request_body_reaches_the_upstream(open_gate):
    # Many haves make git send its fetch request gzip-compressed.
    work = open_gate.clone()
    for i in range(40):
        open_gate.git("commit", "-q", "--allow-empty", "-m", f"local {i}", cwd=work)
    (open_gate.seed / "NEW").write_text("x\n")
    run("git", "add", "-A", cwd=open_gate.seed, env=open_gate.env)
    run("git", "commit", "-q", "-m", "elsewhere", cwd=open_gate.seed, env=open_gate.env)
    run("git", "push", "-q", open_gate.upstream / "iT3E" / "demo.git", "main", cwd=open_gate.seed, env=open_gate.env)
    open_gate.git("fetch", "-q", cwd=work)
    assert open_gate.git("rev-parse", "origin/main", cwd=work).stdout.strip() == open_gate.ref("refs/heads/main")
    assert any(r["content_encoding"] == "gzip" for r in seen(open_gate, "iT3E/demo"))


def test_private_read_uses_the_token(open_gate):
    open_gate.add_upstream("secret", {"a.txt": b"private\n"}, owner="private")
    work = open_gate.clone("secret", owner="private")
    assert (work / "a.txt").read_text() == "private\n"
    assert {r["credential"] for r in seen(open_gate, "private/secret")} == {"token"}


def test_read_refused_with_the_token_retries_with_none(open_gate):
    open_gate.add_upstream("pub", {"a.txt": b"public\n"}, owner="outside")
    work = open_gate.clone("pub", owner="outside")
    assert (work / "a.txt").read_text() == "public\n"
    got = [(r["method"], r["credential"]) for r in seen(open_gate, "outside/pub")]
    # info/refs: the token, refused, then none; the POST starts with what worked.
    assert got[:2] == [("GET", "token"), ("GET", "none")]
    assert ("POST", "token") not in got and ("POST", "none") in got
    assert "403 with the token" in open_gate.log.read_text()


def test_unreadable_repository_is_not_found(open_gate):
    open_gate.add_upstream("secret", {"a.txt": b"private\n"}, owner="private")
    (open_gate.tmp / "token").write_text("not-the-token")
    r = open_gate.clone("secret", owner="private", check=False)
    assert r.returncode != 0
    assert "not found" in r.stderr
    assert [x["credential"] for x in seen(open_gate, "private/secret")] == ["wrong", "none"]
    assert "not-the-token" not in open_gate.log.read_text() + r.stderr


def test_redirect_of_a_renamed_repository_goes_through_the_gate(open_gate):
    work = open_gate.clone("renamed")
    assert (work / "README.md").read_text() == "demo\n"
    assert seen(open_gate, "iT3E/demo")


def test_mirror_fetch_falls_back_to_no_credential(monkeypatch, gate, capsys):
    server = load_server(monkeypatch, gate)
    wrong = server.basic_auth("wrong")["Authorization"]
    args = ["-c", "credential.helper=", "-c", f"http.extraHeader=Authorization: {wrong}"]
    monkeypatch.setattr(server, "credential_args", lambda: args)
    path = server.ensure_mirror("iT3E", "demo")
    assert run("git", "--git-dir", path, "rev-parse", "refs/heads/main").stdout.strip() == gate.ref("refs/heads/main")
    assert "with no credential" in capsys.readouterr().err


def test_mirror_fetch_that_fails_both_ways_names_no_token_and_leaves_nothing(monkeypatch, gate):
    server = load_server(monkeypatch, gate)
    with pytest.raises(RuntimeError) as e:
        server.ensure_mirror("iT3E", "missing")
    assert "upstream fetch of iT3E/missing failed" in str(e.value)
    assert TOKEN not in str(e.value)
    assert not (server.DATA / "iT3E" / "missing.git").exists()


def test_mirror_holds_branches_only(open_gate):
    work = open_gate.clone()
    open_gate.git("tag", "v1", cwd=work)
    run("git", "push", "-q", open_gate.upstream / "iT3E" / "demo.git", "v1", cwd=work, env=open_gate.env)
    open_gate.git("checkout", "-q", "-b", "agent/t", cwd=work)
    open_gate.commit(work, "notes.txt", "hello\n")
    assert open_gate.push(work, "agent/t").returncode == 0
    assert open_gate.ref("refs/tags/v1", where="mirror") is None
    assert open_gate.ref("refs/heads/main", where="mirror") == open_gate.ref("refs/heads/main")


def test_upstream_size(monkeypatch, gate):
    server = load_server(monkeypatch, gate)
    assert server.upstream_size("iT3E", "demo") > 0
    gate.set_size("iT3E/demo", 7)
    assert server.upstream_size("iT3E", "demo") == 7 * 1024
    gate.add_upstream("secret", {"a.txt": b"x\n"}, owner="private")
    gate.set_size("private/secret", 3)
    gate.add_upstream("pub", {"a.txt": b"x\n"}, owner="outside")
    gate.set_size("outside/pub", 5)
    assert server.upstream_size("private", "secret") == 3 * 1024
    assert server.upstream_size("outside", "pub") == 5 * 1024
    assert server.upstream_size("iT3E", "absent") is None
    assert [r["credential"] for r in seen(gate, "outside/pub")] == ["token", "none"]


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
    c = connection(open_gate)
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
    assert open_gate.mirrors() == set()


# The disk budget of the mirrors


def push_to(g, repo, branch="agent/x"):
    work = g.clone(repo)
    g.git("checkout", "-q", "-B", branch, cwd=work)
    g.commit(work, "notes.txt", f"{repo}\n")
    return g.push(work, branch)


def test_lru_eviction_keeps_the_active_mirror(make_gate):
    g = make_gate(allow=False, GATE_MAX_DATA=str(int(2.5 * MiB)))
    for name in ("a", "b", "c"):
        g.add_upstream(name, {"blob.bin": os.urandom(MiB)})
    assert push_to(g, "a").returncode == 0
    assert push_to(g, "b").returncode == 0
    assert g.mirrors() == {"iT3E/a.git", "iT3E/b.git"}
    assert push_to(g, "a", "agent/y").returncode == 0  # a is now used later than b
    r = push_to(g, "c")
    assert r.returncode == 0, r.stderr
    assert g.mirrors() == {"iT3E/a.git", "iT3E/c.git"}
    assert "gate evicted it3e/b" in g.log.read_text()
    # An evicted mirror comes back on the next push.
    assert push_to(g, "b", "agent/z").returncode == 0
    assert "iT3E/b.git" in g.mirrors()


def test_push_to_repository_over_the_budget_is_refused_without_a_fetch(make_gate):
    g = make_gate(allow=False, GATE_MAX_DATA=str(MiB))
    g.add_upstream("huge", {"a.txt": b"small here\n"})
    g.set_size("iT3E/huge", 10 * 1024)
    work = g.clone("huge")
    g.git("checkout", "-q", "-b", "agent/x", cwd=work)
    g.commit(work, "notes.txt", "hello\n")
    before = len(g.requests())
    r = g.push(work, "agent/x")
    assert r.returncode != 0
    assert "more than the disk budget of the gate" in r.stderr
    assert g.mirrors() == set()
    assert [x["path"] for x in seen(g, "iT3E/huge", before)] == ["/api/repos/iT3E/huge"]
    assert g.ref("refs/heads/agent/x", repo="huge") is None


def test_fetch_over_the_budget_is_killed_during_the_fetch(make_gate):
    # The API shows a stale, small size, so only the watch on the disk stops it.
    g = make_gate(allow=False, GATE_MAX_DATA=str(4 * MiB), GATE_WATCH_INTERVAL="0.02")
    g.add_upstream("slow-big", {"blob.bin": os.urandom(24 * MiB)})
    g.set_size("iT3E/slow-big", 1)
    work = g.clone()
    r = g.git("push", f"{g.url}/iT3E/slow-big.git", "HEAD:refs/heads/agent/x", cwd=work, check=False)
    assert r.returncode != 0
    assert "passed the disk budget of the gate" in r.stderr
    evicted = re.search(r"evicted it3e/slow-big \((\d+) bytes\): .* during the fetch", g.log.read_text())
    assert evicted, g.log.read_text()
    # git was stopped soon after the budget, not after the 24 MiB pack.
    assert int(evicted[1]) < 8 * MiB
    assert g.mirrors() == set()
    assert any(x["method"] == "POST" for x in seen(g, "iT3E/slow-big"))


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

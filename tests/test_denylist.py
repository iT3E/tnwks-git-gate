"""The denylist of the gate: the plain list and the opaque line of
bin/privacy-check --encode, read as the write guard of tnwks-ops reads them,
and the gate fails closed on a denylist that does not read or is empty."""

import base64
import gzip
import importlib.util
import secrets
import subprocess
import sys

import pytest
from conftest import GATE, TERM, free_port

spec = importlib.util.spec_from_file_location("gate_hook", GATE / "hook.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


def encode(terms: list[str]) -> str:
    """The opaque line, as bin/privacy-check --encode makes it: each term
    after 16 hex digits, gzip -9n, base64 with no newline."""
    payload = "".join(f"{secrets.token_hex(8)} {t}\n" for t in terms).encode()
    body = base64.b64encode(gzip.compress(payload, compresslevel=9, mtime=0)).decode()
    return hook.OPAQUE + body


def test_opaque_denylist_round_trip():
    terms = [TERM, "Two Words", "x.example"]
    assert hook.read_terms(encode(terms)) == terms
    # As a Secret holds it: one line, maybe with a trailing newline.
    assert hook.read_terms(encode(terms) + "\n") == terms


def test_plain_denylist_drops_blanks_and_comments():
    raw = f"# terms\n\n  {TERM}  \n  # indented comment\nTwo Words\n"
    assert hook.read_terms(raw) == [TERM, "Two Words"]


def gz(text: str) -> str:
    return base64.b64encode(gzip.compress(text.encode(), mtime=0)).decode()


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(hook.OPAQUE + "not*base64", id="bad-base64"),
        pytest.param(hook.OPAQUE + base64.b64encode(b"not gzip at all").decode(), id="bad-gzip"),
        pytest.param(
            hook.OPAQUE + base64.b64encode(gzip.compress(b"0123456789abcdef x\n", mtime=0)[:-6]).decode(),
            id="truncated-gzip",
        ),
        pytest.param(hook.OPAQUE + gz(TERM + "\n"), id="no-hex-prefix"),
        pytest.param(hook.OPAQUE + gz("0123456789ABCDEF " + TERM + "\n"), id="upper-hex-prefix"),
        pytest.param("# terms\n" + encode([TERM]), id="not-one-line"),
        pytest.param("x" + encode([TERM]), id="prefix-not-at-start"),
        pytest.param(encode([TERM])[len(hook.OPAQUE) :], id="lost-prefix"),
    ],
)
def test_malformed_opaque_denylist_is_an_error(raw):
    with pytest.raises(hook.DenylistError) as e:
        hook.read_terms(raw)
    assert TERM.lower() not in str(e.value).lower()


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("", id="empty-file"),
        pytest.param("# only a comment\n\n", id="comments-only"),
        pytest.param(hook.OPAQUE + gz(""), id="opaque-with-no-term"),
    ],
)
def test_empty_denylist_is_an_error(tmp_path, monkeypatch, content):
    (tmp_path / "deny").write_text(content)
    monkeypatch.setenv("GATE_DENYLIST", str(tmp_path / "deny"))
    with pytest.raises(hook.DenylistError):
        hook.load_terms()


def test_missing_denylist_is_an_error(tmp_path, monkeypatch):
    monkeypatch.delenv("GATE_DENYLIST", raising=False)
    with pytest.raises(hook.DenylistError):
        hook.load_terms()
    monkeypatch.setenv("GATE_DENYLIST", str(tmp_path / "absent"))
    with pytest.raises(hook.DenylistError):
        hook.load_terms()


@pytest.mark.parametrize("content", ["", "# only a comment\n", hook.OPAQUE + "not*base64"])
def test_gate_refuses_to_start_without_a_usable_denylist(tmp_path, content):
    (tmp_path / "data").mkdir()
    (tmp_path / "allow").write_text("iT3E/demo\n")
    (tmp_path / "deny").write_text(content)
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "GATE_DATA": str(tmp_path / "data"),
        "GATE_UPSTREAM_BASE": (tmp_path / "upstream").as_uri(),
        "GATE_ALLOW": str(tmp_path / "allow"),
        "GATE_DENYLIST": str(tmp_path / "deny"),
        "GATE_BIND": "127.0.0.1",
        "GATE_PORT": str(free_port()),
    }
    r = subprocess.run([sys.executable, "-I", GATE / "server.py"], env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode != 0
    assert "will not start" in r.stderr and "denylist" in r.stderr


def test_hook_refuses_push_when_denylist_is_empty(gate):
    (gate.tmp / "deny").write_text("# no terms\n")
    work = gate.clone()
    gate.git("checkout", "-q", "-b", "agent/empty", cwd=work)
    gate.commit(work, "notes.txt", "harmless\n")
    r = gate.push(work, "agent/empty")
    assert r.returncode != 0
    assert "denylist" in r.stderr
    assert gate.ref("refs/heads/agent/empty") is None


def test_opaque_denylist_refuses_term_end_to_end(gate):
    (gate.tmp / "deny").write_text(encode([TERM]) + "\n")
    work = gate.clone()
    gate.git("checkout", "-q", "-b", "agent/opaque", cwd=work)
    gate.commit(work, "notes.txt", f"about {TERM.upper()}\n")
    r = gate.push(work, "agent/opaque")
    assert r.returncode != 0
    assert "a denylist term in an added line" in r.stderr
    assert TERM.lower() not in r.stderr.lower()
    assert gate.ref("refs/heads/agent/opaque") is None
    gate.git("reset", "-q", "--hard", "HEAD~1", cwd=work)
    gate.commit(work, "notes.txt", "harmless\n")
    assert gate.push(work, "agent/opaque").returncode == 0

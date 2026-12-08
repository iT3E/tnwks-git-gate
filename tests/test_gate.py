"""The gate end to end: a real git client over HTTP, file:// upstreams."""

import os

from conftest import GATE, TERM, TOKEN, run


def branch(g, work, name):
    g.git("checkout", "-q", "-b", name, cwd=work)


def head(g, work):
    return g.git("rev-parse", "HEAD", cwd=work).stdout.strip()


def test_clone_and_fetch(gate):
    work = gate.clone()
    assert (work / "README.md").read_text() == "demo\n"
    gate.git("fetch", "-q", cwd=work)


def test_fetch_sees_upstream_changes(gate):
    work = gate.clone()
    (gate.seed / "NEW").write_text("x\n")
    run("git", "add", "-A", cwd=gate.seed, env=gate.env)
    run("git", "commit", "-q", "-m", "elsewhere", cwd=gate.seed, env=gate.env)
    run("git", "push", "-q", gate.upstream / "iT3E" / "demo.git", "main", cwd=gate.seed, env=gate.env)
    gate.git("fetch", "-q", cwd=work)
    assert gate.git("rev-parse", "origin/main", cwd=work).stdout.strip() == gate.ref("refs/heads/main")


def test_allowed_push_lands_upstream(gate):
    # The new objects exist only in the gate's quarantine when the hook
    # forwards them, so this also proves the forward reads quarantine.
    work = gate.clone()
    branch(gate, work, "agent/x")
    sha = gate.commit(work, "notes.txt", "hello\n")
    r = gate.push(work, "agent/x")
    assert r.returncode == 0, r.stderr
    assert "forwarded to the upstream" in r.stderr
    assert gate.ref("refs/heads/agent/x") == sha
    assert gate.ref("refs/heads/agent/x", "mirror") == sha


def test_push_to_main_refused(gate):
    work = gate.clone()
    before = gate.ref("refs/heads/main")
    gate.commit(work, "notes.txt", "hello\n")
    r = gate.push(work, "main")
    assert r.returncode != 0
    assert "only refs/heads/agent/* may be pushed" in r.stderr
    assert gate.ref("refs/heads/main") == before


def test_other_branch_refused(gate):
    work = gate.clone()
    branch(gate, work, "feature/x")
    gate.commit(work, "notes.txt", "hello\n")
    assert gate.push(work, "feature/x").returncode != 0
    assert gate.ref("refs/heads/feature/x") is None


def test_tag_refused(gate):
    work = gate.clone()
    gate.git("tag", "v1.0.0", cwd=work)
    r = gate.push(work, "v1.0.0")
    assert r.returncode != 0
    assert gate.ref("refs/tags/v1.0.0") is None


def test_workflow_change_refused(gate):
    work = gate.clone()
    branch(gate, work, "agent/wf")
    gate.commit(work, ".github/workflows/x.yaml", "on: push\n")
    r = gate.push(work, "agent/wf")
    assert r.returncode != 0
    assert ".github/workflows/" in r.stderr
    assert gate.ref("refs/heads/agent/wf") is None


def test_denylist_in_added_line_refused(gate):
    work = gate.clone()
    branch(gate, work, "agent/d1")
    gate.commit(work, "notes.txt", "hello zanzibarFAMILY\n")
    r = gate.push(work, "agent/d1")
    assert r.returncode != 0
    assert "denylist term in an added line" in r.stderr
    assert TERM.lower() not in r.stderr.lower()
    assert gate.ref("refs/heads/agent/d1") is None


def test_denylist_in_message_refused(gate):
    work = gate.clone()
    branch(gate, work, "agent/d2")
    gate.commit(work, "notes.txt", "hello\n", message=f"fix for {TERM}")
    r = gate.push(work, "agent/d2")
    assert r.returncode != 0
    assert "author, committer or message" in r.stderr


def test_denylist_in_path_refused(gate):
    work = gate.clone()
    branch(gate, work, "agent/d3")
    gate.commit(work, f"docs/{TERM.lower()}.md", "hello\n")
    r = gate.push(work, "agent/d3")
    assert r.returncode != 0
    assert "file path" in r.stderr


def test_existing_content_is_not_rescanned(gate):
    # A term already on the upstream is not the agent's addition.
    (gate.seed / "old.txt").write_text(f"{TERM}\n")
    run("git", "add", "-A", cwd=gate.seed, env=gate.env)
    run("git", "commit", "-q", "-m", "old", cwd=gate.seed, env=gate.env)
    run("git", "push", "-q", gate.upstream / "iT3E" / "demo.git", "main", cwd=gate.seed, env=gate.env)
    work = gate.clone()
    branch(gate, work, "agent/ok")
    gate.commit(work, "notes.txt", "clean\n")
    assert gate.push(work, "agent/ok").returncode == 0


def test_repo_not_on_allow_list(gate):
    r = gate.clone("other", check=False)
    assert r.returncode != 0
    work = gate.clone()
    branch(gate, work, "agent/x")
    gate.commit(work, "notes.txt", "hello\n")
    r = gate.git("push", f"{gate.url}/iT3E/other.git", "agent/x", cwd=work, check=False)
    assert r.returncode != 0
    assert (
        run(
            "git",
            "--git-dir",
            gate.upstream / "iT3E" / "other.git",
            "rev-parse",
            "--verify",
            "-q",
            "refs/heads/agent/x",
            env=gate.env,
            check=False,
        ).returncode
        != 0
    )


def test_executable_bit_survives(gate):
    work = gate.clone()
    branch(gate, work, "agent/mode")
    gate.commit(work, "bin/tool", "#!/bin/sh\necho tool\n", mode=0o755)
    assert gate.push(work, "agent/mode").returncode == 0
    tree = run(
        "git", "--git-dir", gate.upstream / "iT3E" / "demo.git", "ls-tree", "-r", "refs/heads/agent/mode", env=gate.env
    ).stdout
    modes = {line.split("\t")[1]: line.split()[0] for line in tree.splitlines()}
    assert modes["bin/tool"] == "100755"
    assert modes["run.sh"] == "100755"


def test_large_push_is_chunked_and_lands(gate):
    work = gate.clone()
    branch(gate, work, "agent/big")
    sha = gate.commit(work, "blob.bin", os.urandom(3 * 1024 * 1024))
    r = gate.push(work, "agent/big")
    assert r.returncode == 0, r.stderr
    assert gate.ref("refs/heads/agent/big") == sha


def test_force_push_and_delete_on_agent_branch(gate):
    work = gate.clone()
    branch(gate, work, "agent/f")
    gate.commit(work, "notes.txt", "one\n")
    assert gate.push(work, "agent/f").returncode == 0
    gate.git("commit", "-q", "--amend", "-m", "rewritten", cwd=work)
    assert gate.push(work, "agent/f").returncode != 0
    r = gate.push(work, "--force", "agent/f")
    assert r.returncode == 0, r.stderr
    assert gate.ref("refs/heads/agent/f") == head(gate, work)
    r = gate.push(work, "--delete", "agent/f")
    assert r.returncode == 0, r.stderr
    assert gate.ref("refs/heads/agent/f") is None
    assert gate.ref("refs/heads/agent/f", "mirror") is None


def test_mirror_has_no_named_remote(gate):
    # A remote with the upstream URL lets newer git move the mirror's own
    # branches during the hook's forward (seen with git 2.56 on a delete).
    # A push makes the mirror; a read keeps none.
    work = gate.clone()
    branch(gate, work, "agent/m")
    gate.commit(work, "notes.txt", "hello\n")
    assert gate.push(work, "agent/m").returncode == 0
    mirror = gate.data / "iT3E" / "demo.git"
    r = run("git", "--git-dir", mirror, "config", "--get-regexp", r"^remote\.", env=gate.env, check=False)
    assert r.stdout == ""


def test_upstream_refusal_leaves_mirror_unchanged(gate):
    work = gate.clone()
    branch(gate, work, "agent/reject")
    gate.commit(work, "notes.txt", "hello\n")
    r = gate.push(work, "agent/reject")
    assert r.returncode != 0
    assert "upstream refused" in r.stderr
    assert gate.ref("refs/heads/agent/reject") is None
    assert gate.ref("refs/heads/agent/reject", "mirror") is None


def test_one_bad_ref_refuses_the_whole_push(gate):
    work = gate.clone()
    gate.commit(work, "notes.txt", "on main\n")
    branch(gate, work, "agent/ok")
    r = gate.push(work, "agent/ok", "main")
    assert r.returncode != 0
    assert gate.ref("refs/heads/agent/ok") is None


def test_credential_helper_serves_the_token():
    env = {"PATH": os.environ["PATH"], "GATE_TOKEN_FILE": "/dev/null"}
    r = run("sh", GATE / "credential-helper", "get", env=env)
    assert r.stdout == "username=x-access-token\npassword=\n"
    assert run("sh", GATE / "credential-helper", "store", env=env).stdout == ""


def test_token_never_reaches_client_or_log(gate):
    work = gate.clone()
    branch(gate, work, "agent/t")
    gate.commit(work, "notes.txt", "fine\n")
    gate.push(work, "agent/t")
    gate.commit(work, ".github/workflows/x.yaml", "on: push\n")
    gate.push(work, "agent/t")
    branch(gate, work, "agent/reject")
    gate.push(work, "agent/reject")
    gate.clone("other", check=False)
    seen = "\n".join(gate.outputs) + gate.log.read_text()
    assert gate.outputs
    assert TOKEN not in seen

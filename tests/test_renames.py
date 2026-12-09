"""Renames and the denylist: an exact rename adds no line, so a file that
already holds a term upstream may move; its new path is still checked, and a
rename that also changes the content is diffed in full."""

from conftest import TERM, run

# A heading of a template that holds a term, as the ADRs of tnwks-coe do.
ADR = f"# Decision\n\n## The {TERM} heading of the template\n\nBody.\n"


def upstream_file(gate, path, content):
    """A file put on the upstream directly, not through the gate."""
    (gate.seed / path).write_text(content)
    run("git", "add", "-A", cwd=gate.seed, env=gate.env)
    run("git", "commit", "-q", "-m", "old", cwd=gate.seed, env=gate.env)
    run("git", "push", "-q", gate.upstream / "iT3E" / "demo.git", "main", cwd=gate.seed, env=gate.env)


def move(gate, work, old, new):
    (work / new).parent.mkdir(parents=True, exist_ok=True)
    gate.git("mv", old, new, cwd=work)


def test_pure_rename_of_a_file_with_a_term_passes(gate):
    upstream_file(gate, "adr.md", ADR)
    work = gate.clone()
    gate.git("checkout", "-q", "-b", "agent/mv", cwd=work)
    move(gate, work, "adr.md", "decisions/0001-adr.md")
    gate.git("commit", "-q", "-m", "move the decision", cwd=work)
    head = gate.git("rev-parse", "HEAD", cwd=work).stdout.strip()
    r = gate.push(work, "agent/mv")
    assert r.returncode == 0, r.stderr
    assert gate.ref("refs/heads/agent/mv") == head


def test_rename_with_a_changed_line_is_diffed_in_full(gate):
    upstream_file(gate, "adr.md", ADR)
    work = gate.clone()
    gate.git("checkout", "-q", "-b", "agent/mv-edit", cwd=work)
    move(gate, work, "adr.md", "decisions/0001-adr.md")
    (work / "decisions/0001-adr.md").write_text(ADR.replace("Body.", "Body, edited."))
    gate.git("commit", "-qam", "move and edit the decision", cwd=work)
    r = gate.push(work, "agent/mv-edit")
    assert r.returncode != 0
    assert "a denylist term in an added line" in r.stderr
    assert TERM.lower() not in r.stderr.lower()
    assert gate.ref("refs/heads/agent/mv-edit") is None


def test_copy_of_a_file_with_a_term_is_diffed_in_full(gate):
    # Only renames are paired: a copy (the old file stays) is all new lines.
    upstream_file(gate, "adr.md", ADR)
    work = gate.clone()
    gate.git("checkout", "-q", "-b", "agent/cp", cwd=work)
    gate.commit(work, "decisions/0001-adr.md", ADR, message="copy the decision")
    r = gate.push(work, "agent/cp")
    assert r.returncode != 0
    assert "a denylist term in an added line" in r.stderr
    assert gate.ref("refs/heads/agent/cp") is None


def test_rename_to_a_path_with_a_term_is_refused(gate):
    upstream_file(gate, "notes.md", "clean\n")
    work = gate.clone()
    gate.git("checkout", "-q", "-b", "agent/mv-path", cwd=work)
    move(gate, work, "notes.md", f"docs/{TERM.lower()}-notes.md")
    gate.git("commit", "-q", "-m", "move the notes", cwd=work)
    r = gate.push(work, "agent/mv-path")
    assert r.returncode != 0
    assert "a denylist term in a file path" in r.stderr
    assert "added line" not in r.stderr
    assert TERM.lower() not in r.stderr.lower()
    assert gate.ref("refs/heads/agent/mv-path") is None

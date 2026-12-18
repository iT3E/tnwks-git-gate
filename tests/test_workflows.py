"""Rule 2 and its opt-in list GATE_ALLOW_WORKFLOWS."""

from conftest import TERM


def push_workflow(g, name, content="on: push\n"):
    work = g.clone()
    g.git("checkout", "-q", "-b", name, cwd=work)
    g.commit(work, ".github/workflows/x.yaml", content)
    return g.push(work, name)


def test_listed_repository_may_change_workflows(make_gate, tmp_path):
    (tmp_path / "workflows").write_text("# repos\n iT3E/Demo \n")
    g = make_gate(GATE_ALLOW_WORKFLOWS=str(tmp_path / "workflows"))
    r = push_workflow(g, "agent/wf")
    assert r.returncode == 0, r.stderr
    assert g.ref("refs/heads/agent/wf") is not None


def test_unlisted_repository_still_refused(make_gate, tmp_path):
    (tmp_path / "workflows").write_text("iT3E/other\n")
    g = make_gate(GATE_ALLOW_WORKFLOWS=str(tmp_path / "workflows"))
    r = push_workflow(g, "agent/wf")
    assert r.returncode != 0
    assert ".github/workflows/" in r.stderr
    assert g.ref("refs/heads/agent/wf") is None


def test_missing_list_refuses(make_gate, tmp_path):
    g = make_gate(GATE_ALLOW_WORKFLOWS=str(tmp_path / "no-such-file"))
    r = push_workflow(g, "agent/wf")
    assert r.returncode != 0
    assert g.ref("refs/heads/agent/wf") is None


def test_comment_line_lists_nothing(make_gate, tmp_path):
    (tmp_path / "workflows").write_text("# iT3E/demo\n")
    g = make_gate(GATE_ALLOW_WORKFLOWS=str(tmp_path / "workflows"))
    assert push_workflow(g, "agent/wf").returncode != 0


def test_denylist_still_covers_workflows(make_gate, tmp_path):
    (tmp_path / "workflows").write_text("iT3E/demo\n")
    g = make_gate(GATE_ALLOW_WORKFLOWS=str(tmp_path / "workflows"))
    r = push_workflow(g, "agent/wf", f"# {TERM}\non: push\n")
    assert r.returncode != 0
    assert "denylist" in r.stderr
    assert g.ref("refs/heads/agent/wf") is None

#!/usr/bin/env python3
"""pre-receive hook of the git gate.

Runs in a mirror (cwd = <GATE_DATA>/<owner>/<repo>.git) with the pushed
objects still in quarantine. It refuses the whole push when one ref breaks a
rule, so a push lands completely or not at all:

- only refs/heads/<GATE_PREFIX>* (default agent/): no default branch, no
  other branch, no tag; force-push and delete are allowed there;
- no change under .github/workflows/ in a new commit, unless the repository
  is on the optional list GATE_ALLOW_WORKFLOWS (off by default);
- no denylist term (case-insensitive) in an added line, a changed path, or
  the author, committer or message of a new commit. A refusal names the ref,
  the commit and the place, never the term.
  An exact rename (the same content under a new path) adds no line; its
  old and new path are still checked, and a rename that also changes the
  content is diffed in full.

The denylist (GATE_DENYLIST) is required, and read as the write guard of
tnwks-ops reads it: a plain list, or the one opaque line of
bin/privacy-check --encode. A denylist that is missing, does not read or
holds no term refuses every push, and the server does not start.

When every ref passes, it forwards the push to the upstream with
"git push --atomic" and a lease on each ref's old value. If the upstream
refuses, the hook fails and the mirror ref does not move either. The gate
keeps no list of repositories one may push to (GATE_ALLOW is optional): the
forward runs with the gate's token only, so a repository that token may not
push to refuses the push here.

Adapted from the pre-receive of Edwinexd/llm-git-guard (MIT, see NOTICE):
the new commits as "rev-list <new> --not --branches --tags", each diffed
against its first parent, and the forward to the upstream URL rather than a
named remote.
"""

import base64
import gzip
import os
import re
import subprocess
import sys
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKFLOWS = ".github/workflows/"
OPAQUE = "#privacy-terms:v1:"


class DenylistError(Exception):
    """The denylist is missing, does not read, or holds no term. The message
    never holds a term."""


def git(*args: str) -> str:
    r = subprocess.run(["git", *args], capture_output=True)
    if r.returncode:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode("utf-8", "replace")


def is_zero(sha: str) -> bool:
    return set(sha) == {"0"}


def read_terms(raw: str) -> list[str]:
    """The terms of a denylist value, by the rules of read_terms in the write
    guard of tnwks-ops (and of bin/privacy-check). Either the list itself,
    one term a line, blank lines and `#` comments dropped; or one opaque
    line, OPAQUE and base64 of gzip of one "<16 lowercase hex> <term>" a
    line, the term after the space. An opaque value that is not exactly
    that, or a plain line that looks like an opaque list that lost its
    prefix, raises DenylistError."""
    raw = raw.replace("\r", "").strip("\n")
    if "privacy-terms:" in raw:
        if "\n" in raw or not raw.startswith(OPAQUE):
            raise DenylistError(f"an opaque denylist must be one line that starts with {OPAQUE}")
        body = raw[len(OPAQUE) :]
        if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", body):
            raise DenylistError("the opaque denylist is not base64")
        try:
            payload = gzip.decompress(base64.b64decode(body)).decode()
        except (ValueError, OSError, EOFError, zlib.error) as e:
            raise DenylistError("the opaque denylist does not decode (base64, then gzip)") from e
        terms = []
        for line in payload.splitlines():
            m = re.fullmatch(r"[0-9a-f]{16} (.+)", line)
            if not m:
                raise DenylistError("a line of the opaque denylist is not '<16 hex> <term>'")
            terms.append(m[1])
        return terms
    terms = []
    for line in raw.splitlines():
        line = line.strip()
        if re.fullmatch(r"[A-Za-z0-9+/=]{40,}", line):
            raise DenylistError("a line of the denylist looks like an opaque list that lost its prefix")
        if line and not line.startswith("#"):
            terms.append(line)
    return terms


def load_terms() -> list[str]:
    """The terms of the file GATE_DENYLIST, lowercased. Fails closed: an unset
    variable, a file that does not read, a value that does not read or one
    with no term raises DenylistError."""
    path = os.environ.get("GATE_DENYLIST")
    if not path:
        raise DenylistError("GATE_DENYLIST is not set")
    try:
        raw = Path(path).read_text()
    except (OSError, UnicodeDecodeError) as e:
        raise DenylistError(f"the denylist file does not read ({e.__class__.__name__})") from e
    terms = [t.lower() for t in read_terms(raw)]
    if not terms:
        raise DenylistError("the denylist holds no term")
    return terms


def hit(text: str, terms: list[str]) -> bool:
    low = text.lower()
    return any(t in low for t in terms)


def workflows_allowed() -> bool:
    """True when GATE_ALLOW_WORKFLOWS names a file that lists the repository of
    this mirror (one owner/repo a line, # comments). Unset, empty, a file that
    does not read, or a repository not on it: False, so the workflow rule
    holds. The denylist rule still applies to workflow files."""
    path = os.environ.get("GATE_ALLOW_WORKFLOWS")
    if not path:
        return False
    try:
        lines = Path(path).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    names = {x.strip().lower() for x in lines if x.strip() and not x.lstrip().startswith("#")}
    cwd = Path.cwd()
    return f"{cwd.parent.name}/{cwd.name.removesuffix('.git')}".lower() in names


def check_commit(ref: str, commit: str, terms: list[str], workflows: bool = False) -> list[str]:
    errors = []
    short = commit[:12]
    parents = git("rev-list", "--parents", "-n", "1", commit).split()[1:]
    base = [parents[0], commit] if parents else ["--root", commit]
    paths = git("diff-tree", "-r", "--no-commit-id", "--name-only", "--no-renames", *base).splitlines()
    if not workflows and any(p.startswith(WORKFLOWS) for p in paths):
        errors.append(f"{ref}: commit {short} changes {WORKFLOWS}; workflow changes go through the owner")
    if hit("\n".join(paths), terms):
        errors.append(f"{ref}: commit {short}: a denylist term in a file path")
    # An exact rename (the same blob under a new path) adds no line: that content
    # is in the parent, so already upstream or already checked, and the path
    # check above still sees the old and the new path. Anything else, a rename
    # that also changes the content, is diffed in full. At 100% git pairs
    # exact renames only and scores no similarity.
    patch = git("diff-tree", "-r", "-p", "--no-commit-id", "--find-renames=100%", "--no-color", "--no-ext-diff", *base)
    added = "\n".join(x[1:] for x in patch.splitlines() if x.startswith("+") and not x.startswith("+++ "))
    if hit(added, terms):
        errors.append(f"{ref}: commit {short}: a denylist term in an added line")
    meta = git("log", "-1", "--format=%an%n%ae%n%cn%n%ce%n%B", commit)
    if hit(meta, terms):
        errors.append(f"{ref}: commit {short}: a denylist term in the author, committer or message")
    return errors


def main() -> int:
    updates = [line.split() for line in sys.stdin.read().splitlines() if line.strip()]
    prefix = "refs/heads/" + os.environ.get("GATE_PREFIX", "agent/")
    try:
        terms = load_terms()
    except DenylistError as e:
        print(f"gate: refused: the denylist of the gate: {e}", file=sys.stderr)
        return 1
    errors = []
    workflows = workflows_allowed()
    for _old, new, ref in updates:
        if not ref.startswith(prefix):
            errors.append(f"{ref}: only {prefix}* may be pushed through the gate")
            continue
        if is_zero(new):
            continue
        for commit in git("rev-list", new, "--not", "--branches", "--tags").split():
            errors.extend(check_commit(ref, commit, terms, workflows))
    if errors:
        for e in errors:
            print(f"gate: refused: {e}", file=sys.stderr)
        return 1

    cwd = Path.cwd()
    owner, repo = cwd.parent.name, cwd.name.removesuffix(".git")
    upstream = f"{os.environ['GATE_UPSTREAM_BASE'].rstrip('/')}/{owner}/{repo}.git"
    args = [
        "git",
        "-c",
        "credential.helper=",
        "-c",
        f"credential.helper=!sh {HERE / 'credential-helper'}",
        "push",
        "--atomic",
        "--porcelain",
        # Only for a local (file://) upstream, which git serves with a
        # receive-pack child of this process: that child must not inherit
        # this hook's quarantine. An https upstream ignores the option.
        "--receive-pack=env -u GIT_QUARANTINE_PATH git-receive-pack",
    ]
    specs = []
    for old, new, ref in updates:
        args.append(f"--force-with-lease={ref}:{'' if is_zero(old) else old}")
        specs.append(f":{ref}" if is_zero(new) else f"+{new}:{ref}")
    # The pushed objects are in quarantine; the environment of this hook
    # (GIT_OBJECT_DIRECTORY, GIT_ALTERNATE_OBJECT_DIRECTORIES) lets this push
    # read them. A push to a URL updates no local ref, which quarantine forbids.
    r = subprocess.run([*args, upstream, *specs], capture_output=True, text=True)
    token = ""
    try:
        token = Path(os.environ["GATE_TOKEN_FILE"]).read_text().strip()
    except (KeyError, OSError):
        pass
    out = (r.stdout + r.stderr).strip()
    if token:
        out = out.replace(token, "[token]")
    if r.returncode:
        print("gate: the upstream refused the push:", file=sys.stderr)
        for line in out.splitlines()[-10:]:
            print(f"gate:   {line}", file=sys.stderr)
        return 1
    print("gate: forwarded to the upstream", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

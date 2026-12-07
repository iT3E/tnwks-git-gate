# tnwks-git-gate

The git gate of the tnwks agents. A sandbox holds no GitHub credential: its
git talks to this gate instead of github.com
(`url."http://git-gate.agents-infra.svc:8080/".insteadOf https://github.com/`).
The gate serves clone, fetch and push with stock `git http-backend`, keeps
one bare mirror for each allowed repository, and checks each push in a
pre-receive hook before it forwards it to GitHub with `git push --atomic`.
The mirror ref moves only when the upstream took the push.

CI builds the image `ghcr.io/it3e/tnwks-git-gate` (public) on each release
tag; tnwks-ops pins it by `:<version>@sha256`.

## The parts

- `gate/server.py`: the HTTP server. Smart HTTP only, the allow list,
  chunked request bodies, one lock for each repository. It refreshes the
  mirror from the upstream before each ref advertisement, and the mirror's
  HEAD follows the default branch of the upstream.
- `gate/hook.py`: the push rules and the forward.
- `gate/credential-helper`: the upstream token from `GATE_TOKEN_FILE`,
  read on each upstream call. It never sits in a URL, an argument or output.
- `tests/`: a real git client over HTTP against `file://` upstreams.

Both Python files use the standard library only. No file needs the
executable bit: the server writes the hook into each mirror at run time and
runs the helper with `sh`.

## Rules of a push

1. Only `refs/heads/agent/*` (`GATE_PREFIX`). Force-push and delete are
   allowed there. No default branch, no other branch, no tag.
2. No change under `.github/workflows/` in a new commit.
3. No denylist term (case-insensitive) in an added line, a changed path, or
   the author, committer or message of a new commit. The refusal names the
   ref, the commit and the place, never the term.
4. One bad ref refuses the whole push. The upstream gets a lease on each old
   value; if it refuses, the mirror does not move either.

New commits are the ones on no upstream branch or tag, each diffed against
its first parent, so content that is already upstream is not scanned again.

## Settings

All from the environment:

| Variable | What |
| --- | --- |
| `GATE_DATA` | Directory of the mirrors (`<owner>/<repo>.git`); needs to be writable |
| `GATE_UPSTREAM_BASE` | The upstream, e.g. `https://github.com` (the tests use `file://`) |
| `GATE_ALLOW` | Allow list file: one `owner/repo` a line, `#` comments |
| `GATE_DENYLIST` | Denylist file, required: a plain list or the opaque line (below) |
| `GATE_TOKEN_FILE` | File with the upstream token, read on each upstream call |
| `GATE_PREFIX` | Branch prefix that a push may write (default `agent/`) |
| `GATE_MAX_BODY` | Largest request body in bytes (default 512 MiB) |
| `GATE_BIND`, `GATE_PORT` | Listen address (default `0.0.0.0`, `8080`) |

## The denylist

`GATE_DENYLIST` takes either form that the write guard of tnwks-ops and
`bin/privacy-check` read, by the same rules:

- a plain list: one term a line; blank lines and `#` comment lines are
  dropped;
- the opaque line of `bin/privacy-check --encode`: `#privacy-terms:v1:`,
  then base64 of gzip of one `<16 lowercase hex> <term>` a line. This is
  the form of the Secret `write-guard-terms` in tnwks-ops, so the gate can
  mount that Secret as it is.

The gate fails closed. An opaque value that does not decode, or a line in
it without the hex prefix, is an error, not an empty list. When the
variable is unset, or the file does not read or holds no term, the server
exits at start (`gate: will not start: ...`) and the hook refuses each
push. No message names a term.

## The image

`python:3.13-slim` at a pinned digest, plus git from Debian. It runs as
user 10001 with `python3 -I /app/gate/server.py` and listens on 8080. It
holds no token, allow list or denylist: the deployment mounts them.

## Tests

```sh
task test   # compileall, then what CI's python job runs:
python3 -m pip install --require-hashes --only-binary :all: -r requirements-dev.txt
python3 -m ruff check .
python3 -m pytest -q -p no:cacheprovider tests
```

The tests need git and take about 8 s. `requirements-dev.txt` pins pytest
and ruff with hashes; Renovate moves them.

## Kubernetes layout (planned, in tnwks-ops)

- Deployment `git-gate` in `agents-infra`, one replica, non-root, read-only
  root, an emptyDir at `GATE_DATA` for the mirrors (a restart fetches again).
- Mounts: the GitHub token Secret (the token file), a SOPS Secret with the
  privacy denylist, a ConfigMap with the allow list.
- Service `git-gate:8080`.
- CiliumNetworkPolicy: ingress only from the infra sandbox pods on 8080;
  egress only to `github.com:443` (toFQDNs) and DNS.
- The sandbox image carries the `insteadOf` line; the OpenShell policy lets
  `/usr/bin/git` reach the gate only.

## Not proven yet

- An https upstream with the credential helper: the tests use `file://`
  upstreams. The first in-cluster test covers it.
- A sandbox reaching the gate through the OpenShell supervisor and its
  policy.
- Concurrency beyond the lock for each repository.

## Gaps

- Responses are buffered in memory, not streamed. That is fine at our
  repository sizes; for large clones, stream or put nginx with fcgiwrap in
  front.
- No authentication from sandbox to gate: only the network policy decides
  who may connect.
- Binary files and LFS are not scanned; a betterleaks run over the new
  commits would be the next step of the hook.
- The `--receive-pack=env -u GIT_QUARANTINE_PATH ...` option of the
  forward is there for the `file://` upstreams of the tests only.

## License notes

`gate/hook.py` adapts ideas of llm-git-guard (MIT); `NOTICE` has the
details and its license text.

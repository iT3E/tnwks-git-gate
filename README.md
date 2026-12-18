# tnwks-git-gate

The git gate of the tnwks agents. A sandbox holds no GitHub credential: its
git talks to this gate instead of github.com
(`url."http://git-gate.agents-infra.svc:8080/".insteadOf https://github.com/`).
A clone or fetch goes straight through to GitHub: the gate proxies it and
streams both ways, so `--depth` and `--filter` cost only what GitHub sends
for them. A push goes to a bare mirror of the repository with stock
`git http-backend`, where a pre-receive hook checks it before it forwards
it to GitHub with `git push --atomic`. The mirror ref moves only when the
upstream took the push.

CI builds the image `ghcr.io/it3e/tnwks-git-gate` (public) on each release
tag; tnwks-ops pins it by `:<version>@sha256`.

## The parts

- `gate/server.py`: the HTTP server. Smart HTTP only, the read proxy,
  chunked request bodies, streamed responses, one lock for each repository,
  the disk budget of the mirrors and the optional allow list. Before the
  ref advertisement of a push it refreshes the mirror from the upstream
  (branches only), and the mirror's HEAD follows the default branch of the
  upstream.
- `gate/hook.py`: the push rules and the forward.
- `gate/credential-helper`: the upstream token from `GATE_TOKEN_FILE`,
  read on each upstream call. It never sits in a URL, an argument or output.
- `tests/`: a real git client over HTTP against a stand-in for github.com
  (`tests/upstream.py`: `git http-backend` over local bare repositories,
  the token rules of an App installation, and the size of the REST API).

Both Python files use the standard library only. No file needs the
executable bit: the server writes the hook into each mirror at run time and
runs the helper with `sh`.

## Which repositories

The gate lets git do what the GitHub MCP tools of the agent can do, and the
upstream decides, not a list in the gate:

- **Read** any `owner/repo`: any public repository on github.com, and the
  private ones the App is installed on. A read is proxied with the token
  first; on 401, 403 or 404 it runs once more with no credential. The gate
  remembers what worked for each repository, so the POST of a clone starts
  with it (a POST body over 1 MiB is not sent a second time). A read the
  upstream refuses both ways is "repository not found" for the client.
- **Push** `agent/*` branches (the rules below) wherever the App's token may
  push: its own repositories, forks under iT3E included. The forward runs
  with the token only, so the upstream refuses a repository the token may
  not push to, and the gate refuses the push. A repository outside is
  changed by a fork under iT3E and a PR, never a direct push.
- `GATE_ALLOW` is optional. When it is set, both stay limited to the
  repositories on it, as before v0.3.0.

Names that are only dots (`.`, `..`) are not found: they would leave
`GATE_DATA`.

## Rules of a push

1. Only `refs/heads/agent/*` (`GATE_PREFIX`). Force-push and delete are
   allowed there. No default branch, no other branch, no tag.
2. No change under `.github/workflows/` in a new commit, unless the
   repository is on `GATE_ALLOW_WORKFLOWS`. That list is off by default; a
   file that is missing or does not read counts as empty. Put a repository
   on it only when a workflow run of an `agent/*` branch can reach no secret
   that writes (those live in environments limited to the default branch),
   and its default branch is protected. Rule 3 still covers workflow files.
3. No denylist term (case-insensitive) in an added line, a changed path, or
   the author, committer or message of a new commit. The refusal names the
   ref, the commit and the place, never the term.
   An exact rename (the same content under a new path) adds no line, since
   that content is already upstream or already checked. Its old and new path
   are still checked, and a rename that also changes the content counts in
   full.
4. One bad ref refuses the whole push. The upstream gets a lease on each old
   value; if it refuses, the mirror does not move either.

New commits are the ones on no upstream branch or tag, each diffed against
its first parent, so content that is already upstream is not scanned again.

## Settings

All from the environment:

| Variable | What |
| --- | --- |
| `GATE_DATA` | Directory of the mirrors (`<owner>/<repo>.git`); needs to be writable |
| `GATE_UPSTREAM_BASE` | The upstream, `https://github.com` (the tests use a local server); http or https |
| `GATE_API_BASE` | The REST API, for the size of a repository (default `https://api.github.com`) |
| `GATE_ALLOW` | Optional allow list file: one `owner/repo` a line, `#` comments. Unset or empty: no list |
| `GATE_DENYLIST` | Denylist file, required: a plain list or the opaque line (below) |
| `GATE_TOKEN_FILE` | File with the upstream token, read on each upstream call |
| `GATE_ALLOW_WORKFLOWS` | Optional file: one `owner/repo` a line, `#` comments, whose `agent/*` pushes may change `.github/workflows/` (rule 2). Unset, empty or unreadable: none |
| `GATE_PREFIX` | Branch prefix that a push may write (default `agent/`) |
| `GATE_MAX_BODY` | Largest request body in bytes (default 512 MiB) |
| `GATE_MAX_DATA` | Disk budget of the mirrors in bytes (default 1.5 GiB, `1610612736`) |
| `GATE_WATCH_INTERVAL` | Seconds between two looks at the disk during a fetch (default `0.2`) |
| `GATE_BIND`, `GATE_PORT` | Listen address (default `0.0.0.0`, `8080`) |

## Memory and disk

- **Reads keep nothing.** The proxy (`http.client`, TLS verified) sends
  the request body up in blocks of 64 KiB and copies the answer back in
  blocks of 64 KiB, with `Connection: close` and no `Content-Length`.
  `Content-Encoding`, `Accept-Encoding` and `Git-Protocol` pass through,
  so protocol v2, `--depth` and `--filter` reach GitHub. A redirect to the
  upstream comes back as a path on the gate. Nothing of a read goes to the
  disk.
- **Push responses are streamed** too: the CGI head of `git http-backend`,
  then its output in blocks of 64 KiB; stderr goes to the log.
- **Only pushes keep a mirror, and the mirrors have a budget**,
  `GATE_MAX_DATA`, counted in allocated blocks as `du` counts them:
  1. Before it creates a mirror, the gate reads the size of the repository
     (`GET /repos/<owner>/<repo>` of `GATE_API_BASE`, the token, then
     none). Over the budget: the push is refused with HTTP 413 and a
     `gate: refused: ...` line, and nothing is fetched. Otherwise it
     deletes the least recently used mirrors (by `gate-last-use`, touched
     on each push request) whose repository lock is free, never the one in
     use, until the new one fits.
  2. The fetch takes the branches only (`--no-tags`), with
     `fetch.unpackLimit=1`, so `index-pack` writes the pack to the disk as
     it comes. A thread looks at `GATE_DATA` every `GATE_WATCH_INTERVAL`:
     over the budget, it deletes other mirrors as above, and if that does
     not help it kills git and its children (the process group, and each
     process found in `/proc` where that is not permitted), deletes the
     mirror and refuses the push. So a size that is unknown (the API does
     not answer) or stale cannot fill the volume either. Measured with a
     24 MiB pack against a 4 MiB budget, at about 12 MB/s: the mirror was
     4.2 MB at the kill with a look every 0.02 s, 5.7 MB every 0.2 s.
  3. After the fetch, a mirror that alone is over the budget is deleted
     and the push refused.

  A deleted mirror comes back with a full fetch of the branches on the next
  push to it.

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
holds no token or denylist (nor an allow list): the deployment mounts them.

## Tests

```sh
task test   # compileall, then what CI's python job runs:
python3 -m pip install --require-hashes --only-binary :all: -r requirements-dev.txt
python3 -m ruff check .
python3 -m pytest -q -p no:cacheprovider tests
```

The tests need git and take about 35 s. `requirements-dev.txt` pins pytest
and ruff with hashes; Renovate moves them.

## Kubernetes layout (planned, in tnwks-ops)

- Deployment `git-gate` in `agents-infra`, one replica, non-root, read-only
  root, an emptyDir at `GATE_DATA` for the mirrors (a restart fetches again).
- Mounts: the GitHub token Secret (the token file), a SOPS Secret with the
  privacy denylist. An allow list ConfigMap only while `GATE_ALLOW` is
  set; v0.3.0 needs none.
- The emptyDir's `sizeLimit` above `GATE_MAX_DATA` by what a fetch writes
  between two looks at the disk (`GATE_WATCH_INTERVAL` times the download
  speed), plus the size of one push: 2Gi over the default 1.5 GiB leaves
  512 MiB.
- Service `git-gate:8080`.
- CiliumNetworkPolicy: ingress only from the infra sandbox pods on 8080;
  egress only to `github.com:443` and `api.github.com:443` (toFQDNs) and
  DNS for both. Without `api.github.com` the size of a repository is
  unknown, and only the watch during the fetch limits a push's mirror.
- The sandbox image carries the `insteadOf` line; the OpenShell policy lets
  `/usr/bin/git` reach the gate only.

## Not proven yet

- The read proxy against github.com (TLS, the token as
  `x-access-token` Basic auth, protocol v2, redirects): the tests use a
  local http server.
- A sandbox reaching the gate through the OpenShell supervisor and its
  policy.
- Concurrency beyond the lock for each repository.
- What github.com answers when the proxy sends the installation token for
  a public repository outside the installation (the read then retries
  with no credential on 401, 403 or 404): GitHub's docs say that REST
  endpoints may read public resources without a permission, and that a
  token covers only the installation's repositories, but nothing about git
  over HTTPS.
- `killpg` in the gate pod: it was not permitted in the sandbox where the
  tests ran, so the kill of a fetch fell back to each process; both paths
  are in the code.

## Gaps

- Request bodies (pushes) are still read into memory, up to
  `GATE_MAX_BODY`.
- A push to a repository over `GATE_MAX_DATA` (its branches) is refused;
  the gate cannot check it without its objects. Such a repository can
  still be cloned, and changed through the GitHub MCP tools.
- `git index-pack` holds each object whole in memory while it hashes it
  (below `core.bigFileThreshold`, 512 MiB), so one large file in a
  push's mirror fetch uses that much of the pod's memory.
- The hook's "new commits" are the ones on no upstream branch (the mirror
  has no tags): a branch made from a tag that no branch holds is scanned
  back to a branch.
- No authentication from sandbox to gate: only the network policy decides
  who may connect.
- Binary files and LFS are not scanned; a betterleaks run over the new
  commits would be the next step of the hook.
- The `--receive-pack=env -u GIT_QUARANTINE_PATH ...` option of the
  forward is there for a `file://` upstream only; the tests now use http.

## License notes

`gate/hook.py` adapts ideas of llm-git-guard (MIT); `NOTICE` has the
details and its license text.

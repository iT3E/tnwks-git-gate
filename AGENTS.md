# AGENTS.md

How to work in this repo. It follows the app-repo standard in
[iT3E/app-repo-template](https://github.com/iT3E/app-repo-template), which
manages most of the repo setup (`.copier-answers.yml` lists the release);
tnwks-ops is the reference for anything not covered there.

## What this is

The git gate of the tnwks agents (effort 0010 in tnwks-coe): stock `git
http-backend` behind a small Python server, with a pre-receive hook that
checks each push and forwards it to GitHub with `git push --atomic`. A
sandbox holds no GitHub credential; its git talks to the gate instead of
github.com. CI builds the image `ghcr.io/it3e/tnwks-git-gate`, which is
public. tnwks-ops deploys it in `agents-infra`, pinned by
`:<version>@sha256`. `README.md` has the settings and the rules.

- **The upstream decides which repositories, as for the MCP tools.** Any
  `owner/repo` reads (the token first, then once with no credential),
  proxied to GitHub with no mirror; a push goes through a mirror, the
  hook's rules and then the upstream, with the token only. A mirror never
  passes `GATE_MAX_DATA`: the size check before it, the watch during the
  fetch. `GATE_ALLOW` is an optional extra limit. Keep it that way:
  a read must never fall back to a credential other than the token, and a
  push never to no credential.

- **The gate holds the upstream token, the sandbox never does.** It reaches
  git only through `gate/credential-helper`, and the read proxy and the
  size lookup only as the `Authorization` header of their own request to
  GitHub: never in a URL, an argument, a log line or a reply. Keep it that
  way.
- **A change to a push rule is a security change:** a `Changed` or
  `Breaking` fragment, with the README and a test in the same PR.
- **The standard library only.** The server and the hook import nothing
  from PyPI, and the image installs nothing from it. `requirements-dev.txt`
  holds the tools of CI (pytest, ruff) only.
- **The tests** run a real git client over HTTP against a local stand-in for
  github.com (`tests/upstream.py`, not `file://`, since reads are proxied)
  (`task test`, about 35 s); they need git. `ruff check` and
  `ruff format` (the hook) read `ruff.toml`.
- No file needs the executable bit: the server writes the hook into each
  mirror and runs the credential helper with `sh`.

## Change workflow

- Every change goes through a PR, squash-merged. Never push to `main`.
  GitHub Free has no rulesets on private repos, so nothing enforces this
  except you: merge with `gh-merge-safe.sh <pr> iT3E/<this repo>`, which
  refuses unless every check passed. Renovate merges its own PRs only when
  every check is green (`ignoreTests: false`).
- Install the hooks once per clone: `task precommit:init`.
- Add a Changie fragment (`changie new`, under `.changes/unreleased/`) or
  label the PR `skip-changelog` (docs, CI-only, chores). Merging fragments
  cuts a release: `release.yaml` tags `vX.Y.Z` and builds `:X.Y.Z`. Kinds:
  Fixed/Security are a patch, Added/Changed/Deprecated/Removed a minor,
  Breaking a major.
- Renovate PRs carry no fragment. A merged one that changed what goes into
  the image (dependencies, the Dockerfile) releases a patch by itself
  (`auto-fragment`, "Dependency updates"); template and CI-only updates
  release nothing. A PR by a person always brings its own fragment.
- Image tags: only a release tag pushes, as `:<version>` and
  `:sha-<short>`; `main` builds without pushing. tnwks-ops pins
  `:<version>@sha256`, so a release reaches the cluster only when a
  tnwks-ops PR moves that pin.
- Checks: `build.yaml` (compileall, the tests, the Docker build), `privacy`, `betterleaks`, `changelog`,
  `actionlint` (workflow changes only), and the labeler. Locally: `task test`.
- The workflows are thin callers of the reusable workflows in
  iT3E/github-workflows, pinned by the template, and the files listed in
  app-repo-template's README are managed by Copier. Change them there; a
  template release reaches this repo as a
  `copier update` PR (Renovate, label `renovate/template`, merged by
  Renovate when green, or `task template:update`). A local edit to a managed file survives
  updates, but keep those rare.

## Privacy

The image is public, and the same rules as tnwks-ops apply here: no family
names (first names, nicknames, surname), personal email addresses, schools,
ages, addresses or anything else that says who is who. That covers files,
paths, commit messages, your git identity, PR and issue titles and bodies,
comments and reviews.

- `bin/privacy-check` checks the tnwks-ops denylist. CI reads it from the
  `PRIVACY_TERMS` secret (`task privacy:sync` refreshes it); locally it
  reads `$PRIVACY_TERMS` or a tnwks-ops checkout at `../tnwks-ops`.
- Before posting a PR body, comment or review, write it to a file, run
  `bin/privacy-check --text < file`, and post with `--body-file`.
- Exceptions (`.github/privacy-allow`, `privacy:allow` on a line) are the
  owner's call. Don't add one to get a PR through.
- Never put a credential in a file or doc. Secrets are SOPS Secrets in
  tnwks-ops and reach the service as env vars.

## Writing

Plain prose, short sentences. No emdashes in new prose (use a comma, colon
or parentheses). No AI attribution (a tool's co-author trailer, a "generated
with" line or a tool's link) in commits, PR titles or bodies, or comments:
`bin/privacy-check` fails them.

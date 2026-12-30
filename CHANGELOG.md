# Changelog

Notable changes to this repository, newest first. Each PR adds a Changie
fragment under `.changes/unreleased/`; merging to `main` releases them.

## v0.9.0 - 2026-12-30

### Changed

* Dependency updates: Python 3.15 and a pinned Dockerfile syntax image

## v0.8.4 - 2026-12-30

### Fixed

* Dependency updates: chore(deps): pin image docker/dockerfile to 572cebb (#13)

## v0.8.3 - 2026-12-28

### Fixed

* Dependency updates: fix(python): update pygments to 2.21.1 (#18)

## v0.8.2 - 2026-12-26

### Fixed

* Dependency updates: chore(container): update image docker.io/library/python to 8ecf205 (#14)

## v0.8.1 - 2026-12-25

### Fixed

* Dependency updates: fix(python): update ruff to 0.17.8 (#15)

## v0.8.0 - 2026-12-21

### Added

* A tier file for the merge check and a CODEOWNERS file with the same owner-only paths, so that the reviewer App can review the agent pull requests here and a review ruleset can require the review of the owner on those paths (design 0011 of tnwks-coe).

## v0.7.0 - 2026-12-20

### Changed

* Template app-repo-template v0.20.3 (shared workflows v1.17.4): PRIVACY_TERMS comes from the environment privacy, and a PR is checked by privacy-pr.yaml (status privacy / pr).

## v0.6.1 - 2026-12-19

### Fixed

* Release: the caller passes RELEASE_APP_PRIVATE_KEY by name again, so the release job in the environment release gets its key.

### Security

* The release job takes RELEASE_APP_PRIVATE_KEY from the environment release, which deploys from main only, instead of a repository secret (github-workflows v1.17.0).

## v0.6.0 - 2026-12-18

### Added

* GATE_ALLOW_WORKFLOWS: an optional list of repositories whose agent branches may change .github/workflows/. Off by default; an unreadable list counts as empty, and the denylist still covers workflow files.

## v0.5.0 - 2026-12-09

### Changed

* The denylist check no longer counts an exact rename (a file moved with the same content) as added lines: the patch is diffed with --find-renames=100%, which pairs exact renames only. A file that already holds a term upstream may move. The path check still lists the old and the new path, and a rename that also changes the content, or a copy, is diffed in full.

## v0.4.0 - 2026-12-08

### Changed

* Clone and fetch go straight to GitHub: the gate proxies them (http.client, TLS verified) and streams the request and the answer, with Content-Encoding, Accept-Encoding and Git-Protocol passed through, so --depth and --filter cost only what GitHub sends; a read keeps no mirror (the token first, then once with no credential on 401, 403 or 404). Only a push keeps a mirror, of the branches only, and it never passes GATE_MAX_DATA: the gate reads the repository size from the API first (GATE_API_BASE) and refuses a push to a repository over the budget without a fetch, and a watch on the disk during the fetch kills git when the budget is passed. New: GATE_API_BASE, GATE_WATCH_INTERVAL.

## v0.3.0 - 2026-12-08

### Changed

* The gate serves any repository, as the GitHub MCP tools of the agent can: any owner/repo reads (the token first, then once with no credential, for a public repository outside the App installation), and a push goes through the same hook rules and then the upstream, which refuses a repository the token may not push to. GATE_ALLOW is now optional (set: the old allow list). Responses of git http-backend are streamed instead of held in memory, and the mirrors have a disk budget (GATE_MAX_DATA, default 1.5 GiB): least recently used mirrors whose lock is free are deleted, never the one in use.

## v0.2.0 - 2026-12-07

### Added

* GATE_DENYLIST also takes the opaque line of bin/privacy-check --encode (the form of the write guard Secret in tnwks-ops), read by the same rules as the write guard. The gate fails closed: a denylist that is unset, does not read or holds no term stops the server at start and refuses each push.

## v0.1.0 - 2026-12-07

### Added

* The git gate image: git http-backend behind a Python server of the standard library, with a pre-receive hook that lets a push through only to agent/* branches, with no change under .github/workflows/ and no denylist term, and forwards it to GitHub with git push --atomic.

# Changelog

Notable changes to this repository, newest first. Each PR adds a Changie
fragment under `.changes/unreleased/`; merging to `main` releases them.

## v0.2.0 - 2026-12-07

### Added

* GATE_DENYLIST also takes the opaque line of bin/privacy-check --encode (the form of the write guard Secret in tnwks-ops), read by the same rules as the write guard. The gate fails closed: a denylist that is unset, does not read or holds no term stops the server at start and refuses each push.

## v0.1.0 - 2026-12-07

### Added

* The git gate image: git http-backend behind a Python server of the standard library, with a pre-receive hook that lets a push through only to agent/* branches, with no change under .github/workflows/ and no denylist term, and forwards it to GitHub with git push --atomic.

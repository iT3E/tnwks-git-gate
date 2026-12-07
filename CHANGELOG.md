# Changelog

Notable changes to this repository, newest first. Each PR adds a Changie
fragment under `.changes/unreleased/`; merging to `main` releases them.

## v0.1.0 - 2026-12-07

### Added

* The git gate image: git http-backend behind a Python server of the standard library, with a pre-receive hook that lets a push through only to agent/* branches, with no change under .github/workflows/ and no denylist term, and forwards it to GitHub with git push --atomic.

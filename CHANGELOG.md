# Changelog

All notable changes to this project are documented here.
This project follows semantic versioning.

## [0.1.0] — 2026-12-04

First public English release. Functionality matches the Chinese edition at
version 0.10.5; all code comments, UI strings, logs, errors, documentation,
and tests have been rewritten in English.

### Features

- Two-phase cloning: source card to first target (copy + bidirectional MD5),
  then first target to backup drives (parallel copy + quick verify)
- Inline MD5 hashing in a single read pass
- Three independent slots with per-slot SSE streams
- Batch distribution with an explicit plan confirmation step
- Resumable jobs after refresh, restart, or drive disconnect
- Per-slot mid-task cancellation, including force-stop fallback
- Live progress driven by in-flight bytes, with tooltip detail
- Sleep prevention for the duration of a job
- Built-in Finder-style directory browser with multi-select
- Safety guards for same-volume targets, duplicate names, and unsealed sources

### Test suite

- 425 automated tests, including an English-only guard that fails if CJK text
  reappears in source files

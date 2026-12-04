# Changelog

All notable changes to this project are documented here.
This project follows semantic versioning.

## [0.1.3] — 2026-12-04

### Fixed

- The Phase 2 explanation added in 0.1.2 was rendered three times inside slot 1
  and not at all in slots 2 and 3. The insert loop used
  `str.replace(old, new, 1)`, and because the replacement text contains the
  search text, every iteration matched the block it had just inserted.
  Each slot now shows exactly one note.

### Tests

- `tests/test_phase2_explained.py` now asserts the note's position per slot
  rather than only the total count, which is what let the duplicate through.
  4 of its 5 cases fail against the broken markup.
- 425 -> 427.

## [0.1.2] — 2026-12-04

### UI

- Each slot's Phase 2 section now explains what "distribute" means and how it
  differs from Phase 1: Phase 1 re-creates and checks every MD5, while Phase 2
  only checks file count and size, with a hint to run `md5 -c` in the backup
  folder for a later full verification.
  Previously the UI used "distribute" and "copy" without stating the
  verification difference, which made the two phases look interchangeable.

### Tests

- Added `tests/test_phase2_explained.py` (3 cases) asserting that all three
  slots carry the note, that it states the verification difference, and that
  it never claims a full verification.
- 422 -> 425.

## [0.1.1] — 2026-12-04

Editorial pass: removed translation traces left by the initial Chinese-to-English
conversion. No behavior changes.

### UI and messages

- Rewrote comma-spliced hints such as `The source card is not connected, please
  reconnect it` as complete sentences with a direct instruction
- Replaced `please + verb` appeals throughout (a literal rendering of the Chinese habit of
  appending an interjection before the verb) with plain instructions
- Made destructive-action buttons name the action: `Copy without verification`,
  `Start distribution`
- Fixed ungrammatical and unclear strings: `will skip` to `will be skipped`,
  `has no running job` to `has no job running`, `Current progress unknown` to
  `Current progress: unknown`
- Made error messages actionable, for example `Could not build a backup plan.
  Check the source folders and try again.`
- Distinguished state badges that shared a label: `pending` now reads `Queued`,
  the success badge reads `Complete`

### Terminology

- Unified `folder` for anything the user picks in the UI (was a mix of
  `directory`/`folder`/`parent`)
- Unified the Phase 2 verb on `distribute` (`Distribute to backup`,
  `Start distribution`)
- Relabelled `First target parent` to `First target parent folder` and
  `Backup target directory` to `Backup target folder`
- Browser buttons now read `Choose…` instead of `Browse…` (the label for the
  control that opens a picker)
- `Phase 1 preflight` now reads `Phase 1: checking`; `Phase 2: redundant
  distribution` now reads `Phase 2: distribute to backup drives`

### Documentation

- Rewrote the README opening paragraph, feature list, and safety table as
  native English prose instead of translated fragments
- Removed internal jargon from user-facing docs (`in-flight bytes`, `guard`)

### Verified

- No CJK characters or full-width punctuation anywhere in tracked text files
- 422 tests passing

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
- Live progress based on bytes written, with file details on hover
- Sleep prevention for the duration of a job
- Built-in Finder-style directory browser with multi-select
- Safety guards for same-volume targets, duplicate names, and unsealed sources

### Test suite

- 425 automated tests, including an English-only guard that fails if CJK text
  reappears in source files

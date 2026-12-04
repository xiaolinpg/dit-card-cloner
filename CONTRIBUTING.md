# Contributing

## Development setup

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/pip install pytest

venv/bin/python -m dit --port 8080
```

## Running tests

```bash
venv/bin/python -B -m pytest tests/ -q -p no:cacheprovider
```

`-B` and `-p no:cacheprovider` keep the working tree clean.

## Project conventions

- **English only.** Comments, docstrings, log lines, error messages, UI text,
  and test messages are written in English. `tests/test_english_only.py`
  enforces this and fails if it finds any CJK character.
- **ASCII punctuation** in source and documentation. No full-width characters.
- **Stable contracts.** Do not rename these without a migration plan:
  - artifact names: `*_FINAL_MANIFEST.md5`, `*_DISTRIBUTION.log`,
    `.dit-job-running.json`, `.dit-job-done.json`
  - log tags and progress format: `[P1]`, `[P2]`, `ETA 123s`
  - state codes: `phase1_syncing`, `phase2_copying`, `paused`, `cancelled`
  - API JSON field names
- **Wherever possible, tests assert behavior rather than wording.** When wording is
  part of a contract (for example a log line parsed by the frontend), update
  both sides in the same change.

## Versioning

Patch releases (`0.1.1`) for fixes and small changes. Minor releases (`0.2.0`)
for new features or behavior changes. Update `CHANGELOG.md` with every release.

## Pull requests

1. Keep changes focused and explain the motivation
2. Add or update tests for behavior changes
3. Run the full suite before opening the PR
4. Describe any user-visible behavior change explicitly

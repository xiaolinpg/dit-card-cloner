# DIT — Two-Phase Safe Card Cloning

A macOS web tool for cloning camera cards and media drives. It copies a card
to a first target drive and verifies both sides with MD5, then copies from that
golden copy to one or more backup drives. It runs three independent slots and
supports batch distribution, resumable jobs, live progress, and cancelling a
job partway through.

> macOS only (relies on `diskutil`, `osascript`, `find`, `md5`, and `df`).
> The tool writes to target drives. Keep the original card until verification
> passes.

---

## Why two phases

A DIT cart typically has two kinds of drives:

- **First target** — the golden copy, verified end to end with per-file MD5
- **Backup drives** — redundant copies, verified by file count and size

Splitting the work means the expensive full MD5 pass happens once. Phase 2
then fans out from the golden copy, in parallel, in batches, with quick
verification only.

```
Source card ──Phase 1 (copy + bidirectional MD5)──▶ First target (golden copy)
                                                          │
                                                          ├─Phase 2──▶ Backup drive 1
                                                          └─Phase 2──▶ Backup drive 2
```

---

## Features

- **Two-phase pipeline** — Phase 1: card → first target; Phase 2: first target → backups
- **Inline MD5** — Phase 1 reads each source file once, writing and hashing in the same pass
- **Bidirectional verification** — source and target MD5 manifests are compared line by line
- **Three independent slots** — three jobs can run at once without interfering
- **Batch distribution** — select several folders, review a plan (files, size, seal status, free space), then copy them one at a time
- **Resume** — after a page refresh, an app restart, or a drive disconnect, resume from the Unfinished Jobs panel
- **Cancel** — stop per slot; finished files are kept and the partial file is removed
- **Live progress** — large files advance the progress bar by bytes written, with a smooth ETA
- **Sleep prevention** — `caffeinate` keeps the Mac awake while a job runs
- **Volume-aware browsing** — a built-in browser distinguishes `/Volumes/Untitled` from `/Volumes/Untitled 1`
- **Safety guards** — refuses to use the same volume for source and target, rejects duplicate folder names, and asks for confirmation when the source has no seal

---

## Requirements

- macOS 12 or later
- Python 3.9+
- Flask (see `requirements.txt`)

The built-in directory browser needs no Automation permission, so the tool
works when launched from any terminal.

---

## Quick start

```bash
git clone https://github.com/xiaolinpg/dit-card-cloner.git
cd dit-card-cloner

python3 -m venv venv
venv/bin/pip install -r requirements.txt

venv/bin/python -m dit --port 8080
```

Open <http://127.0.0.1:8080>.

---

## Workflow

### Phase 1: source card → first target

1. Pick the source card, the first target parent directory, and a job name
2. Click **Start slot N Phase 1**
3. Wait for copy and MD5 verification to finish
4. The first target gains `{job name}_FINAL_MANIFEST.md5` (the seal) and a report log

### Phase 2: first target → backup drive

1. Pick the first target (golden copy) and the backup drive
2. Distribute a single directory directly, or use **Browse… (multi-select)** for several
3. Review the plan: file count, size, seal status, and free space on the target
4. Confirm to distribute serially

When the source has a seal, it is copied to the backup directory as
`{backup directory name}_FINAL_MANIFEST.md5`. The backup can then be verified
standalone with `md5 -c`, and it can act as the seal source for its own
next distribution.

### Interruption and cancellation

- Refresh, restart, or drive disconnect: resume from the Unfinished Jobs panel
- Stop a running job: click **⏹ Stop** at the right of the slot header
- Stopping a batch leaves the remaining folders untouched

---

## Safety design

| Situation | Behavior |
|---|---|
| Source and target on the same physical drive | Refused |
| Two source directories with the same name | Refused (they would map to the same target) |
| Target folder already exists | Tells a copy made by this tool apart from an unrelated folder; never overwrites on conflict |
| Source has no seal | Requires confirmation; quick verify (count + size) only |
| Task cancelled | Keeps completed files, deletes the partial file |
| Drive disconnected | The tool does not poll; reconnect the drive and click Re-detect |
| System sleep | Prevented with `caffeinate` while a job runs |

---

## Project structure

```
dit/                  # Python package
├── app.py            # Flask app factory
├── config.py         # Constants: states, thresholds
├── copy_pipeline.py  # Multiprocess copy, inline hashing, progress
├── phase1.py         # Phase 1 business logic
├── phase2.py         # Phase 2 business logic
├── cancel.py         # Cross-process cancellation flags
├── caffeinate.py     # Sleep prevention
├── resume.py         # Resumable job state
├── disk.py           # Volume detection, free space
├── hasher.py         # MD5 manifests
├── scanner.py        # File scanning
├── state.py          # Job state and SSE
└── routes/           # HTTP routes
tests/                # pytest suite
```

---

## Tests

```bash
venv/bin/pip install pytest
venv/bin/python -B -m pytest tests/ -q -p no:cacheprovider
```

One test fails if any CJK text reappears in the source.

---

## Known limitations

- macOS only; volume detection assumptions differ on other platforms
- Phase 2 performs a quick check (file count and size) only. Use `md5 -c` in the backup folder for a full verification
- Large-file progress depends on sampling the target file size; some filesystems may update it late
- No handling of RAID controller or network drive faults

---

## License

MIT. See [LICENSE](LICENSE).

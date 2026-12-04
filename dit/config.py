"""
Global configuration constants.
Pure constants module, no side effects - safe for multiprocessing spawn.
"""

# Pipeline concurrency limit (adjusted dynamically based on the media type)
PIPELINE_WORKERS_MAX = 8

# Large file threshold (100MB); files larger than this are treated as large files
LARGE_FILE_THRESHOLD = 100 * 1024 * 1024

# Chunk size (8MB)
BLOCK_SIZE = 8 * 1024 * 1024

# Maximum wait time for each file in the pool (seconds)
POOL_TASK_TIMEOUT = 3600

# Stall detection: how many consecutive wait windows with "no file completed"
# count as a deadlock. A single huge file (hundreds of GB on an HDD) may
# legitimately take longer than one window; as long as files keep completing it
# is not a stall. Only N consecutive windows with zero completions abort.
POOL_STALL_TIMEOUTS = 2

# Whether to enable APFS COW zero-copy cloning
USE_APFS_CLONE = True

# ============================================================================
# Job state constants
# ============================================================================
STATE_WAITING = "waiting"
STATE_PENDING = "pending"
STATE_PHASE1_CHECKING = "phase1_checking"
STATE_PHASE1_SYNCING = "phase1_syncing"
STATE_PHASE1_HASHING = "phase1_hashing"
STATE_PHASE1_COMPLETE = "phase1_complete"
STATE_PHASE2_DISTRIBUTING = "phase2_distributing"
STATE_PHASE2_COPYING = "phase2_copying"
STATE_PHASE2_VERIFYING = "phase2_verifying"
STATE_PHASE2_LOGGING = "phase2_logging"
STATE_ERROR = "error"
STATE_SUCCESS = "success"
STATE_FAILED = "failed"
STATE_PARTIAL = "partial"
STATE_SKIPPED = "skipped"
STATE_CONFLICT = "conflict"
STATE_PHASE1 = "phase1"
STATE_PHASE2 = "phase2"
STATE_IDLE = "idle"
STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_RESUMING = "resuming"
STATE_CANCELLING = "cancelling"
STATE_CANCELLED = "cancelled"

# Critical states that trigger an immediate SSE push
CRITICAL_STATES = {
    STATE_PHASE1_COMPLETE, STATE_ERROR, STATE_SUCCESS,
    STATE_SKIPPED, STATE_RUNNING, STATE_PAUSED, STATE_RESUMING,
    STATE_CANCELLING, STATE_CANCELLED,
}

# States that the user is allowed to cancel
RUNNING_STATES = {
    STATE_PENDING, STATE_PHASE1_CHECKING, STATE_PHASE1_SYNCING,
    STATE_PHASE1_HASHING, STATE_PHASE2_DISTRIBUTING, STATE_PHASE2_COPYING,
    STATE_PHASE2_VERIFYING, STATE_PHASE2_LOGGING, STATE_RUNNING,
    STATE_RESUMING,
}

# Cancel check interval (seconds): workers check once per chunk, throttled by time
CANCEL_CHECK_INTERVAL = 0.2
# Grace period (seconds) to wait for workers to exit after a cancel; force
# terminate on timeout
CANCEL_GRACE_SECONDS = 10
# Files below this threshold still use shutil.copyfile (no mid-way cancel needed)
CANCEL_CHUNK_THRESHOLD = 64 * 1024 * 1024

# ============================================================================
# System junk directories/files exclusion list
# ============================================================================
SYSTEM_EXCLUDES = [
    ".DS_Store",
    "._*",
    ".Spotlight-V100",
    ".Trashes",
    ".fseventsd",
    ".TemporaryItems",
    ".DocumentRevisions-V100",
]

# DIT metadata files (should be excluded when generating manifests)
DIT_METADATA_FILES = [
    ".dit-job-running.json",
    ".dit-job-done.json",
]

# Report/manifest file suffixes produced by DIT itself (relative to the task name).
# Note: never filter by generic suffixes such as '.md5' / '.log', otherwise the
# .md5 checksum file a photographer left on the card, or a script supervisor's
# .log file, would be wrongly deleted.
DIT_ARTIFACT_SUFFIXES = [
    "_FINAL_MANIFEST.md5",
    "_REFERENCE_MANIFEST.md5",
    "_QUICK_MANIFEST.log",   # produced by v0.8.0, now merged into _DISTRIBUTION.log (kept for compatibility)
    "_DIT_REPORT.log",
    "_DISTRIBUTION.log",
    "_verify_diff.txt",
]


def is_dit_artifact(file_name):
    """Whether the file is a report/manifest produced by DIT itself (it must not be copied or verified as material)."""
    if file_name in DIT_METADATA_FILES:
        return True
    return any(file_name.endswith(s) for s in DIT_ARTIFACT_SUFFIXES)

# ============================================================================
# Log paths
# ============================================================================
import os

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'logs')
LOG_FILE = os.path.join(LOG_DIR, 'dit_operations.log')

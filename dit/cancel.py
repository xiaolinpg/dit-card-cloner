"""
Job cancel flag (cross-process, stateless).

Why a file instead of an Event:

- `threading.Event` is invisible to child processes
- `multiprocessing.Event` cannot be pickled as a Pool task argument
  (a SemLock can only be shared through process inheritance)
- `Manager().Event()` would work, but needs an extra manager process

A file flag is simple, cross-platform, and can be constructed directly in tests.
A flag left behind after a server crash only affects the same job_id.

Convention:

    /tmp/dit-cancel-<job_id>.flag exists == the user requested a cancel
"""

import os
import tempfile
import time

from . import config


def flag_path(job_id):
    """Cancel flag path for a job."""
    return os.path.join(tempfile.gettempdir(), f"dit-cancel-{job_id}.flag")


def request(job_id):
    """Request a cancel: create the flag file. Treated as an idempotent success if it exists."""
    try:
        with open(flag_path(job_id), "w") as f:
            f.write("cancel\n")
        return True
    except OSError:
        return False


def clear(job_id):
    """Clear the flag (called when a job starts or ends)."""
    try:
        os.remove(flag_path(job_id))
    except FileNotFoundError:
        pass
    except OSError:
        pass


def is_requested(job_id):
    """Whether a cancel has been requested."""
    try:
        return os.path.exists(flag_path(job_id))
    except OSError:
        return False


def check(cancel_path, last_check):
    """Time-throttled check for the chunk loops of the workers.

    Returns (cancelled, new_check_time). The flag is only stat'ed once every
    config.CANCEL_CHECK_INTERVAL seconds, so there is no syscall per 8MB chunk.
    """
    if not cancel_path:
        return False, last_check
    now = time.monotonic()
    if now - last_check < config.CANCEL_CHECK_INTERVAL:
        return False, last_check
    try:
        return os.path.exists(cancel_path), now
    except OSError:
        return False, now

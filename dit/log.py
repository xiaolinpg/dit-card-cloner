"""
Logging system.
Simple design: synchronous writes, no asynchronous buffering.
Thread safety is guaranteed by the internal lock of RotatingFileHandler.
"""

import logging
import os
from logging.handlers import RotatingFileHandler

from . import config

# ---------------------------------------------------------------------------
# Local file logger (singleton)
# ---------------------------------------------------------------------------
_file_logger = logging.getLogger('dit_log')
_file_logger.setLevel(logging.INFO)
_file_logger.propagate = False  # do not clash with the root logger (Flask)

if not _file_logger.handlers:
    os.makedirs(config.LOG_DIR, exist_ok=True)
    _handler = RotatingFileHandler(
        config.LOG_FILE,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding='utf-8',
    )
    _handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    _file_logger.addHandler(_handler)


# ---------------------------------------------------------------------------
# SSE push function (registered by state.py to avoid a circular import)
# ---------------------------------------------------------------------------
_push_to_sse = None


def set_sse_pusher(fn):
    """Register the SSE push callback. Called by app.py when the Flask app is created."""
    global _push_to_sse
    _push_to_sse = fn


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def write(job_id, slot, message):
    """Write a log line: terminal + local file + SSE push to the frontend."""
    import time
    from datetime import datetime

    timestamp = datetime.now().strftime("%H:%M:%S")
    tag = f"[Slot {slot}]" if slot else ""
    log = f"{timestamp} [{job_id}] {tag} {message}"

    # Terminal
    print(log)

    # Local file
    _file_logger.info(log)

    # SSE
    if _push_to_sse:
        try:
            _push_to_sse(job_id, slot, log)
        except Exception:
            pass

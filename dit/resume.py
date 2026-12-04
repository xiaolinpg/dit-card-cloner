"""
Resume state management.
Handles reading/writing .dit-job-running.json / .dit-job-done.json, job
recovery, and device reconnection detection.
Dependencies: config, disk, scanner, hasher, manifest
"""

import json
import os
import plistlib
import subprocess
import time
from datetime import datetime, timezone

from . import __version__ as _version
from . import config
from . import disk as disk_utils
from . import scanner
from .hasher import generate_manifest
from .manifest import stream_compare


JOB_STATE_FILE = ".dit-job-running.json"
DONE_STATE_FILE = ".dit-job-done.json"


# ---------------------------------------------------------------------------
# JobState data structure
# ---------------------------------------------------------------------------
def new_job_state(job_id, phase, src, dest_parent, name, filter_junk=True,
                  src_volume_uuid=None, src_device_id=None,
                  dest_volume_uuid=None, dest_device_id=None):
    """Create a new job state."""
    return {
        "job_id": job_id,
        "version": _version,
        "phase": phase,
        "state": "running",
        "name": name,
        "filter_junk": filter_junk,
        "source": {
            "path": src,
            "volume_uuid": src_volume_uuid,
            "device_id": src_device_id,
            "name": os.path.basename(src) or src,
        },
        "first_target": {
            "path": os.path.join(dest_parent, name),
            "volume_uuid": dest_volume_uuid,
            "device_id": dest_device_id,
            "name": os.path.basename(dest_parent) or dest_parent,
        },
        "backup_target": None,
        "files": {
            "total": 0,
            "bytes_total": 0,
            "done": [],
            "failed": [],
            "pending": [],
        },
        "error": None,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# File paths
# ---------------------------------------------------------------------------
def job_state_path(first_target):
    """Return the job state file path under the first target directory."""
    return os.path.join(first_target, JOB_STATE_FILE)


def backup_job_state_path(backup_target):
    """Return the job state file path under the backup target directory."""
    return os.path.join(backup_target, JOB_STATE_FILE)


# ---------------------------------------------------------------------------
# Read/write
# ---------------------------------------------------------------------------
def load(first_target):
    """Read the job state."""
    path = job_state_path(first_target)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_from_path(path):
    """Read the job state from the given path."""
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save(first_target, state):
    """Atomically write the job state."""
    path = job_state_path(first_target)
    tmp = path + ".tmp"
    state["updated_at"] = _now_iso()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def save_backup_state(backup_target, state):
    """Write the job state of the backup target."""
    path = backup_job_state_path(backup_target)
    tmp = path + ".tmp"
    state["updated_at"] = _now_iso()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def archive(first_target, state):
    """Archive the job state as .dit-job-done.json after the job completes."""
    path = job_state_path(first_target)
    done_path = os.path.join(first_target, DONE_STATE_FILE)
    state["state"] = "done"
    state["updated_at"] = _now_iso()
    with open(done_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    if os.path.exists(path):
        os.remove(path)


# ---------------------------------------------------------------------------
# Throttled writes
# ---------------------------------------------------------------------------
class StateFlusher:
    """Throttled writing of the job state.

    Rewriting the whole job state after every finished file means a lot of
    pointless serialization and disk writes at ten-thousand-file scale (about
    0.87MB per write with 10k files). This class only performs a real write when
    "N changes have accumulated" or "more than T seconds have passed since the
    last write".

    Safety: even if throttling loses the last batch, only progress records are
    lost, never data - the target files are verified again on resume.

    Usage:
        flusher = StateFlusher(first_target, job_state, save)
        ... on_file_done: flusher.mark_dirty()
        before finishing: flusher.flush(force=True)
    """

    def __init__(self, target, state, save_func, every=200, interval=2.0):
        self._target = target
        self._state = state
        self._save = save_func
        self._every = max(1, int(every))
        self._interval = float(interval)
        self._pending = 0
        self._last = time.time()

    def mark_dirty(self):
        """Record one state change; flush immediately when a threshold is reached."""
        self._pending += 1
        now = time.time()
        if self._pending >= self._every or (now - self._last) >= self._interval:
            self.flush()

    def flush(self, force=False):
        """Flush now. With force=False, skip when there is nothing pending."""
        if self._pending == 0 and not force:
            return
        self._save(self._target, self._state)
        self._pending = 0
        self._last = time.time()

    @property
    def pending(self):
        return self._pending


def remove(first_target):
    """Delete the job state."""
    path = job_state_path(first_target)
    if os.path.exists(path):
        os.remove(path)


# ---------------------------------------------------------------------------
# File state operations
# ---------------------------------------------------------------------------
def set_file_total(state, total, bytes_total):
    """Set the total file count."""
    state["files"]["total"] = total
    state["files"]["bytes_total"] = bytes_total


def add_done(state, rel_path, size, md5):
    """Add a finished file."""
    _remove_from_pending(state, rel_path)
    _remove_from_failed(state, rel_path)
    state["files"]["done"].append({
        "rel": rel_path,
        "size": size,
        "md5": md5,
    })


def remove_from_done(state, rel_paths):
    """Move a group of files out of done (used to force a re-copy after
    verification finds damage or missing files).

    Without removing them from done, the `f not in done_rels` filter on resume
    would exclude these files again, creating a loop that reports damage but
    never re-copies.
    """
    drop = set(rel_paths)
    state["files"]["done"] = [
        f for f in state["files"].get("done", []) if f["rel"] not in drop
    ]


def add_failed(state, rel_path, size, error):
    """Add a failed file."""
    _remove_from_pending(state, rel_path)
    _remove_from_failed(state, rel_path)
    state["files"]["failed"].append({
        "rel": rel_path,
        "size": size,
        "error": str(error),
        "retries": 0,
    })


def mark_retry(state, rel_path):
    """Move a failed file back to pending."""
    for f in state["files"]["failed"]:
        if f["rel"] == rel_path:
            f["retries"] = f.get("retries", 0) + 1
            state["files"]["pending"].append(rel_path)
            state["files"]["failed"] = [x for x in state["files"]["failed"]
                                        if x["rel"] != rel_path]
            return


def set_pending(state, rel_paths):
    """Set the initial pending list."""
    state["files"]["pending"] = list(rel_paths)


def _remove_from_pending(state, rel_path):
    state["files"]["pending"] = [p for p in state["files"]["pending"]
                                  if p != rel_path]


def _remove_from_failed(state, rel_path):
    state["files"]["failed"] = [f for f in state["files"]["failed"]
                                 if f["rel"] != rel_path]


# ---------------------------------------------------------------------------
# Find resumable jobs
# ---------------------------------------------------------------------------
def find_resumable_tasks(mount_points=None, max_depth=4):
    """Find all resumable jobs.

    When mount_points is None, non-system volumes under /Volumes are scanned by
    default. Returns the job list, most recently updated first.
    """
    if mount_points is None:
        mount_points = _list_volume_mounts()

    excluded_dirs = {
        "System", "Users", "Applications", "Library", "Volumes",
        "Music", "Pictures", "Movies", "Desktop", "Documents", "Downloads",
        "Public", "opt", "usr", "bin", "sbin", "etc", "var", "tmp",
    }

    tasks = []
    for mp in mount_points:
        if not os.path.isdir(mp):
            continue
        if _is_system_volume(mp):
            continue
        depth = 0
        for root, dirs, files in os.walk(mp, topdown=True):
            depth += 1
            if depth > max_depth:
                dirs[:] = []
                continue
            # Do not descend into system directories or other jobs' target
            # directories
            dirs[:] = [d for d in dirs
                       if not d.startswith(".") and d not in excluded_dirs]
            if JOB_STATE_FILE in files:
                state = load_from_path(os.path.join(root, JOB_STATE_FILE))
                if state:
                    tasks.append(_resumable_summary(state, root))
                    # Once the directory holding the job state is found, stop
                    # descending into subdirectories
                    dirs[:] = []
    tasks.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return tasks


def _list_volume_mounts():
    """List common mount points, excluding the system boot volume."""
    mounts = []
    volumes = "/Volumes"
    if not os.path.isdir(volumes):
        return mounts

    boot_volume = _get_boot_volume_name()
    for item in os.listdir(volumes):
        path = os.path.join(volumes, item)
        if os.path.isdir(path) and item != boot_volume:
            mounts.append(path)
    return mounts


def _get_boot_volume_name():
    """Get the macOS boot volume name (macOS only)."""
    try:
        result = subprocess.run(
            ["diskutil", "info", "-plist", "/"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            plist = plistlib.loads(result.stdout.encode())
            return plist.get("VolumeName", "")
    except Exception:
        pass
    return ""


def _is_system_volume(path):
    """Whether the path is the system boot volume."""
    try:
        # The macOS system volume normally contains /System/Library/CoreServices
        core_services = os.path.join(path, "System", "Library", "CoreServices")
        if os.path.isdir(core_services):
            return True
    except Exception:
        pass
    return False


def _resumable_summary(state, location):
    """Build a resumable job summary."""
    done = len(state.get("files", {}).get("done", []))
    total = state.get("files", {}).get("total", 0)
    failed = len(state.get("files", {}).get("failed", []))
    percent = (done / total * 100) if total > 0 else 0
    return {
        "job_id": state["job_id"],
        "phase": state["phase"],
        "state": state.get("state", "running"),
        "name": state["name"],
        "source_name": state["source"]["name"],
        "target_name": state["first_target"]["name"],
        "location": location,
        "progress": {"done": done, "failed": failed, "total": total},
        "percent": round(percent, 1),
        "updated_at": state.get("updated_at", ""),
    }


# ---------------------------------------------------------------------------
# Device checks
# ---------------------------------------------------------------------------
def check_devices(state, current_source_path=None, current_target_path=None):
    """Check whether the devices the job needs are online.

    Returns:
        {"status": "resumable"}                   devices are online
        {"status": "source_disconnected"}         source card is offline
        {"status": "target_disconnected"}         first target is offline
        {"status": "both_disconnected"}           both are offline
        {"status": "source_mismatch"}             source card UUID mismatch
        {"status": "target_mismatch"}             target UUID mismatch
    """
    src_expected = state.get("source", {})
    tgt_expected = state.get("first_target", {})

    src_online = False
    tgt_online = False
    src_mismatch = False
    tgt_mismatch = False

    # Deciding "is this the same volume as before": prefer the whole-disk
    # identity (recognizes same-name volumes and mount-point changes after a
    # replug), VolumeUUID second. Only when neither is available is the check
    # skipped - an undecidable case must not block the user from resuming.
    if current_source_path and os.path.isdir(current_source_path):
        src_ok = _same_volume_as_recorded(current_source_path, src_expected)
        if src_ok is None:
            src_online = True
        else:
            src_online = src_ok
            src_mismatch = not src_ok

    if current_target_path and os.path.isdir(current_target_path):
        tgt_ok = _same_volume_as_recorded(current_target_path, tgt_expected)
        if tgt_ok is None:
            tgt_online = True
        else:
            tgt_online = tgt_ok
            tgt_mismatch = not tgt_ok

    if src_mismatch and tgt_mismatch:
        return {"status": "both_mismatch"}
    if src_mismatch:
        return {"status": "source_mismatch"}
    if tgt_mismatch:
        return {"status": "target_mismatch"}
    if not src_online and not tgt_online:
        return {"status": "both_disconnected"}
    if not src_online:
        return {"status": "source_disconnected"}
    if not tgt_online:
        return {"status": "target_disconnected"}
    return {"status": "resumable"}


# ---------------------------------------------------------------------------
# File verification
# ---------------------------------------------------------------------------
def verify_done_files(first_target, state, workers=4, log_func=None):
    """Verify the finished files; returns (ok, failed_list, missing_list).

    Checks that each target file exists and that its size and MD5 match the
    done record.

    Note: files missing on the target (missing) and files with a wrong hash
    (failed) are both written back to the state: the former are added to the
    failed list, and both are removed from done, so build_pending_files() picks
    them up again. An earlier implementation only returned the two lists without
    updating the state, so missing files were never re-copied on resume.
    """
    done = state.get("files", {}).get("done", [])
    if not done:
        return True, [], []

    # Generate a temporary target manifest
    tmp_dir = os.path.join("/tmp", f"dit_resume_{state['job_id']}")
    os.makedirs(tmp_dir, exist_ok=True)
    dest_md5 = os.path.join(tmp_dir, "dest.md5")

    try:
        # Resume verification also hashes the whole disk and can take a long
        # time; sleep prevention covers this phase
        generate_manifest(first_target, state.get("filter_junk", True),
                          dest_md5, label="Resume verification", workers=workers,
                          task_name=state.get("name"))

        # Build the expected manifest (path code-point order, consistent with
        # generate_manifest / stream_compare; no external sort, so a locale
        # ordering cannot disagree with code-point order and misclassify
        # differences)
        expected_md5 = os.path.join(tmp_dir, "expected.md5")
        lines = [f"{item['md5']} {item['rel']}\n" for item in done]
        lines.sort(key=lambda l: l.split(" ", 1)[1])
        with open(expected_md5, "w", encoding="utf-8") as f:
            f.writelines(lines)

        mismatches, missing, extra = stream_compare(expected_md5, dest_md5)

        failed_list = []
        for m in mismatches:
            rel = m.split(":", 1)[0].strip()
            failed_list.append(rel)

        missing_list = []
        for m in missing:
            parts = m.split(" ", 1)
            if len(parts) == 2:
                missing_list.append(parts[1])

        # ---- Write back to the state so these files are copied again ----
        size_by_rel = {item["rel"]: item.get("size", 0) for item in done}
        for rel in failed_list:
            add_failed(state, rel, size_by_rel.get(rel, 0), "verify_mismatch")
        for rel in missing_list:
            add_failed(state, rel, size_by_rel.get(rel, 0), "missing_in_target")

        if failed_list or missing_list:
            redo = set(failed_list) | set(missing_list)
            state["files"]["done"] = [
                item for item in done if item["rel"] not in redo
            ]

        if log_func and missing_list:
            log_func(f"⚠️ {len(missing_list)} files missing on the target, they will be copied again")

        return not (failed_list or missing_list), failed_list, missing_list

    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


def build_pending_files(state, include_done_failed=True):
    """Build the list of files that need copying/retrying."""
    if include_done_failed:
        # Failed files first, then pending
        result = [f["rel"] for f in state["files"].get("failed", [])]
        result.extend([p for p in state["files"].get("pending", [])
                       if p not in result])
        return result
    return list(state["files"].get("pending", []))


# ---------------------------------------------------------------------------
# Phase 2 backup target state
# ---------------------------------------------------------------------------
def new_backup_state(job_state, backup_target, backup_name,
                     backup_volume_uuid=None, backup_device_id=None):
    """Create the job state for a Phase 2 backup target."""
    state = dict(job_state)
    state["phase"] = "phase2"
    state["state"] = "running"
    state["backup_target"] = {
        "path": os.path.join(backup_target, backup_name),
        "volume_uuid": backup_volume_uuid,
        "device_id": backup_device_id,
        "name": os.path.basename(backup_target) or backup_target,
    }
    state["files"]["done"] = []
    state["files"]["failed"] = []
    state["files"]["pending"] = [f["rel"] for f in job_state["files"]["done"]]
    state["updated_at"] = _now_iso()
    return state


def load_backup_state(backup_target):
    """Read the job state of the backup target."""
    path = backup_job_state_path(backup_target)
    return load_from_path(path)


def backup_verify_done(first_target, backup_target, state, log_func=None):
    """Quick verify the finished files on the backup target (size + count)."""
    done = [f["rel"] for f in state.get("files", {}).get("done", [])]
    failed = []
    for rel in done:
        src_path = os.path.join(first_target, rel)
        dest_path = os.path.join(backup_target, rel)
        if not os.path.exists(dest_path):
            failed.append(rel)
            continue
        try:
            if os.path.getsize(src_path) != os.path.getsize(dest_path):
                failed.append(rel)
        except OSError:
            failed.append(rel)
    return failed


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def has_job_state(first_target):
    """Whether the directory has an unfinished job state."""
    return os.path.exists(job_state_path(first_target))


def is_done(first_target):
    """Whether the job is complete (an archive file exists)."""
    return os.path.exists(os.path.join(first_target, DONE_STATE_FILE))


def _same_volume_as_recorded(path, recorded):
    """Whether path is the same volume as recorded in the job_state.

    Returns True / False; returns None when it cannot be decided (both the
    record and the device information are missing).
    """
    recorded_uuid = recorded.get("volume_uuid")
    recorded_disk = recorded.get("device_id") or recorded.get("whole_disk")
    if not recorded_uuid and not recorded_disk:
        return None

    actual = disk_utils.get_volume_identity(path)
    if not actual:
        return None

    actual_disk = actual.get("whole_disk") or actual.get("disk_id")
    if recorded_disk and actual_disk:
        return recorded_disk == actual_disk
    if recorded_uuid and actual.get("volume_uuid"):
        return recorded_uuid == actual.get("volume_uuid")
    return None

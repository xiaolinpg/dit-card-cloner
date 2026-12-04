"""
Multi-process copy pipeline.
Supports APFS copy-on-write cloning, inline MD5, and media-aware concurrency.
Depends on: config, scanner, hasher
"""

import ctypes
import ctypes.util
import hashlib
import multiprocessing as mp
import os
import shutil
import time

from . import cancel
from . import config
from .state import update_task
from .scanner import classify_files
from .exceptions import CopyFailedError, CopyCancelled
from .disk import _human_size as _human


# copyfile(3) flags (see macOS copyfile.h)
_COPYFILE_ALL = 0xF          # ACL|STAT|XATTR|DATA
_COPYFILE_CLONE = 1 << 24    # APFS copy-on-write clone

# Cancellation marker returned by workers (a string, since exceptions cannot cross processes)
CANCEL_MARK = "__dit_cancelled__"

# Progress publish interval (seconds); tests may monkeypatch it to 0
PROGRESS_INTERVAL = 1.0


class _WorkerCancelled(Exception):
    """Internal to a worker; never passed across processes."""


def _remove_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _sample_pending_bytes(dest, pending, done_set):
    """Sum bytes written for unfinished large files.

    Returns (in_flight_bytes, current_rel, current_size).
    Missing or unstat-able target files count as 0.
    """
    total = 0
    current = None
    current_size = -1
    for rel in pending:
        if rel in done_set:
            continue
        try:
            size = os.path.getsize(os.path.join(dest, rel))
        except OSError:
            continue
        total += size
        if size > current_size:
            current, current_size = rel, size
    return total, current, max(current_size, 0)


def _publish_progress(job_id, slot, done, total, bytes_done, bytes_total,
                      speed=0.0, eta=0, current="", current_done=0,
                      current_total=0):
    """Write progress into task state (pushed over SSE); never writes a log line."""
    try:
        update_task(job_id, slot, progress={
            "done": done,
            "total": total,
            "bytes_done": int(bytes_done),
            "bytes_total": int(bytes_total),
            "speed": round(float(speed), 1),
            "eta": int(eta) if eta else 0,
            "current": current or "",
            "current_done": int(current_done),
            "current_total": int(current_total),
        })
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Worker functions (must be at module level for spawn)
# ---------------------------------------------------------------------------
def _copy_and_hash_worker(args):
    """Multi-process worker: copy + source MD5 (pipeline mode).

    Returns (rel_path, hash, error, method).
        method: 'clone' | 'chunked' | 'cancelled' | 'error'
    """
    rel_path, src_root, dest_root, block_size, use_clone = args[:5]
    cancel_path = args[5] if len(args) > 5 else None
    src_path = os.path.join(src_root, rel_path)
    dest_path = os.path.join(dest_root, rel_path)

    # Check on entry: do not start a new file if already cancelled.
    # Do not delete an existing target: it is someone else's data until this run overwrites it.
    if cancel_path and os.path.exists(cancel_path):
        return rel_path, None, CANCEL_MARK, "cancelled"

    try:
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)

        # Try an APFS copy-on-write clone
        if use_clone:
            try:
                src_mount = _find_mount(src_path)
                dest_mount = _find_mount(dest_path)
                if src_mount and src_mount == dest_mount:
                    # Compare devices using the target directory: the target file may not exist yet,
                    # and stat(dest_path) would raise OSError and silently skip the clone.
                    if os.stat(src_path).st_dev == os.stat(dest_root).st_dev:
                        libc = ctypes.CDLL(ctypes.util.find_library('copyfile'))
                        c_src = ctypes.c_char_p(src_path.encode('utf-8'))
                        c_dest = ctypes.c_char_p(dest_path.encode('utf-8'))
                        # COPYFILE_ALL (0xF) includes the DATA bit; COPYFILE_CLONE is 1<<24.
                        flags = ctypes.c_uint32(_COPYFILE_ALL | _COPYFILE_CLONE)
                        _prepare_for_write(dest_path)
                        if libc.copyfile(c_src, c_dest, None, flags) == 0:
                            # Size guard: fall back to a chunked rewrite if the clone did not write data
                            if os.path.getsize(dest_path) == os.path.getsize(src_path):
                                # After cloning, still read the source to compute MD5 (the source manifest must reflect the source)
                                h = hashlib.md5()
                                last = 0.0
                                with open(src_path, 'rb') as f:
                                    while True:
                                        chunk = f.read(block_size)
                                        if not chunk:
                                            break
                                        hit, last = cancel.check(cancel_path, last)
                                        if hit:
                                            raise _WorkerCancelled()
                                        h.update(chunk)
                                return rel_path, h.hexdigest(), None, "clone"
            except _WorkerCancelled:
                # Clone completed but hashing was interrupted: remove the new target to keep
                # "after cancellation only complete, recorded files remain in the target"
                _remove_quiet(dest_path)
                return rel_path, None, CANCEL_MARK, "cancelled"
            except Exception:
                pass

        # Standard copy + inline hash (single read: chunk -> h.update -> write target)
        h = hashlib.md5()
        _prepare_for_write(dest_path)
        last = 0.0
        with open(src_path, 'rb') as fsrc, open(dest_path, 'wb') as fdest:
            while True:
                chunk = fsrc.read(block_size)
                if not chunk:
                    break
                hit, last = cancel.check(cancel_path, last)
                if hit:
                    raise _WorkerCancelled()
                h.update(chunk)
                fdest.write(chunk)

        # Restore metadata (mtime / permissions) after the copy.
        # Must happen after writing: copystat may make the target read-only, and calling it early
        # would make a later open('wb') fail with PermissionError.
        _copy_metadata(src_path, dest_path)
        return rel_path, h.hexdigest(), None, "chunked"

    except _WorkerCancelled:
        # Half written: delete the partial file so it does not look like complete media
        _remove_quiet(dest_path)
        return rel_path, None, CANCEL_MARK, "cancelled"
    except Exception as e:
        return rel_path, None, str(e), "error"


def _prepare_for_write(dest_path):
    """Restore write permission if an existing target is read-only (e.g., a prior 0444 copy).

    Otherwise a recopy (resume or verify retry) would fail with PermissionError.
    """
    try:
        if os.path.exists(dest_path) and not os.access(dest_path, os.W_OK):
            mode = os.stat(dest_path).st_mode
            os.chmod(dest_path, mode | 0o200)
    except OSError:
        pass


def _copy_metadata(src_path, dest_path):
    """Copy mtime / permissions and related metadata from source to target.

    On macOS, shutil.copystat also copies extended attributes.
    Failures are ignored: missing metadata must not fail a media copy.
    """
    try:
        shutil.copystat(src_path, dest_path, follow_symlinks=False)
    except (OSError, NotImplementedError):
        pass


def _copy_file_worker(args):
    """Multi-process worker: copy only (Phase 2; no hash).

    Returns (rel_path, error, copied_size).
    Large files use a chunked loop so they can be cancelled; small files use shutil.copyfile.
    """
    rel_path, src_root, dest_root = args[:3]
    cancel_path = args[3] if len(args) > 3 else None
    src_path = os.path.join(src_root, rel_path)
    dest_path = os.path.join(dest_root, rel_path)

    if cancel_path and os.path.exists(cancel_path):
        return rel_path, CANCEL_MARK, 0

    try:
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        _prepare_for_write(dest_path)

        try:
            size = os.path.getsize(src_path)
        except OSError:
            size = 0

        if size <= config.CANCEL_CHUNK_THRESHOLD:
            # Small files finish in milliseconds; a Python loop is not worth the cancellation overhead
            shutil.copyfile(src_path, dest_path)
        else:
            last = 0.0
            with open(src_path, 'rb') as fsrc, open(dest_path, 'wb') as fdest:
                while True:
                    chunk = fsrc.read(config.BLOCK_SIZE)
                    if not chunk:
                        break
                    hit, last = cancel.check(cancel_path, last)
                    if hit:
                        raise _WorkerCancelled()
                    fdest.write(chunk)

        _copy_metadata(src_path, dest_path)
        return rel_path, None, os.path.getsize(dest_path)

    except _WorkerCancelled:
        _remove_quiet(dest_path)
        return rel_path, CANCEL_MARK, 0
    except Exception as e:
        return rel_path, str(e), 0


def copy_files_pipeline(job_id, slot, src, dest, files, dest_info,
                        shared_bus_slots=1, log_func=None, size_map=None,
                        on_file_done=None, cancel_path=None):
    """v0.5 pipeline copy + hash.

    If size_map is provided (from scan_files_fast), reuse it to avoid extra stat calls.
    on_file_done(rel_path, hash, size) is called once per completed file.
    Returns a {rel_path: hash} dict.
    """
    total = len(files)
    if total == 0:
        return {}

    large, small = classify_files(src, files, size_map=size_map)
    total_large = len(large)
    workers = _optimal_workers(dest_info, total, total_large, shared_bus_slots)
    can_clone = _detect_clone(src, dest, files)

    all_tasks = []
    for rel in large:
        all_tasks.append((rel, src, dest, config.BLOCK_SIZE, can_clone,
                          cancel_path))
    for rel in small:
        all_tasks.append((rel, src, dest, config.BLOCK_SIZE, can_clone,
                          cancel_path))

    source_hashes = {}
    completed = 0
    ctx = mp.get_context('spawn')

    if log_func:
        log_func(f"🚀 Starting pipeline: workers={workers}, clone={can_clone}, "
                 f"large={total_large}, small={total - total_large}")

    total_bytes = sum(size_map.get(f, 0) for f in files) if size_map else 0
    copied_bytes = 0
    last_log_time = time.time()
    last_log_bytes = 0
    pending_large = list(large)
    done_set = set()
    last_display = 0
    last_publish = time.monotonic()
    last_publish_bytes = 0
    _publish_progress(job_id, slot, 0, total, 0, total_bytes)
    # With a cancellation channel, poll briefly so cancellation and the force-stop
    # fallback are noticed promptly. Without one, keep the original one-hour window.
    poll = 0.5 if cancel_path else config.POOL_TASK_TIMEOUT
    stall_elapsed = 0.0
    stall_logged = 0
    cancel_since = None
    cancelled = False

    with ctx.Pool(processes=workers) as pool:
        it = pool.imap_unordered(_copy_and_hash_worker, all_tasks)
        while True:
            try:
                rel_path, hash_val, error, method = it.next(timeout=poll)
            except StopIteration:
                break
            except mp.TimeoutError:
                now = time.monotonic()
                if cancel_path and os.path.exists(cancel_path):
                    if cancel_since is None:
                        cancel_since = now
                    elif now - cancel_since >= config.CANCEL_GRACE_SECONDS:
                        # Worker is stuck in I/O and not responding: terminate the pool
                        cancelled = True
                        pool.terminate()
                        break
                    continue
                # Stall detection: watch byte growth, not only completed-file count
                inflight, cur_rel, cur_size = _sample_pending_bytes(
                    dest, pending_large, done_set)
                display = min(total_bytes, copied_bytes + inflight)
                if display > last_display:
                    last_display = display
                    stall_elapsed = 0.0
                    stall_logged = 0
                else:
                    stall_elapsed += poll
                    windows = int(stall_elapsed // config.POOL_TASK_TIMEOUT)
                    if windows >= config.POOL_STALL_TIMEOUTS:
                        raise CopyFailedError(
                            f"Phase 1 stalled: {windows} consecutive wait windows"
                            f" ({config.POOL_TASK_TIMEOUT}s each) with no completed file"
                        )
                    if log_func and windows > stall_logged:
                        stall_logged = windows
                        log_func(f"⏳ Phase 1 waiting ({windows}/{config.POOL_STALL_TIMEOUTS} "
                                 f" windows without completion); large files may still be copying")

                now_m = time.monotonic()
                if now_m - last_publish >= PROGRESS_INTERVAL:
                    publish_elapsed = now_m - last_publish
                    publish_speed = (
                        (display - last_publish_bytes) / publish_elapsed
                        / 1024 / 1024 if publish_elapsed > 0 else 0.0
                    )
                    publish_eta = (
                        (total_bytes - display) / (publish_speed * 1024 * 1024)
                        if publish_speed > 0.1 else 0
                    )
                    _publish_progress(
                        job_id, slot, completed, total, display, total_bytes,
                        publish_speed, publish_eta, cur_rel, cur_size,
                        size_map.get(cur_rel, 0) if (size_map and cur_rel) else 0,
                    )
                    last_publish = now_m
                    last_publish_bytes = display
                continue
            cancel_since = None
            stall_elapsed = 0.0
            stall_logged = 0

            if error == CANCEL_MARK:
                cancelled = True
                # Keep draining: other workers will quickly return CANCEL_MARK and remove their partial files
                continue

            if error:
                if log_func:
                    log_func(f"❌ Copy failed {rel_path}: {error}")
                raise CopyFailedError(
                    f"Pipeline copy failed [{rel_path}]: {error}"
                )

            source_hashes[rel_path] = hash_val
            fsize = size_map.get(rel_path, 0) if size_map else 0
            if on_file_done:
                try:
                    on_file_done(rel_path, hash_val, fsize)
                except Exception:
                    pass
            done_set.add(rel_path)
            completed += 1
            copied_bytes += fsize
            now = time.time()

            inflight, cur_rel, cur_size = _sample_pending_bytes(
                dest, pending_large, done_set)
            display = min(total_bytes, copied_bytes + inflight)
            if display > last_display:
                last_display = display
                stall_elapsed = 0.0
                stall_logged = 0

            # Progress state: at most once per second, always on completion
            now_m = time.monotonic()
            if now_m - last_publish >= PROGRESS_INTERVAL or completed == total:
                publish_elapsed = now_m - last_publish
                publish_speed = (
                    (display - last_publish_bytes) / publish_elapsed
                    / 1024 / 1024 if publish_elapsed > 0 else 0.0
                )
                publish_eta = (
                    (total_bytes - display) / (publish_speed * 1024 * 1024)
                    if publish_speed > 0.1 else 0
                )
                _publish_progress(
                    job_id, slot, completed, total, display, total_bytes,
                    publish_speed, publish_eta, cur_rel, cur_size,
                    size_map.get(cur_rel, 0) if (size_map and cur_rel) else 0,
                )
                last_publish = now_m
                last_publish_bytes = display

            if completed == total or now - last_log_time >= 2.0:
                elapsed = now - last_log_time
                speed = (
                    (display - last_log_bytes) / elapsed / 1024 / 1024
                    if elapsed > 0 else 0.0
                )
                remaining = total_bytes - display
                eta = (
                    remaining
                    / (speed * 1024 * 1024)
                    if speed > 0.1 else 0
                )
                pct = (
                    (display / total_bytes * 100)
                    if total_bytes > 0 else 0
                )
                if log_func:
                    log_func(
                        f"📄 [P1] {completed}/{total} {pct:.1f}% | "
                        f"{speed:.1f}MB/s | ETA {int(eta)}s | "
                        f"{rel_path} ({method})"
                    )
                last_log_time = now
                last_log_bytes = display

    if cancelled:
        if log_func:
            log_func("⏹️ Cancelled; stopping copy")
        raise CopyCancelled("User cancelled")

    _publish_progress(job_id, slot, total, total, total_bytes, total_bytes,
                      0, 0, "", 0, 0)
    if log_func:
        log_func(f"✅ Pipeline complete: {total} files (workers={workers})")
    return source_hashes


def copy_files_parallel(job_id, slot, src, dest, files, size_map, dest_info,
                        shared_bus_slots=1, log_func=None, on_file_done=None,
                        cancel_path=None):
    """Phase 2 multi-process parallel copy (no hash).

    on_file_done(rel_path, copied_size) is called once per completed file.
    Returns the number of files copied successfully.
    """
    total = len(files)
    if total == 0:
        return 0

    total_bytes = sum(size_map.get(f, 0) for f in files)
    workers = _optimal_workers(dest_info, total, 0, shared_bus_slots)
    tasks = [(f, src, dest, cancel_path) for f in files]
    ctx = mp.get_context('spawn')
    completed = 0
    copied_bytes = 0
    last_log_time = time.time()
    last_log_bytes = 0
    pending_large = [
        f for f in files
        if size_map.get(f, 0) > config.LARGE_FILE_THRESHOLD
    ]
    done_set = set()
    last_display = 0
    last_publish = time.monotonic()
    last_publish_bytes = 0
    _publish_progress(job_id, slot, 0, total, 0, total_bytes)
    poll = 0.5 if cancel_path else config.POOL_TASK_TIMEOUT
    stall_elapsed = 0.0
    stall_logged = 0
    cancel_since = None
    cancelled = False

    if log_func:
        log_func(f"🚀 Starting Phase 2 copy: workers={workers}, "
                 f"files={total}, size={_human(total_bytes)}")

    with ctx.Pool(processes=workers) as pool:
        it = pool.imap_unordered(_copy_file_worker, tasks)
        while True:
            try:
                rel_path, error, copied_size = it.next(timeout=poll)
            except StopIteration:
                break
            except mp.TimeoutError:
                now = time.monotonic()
                if cancel_path and os.path.exists(cancel_path):
                    if cancel_since is None:
                        cancel_since = now
                    elif now - cancel_since >= config.CANCEL_GRACE_SECONDS:
                        cancelled = True
                        pool.terminate()
                        break
                    continue
                # Stall detection: watch byte growth, not only completed-file count
                inflight, cur_rel, cur_size = _sample_pending_bytes(
                    dest, pending_large, done_set)
                display = min(total_bytes, copied_bytes + inflight)
                if display > last_display:
                    last_display = display
                    stall_elapsed = 0.0
                    stall_logged = 0
                else:
                    stall_elapsed += poll
                    windows = int(stall_elapsed // config.POOL_TASK_TIMEOUT)
                    if windows >= config.POOL_STALL_TIMEOUTS:
                        raise CopyFailedError(
                            f"Phase 2 stalled: {windows} consecutive wait windows"
                            f" ({config.POOL_TASK_TIMEOUT}s each) with no completed file"
                        )
                    if log_func and windows > stall_logged:
                        stall_logged = windows
                        log_func(f"⏳ Phase 2 waiting ({windows}/{config.POOL_STALL_TIMEOUTS} "
                                 f" windows without completion); large files may still be copying")

                now_m = time.monotonic()
                if now_m - last_publish >= PROGRESS_INTERVAL:
                    publish_elapsed = now_m - last_publish
                    publish_speed = (
                        (display - last_publish_bytes) / publish_elapsed
                        / 1024 / 1024 if publish_elapsed > 0 else 0.0
                    )
                    publish_eta = (
                        (total_bytes - display) / (publish_speed * 1024 * 1024)
                        if publish_speed > 0.1 else 0
                    )
                    _publish_progress(
                        job_id, slot, completed, total, display, total_bytes,
                        publish_speed, publish_eta, cur_rel, cur_size,
                        size_map.get(cur_rel, 0) if cur_rel else 0,
                    )
                    last_publish = now_m
                    last_publish_bytes = display
                continue
            cancel_since = None
            stall_elapsed = 0.0
            stall_logged = 0

            if error == CANCEL_MARK:
                cancelled = True
                continue

            if error:
                if log_func:
                    log_func(f"❌ Copy failed {rel_path}: {error}")
                raise CopyFailedError(f"Phase 2 copy failed [{rel_path}]: {error}")

            completed += 1
            copied_bytes += copied_size
            if on_file_done:
                try:
                    on_file_done(rel_path, copied_size)
                except Exception:
                    pass
            done_set.add(rel_path)
            now = time.time()

            inflight, cur_rel, cur_size = _sample_pending_bytes(
                dest, pending_large, done_set)
            display = min(total_bytes, copied_bytes + inflight)
            if display > last_display:
                last_display = display
                stall_elapsed = 0.0
                stall_logged = 0

            # Progress state: at most once per second, always on completion
            now_m = time.monotonic()
            if now_m - last_publish >= PROGRESS_INTERVAL or completed == total:
                publish_elapsed = now_m - last_publish
                publish_speed = (
                    (display - last_publish_bytes) / publish_elapsed
                    / 1024 / 1024 if publish_elapsed > 0 else 0.0
                )
                publish_eta = (
                    (total_bytes - display) / (publish_speed * 1024 * 1024)
                    if publish_speed > 0.1 else 0
                )
                _publish_progress(
                    job_id, slot, completed, total, display, total_bytes,
                    publish_speed, publish_eta, cur_rel, cur_size,
                    size_map.get(cur_rel, 0) if cur_rel else 0,
                )
                last_publish = now_m
                last_publish_bytes = display

            if completed == total or now - last_log_time >= 2.0:
                elapsed = now - last_log_time
                speed = ((display - last_log_bytes) / elapsed / 1024 / 1024
                         if elapsed > 0 else 0.0)
                remaining = total_bytes - display
                eta = (remaining / (speed * 1024 * 1024) if speed > 0.1 else 0)
                pct = (display / total_bytes * 100) if total_bytes > 0 else 0
                if log_func:
                    log_func(
                        f"📄 [P2] {completed}/{total} {pct:.1f}% | "
                        f"{speed:.1f}MB/s | ETA {int(eta)}s | {rel_path}"
                    )
                last_log_time = now
                last_log_bytes = display

    if cancelled:
        if log_func:
            log_func("⏹️ Cancelled; stopping copy")
        raise CopyCancelled("User cancelled")

    _publish_progress(job_id, slot, total, total, total_bytes, total_bytes,
                      0, 0, "", 0, 0)
    if log_func:
        log_func(f"✅ Phase 2 copy complete ({completed} files, "
                 f"{_human(copied_bytes)})")
    return completed


# ---------------------------------------------------------------------------
# Internal
# ---------------------------------------------------------------------------
def _find_mount(path):
    """Walk up from a path to find its mount point."""
    p = os.path.dirname(path)
    while p and not os.path.ismount(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    return p


def _detect_clone(src, dest, files):
    """Detect whether APFS clone can be used."""
    if not config.USE_APFS_CLONE or not files:
        return False
    try:
        sample_src = os.path.join(src, files[0])
        if os.path.exists(sample_src):
            if os.stat(sample_src).st_dev == os.stat(dest).st_dev:
                return True
    except Exception:
        pass
    return False


def _optimal_workers(dest_info, total_files, large_files, shared_bus_slots=1):
    """Compute the best worker count from media type and file mix."""
    if dest_info.get('type') == 'hdd':
        return 1

    large_ratio = large_files / total_files if total_files else 0
    if dest_info.get('type') == 'nvme':
        base = 2 if large_ratio > 0.5 else 6
    elif dest_info.get('type') == 'ssd':
        base = 2 if large_ratio > 0.5 else 4
    else:
        base = 2

    if shared_bus_slots > 1 and dest_info.get('bus') == 'usb':
        base = max(1, base // shared_bus_slots)

    return max(1, min(base, config.PIPELINE_WORKERS_MAX))


# ---------------------------------------------------------------------------
# Directory structure sync
# ---------------------------------------------------------------------------
def copy_empty_dirs(src, dest, log_func=None):
    """Mirror the source directory structure to the target, keeping empty directories.

    Creates directories only. Called after files are copied, it fills in empty
    directories that exist on the source but were not created because they had no files.
    """
    if not os.path.isdir(src) or not os.path.isdir(dest):
        return

    excluded_dirs = set(config.SYSTEM_EXCLUDES)
    created = 0
    for root, dirs, _ in os.walk(src, topdown=True):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and d not in excluded_dirs]
        rel = os.path.relpath(root, src)
        if rel == ".":
            rel = ""
        target_dir = os.path.join(dest, rel)
        if not os.path.exists(target_dir):
            os.makedirs(target_dir, exist_ok=True)
            created += 1

    if log_func and created > 0:
        log_func(f"📁 Syncing directory structure: created {created} empty directories")

"""
Phase 1 business logic: source card -> first target (safe clone + verify).
Depends on: copy_pipeline, hasher, scanner, disk, manifest, state, log, resume
"""

import os
import re
import shutil
import subprocess
from datetime import datetime

from . import cancel
from . import config
from . import disk
from . import resume
from . import scanner
from . import hasher
from .manifest import write_diff
from .caffeinate import Caffeinate
from .copy_pipeline import copy_files_pipeline, copy_empty_dirs
from .exceptions import CopyCancelled
from .state import update_task
from .log import write as log_write
from .exceptions import DITError


def phase1_clone(job_id, slot, src, dest_parent, name, filter_junk=True,
                 shared_bus_slots=1, log_func=None, src_volume_uuid=None,
                 src_device_id=None, dest_volume_uuid=None, dest_device_id=None):
    """Run the full Phase 1 flow.

    Returns (ok, first_target, manifest, report).
    """
    if log_func is None:
        log_func = lambda msg: log_write(job_id, slot, msg)

    first_target = os.path.join(dest_parent, name)
    job_state = resume.new_job_state(
        job_id, "phase1", src, dest_parent, name, filter_junk,
        src_volume_uuid, src_device_id,
        dest_volume_uuid, dest_device_id,
    )

    return _phase1_run(job_id, slot, src, first_target, name, filter_junk,
                       shared_bus_slots, log_func, job_state, fresh=True)


def phase1_resume(job_id, slot, src, dest_parent, name, job_state,
                  shared_bus_slots=1, log_func=None):
    """Resume Phase 1 from a checkpoint.

    Returns (ok, first_target, manifest, report).
    """
    if log_func is None:
        log_func = lambda msg: log_write(job_id, slot, msg)

    first_target = os.path.join(dest_parent, name)
    return _phase1_run(job_id, slot, src, first_target, name,
                       job_state.get("filter_junk", True),
                       shared_bus_slots, log_func, job_state, fresh=False)


def _phase1_run(job_id, slot, src, first_target, name, filter_junk,
                shared_bus_slots, log_func, job_state, fresh=True):
    """Phase 1 task boundary: keep the system awake during copy + verify.

    The guard lives here, not inside the copy function: there is a long stretch
    between the end of copy and the end of verification (full target MD5). If the
    guard were released with the copy function, the system could sleep right at
    """
    with Caffeinate(log_func=log_func):
        return _phase1_run_impl(
            job_id, slot, src, first_target, name, filter_junk,
            shared_bus_slots, log_func, job_state, fresh=fresh,
        )


def _phase1_cancelled(job_id, slot, job_state, first_target, log_func):
    """Cancellation cleanup: save progress, mark state, clear the flag."""
    job_state["state"] = "paused"
    job_state["cancelled_at"] = datetime.now().isoformat()
    job_state["cancel_reason"] = "user"
    try:
        resume.save(first_target, job_state)
    except Exception as e:
        log_func(f"⚠️ Failed to save cancelled state: {e}")
    cancel.clear(job_id)
    update_task(job_id, slot, status=config.STATE_CANCELLED,
                message="Cancelled; can be resumed")
    log_func("⏹️ Cancelled: completed files are kept; resume later")
    return False, None, None, None


def _phase1_run_impl(job_id, slot, src, first_target, name, filter_junk,
                     shared_bus_slots, log_func, job_state, fresh=True):
    """Actual Phase 1 body (new job or resume)."""
    tmp_dir = None

    try:
        log_func("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        if fresh:
            log_func("[Phase 1] Safe clone: source card -> first target")
        else:
            log_func("[Phase 1] Resuming: source card -> first target")
        log_func("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        update_task(job_id, slot, status=config.STATE_PHASE1_CHECKING,
                    message="Phase 1: preflight...", phase=config.STATE_PHASE1)

        # ---- Path checks ----
        if not os.path.isdir(src):
            update_task(job_id, slot, status=config.STATE_ERROR,
                        message="Source path does not exist")
            log_func(f"❌ Source path does not exist: {src}")
            return False, None, None, None

        if not os.path.isdir(os.path.dirname(first_target)):
            update_task(job_id, slot, status=config.STATE_ERROR,
                        message="Target parent directory does not exist")
            log_func(f"❌ Target parent directory does not exist: {os.path.dirname(first_target)}")
            return False, None, None, None

        if fresh and os.path.exists(first_target):
            if os.path.isdir(first_target) and os.listdir(first_target):
                update_task(job_id, slot, status=config.STATE_ERROR,
                            message="First target already exists and is not empty")
                log_func(f"⚠️ Safety check: [{first_target}] already exists and is not empty!")
                return False, None, None, None
            elif not os.path.isdir(first_target):
                update_task(job_id, slot, status=config.STATE_ERROR,
                            message="A file with the same name exists at the target path")
                return False, None, None, None

        # ---- Source/target same-volume check (also covers subdirectories) ----
        # Policy: refuse whenever they are on the same volume, regardless of overlap.
        # A target anywhere on the source card would write to the camera card and
        # break bidirectional verification; if the target is inside the source tree,
        dest_parent = os.path.dirname(first_target)
        if disk.is_same_volume(src, dest_parent):
            nested = disk.target_inside_source(src, dest_parent)
            if nested:
                detail = "Target directory is inside the source card directory"
            else:
                detail = "Source card and target drive are the same physical drive"
            update_task(job_id, slot, status=config.STATE_ERROR,
                        message=f"Refused to start: {detail}")
            log_func(f"💥 Safety check failed: {detail}")
            log_func(f"   Source:   {src}")
            log_func(f"   Target: {dest_parent}")
            log_func("   Choose a separate physical drive as the target"
                     "to avoid writing to the camera card or breaking verification.")
            return False, None, None, None

        # ---- Free-space check ----
        ok, src_size, dest_free, buffered = disk.check_disk_space(src, os.path.dirname(first_target))
        if ok is None:
            update_task(job_id, slot, status=config.STATE_ERROR,
                        message="Target parent directory does not exist")
            return False, None, None, None
        if not ok:
            update_task(job_id, slot, status=config.STATE_ERROR,
                        message="Not enough space")
            # buffered / dest_free are in KB. Older code did //1024//1024 and
            # labeled the result GB, producing MB-scale values (55GB showed as 0GB).
            log_func(f"❌ Not enough space: need {disk.human_size_kb(buffered)} "
                     f"(with headroom), only {disk.human_size_kb(dest_free)} free")
            return False, None, None, None

        log_func(f"✅ Preflight passed: source ~{disk.human_size_kb(src_size)}, "
                 f"target free {disk.human_size_kb(dest_free)}")

        # ---- Scan ----
        log_func("🔍 Scanning file list...")
        files, total_bytes, file_count, size_map = scanner.scan_files_fast(
            src, filter_junk,
            log_func=lambda m: log_func(m),
        )
        log_func(f"📋 Scan complete: {file_count} files, "
                 f"{disk.human_size_kb(total_bytes / 1024)}")

        os.makedirs(first_target, exist_ok=True)
        log_func(f"📁 First target: {first_target}")

        # ---- Create the report in the first target directory (kept even on failure) ----
        report = os.path.join(first_target, f"{name}_DIT_REPORT.log")
        log_func = _ReportLog(report, log_func)

        # ---- Initialize job_state file total ----
        resume.set_file_total(job_state, file_count, total_bytes)
        if fresh:
            resume.set_pending(job_state, files)
        resume.save(first_target, job_state)

        # ---- Temp directory (intermediate manifests only; the report lives elsewhere) ----
        tmp_dir = os.path.join("/tmp", f"dit_{job_id}_{slot}")
        os.makedirs(tmp_dir, exist_ok=True)
        source_md5 = os.path.join(tmp_dir, "source.md5")
        dest_md5 = os.path.join(tmp_dir, "dest.md5")

        # ---- Media detection ----
        dest_info = disk.detect_storage_info(os.path.dirname(first_target))
        log_func(f"🔍 Target media: {dest_info['type'].upper()} "
                 f"| Bus: {dest_info['bus']} "
                 f"| Filesystem: {dest_info['filesystem']}")

        # ---- Resume: verify completed files ----
        source_hashes = {}
        files_to_copy = list(files)
        if not fresh:
            log_func("⏳ Verifying completed files...")
            ok, failed, missing = resume.verify_done_files(
                first_target, job_state, workers=4, log_func=log_func,
            )
            if not ok:
                log_func(f"⚠️ {len(failed)} files have hash mismatches and "
                         f"{len(missing)} are missing at the target; they will be recopied")
            # Merge existing done hashes (verify_done_files already removed files that need recopy)
            for item in job_state["files"]["done"]:
                source_hashes[item["rel"]] = item["md5"]
            # Build the copy list
            files_to_copy = resume.build_pending_files(job_state, include_done_failed=True)
            # Filter to files still present in the source
            still_present = [f for f in files if f in files_to_copy]
            dropped = len(files_to_copy) - len(still_present)
            if dropped > 0:
                log_func(f"⚠️ {dropped} files to copy no longer exist on the source card; skipping")
            files_to_copy = still_present
            pending_count = len(files_to_copy)
            log_func(f"📋 To copy/retry: {pending_count} files")
            if pending_count == 0:
                log_func("✅ All files already complete; proceeding to verify")

        # ---- Cancellation checkpoint: before copy ----
        cancel_path = cancel.flag_path(job_id)
        if cancel.is_requested(job_id):
            return _phase1_cancelled(job_id, slot, job_state, first_target,
                                     log_func)

        # ---- Pipeline copy + hash ----
        log_func("⏳ Running pipeline copy + hash...")
        update_task(job_id, slot, status=config.STATE_PHASE1_SYNCING,
                    message="Phase 1: copying + hashing...")

        flusher = resume.StateFlusher(first_target, job_state, resume.save)

        def _on_file_done(rel_path, hash_val, fsize):
            resume.add_done(job_state, rel_path, fsize, hash_val)
            source_hashes[rel_path] = hash_val
            flusher.mark_dirty()

        try:
            new_hashes = copy_files_pipeline(
                job_id, slot, src, first_target, files_to_copy, dest_info,
                shared_bus_slots, log_func=log_func,
                size_map=size_map,
                on_file_done=_on_file_done,
                cancel_path=cancel_path,
            )
        except CopyCancelled:
            return _phase1_cancelled(job_id, slot, job_state, first_target,
                                     log_func)
        finally:
            # Flush accumulated progress on success or error so resume does not lose it
            flusher.flush(force=True)
        source_hashes.update(new_hashes)

        # ---- Create empty directory structure ----
        copy_empty_dirs(src, first_target, log_func=log_func)

        _write_manifest(source_md5, source_hashes)
        log_func("✅ Copy complete; source hashes computed inline")

        # ---- Pipeline log ----
        _write_pipeline_log(report, src, first_target, files, dest_info)

        # ---- Target MD5 ----
        log_func("⏳ Target MD5 verification (parallel)...")
        update_task(job_id, slot, status=config.STATE_PHASE1_HASHING,
                    message="Phase 1: verifying...")
        md5_workers = 4 if dest_info['type'] in ('ssd', 'nvme') else 2
        if cancel.is_requested(job_id):
            return _phase1_cancelled(job_id, slot, job_state, first_target,
                                     log_func)
        # Verification also reads for a long time; the task boundary holds the sleep guard
        try:
            hasher.generate_manifest(
                first_target, filter_junk, dest_md5,
                label="target", workers=md5_workers,
                task_name=name,
                cancel_path=cancel_path,
            )
        except CopyCancelled:
            return _phase1_cancelled(job_id, slot, job_state, first_target,
                                     log_func)

        # ---- Manifest comparison ----
        diff_file = os.path.join(tmp_dir, f"{name}_verify_diff.txt")
        diff_status = write_diff(source_md5, dest_md5, diff_file)

        if diff_status != 0:
            # Record differing files in job_state for the next resume
            _update_failed_from_diff(job_state, diff_file, size_map)
            resume.save(first_target, job_state)
            shutil.copy2(diff_file, os.path.join(first_target,
                                                 f"{name}_verify_diff.txt"))
            update_task(job_id, slot, status=config.STATE_ERROR,
                        message="Phase 1: hash mismatch!")
            log_func("💥 [CRITICAL] Bidirectional hash mismatch!")
            return False, None, None, None

        log_func("🏆 Bidirectional MD5 matches!")

        # ---- Outputs ----
        manifest = os.path.join(first_target, f"{name}_FINAL_MANIFEST.md5")
        shutil.copy2(dest_md5, manifest)

        log_func(f"📄 Seal: {manifest}")
        log_func(f"📄 Report: {report}")

        # Job complete; archive job_state
        resume.archive(first_target, job_state)

        update_task(
            job_id, slot,
            status=config.STATE_PHASE1_COMPLETE,
            message="Phase 1 complete! You can start Phase 2",
            phase1_complete=True,
            phase1={"first_target": first_target,
                     "manifest": manifest,
                     "report": report},
        )
        log_func("✅ Phase 1 complete! Golden copy is ready.")
        return True, first_target, manifest, report

    except DITError as e:
        _save_error_state(first_target, job_state, str(e))
        raise  # propagate the business exception directly
    except Exception as e:
        log_func(f"❌ Error: {str(e)}")
        _save_error_state(first_target, job_state, str(e))
        update_task(job_id, slot, status=config.STATE_ERROR,
                    message=f"Phase 1 error: {str(e)}")
        return False, None, None, None
    finally:
        if tmp_dir and os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _save_error_state(first_target, job_state, error):
    """Save error state to job_state."""
    if job_state and first_target:
        job_state["state"] = "paused"
        job_state["error"] = error
        try:
            resume.save(first_target, job_state)
        except Exception:
            pass


def _update_failed_from_diff(job_state, diff_file, size_map):
    """Update the failed list in job_state from the diff file."""
    failed_rels = set()
    with open(diff_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("✅"):
                continue
            # Parse "path: ..." or "hash path" formats
            m = re.match(r"(.+?):\s+source", line)
            if m:
                failed_rels.add(m.group(1).strip())
            else:
                parts = line.split(" ", 1)
                if len(parts) == 2:
                    failed_rels.add(parts[1])

    for rel in failed_rels:
        size = size_map.get(rel, 0) if size_map else 0
        resume.add_failed(job_state, rel, size, "verify_mismatch")
    # Remove failed files from done
    job_state["files"]["done"] = [
        f for f in job_state["files"]["done"]
        if f["rel"] not in failed_rels
    ]


def _write_manifest(path, hashes):
    """Write {rel_path: hash} to a sorted manifest (path code point order)."""
    # Sort by Python code point order to match manifest.stream_compare's merge.
    # External sort is locale-dependent (en_US case/punctuation weights differ),
    # which misclassifies differences when the file sets differ.
    lines = [f"{h} {rel}\n" for rel, h in hashes.items()]
    lines.sort(key=lambda l: l.split(" ", 1)[1])
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def _write_pipeline_log(log_file, src, first_target, files, dest_info):
    """Write the pipeline summary (prepended to the report)."""
    with open(log_file, "a", encoding="utf-8") as f:
        f.write("=" * 60 + "\n")
        f.write(f"DIT Pipeline Copy Log\n")
        f.write(f"Source: {src}\n")
        f.write(f"Target: {first_target}\n")
        f.write(f"Files: {len(files)}\n")
        f.write(f"Timestamp: {datetime.now().isoformat()}\n")
        f.write("Mode: Pipeline Copy+Hash (multiprocessing)\n")
        f.write(f"DestType: {dest_info['type']}\n")
        f.write(f"DestBus: {dest_info['bus']}\n")
        f.write(f"DestFS: {dest_info['filesystem']}\n")
        f.write("=" * 60 + "\n\n")


class _ReportLog:
    """Write every log line to the report file, so failures leave a full trace.

    Earlier versions wrote the report to /tmp and copied it to the target only on
    success, while finally removed the temp directory unconditionally, deleting
    the log on failure. The report is now created in the first target directory
    """

    def __init__(self, path, log_func):
        self._path = path
        self._log_func = log_func

    def __call__(self, message):
        self._log_func(message)
        try:
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now().isoformat()} {message}\n")
        except OSError:
            pass  # report write failures must not interrupt copying

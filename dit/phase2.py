"""
Phase 2 business logic: first target -> backup (redundant distribution + quick verify).
Depends on: copy_pipeline, scanner, disk, manifest, state, log
"""

import json
import os
import shutil
import subprocess
import time
from datetime import datetime

from . import cancel
from . import config
from . import disk
from . import resume
from . import scanner
from .disk import _human_size
from .copy_pipeline import copy_files_parallel, copy_empty_dirs
from .state import update_task
from .log import write as log_write
from .exceptions import DITError, CopyCancelled

# Return values for phase2_distribute.
# Older versions returned True/False, so "target exists, refusing to overwrite" was
# recorded as a failure by batch distribution, contradicting the "skipped" log line.
RESULT_SUCCESS = "success"
RESULT_SKIPPED = "skipped"      # already backed up and verified; safe to skip
RESULT_CONFLICT = "conflict"    # target exists but cannot be confirmed; needs manual review
RESULT_CANCELLED = "cancelled"  # user cancelled; can be resumed
RESULT_FAILED = "failed"


def phase2_distribute(job_id, slot, first_target, manifest,
                      backup_target_parent, backup_name,
                      skip_junk_clean=False, log_func=None,
                      resume_state=None,
                      backup_volume_uuid=None, backup_device_id=None):
    """Run the full Phase 2 flow.

    Run resume when resume_state is provided.
    manifest=None means the source has no first-round seal (working-drive second
    copy, non-DIT directory, etc.): quick verify (count + size) only, and the file
    list is appended to DISTRIBUTION.log. Returns a result constant.
    """
    if log_func is None:
        log_func = lambda msg: log_write(job_id, slot, msg)

    try:
        log_func("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        if resume_state:
            log_func(f"[Phase 2] Resuming → {backup_target_parent}")
        else:
            log_func(f"[Phase 2] Distributing → {backup_target_parent}")
        log_func("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        update_task(job_id, slot, status=config.STATE_PHASE2_DISTRIBUTING,
                    message="Phase 2: distributing...", phase=config.STATE_PHASE2)

        backup_target = os.path.join(backup_target_parent, backup_name)

        # The first-target directory name is the job name; used to identify DIT artifacts ({name}_*.md5 etc.)
        job_name = os.path.basename(os.path.normpath(first_target))

        # ---- Path checks ----
        if not os.path.isdir(backup_target_parent):
            log_func(f"❌ Backup parent directory does not exist: {backup_target_parent}")
            update_task(job_id, slot, status=config.STATE_PHASE1_COMPLETE,
                        message="Phase 1 complete, Phase 2 failed")
            return RESULT_FAILED

        if not resume_state and os.path.exists(backup_target):
            if os.path.isdir(backup_target) and os.listdir(backup_target):
                # Same target name does not mean already backed up: distinguish "our backup" from a foreign directory
                outcome = _classify_existing_target(
                    first_target, backup_target, job_name, backup_name, log_func)
                if outcome == RESULT_SKIPPED:
                    update_task(job_id, slot, status=config.STATE_SKIPPED,
                                message="Phase 2 skipped: directory already backed up and verified")
                else:
                    update_task(job_id, slot, status=config.STATE_CONFLICT,
                                message="Phase 2 conflict: target exists but cannot be confirmed as the same content")
                return outcome
            elif not os.path.isdir(backup_target):
                log_func(f"❌ A file with the same name already exists")
                update_task(job_id, slot, status=config.STATE_PHASE1_COMPLETE,
                            message="Phase 1 complete, Phase 2 failed")
                return RESULT_FAILED

        # ---- Free-space check ----
        ok, _, dest_free, buffered = disk.check_disk_space(
            first_target, backup_target_parent,
        )
        if not ok:
            log_func(f"❌ Not enough free space on the backup target")
            update_task(job_id, slot, status=config.STATE_PHASE1_COMPLETE,
                        message="Phase 1 complete, Phase 2 failed (not enough space)")
            return RESULT_FAILED

        os.makedirs(backup_target, exist_ok=True)

        # ---- Media detection ----
        dest_info = disk.detect_storage_info(backup_target_parent)
        log_func(f"🔍 Backup target: {dest_info['type'].upper()} | "
                 f"Bus: {dest_info['bus']} | "
                 f"Filesystem: {dest_info['filesystem']}")

        # ---- Scan first_target ----
        update_task(job_id, slot, status=config.STATE_PHASE2_COPYING,
                    message="Phase 2: copying...")
        log_func("⏳ Running Phase 2 parallel copy...")

        files, total_bytes, file_count, size_map = scanner.scan_files_fast(
            first_target, True,
            log_func=lambda m: log_func(m),
        )
        # Exclude only DIT artifacts; do not filter by generic '.md5'/'.log' suffixes,
        # or we would drop the photographer's .md5 checksums and the script supervisor's .log files.
        copy_files = [
            f for f in files
            if not _is_dit_output(f, job_name)
        ]
        log_func(f"📋 Found {len(files)} files, {len(copy_files)} copyable,"
                 f"{disk.human_size_kb(total_bytes / 1024)} total")

        # ---- Initialize or load job state ----
        if resume_state is None:
            job_state = resume.new_backup_state(
                resume.new_job_state(job_id, "phase2", first_target, backup_target_parent,
                                     backup_name, True, None, None,
                                     backup_volume_uuid, backup_device_id),
                backup_target_parent, backup_name,
                backup_volume_uuid, backup_device_id,
            )
            resume.set_file_total(job_state, len(copy_files), total_bytes)
            resume.set_pending(job_state, copy_files)
        else:
            job_state = resume_state
            # Refresh pending: the source may have new files; keep completed ones
            done_rels = {f["rel"] for f in job_state["files"].get("done", [])}
            new_pending = [f for f in copy_files if f not in done_rels]
            job_state["files"]["pending"] = new_pending
            job_state["files"]["total"] = len(copy_files)
            job_state["files"]["bytes_total"] = total_bytes

        resume.save_backup_state(backup_target, job_state)

        # ---- Resume: check completed files ----
        files_to_copy = list(copy_files)
        if resume_state:
            log_func("⏳ Checking completed files in the backup target...")
            bad = resume.backup_verify_done(first_target, backup_target, job_state, log_func)
            if bad:
                log_func(f"⚠️ {len(bad)} files need to be copied again")
                for rel in bad:
                    size = size_map.get(rel, 0)
                    resume.add_failed(job_state, rel, size, "verify_size_mismatch")
                # Corrupt files must be removed from done; otherwise the done_rels filter below
                # excludes them again, causing an endless "reported corrupt but never recopied" loop (same as Phase 1 T4).
                resume.remove_from_done(job_state, bad)
            done_rels = {f["rel"] for f in job_state["files"].get("done", [])}
            files_to_copy = [f for f in copy_files if f not in done_rels]
            pending_count = len(files_to_copy)
            log_func(f"📋 To copy/retry: {pending_count} files")
            if pending_count == 0:
                log_func("✅ All files already exist; proceeding to verify")

        # ---- Copy ----
        if files_to_copy:
            flusher = resume.StateFlusher(backup_target, job_state,
                                          resume.save_backup_state)

            def _on_file_done(rel_path, copied_size):
                size = size_map.get(rel_path, copied_size)
                resume.add_done(job_state, rel_path, size, "")
                flusher.mark_dirty()

            try:
                copy_files_parallel(
                    job_id, slot, first_target, backup_target,
                    files_to_copy, size_map, dest_info,
                    log_func=log_func,
                    on_file_done=_on_file_done,
                    cancel_path=cancel.flag_path(job_id),
                )
            finally:
                flusher.flush(force=True)

        # ---- Create empty directory structure ----
        copy_empty_dirs(first_target, backup_target, log_func=log_func)

        # ---- Junk cleanup ----
        if not skip_junk_clean:
            _clean_junk(backup_target, log_func)

        # ---- Quick verify ----
        update_task(job_id, slot, status=config.STATE_PHASE2_VERIFYING,
                    message="Phase 2: verifying...")
        log_func("🔍 Quick verify (file count + size)...")

        ok, verify_msg, src_count, src_total, dest_count, dest_total = \
            _quick_verify(
                job_id, slot, first_target, backup_target,
                files=copy_files, size_map=size_map, log_func=log_func,
                job_name=job_name, backup_name=backup_name,
                cancel_path=cancel.flag_path(job_id),
            )

        if not ok:
            update_task(job_id, slot, status=config.STATE_ERROR,
                        message="Phase 2 failed: verification failed")
            return RESULT_FAILED

        log_func(f"✅ Quick verify passed! {verify_msg}")

        # ---- Seal copy ----
        update_task(job_id, slot, status=config.STATE_PHASE2_LOGGING,
                    message="Phase 2: writing logs...")
        seal_copied = False
        if manifest and os.path.exists(manifest):
            # First-round seal exists: copy it and rename it to the backup's own seal name.
            # This makes the backup self-contained: it can be verified with md5 -c and used
            # as the seal source for the next distribution (_find_manifest recognizes FINAL).
            copied_seal = os.path.join(
                backup_target, f"{backup_name}_FINAL_MANIFEST.md5",
            )
            try:
                shutil.copy2(manifest, copied_seal)
                seal_copied = True
                log_func(f"📄 Seal copied (inherited from source; Phase 2 quick verify only): "
                         f"{copied_seal}")
            except Exception as e:
                log_func(f"⚠️ Failed to copy seal: {e}")
        else:
            # No seal: do not generate QUICK_MANIFEST.log separately; append the file list
            # to the distribution log, keeping a single log file on the backup side.
            log_func("⚠️ Source has no first-round seal; quick verify (count + size) only")

        # ---- Distribution log (the only log file) ----
        _write_distribution_log(
            backup_target, backup_name, first_target, dest_info,
            src_count, src_total,
            bool(manifest and os.path.exists(manifest)),
            copy_files, size_map,
            seal_copied=seal_copied,
        )
        log_func(f"📄 Distribution log: {backup_name}_DISTRIBUTION.log")

        # Archive backup job state
        resume.save_backup_state(backup_target, job_state)
        done_path = os.path.join(backup_target, resume.DONE_STATE_FILE)
        try:
            job_state["state"] = "done"
            job_state["updated_at"] = datetime.now().isoformat()
            with open(done_path, "w", encoding="utf-8") as f:
                json.dump(job_state, f, ensure_ascii=False, indent=2)
            import os as _os
            js_path = resume.backup_job_state_path(backup_target)
            if _os.path.exists(js_path):
                _os.remove(js_path)
        except Exception as e:
            log_func(f"⚠️ Failed to archive backup job state: {e}")

        update_task(job_id, slot, status=config.STATE_SUCCESS,
                    message="Phase 2 complete! Backup succeeded")
        log_func(f"✅ Phase 2 complete! Backup written to: {backup_target}")
        return RESULT_SUCCESS

    except CopyCancelled:
        log_func("⏹️ Cancelled: completed files are kept; resume later")
        try:
            if 'job_state' in locals() and 'backup_target' in locals():
                job_state["state"] = "paused"
                job_state["cancelled_at"] = datetime.now().isoformat()
                job_state["cancel_reason"] = "user"
                resume.save_backup_state(backup_target, job_state)
        except Exception as e:
            log_func(f"⚠️ Failed to save cancelled state: {e}")
        cancel.clear(job_id)
        update_task(job_id, slot, status=config.STATE_CANCELLED,
                    message="Cancelled; can be resumed")
        return RESULT_CANCELLED

    except Exception as e:
        log_func(f"❌ Phase 2 error: {str(e)}")
        if 'backup_target' in locals() and 'job_state' in locals():
            try:
                job_state["state"] = "paused"
                job_state["error"] = str(e)
                resume.save_backup_state(backup_target, job_state)
            except Exception:
                pass
        update_task(job_id, slot, status=config.STATE_ERROR,
                    message=f"Phase 2 error: {str(e)}")
        return RESULT_FAILED


# ---------------------------------------------------------------------------
# Quick verify
# ---------------------------------------------------------------------------
def _classify_existing_target(first_target, backup_target, job_name,
                              backup_name, log_func):
    """An existing same-name backup target: decide "already backed up" vs "unknown origin".

    Skipping just because the directory exists and is non-empty is dangerous: an unrelated
    old directory on the backup drive would leave the new media unbacked while the user sees
    "skipped" and assumes it was backed up.

    Check our marker first (fast):
      - marker present -> our output; compare file count and total size
      - no marker -> unknown origin; treat as conflict, never as "backed up"
    """
    markers = (
        os.path.join(backup_target, resume.DONE_STATE_FILE),
        os.path.join(backup_target, f"{backup_name}_DISTRIBUTION.log"),
    )
    ours = any(os.path.exists(m) for m in markers)

    if not ours:
        log_func("⚠️ Target directory exists but was not produced by this tool (no DIT marker)")
        log_func(f"   Path: {backup_target}")
        log_func("   Cannot confirm it is the same content; no data was written")
        return RESULT_CONFLICT

    # Our output: compare real media file count and total size
    src_files, _s1, _s2, src_map = scanner.scan_files_fast(first_target, True)
    src_copy = [f for f in src_files if not _is_dit_output(f, job_name)]
    src_total = sum(src_map.get(f, 0) for f in src_copy)

    tgt_files, _t1, _t2, tgt_map = scanner.scan_files_fast(backup_target, True)
    tgt_copy = [f for f in tgt_files if not _is_dit_output(f, backup_name)]
    tgt_total = sum(tgt_map.get(f, 0) for f in tgt_copy)

    if len(src_copy) == len(tgt_copy) and src_total == tgt_total:
        log_func(f"⏭️ Target already backed up and verified"
                 f"({len(src_copy)} files / {_human_size(src_total)}); no need to repeat")
        return RESULT_SKIPPED

    log_func("⚠️ Target exists but its content differs from the source:")
    log_func(f"   Source: {len(src_copy)} files / {_human_size(src_total)}")
    log_func(f"   Target: {len(tgt_copy)} files / {_human_size(tgt_total)}")
    log_func("   The source may have changed or the previous backup is incomplete; target was not overwritten")
    return RESULT_CONFLICT


def _write_distribution_log(backup_target, backup_name, first_target,
                            dest_info, src_count, src_total, sealed,
                            copy_files, size_map, seal_copied=False):
    """Write the distribution log (the only log file in the backup directory).

    Without a first-round seal, append the file list to the same log; with a seal,
    do not append it, avoiding both QUICK_MANIFEST.log and DISTRIBUTION.log in one directory.

    Build the full content in memory and write it once to avoid a half-written file on error.
    """
    path = os.path.join(backup_target, f"{backup_name}_DISTRIBUTION.log")
    lines = [
        "DIT Distribution Log v0.5",
        "=======================",
        f"Source: {first_target}",
        f"Backup Target: {backup_target}",
        f"Timestamp: {datetime.now().isoformat()}",
        "Status: SUCCESS",
        f"Files Copied: {src_count}",
        f"Total Bytes: {src_total}",
        f"Total Size: {_human_size(src_total)}",
        "Verify Mode: QUICK (size + count)",
    ]
    if not sealed:
        lines.append("Seal: none (source had no FINAL_MANIFEST.md5)")
    elif seal_copied:
        # The seal is inherited from the source; Phase 2 only did a count + size verify
        lines.append("Seal: inherited from source (quick verify only)")
    else:
        lines.append("Seal: copy failed")
    lines.append(f"DestType: {dest_info['type']}")
    lines.append(f"DestBus: {dest_info['bus']}")
    if not sealed:
        lines.append("")
        lines.append("File List (size  relative path)")
        lines.append("-" * 40)
        for rel in sorted(copy_files):
            lines.append(f"{size_map.get(rel, 0):>14}  {rel}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _is_dit_output(rel_path, task_name):
    """Return True if rel_path is an artifact DIT generated for task_name.

    Match exactly on the current task name ({name}_FINAL_MANIFEST.md5 etc.);
    never use generic '.md5' / '.log' suffixes, which would drop the user's own files.
    """
    if not task_name:
        return False
    base = os.path.basename(rel_path)
    if base in config.DIT_METADATA_FILES:
        return True
    for suffix in config.DIT_ARTIFACT_SUFFIXES:
        if base == f"{task_name}{suffix}":
            return True
    return False


def _quick_verify(job_id, slot, first_target, backup_target,
                  files=None, size_map=None, log_func=None,
                  job_name=None, backup_name=None, cancel_path=None):
    """Compare file count and size without re-reading MD5."""
    if log_func is None:
        log_func = lambda msg: log_write(job_id, slot, msg)

    log_func("🔍 Quick verify (file count + size)...")

    # ---- Source file list ----
    if files is not None and size_map is not None:
        src_files = [f for f in files if not _is_dit_output(f, job_name)]
        src_total = sum(size_map.get(f, 0) for f in src_files)
    else:
        src_files = [
            f for f in scanner.get_file_list(first_target, True)
            if not _is_dit_output(f, job_name)
        ]
        size_map = {}
        src_total = 0
        for f in src_files:
            try:
                s = os.path.getsize(os.path.join(first_target, f))
                size_map[f] = s
                src_total += s
            except OSError:
                pass

    # ---- Target file list (also exclude DIT artifacts, or the counts will not match) ----
    dest_files = [
        f for f in scanner.get_file_list(backup_target, True)
        if not _is_dit_output(f, job_name) and not _is_dit_output(f, backup_name)
    ]

    if len(src_files) != len(dest_files):
        msg = f"File count mismatch: source {len(src_files)} vs backup {len(dest_files)}"
        log_func(f"❌ {msg}")
        return False, msg, len(src_files), 0, len(dest_files), 0

    # ---- Per-file size comparison ----
    src_total = 0
    dest_total = 0
    verify_interval = 100
    last_verify_log = time.time()

    for i, rel in enumerate(sorted(src_files)):
        if cancel_path and i % 100 == 0 and os.path.exists(cancel_path):
            raise CopyCancelled("User cancelled verification")
        src_path = os.path.join(first_target, rel)
        dest_path = os.path.join(backup_target, rel)

        if not os.path.exists(dest_path):
            msg = f"Missing file: {rel}"
            log_func(f"❌ {msg}")
            return False, msg, len(src_files), src_total, len(dest_files), dest_total

        s_size = os.path.getsize(src_path)
        d_size = os.path.getsize(dest_path)
        src_total += s_size
        dest_total += d_size

        if s_size != d_size:
            msg = f"{rel}: size mismatch {s_size} vs {d_size}"
            log_func(f"❌ {msg}")
            return False, msg, len(src_files), src_total, len(dest_files), dest_total

        now = time.time()
        if (i % verify_interval == 0 or i == len(src_files) - 1
                or now - last_verify_log >= 1.0):
            pct = (i + 1) / len(src_files) * 100
            log_func(f"🔍 Verifying {i+1}/{len(src_files)} ({pct:.1f}%)")
            last_verify_log = now

    msg = f"All {len(src_files)} files verified; total size {src_total} bytes"
    log_func(f"✅ {msg}")
    return True, msg, len(src_files), src_total, len(dest_files), dest_total


# ---------------------------------------------------------------------------
# Junk cleanup
# ---------------------------------------------------------------------------
def _clean_junk(target, log_func):
    """Remove system junk files from the target directory."""
    log_func("🧹 Cleaning system junk...")
    for item in config.SYSTEM_EXCLUDES:
        pattern = os.path.join(target, item)
        subprocess.run(
            ["find", pattern, "-depth", "-exec", "rm", "-rf", "{}", "+"],
            capture_output=True, timeout=60,
        )

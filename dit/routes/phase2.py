"""
Phase 2 routes: distribution, resume, batch distribution, preview.

Design notes (v0.8.0):
- Phase 2 no longer asks for a name: it uses the source directory name,
- The first-round seal (FINAL_MANIFEST.md5) is optional, not mandatory:
  working-drive second copies and non-DIT directories can also be distributed
- Without a seal, the file list is appended to DISTRIBUTION.log, keeping a single log file on the backup side.
"""

import json
import os
import threading

from flask import Blueprint, jsonify, request

from .. import cancel, state, log, scanner
from .. import disk as disk_utils
from .. import resume as resume_utils
from ..caffeinate import Caffeinate
from ..phase2 import (phase2_distribute, _is_dit_output,
                      RESULT_SUCCESS, RESULT_SKIPPED,
                      RESULT_CONFLICT, RESULT_CANCELLED, RESULT_FAILED)
from .. import config

phase2_bp = Blueprint('phase2', __name__)

VERIFY_SEALED = "md5_sealed"     # first-round seal present
VERIFY_QUICK = "quick_only"      # no seal; count + size only

# Project/cache directories skipped during candidate scans
_SKIP_DIR_NAMES = {
    "__pycache__", "node_modules", ".git", ".svn", ".idea", ".vscode",
    "$RECYCLE.BIN", "System Volume Information",
}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def _source_name(first_target):
    """Phase 2 job name: use the source directory name; no user input needed."""
    return os.path.basename(os.path.normpath(first_target))


def _find_manifest(first_target, name):
    """Return the first-round seal path, or None if absent."""
    path = os.path.join(first_target, f"{name}_FINAL_MANIFEST.md5")
    return path if os.path.exists(path) else None


def _backup_targets(backup_dest, name, limit=50):
    """List candidate backup targets for this source in _BACKUP1.._BACKUPn order."""
    out = []
    for n in range(1, limit + 1):
        out.append(os.path.join(backup_dest, f"{name}_BACKUP{n}"))
    return out


def _validate_slot(slot):
    return bool(slot) and slot in ("1", "2", "3")


def build_preview(first_target, backup_dest):
    """Collect distribution preview data for the frontend confirmation dialog.

    Returns a dict; includes an error field when first_target is invalid.
    """
    if not first_target or not os.path.isdir(first_target):
        return {"error": "Source directory does not exist"}
    if not backup_dest:
        return {"error": "No backup target directory specified"}

    name = _source_name(first_target)
    files, total_bytes, file_count, size_map = scanner.scan_files_fast(
        first_target, True,
    )
    copy_files = [f for f in files if not _is_dit_output(f, name)]
    copy_bytes = sum(size_map.get(f, 0) for f in copy_files)
    skipped = len(files) - len(copy_files)

    manifest = _find_manifest(first_target, name)
    # The target is always _BACKUP1: if it exists, distribution is skipped (never overwrites data),
    # so the preview must say so instead of silently renaming to _BACKUP2.
    backup_name = f"{name}_BACKUP1"
    backup_target = os.path.join(backup_dest, backup_name)
    target_exists = os.path.isdir(backup_target) and bool(os.listdir(backup_target))

    free_kb = disk_utils.get_dest_free_kb(backup_dest) if os.path.isdir(backup_dest) else 0
    free_bytes = free_kb * 1024
    enough = free_bytes >= copy_bytes * 1.1

    return {
        "ok": True,
        "source": {
            "path": first_target,
            "label": name,
            "file_count": len(copy_files),
            "total_bytes": copy_bytes,
            "total_human": disk_utils._human_size(copy_bytes),
            "skipped_system": skipped,
            "has_manifest": manifest is not None,
            "verify_level": VERIFY_SEALED if manifest else VERIFY_QUICK,
        },
        "target": {
            "dest": backup_dest,
            "name": backup_name,
            "path": backup_target,
            "free_bytes": free_bytes,
            "free_human": disk_utils._human_size(free_bytes),
            "enough": enough,
            "exists": target_exists,
        },
        "error": None,
    }


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------
@phase2_bp.route('/api/preview_distribution', methods=['GET', 'POST'])
def api_preview_distribution():
    """Distribution preview: source summary + target path + free space."""
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
    else:
        data = request.args
    first_target = disk_utils.clean_path(data.get('first_target', ''))
    backup_dest = disk_utils.clean_path(data.get('backup_dest', ''))

    result = build_preview(first_target, backup_dest)
    if result.get("error"):
        return jsonify(result), 400
    return jsonify(result)


# ---------------------------------------------------------------------------
# Candidate directory scan (for batch distribution)
# ---------------------------------------------------------------------------
@phase2_bp.route('/api/scan_distribution_candidates')
def api_scan_distribution_candidates():
    """List subdirectories of a parent that can be used as distribution sources."""
    parent = disk_utils.clean_path(request.args.get('parent', ''))
    if not parent or not os.path.isdir(parent):
        return jsonify({"error": "Directory does not exist"}), 400

    candidates = []
    try:
        names = sorted(os.listdir(parent), key=str.lower)
    except OSError as e:
        return jsonify({"error": f"Failed to read directory: {e}"}), 400

    for entry in names:
        if entry.startswith("."):
            continue
        # Skip system/build directories (__pycache__, .Spotlight-V100, etc.):
        # they are not media and would only clutter the on-site picker.
        if entry in config.SYSTEM_EXCLUDES or entry in _SKIP_DIR_NAMES:
            continue
        full = os.path.join(parent, entry)
        if not os.path.isdir(full):
            continue
        try:
            files, total_bytes, _fc, size_map = scanner.scan_files_fast(full, True)
            copy_files = [f for f in files if not _is_dit_output(f, entry)]
            copy_bytes = sum(size_map.get(f, 0) for f in copy_files)
            has_manifest = _find_manifest(full, entry) is not None
            candidates.append({
                "name": entry,
                "path": full,
                "file_count": len(copy_files),
                "total_bytes": copy_bytes,
                "total_human": disk_utils._human_size(copy_bytes),
                "has_manifest": has_manifest,
                "verify_level": VERIFY_SEALED if has_manifest else VERIFY_QUICK,
            })
        except Exception as e:
            candidates.append({
                "name": entry, "path": full, "file_count": 0,
                "total_bytes": 0, "total_human": "", "has_manifest": False,
                "verify_level": VERIFY_QUICK, "error": str(e),
            })

    total_bytes = sum(c["total_bytes"] for c in candidates)
    return jsonify({
        "parent": parent,
        "candidates": candidates,
        "total_bytes": total_bytes,
        "total_human": disk_utils._human_size(total_bytes),
    })


# ---------------------------------------------------------------------------
# Start (single directory)
# ---------------------------------------------------------------------------
@phase2_bp.route('/api/start_phase2', methods=['POST'])
def api_start_phase2():
    """Start a single-directory Phase 2 distribution.

    Two modes:
    1. job_id: continue from that job's Phase 1 result
    2. first_target: distribute any directory directly (working-drive second copy, etc.)
    """
    data = request.get_json() or {}
    job_id = data.get('job_id')
    slot = data.get('slot')
    backup_dest = disk_utils.clean_path(data.get('backup_dest', ''))
    first_target = disk_utils.clean_path(data.get('first_target', ''))
    force_new = data.get('force_new', False)
    # The frontend has already confirmed the "no seal" warning
    allow_unsealed = bool(data.get('allow_unsealed', False))

    if not _validate_slot(slot):
        return jsonify({"error": "Invalid slot"}), 400
    if not backup_dest:
        return jsonify({"error": "Missing required parameters"}), 400

    # ---- Mode 1: existing job_id ----
    if job_id:
        with state.jobs_lock:
            job = state.jobs.get(job_id)
            if not job:
                return jsonify({"error": "Job not found"}), 404
            task = job["tasks"].get(slot)
            if not task:
                return jsonify({"error": "Slot not found"}), 404
            if not task.get("phase1_complete"):
                return jsonify({"error": "Phase 1 is not complete"}), 400
            if task.get("phase2_running"):
                return jsonify({"error": "Phase 2 is already running"}), 400

            phase1 = task.get("phase1", {})
            first_target = phase1.get("first_target")
            if not first_target:
                return jsonify({"error": "Phase 1 data is missing"}), 500

            name = _source_name(first_target)
            backup_count = len(task.get("phase2_targets", [])) + 1
            backup_name = f"{name}_BACKUP{backup_count}"
            task["phase2_running"] = True

        # Pass the first-round seal to Phase 2: it controls seal copying and logging
        manifest = _find_manifest(first_target, name)
        return _start_phase2_thread(
            job_id, slot, first_target, backup_dest, backup_name, task,
            manifest=manifest,
        )

    # ---- Mode 2: choose a source directory directly ----
    if not first_target:
        return jsonify({"error": "Missing first_target or job_id"}), 400
    if not os.path.isdir(first_target):
        return jsonify({"error": "Source directory does not exist"}), 400
    if not os.path.isdir(backup_dest):
        return jsonify({"error": "Backup target directory does not exist"}), 400
    if disk_utils.is_same_volume(first_target, backup_dest):
        return jsonify({"error": "Source and backup target are on the same physical drive; refused"}), 409

    name = _source_name(first_target)
    manifest = _find_manifest(first_target, name)

    # No seal: continue only after frontend confirmation
    if manifest is None and not allow_unsealed:
        preview = build_preview(first_target, backup_dest)
        return jsonify({
            "need_confirm": True,
            "reason": "unsealed",
            "message": "This directory has no first-round seal; only a quick verify (file count + size) will be done",
            "preview": preview,
        }), 200

    backup_name = f"{name}_BACKUP1"
    backup_target = os.path.join(backup_dest, backup_name)

    if not force_new and resume_utils.load_backup_state(backup_target):
        return jsonify({
            "resume": True,
            "phase": "phase2",
            "backup_target": backup_target,
            "message": "This backup target has an unfinished Phase 2 distribution",
        }), 200

    job_id = state.create_job(slot, first_target, backup_dest, name, True)
    state.update_task(job_id, slot, phase1_complete=True,
                      phase1={"first_target": first_target,
                              "manifest": manifest or "",
                              "report": ""})

    return _start_phase2_thread(
        job_id, slot, first_target, backup_dest, backup_name, None,
        manifest=manifest,
    )


# ---------------------------------------------------------------------------
# Batch distribution (serial)
# ---------------------------------------------------------------------------
@phase2_bp.route('/api/start_phase2_batch', methods=['POST'])
def api_start_phase2_batch():
    """Distribute multiple source directories to a backup target serially.

    Two-step call:
    1. Without plan: scan all directories and return the plan for review (seal or not)
    2. With plan: start if the plan matches dirs; the plan is used only for logging and frontend ETA

    The client sends the plan back; the server stores no state: no TTL, no expiry,
    no impact from restarts. The plan does not decide what is copied or where; tampering
    can only make the displayed ETA inaccurate.
    """
    data = request.get_json() or {}
    slot = data.get('slot')
    backup_dest = disk_utils.clean_path(data.get('backup_dest', ''))
    dirs = data.get('dirs') or []

    if not _validate_slot(slot):
        return jsonify({"error": "Invalid slot"}), 400
    if not backup_dest or not os.path.isdir(backup_dest):
        return jsonify({"error": "Backup target directory does not exist"}), 400
    if not isinstance(dirs, list) or not dirs:
        return jsonify({"error": "No directories selected"}), 400

    tasks = []
    seen = set()
    for d in dirs:
        p = disk_utils.clean_path(str(d))
        if not p or not os.path.isdir(p):
            return jsonify({"error": f"Source directory does not exist: {d}"}), 400
        # Deduplicate repeated paths (frontend double-select or retry): distribute once
        if p in seen:
            continue
        seen.add(p)
        if disk_utils.is_same_volume(p, backup_dest):
            return jsonify({"error": f"Source and backup target are on the same drive; refused: {p}"}), 409
        tasks.append(p)

    # Duplicate names map to the same {name}_BACKUP1: the first wins, the rest are skipped
    # because the target is non-empty, so the user thinks both were backed up when only one was. Reject explicitly.
    names = [_source_name(p) for p in tasks]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        return jsonify({
            "error": f"Duplicate directory names; cannot distinguish backup targets: {', '.join(dupes)}. "
                     f"Distribute them separately, or rename one of them first."
        }), 400

    plan = data.get('plan')
    if not _plan_matches(plan, tasks):
        # First call, or the plan does not match dirs: rescan and return the plan.
        # This avoids reusing a stale plan after the user changes the selection, and cannot loop.
        return jsonify({
            "need_confirm": True,
            "reason": "review",
            "plan": build_batch_plan(tasks, backup_dest),
        }), 200

    return _start_batch_thread(slot, tasks, backup_dest, plan)


def _start_batch_thread(slot, tasks, backup_dest, plan):
    """Distribute serially according to the plan. The plan is for logging and frontend ETA only."""
    job_id = state.create_job(slot, tasks[0], backup_dest,
                              _source_name(tasks[0]), True)
    state.update_task(job_id, slot, phase1_complete=True,
                      phase1={"first_target": tasks[0], "manifest": "",
                              "report": ""})

    sizes = {d["path"]: d.get("bytes") for d in plan.get("dirs", [])}
    total_bytes = plan.get("total_bytes") or 0

    def _human(n):
        return disk_utils._human_size(n)

    def _run():
        with Caffeinate(log_func=lambda m: log.write(job_id, slot, m)):
            results = []
            total = len(tasks)
            cumulative = 0
            try:
                if total_bytes:
                    log.write(job_id, slot,
                              f"📦 Batch plan: {total} directories / {_human(total_bytes)}")
                for idx, src_dir in enumerate(tasks, 1):
                    if cancel.is_requested(job_id):
                        log.write(job_id, slot,
                                  "⏹️ Cancelled: not starting further directories")
                        break
                    name = _source_name(src_dir)
                    size = sizes.get(src_dir) or 0
                    backup_name = f"{name}_BACKUP1"
                    backup_target = os.path.join(backup_dest, backup_name)

                    if total_bytes:
                        log.write(job_id, slot,
                                  f"━━━ Batch {idx}/{total}: {name}"
                                  f" ({_human(size)}, cumulative {_human(cumulative)}"
                                  f"/{_human(total_bytes)}) ━━━")
                    else:
                        log.write(job_id, slot,
                                  f"━━━ Batch {idx}/{total}: {name} ━━━")

                    # Claim before distributing. After a successful claim, only `claimed` is recorded;
                    # the finally block always releases the path that was actually locked. Older code
                    # reassigned backup_target inside try, so finally released the new path and leaked
                    # the original lock; that directory stayed "being distributed" until restart.
                    claimed = None
                    outcome = None
                    if not state.claim_phase2_target(backup_target):
                        log.write(job_id, slot,
                                  f"⏭️ Skipping {name}: backup target is already being distributed")
                        results.append({"name": name, "result": RESULT_SKIPPED,
                                        "reason": "target_busy"})
                    else:
                        claimed = backup_target
                        try:
                            manifest = _find_manifest(src_dir, name)
                            outcome = phase2_distribute(
                                job_id, slot, src_dir, manifest,
                                backup_dest, backup_name,
                            )
                            results.append({"name": name, "result": outcome,
                                            "backup_name": backup_name})
                            if outcome == RESULT_SUCCESS:
                                log.write(job_id, slot, f"✅ {name} complete")
                                record_target(job_id, slot, backup_dest, backup_name)
                            elif outcome == RESULT_CANCELLED:
                                log.write(job_id, slot, f"⏹️ {name} cancelled")
                            elif outcome == RESULT_SKIPPED:
                                log.write(job_id, slot,
                                          f"⏭️ {name} skipped: already backed up and verified")
                            elif outcome == RESULT_CONFLICT:
                                log.write(job_id, slot,
                                          f"⚠️ {name} conflict: target exists but cannot be confirmed as the same content")
                            else:
                                log.write(job_id, slot, f"❌ {name} failed")
                        except Exception as e:
                            log.write(job_id, slot, f"💥 {name} distribution error: {e}")
                            results.append({"name": name, "result": RESULT_FAILED,
                                            "error": str(e)})
                        finally:
                            state.release_phase2_target(claimed)

                    # Advance the cumulative total on success, skip, or failure alike: ETA measures
                    # how long the whole batch takes, and this directory is already in the past.
                    cumulative += size
                    if total_bytes:
                        log.write(job_id, slot,
                                  f"🏁 {idx}/{total} done (cumulative {_human(cumulative)}"
                                  f"/{_human(total_bytes)})")

                    if outcome == RESULT_CANCELLED:
                        break

                done = sum(1 for r in results if r["result"] == RESULT_SUCCESS)
                skipped = sum(1 for r in results if r["result"] == RESULT_SKIPPED)
                conflict = sum(1 for r in results if r["result"] == RESULT_CONFLICT)
                cancelled = sum(1 for r in results
                                if r["result"] == RESULT_CANCELLED)
                failed = sum(1 for r in results if r["result"] == RESULT_FAILED)

                # The summary should name skipped/failed directories; bare counts do not tell the user what to fix.
                def _names(result, limit=5):
                    names = [r["name"] for r in results if r["result"] == result]
                    shown = ", ".join(names[:limit])
                    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")

                parts = [f"succeeded {done}/{total}"]
                if skipped:
                    parts.append(f"skipped {skipped} ({_names(RESULT_SKIPPED)}, "
                                 f"already backed up and verified)")
                if conflict:
                    parts.append(f"conflicts {conflict} ({_names(RESULT_CONFLICT)}, "
                                 f"target exists but cannot be confirmed as the same content)")
                if cancelled:
                    parts.append(f"cancelled {cancelled}")
                if failed:
                    parts.append(f"failed {failed} ({_names(RESULT_FAILED)})")
                summary = ", ".join(parts)
                log.write(job_id, slot, f"🏁 Batch distribution finished: {summary}")
                if skipped:
                    log.write(job_id, slot,
                              "Note: skipped directories already exist in the backup target."
                              "To distribute again, move or rename the old backup directories first.")

                # All skipped != success: no data was copied; marking success would imply a backup exists.
                if cancelled:
                    final = config.STATE_CANCELLED
                elif failed == 0 and conflict == 0 and done == total:
                    final = config.STATE_SUCCESS
                elif conflict and done == 0 and failed == 0:
                    final = config.STATE_CONFLICT
                elif done == 0 and failed == 0:
                    final = config.STATE_SKIPPED
                elif failed == 0:
                    final = config.STATE_PARTIAL
                elif done == 0:
                    final = config.STATE_ERROR
                else:
                    final = config.STATE_PARTIAL
                message = f"Batch distribution complete: {summary}"
                if cancelled:
                    message += ". Completed directories are kept; resume or select the remaining ones."
                elif conflict:
                    message += ". Conflicting items were not written; inspect the target directories and rename or move them."
                elif skipped:
                    message += ". To distribute again, move or rename the old backup directories first."
                state.update_task(job_id, slot, status=final, message=message)
            finally:
                cancel.clear(job_id)
                state.update_task(job_id, slot, phase2_running=False)

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    return jsonify({"job_id": job_id, "slot": slot, "queued": len(tasks)})


def build_batch_plan(tasks, backup_dest):
    """Scan all directories and build the plan used for confirmation and ETA.

    Read-only: creates no directories and writes no files. If one directory fails,
    record the error and exclude it from the totals without affecting the others.
    """
    dirs = []
    total_bytes = 0
    total_files = 0
    unsealed = 0

    for path in tasks:
        name = _source_name(path)
        nbytes = 0
        nfiles = 0
        error = None
        try:
            files, _tb, _fc, size_map = scanner.scan_files_fast(path, True)
            copy_files = [f for f in files if not _is_dit_output(f, name)]
            nbytes = sum(size_map.get(f, 0) for f in copy_files)
            nfiles = len(copy_files)
        except Exception as e:
            error = str(e)
            nbytes = None

        sealed = _find_manifest(path, name) is not None
        if not sealed:
            unsealed += 1
        tgt = os.path.join(backup_dest, f"{name}_BACKUP1")
        dirs.append({
            "name": name,
            "path": path,
            "bytes": nbytes,
            "files": nfiles,
            "sealed": sealed,
            "target_exists": os.path.isdir(tgt) and bool(os.listdir(tgt)),
            "error": error,
        })
        if nbytes:
            total_bytes += nbytes
            total_files += nfiles

    free_kb = disk_utils.get_dest_free_kb(backup_dest) \
        if os.path.isdir(backup_dest) else 0
    free_bytes = free_kb * 1024
    return {
        "dirs": dirs,
        "total_bytes": total_bytes,
        "total_files": total_files,
        "unsealed_count": unsealed,
        "target": {
            "dest": backup_dest,
            "free_bytes": free_bytes,
            "free_human": disk_utils._human_size(free_bytes),
            "enough": free_bytes >= total_bytes * 1.1,
        },
    }


def _plan_matches(plan, tasks):
    """The plan is for display only, but it must match the current dirs; otherwise regenerate.

    Return False on mismatch; the caller rescans and returns a new plan (self-healing, no error).
    """
    if not isinstance(plan, dict):
        return False
    dirs = plan.get("dirs")
    if not isinstance(dirs, list) or len(dirs) != len(tasks):
        return False
    for item, path in zip(dirs, tasks):
        if not isinstance(item, dict) or item.get("path") != path:
            return False
        b = item.get("bytes")
        if b is not None and (not isinstance(b, int) or b < 0):
            return False
    total = plan.get("total_bytes")
    return isinstance(total, int) and total >= 0


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------
@phase2_bp.route('/api/resume_phase2', methods=['POST'])
def api_resume_phase2():
    """Resume a Phase 2 distribution. A seal is no longer required."""
    data = request.get_json() or {}
    slot = data.get('slot')
    first_target = disk_utils.clean_path(data.get('first_target', ''))
    backup_dest = disk_utils.clean_path(data.get('backup_dest', ''))

    if not _validate_slot(slot):
        return jsonify({"error": "Invalid slot"}), 400
    if not first_target or not backup_dest:
        return jsonify({"error": "Missing required parameters"}), 400

    name = _source_name(first_target)
    # Historical backups may be _BACKUP1, _BACKUP2, ...; find the one with unfinished state,
    # otherwise _BACKUP2 created by an older rename can never resume.
    backup_name = None
    backup_target = None
    resume_state = None
    for candidate in _backup_targets(backup_dest, name):
        st = resume_utils.load_backup_state(candidate)
        if st:
            backup_name = os.path.basename(candidate)
            backup_target = candidate
            resume_state = st
            break
    if not resume_state:
        return jsonify({"error": "No resumable Phase 2 job found"}), 404

    manifest = _find_manifest(first_target, name)

    job_id = state.create_job(slot, first_target, backup_dest, name, True)
    state.update_task(job_id, slot, phase1_complete=True,
                      phase1={"first_target": first_target,
                              "manifest": manifest or "",
                              "report": ""})

    return _start_phase2_thread(
        job_id, slot, first_target, backup_dest, backup_name, None,
        resume_state=resume_state,
        manifest=manifest,
    )


# ---------------------------------------------------------------------------
# Start the thread
# ---------------------------------------------------------------------------
def record_target(job_id, slot, backup_dest, backup_name):
    """Record a completed backup target on this slot for the frontend's completed-targets list."""
    info = {
        "name": backup_name,
        "dest": backup_dest,
        "target": os.path.join(backup_dest, backup_name),
    }
    with state.jobs_lock:
        job = state.jobs.get(job_id)
        if not job:
            return
        task = job["tasks"].get(slot)
        if task is None:
            return
        targets = task.setdefault("phase2_targets", [])
        if not any(t.get("target") == info["target"] for t in targets):
            targets.append(info)


def _start_phase2_thread(job_id, slot, first_target, backup_dest,
                         backup_name, task=None, resume_state=None,
                         manifest=None):
    """Start the Phase 2 worker thread (single directory)."""
    backup_target = os.path.join(backup_dest, backup_name)
    if not state.claim_phase2_target(backup_target):
        # Mode 1 has already set phase2_running=True before calling this function.
        # It must be reset here, or the slot stays stuck in "Phase 2 is already running".
        # It can only be unlocked by creating a new job.
        state.update_task(job_id, slot, phase2_running=False)
        return jsonify({
            "error": f"This backup target is already being distributed: {backup_target}"
        }), 409

    backup_volume_uuid = disk_utils.get_volume_uuid(backup_dest)
    backup_device_id = disk_utils.get_device_id(backup_dest)

    def _run():
        with Caffeinate(log_func=lambda m: log.write(job_id, slot, m)):
            try:
                outcome = phase2_distribute(
                    job_id, slot, first_target, manifest,
                    backup_dest, backup_name,
                    resume_state=resume_state,
                    backup_volume_uuid=backup_volume_uuid,
                    backup_device_id=backup_device_id,
                )
                # Must compare with == rather than truthiness: RESULT_SKIPPED is also a non-empty string
                if outcome == RESULT_SUCCESS:
                    record_target(job_id, slot, backup_dest, backup_name)
            except Exception as e:
                log.write(job_id, slot, f"💥 Phase 2 thread error: {e}")
            finally:
                cancel.clear(job_id)
                state.update_task(job_id, slot, phase2_running=False)
                state.release_phase2_target(backup_target)

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    return jsonify({"job_id": job_id, "slot": slot, "backup_name": backup_name})
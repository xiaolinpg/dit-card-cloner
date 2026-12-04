"""
Phase 1 routes: start, resume, status queries.
"""

import os
import threading
from flask import Blueprint, jsonify, request

from .. import state, log
from .. import disk as disk_utils
from .. import resume as resume_utils
from ..phase1 import phase1_clone, phase1_resume

phase1_bp = Blueprint('phase1', __name__)


@phase1_bp.route('/api/start_phase1', methods=['POST'])
def api_start_phase1():
    """Start Phase 1 for a single slot. Returns a resume prompt when an unfinished job is found."""
    data = request.get_json()
    slot = data.get('slot')
    src = disk_utils.clean_path(data.get('src', ''))
    dest = disk_utils.clean_path(data.get('dest', ''))
    name_ok, name, name_err = disk_utils.validate_name(data.get('name', ''))
    filter_junk = data.get('filter_junk', True)
    force_new = data.get('force_new', False)

    if not slot or slot not in ("1", "2", "3"):
        return jsonify({"error": "Invalid slot number"}), 400
    if not src or not dest:
        return jsonify({"error": "Required fields are missing"}), 400
    if not name_ok:
        return jsonify({"error": name_err}), 400

    first_target = os.path.join(dest, name)

    # Force new: delete the existing job state
    if force_new and resume_utils.has_job_state(first_target):
        resume_utils.remove(first_target)

    # Check whether an unfinished job state exists
    if not force_new and resume_utils.has_job_state(first_target):
        job_state = resume_utils.load(first_target)
        if job_state and job_state.get("phase") == "phase1":
            check = resume_utils.check_devices(job_state, src, first_target)
            return jsonify({
                "resume": True,
                "phase": "phase1",
                "job_state": resume_utils._resumable_summary(job_state, first_target),
                "device_status": check["status"],
                "message": _resume_message(check["status"]),
            }), 200

    # ---- Device conflict detection (same-name volumes / same card at a
    # different mount point) ----
    # A common accident on set: two cards are both named Untitled, mounted as
    # /Volumes/Untitled and /Volumes/Untitled 1, both slots get pointed at the
    # same card, and the other card is never backed up even though two copies
    # seem to exist. This compares whole-disk id + volume UUID + device id, so
    # the same card is recognized even at a different path.
    src_identity = disk_utils.get_volume_identity(src)
    vol_uuid = src_identity.get("volume_uuid")
    dev_id = src_identity.get("disk_id")

    conflict_slot = _find_conflicting_slot(slot, src_identity)
    if conflict_slot:
        return jsonify({
            "error": f"This storage card is already in use by slot {conflict_slot}"
                     f" (the same physical volume, possibly a same-named volume; check that you picked the other card)"
        }), 409

    target_conflict = _find_target_conflict(slot, first_target)
    if target_conflict:
        return jsonify({
            "error": f"The target directory is already in use by slot {target_conflict}"
                     f" ({first_target}); choose a different name or target directory"
        }), 409

    job_id = state.create_job(slot, src, dest, name, filter_junk,
                              src_device_id=dev_id, src_volume_uuid=vol_uuid)
    # Record the whole-disk id so other slots can detect conflicts
    state.record_source_identity(job_id, slot, src_identity)

    def _run():
        try:
            phase1_clone(job_id, slot, src, dest, name, filter_junk,
                         src_volume_uuid=vol_uuid, src_device_id=dev_id,
                         dest_volume_uuid=disk_utils.get_volume_uuid(dest),
                         dest_device_id=disk_utils.get_device_id(dest))
        except Exception as e:
            log.write(job_id, slot, f"💥 Phase1 thread error: {e}")
            state.update_task(job_id, slot, status='error',
                              message=f"Thread error: {e}")

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    return jsonify({"job_id": job_id, "slot": slot})


@phase1_bp.route('/api/resume_phase1', methods=['POST'])
def api_resume_phase1():
    """Continue Phase 1."""
    data = request.get_json()
    slot = data.get('slot')
    src = disk_utils.clean_path(data.get('src', ''))
    dest = disk_utils.clean_path(data.get('dest', ''))
    name_ok, name, name_err = disk_utils.validate_name(data.get('name', ''))

    if not slot or slot not in ("1", "2", "3"):
        return jsonify({"error": "Invalid slot number"}), 400
    if not src or not dest:
        return jsonify({"error": "Required fields are missing"}), 400
    if not name_ok:
        return jsonify({"error": name_err}), 400

    first_target = os.path.join(dest, name)
    job_state = resume_utils.load(first_target)
    if not job_state:
        return jsonify({"error": "No resumable job found"}), 404
    if job_state.get("phase") != "phase1":
        return jsonify({"error": "This job is not Phase 1"}), 400

    check = resume_utils.check_devices(job_state, src, first_target)
    if check["status"] != "resumable":
        return jsonify({
            "error": _resume_message(check["status"]),
            "device_status": check["status"],
        }), 409

    # Resume must run the conflict detection too: otherwise, while slot 1 is
    # using some card / target directory, slot 2 could "resume" with the same
    # card / directory unchecked, causing concurrent writes and a job_state
    # overwrite.
    src_identity = disk_utils.get_volume_identity(src)
    conflict_slot = _find_conflicting_slot(slot, src_identity)
    if conflict_slot:
        return jsonify({
            "error": f"This storage card is already in use by slot {conflict_slot}"
                     f" (the same physical volume, possibly a same-named volume)"
        }), 409
    target_conflict = _find_target_conflict(slot, first_target)
    if target_conflict:
        return jsonify({
            "error": f"The target directory is already in use by slot {target_conflict} ({first_target})"
        }), 409

    filter_junk = job_state.get("filter_junk", True)
    job_id = state.create_job(slot, src, dest, name, filter_junk,
                              src_device_id=job_state.get("source", {}).get("device_id"),
                              src_volume_uuid=job_state.get("source", {}).get("volume_uuid"))

    def _run():
        try:
            phase1_resume(job_id, slot, src, dest, name, job_state)
        except Exception as e:
            log.write(job_id, slot, f"💥 Phase1 resume thread error: {e}")
            state.update_task(job_id, slot, status='error',
                              message=f"Resume thread error: {e}")

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    return jsonify({"job_id": job_id, "slot": slot})


@phase1_bp.route('/api/check_resume', methods=['POST'])
def api_check_resume():
    """Check whether the given path has a resumable job, and its device state."""
    data = request.get_json()
    first_target = disk_utils.clean_path(data.get('first_target', ''))
    current_source = disk_utils.clean_path(data.get('current_source', ''))

    if not first_target or not os.path.isdir(first_target):
        return jsonify({"error": "Invalid path"}), 400

    job_state = resume_utils.load(first_target)
    if not job_state:
        return jsonify({"resumable": False})

    check = resume_utils.check_devices(job_state, current_source, first_target)
    summary = resume_utils._resumable_summary(job_state, first_target)
    return jsonify({
        "resumable": check["status"] == "resumable",
        "device_status": check["status"],
        "message": _resume_message(check["status"]),
        "job_state": summary,
    })


@phase1_bp.route('/api/resumable_tasks', methods=['GET'])
def api_resumable_tasks():
    """Get all resumable jobs."""
    tasks = resume_utils.find_resumable_tasks()
    return jsonify({"tasks": tasks})


def _resume_message(status):
    """Return the hint text for a device status."""
    messages = {
        "resumable": "Devices are ready. You can resume.",
        "source_disconnected": "The source card is not connected. Reconnect it and try again.",
        "target_disconnected": "The first target is not connected. Reconnect it and try again.",
        "both_disconnected": "Neither the source card nor the target drive is connected. Check both.",
        "source_mismatch": "The source card's volume UUID does not match the one recorded. Check that you have the same card.",
        "target_mismatch": "The target's volume UUID does not match the one recorded. Check that you have the same drive.",
        "both_mismatch": "Neither the source card nor the target drive matches what was recorded. Check both.",
    }
    return messages.get(status, "Unexpected device status")


def _find_target_conflict(slot, first_target):
    """Find another running slot that already claims the same target directory.

    When two slots use different cards but the same dest+name, they write to the
    same first_target and the same job_state; the fresh "non-empty check" can
    pass for both inside the concurrency window.
    """
    if not first_target:
        return None
    try:
        want = os.path.realpath(first_target)
    except OSError:
        return None
    with state.jobs_lock:
        for jid, job in list(state.jobs.items()):
            for sid, task in job["tasks"].items():
                if sid == slot:
                    continue
                task_status = task.get("status", "")
                if task_status in ("error", "phase1_complete", "skipped",
                                   "waiting", "success"):
                    continue
                existing = task.get("phase1", {}).get("first_target")
                if not existing:
                    continue
                try:
                    if os.path.realpath(existing) == want:
                        return sid
                except OSError:
                    continue
    return None


def _find_conflicting_slot(slot, src_identity):
    """Find a slot among the running jobs that uses the same physical volume.

    Returns the conflicting slot number (a string) or None. Finished slots are
    not compared because the same card is reused repeatedly on set.
    """
    if not src_identity:
        return None
    with state.jobs_lock:
        for jid, job in list(state.jobs.items()):
            for sid, task in job["tasks"].items():
                if sid == slot:
                    continue
                task_status = task.get("status", "")
                if task_status in ("error", "phase1_complete", "skipped"):
                    continue
                existing = task.get("phase1", {}).get("src_identity")
                if existing and disk_utils.same_physical_volume(
                        src_identity, existing):
                    return sid
                # Compatibility with old jobs: only the uuid was stored
                existing_uuid = task.get("phase1", {}).get("src_volume_uuid")
                if (existing_uuid and src_identity.get("volume_uuid")
                        and existing_uuid == src_identity["volume_uuid"]):
                    return sid
    return None

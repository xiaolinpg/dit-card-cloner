"""
Common routes: home page, system information, file browsing, SSE stream, file
download.
"""

import os
from flask import (Blueprint, Response, jsonify, request,
                   render_template, send_file, stream_with_context)

from .. import __version__
from .. import cancel
from .. import config
from .. import disk
from .. import state
from ..log import write as log_write

common_bp = Blueprint('common', __name__)


@common_bp.route('/')
def index():
    return render_template('index.html')


@common_bp.route('/api/cancel', methods=['POST'])
def api_cancel():
    """Request a cancel for the job currently running in a slot.

    Cancelling is cooperative: this only creates the flag file, the workers exit
    at their next checkpoint, and the job thread then saves the state and marks
    it cancelled.
    """
    data = request.get_json() or {}
    job_id = data.get('job_id')
    slot = str(data.get('slot', ''))

    if not job_id or slot not in ("1", "2", "3"):
        return jsonify({"error": "Invalid parameters"}), 400

    with state.jobs_lock:
        job = state.jobs.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        task = job["tasks"].get(slot)
        if not task:
            return jsonify({"error": "Slot not found"}), 404
        status = task.get("status")
        if status == config.STATE_CANCELLING:
            return jsonify({"ok": True, "job_id": job_id, "slot": slot,
                            "status": config.STATE_CANCELLING})
        if status not in config.RUNNING_STATES:
            return jsonify({"error": "The job has already finished and can no longer be cancelled"}), 409

    if not cancel.request(job_id):
        return jsonify({"error": "Could not create the cancel flag"}), 500

    state.update_task(job_id, slot, status=config.STATE_CANCELLING,
                      message="Stopping...")
    log_write(job_id, slot, "⏹️ Cancel request received, stopping (files already copied are kept)")
    return jsonify({"ok": True, "job_id": job_id, "slot": slot,
                    "status": config.STATE_CANCELLING})


@common_bp.route('/api/sysinfo')
def api_sysinfo():
    """System information.

    The frontend reads every field returned here, so it must stay in sync with
    templates/index.html; otherwise a frontend exception would skip the
    subsequent initialization (such as loadResumableTasks).
    Note: the project stopped using rsync in v5.0 and copies with native Python
    multiprocessing instead.
    """
    return jsonify({
        "version": __version__,
        "pipeline_mode": True,
        "copy_engine": "multiprocessing",
        "apfs_clone": bool(config.USE_APFS_CLONE),
        "workers_max": config.PIPELINE_WORKERS_MAX,
        "block_size_mb": config.BLOCK_SIZE // 1024 // 1024,
        "prune_dirs": list(config.SYSTEM_EXCLUDES),
    })


@common_bp.route('/api/storage_info')
def api_storage_info():
    path = request.args.get('path', '')
    path = disk.clean_path(path)
    if not path or not os.path.exists(path):
        return jsonify({"error": "Invalid path"}), 400
    info = disk.detect_storage_info(path)
    return jsonify({"path": path, "storage": info})


@common_bp.route('/api/browse')
def api_browse():
    """Open the system folder picker.

    Returns {path, ok, code, error, hint}:
        path   the selected absolute path (null on failure)
        code   ok / cancelled / permission_denied / timeout / unavailable / failed
    The frontend uses this to tell "user cancelled" from "permission denied"
    instead of failing silently.
    """
    prompt = request.args.get('prompt', 'Choose Folder')
    app = request.args.get('app', 'Finder')
    if app not in ("Finder", "System Events"):
        app = "Finder"

    result = disk.browse_macos_folder(prompt, app=app)
    log_write(None, None,
              f"📂 Folder picker returned: {result.get('path')!r} "
              f"(code={result.get('code')}, app={app})")
    return jsonify({
        "path": result.get("path"),
        "ok": result.get("ok", False),
        "code": result.get("code"),
        "error": result.get("error"),
        "hint": result.get("hint"),
    })


@common_bp.route('/api/job_stream/<job_id>')
def api_job_stream(job_id):
    """SSE: push job state to the frontend.

    The optional ?slot=1 subscribes to that slot only; without it the whole job
    is subscribed (used by the global status bar).
    """
    slot = request.args.get('slot') or None

    def generate():
        sub = state.sse_connect(job_id, slot=slot)
        try:
            # Send the full state once immediately
            full = state.get_job(job_id)
            if full:
                yield f"data: {json.dumps(full)}\n\n"
            else:
                yield f"data: {json.dumps({'job_id': job_id})}\n\n"

            while True:
                try:
                    data = sub.queue.get(timeout=30)
                    yield f"data: {json.dumps(data)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        except GeneratorExit:
            pass
        finally:
            state.sse_disconnect(job_id, sub)

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


@common_bp.route('/api/job_status')
def api_job_status():
    """Query job state."""
    job_id = request.args.get('job_id', '')
    if not job_id:
        return jsonify({"error": "Missing job_id"}), 400
    job = state.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@common_bp.route('/api/download_file')
def api_download_file():
    """Download a report file produced by the job."""
    job_id = request.args.get('job_id', '')
    slot = request.args.get('slot', '')
    file_type = request.args.get('type', '')

    with state.jobs_lock:
        job = state.jobs.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        task = job["tasks"].get(slot)
        if not task:
            return jsonify({"error": "Slot not found"}), 404
        phase1 = task.get("phase1", {})
        first_target = phase1.get("first_target", "")
        filepath = None
        if file_type == "manifest":
            filepath = phase1.get("manifest")
        elif file_type == "report":
            filepath = phase1.get("report")

    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "File not found"}), 404

    # Path ownership check: realpath plus a separator boundary comparison is
    # required. A bare startswith would let /Volumes/CARD_evil/x pass the check
    # for /Volumes/CARD, and same-name volumes (Untitled vs Untitled 1) would be
    # misjudged as well.
    if not first_target or not _is_within(filepath, first_target):
        return jsonify({"error": "Not allowed to access this file"}), 403

    return send_file(filepath, as_attachment=True)


def _is_within(path, parent):
    """Whether path is inside the parent directory (symlinks resolved)."""
    try:
        real_p = os.path.realpath(path)
        real_parent = os.path.realpath(parent)
    except OSError:
        return False
    if real_p == real_parent:
        return True
    return real_p.startswith(real_parent.rstrip(os.sep) + os.sep)


@common_bp.route('/api/list_dir')
def api_list_dir():
    """Built-in directory browser: list the subdirectories of a directory.

    Does not depend on AppleScript / Finder automation permission, so it is the
    fallback when the system picker is unavailable.
    When ?path= is omitted, the list of available starting points is returned.
    """
    path = disk.clean_path(request.args.get('path', ''))

    if not path:
        return jsonify({
            "ok": True,
            "path": None,
            "parent": None,
            "entries": [],
            "spots": disk.list_volumes(),
            "error": None,
        })

    result = disk.list_directory(path)
    result["spots"] = disk.list_volumes()
    if not result["ok"]:
        log_write(None, None, f"📂 Failed to list directory: {path} ({result['error']})")
    return jsonify(result)


# json and queue are needed, but only on the SSE path
import json
import queue

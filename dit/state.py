"""
Job state management.
Manages the jobs dict, the SSE event queues, and frontend notification pushes.
"""

import collections
import json
import os
import queue
import threading
import time
import uuid

from . import config
from .log import write as log_write


# ---------------------------------------------------------------------------
# Global state
# ---------------------------------------------------------------------------
jobs = {}
jobs_lock = threading.RLock()
job_queues = {}
last_notify_time = {}
NOTIFY_INTERVAL = 0.5
job_create_time = {}

# ---------------------------------------------------------------------------
# Job management
# ---------------------------------------------------------------------------
def create_job(slot, src, dest, name, filter_junk=True,
               src_device_id=None, src_volume_uuid=None):
    """Create a new job and return its job_id."""
    job_id = str(uuid.uuid4())[:8]

    phase1_meta = {}
    if src_device_id:
        phase1_meta["src_device_id"] = src_device_id
    if src_volume_uuid:
        phase1_meta["src_volume_uuid"] = src_volume_uuid

    with jobs_lock:
        cleanup_old_jobs()
        jobs[job_id] = {
            "overall_status": config.STATE_RUNNING,
            "overall_message": f"Slot {slot} is running...",
            "tasks": {},
        }
        job_create_time[job_id] = time.time()
        for s in ["1", "2", "3"]:
            jobs[job_id]["tasks"][s] = {
                "status": config.STATE_WAITING if s != slot else config.STATE_PENDING,
                "phase": config.STATE_IDLE,
                "message": "Not configured" if s != slot else "Waiting to start...",
                "logs": collections.deque(maxlen=3000),
                "files": {},
                "phase1_complete": False,
                "phase1": dict(phase1_meta),
                "phase2_targets": [],
                "phase2_running": False,
                "name": name if s == slot else "",
            }
            # Record this slot's target directory so other slots can detect
            # conflicts on the target side
            if s == slot:
                jobs[job_id]["tasks"][s]["phase1"]["first_target"] = \
                    os.path.join(dest, name)

    return job_id


def get_job(job_id):
    """Get a copy of the job (safe to serialize)."""
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return None
        return _serialize_job(job)


def record_source_identity(job_id, slot, identity):
    """Record the full identity of a slot's source card so other slots can
    detect conflicts.

    Separate from update_task because identity is a structured dict and must
    not trigger a push.
    """
    if not identity:
        return
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        task = job["tasks"].get(slot)
        if not task:
            return
        task.setdefault("phase1", {})["src_identity"] = dict(identity)


# ---------------------------------------------------------------------------
# Phase 2 target claims (prevent the same backup directory from being started
# twice concurrently)
# ---------------------------------------------------------------------------
phase2_running_targets = set()


def claim_phase2_target(backup_target):
    """Try to claim a backup target directory. Returns False if already claimed."""
    key = os.path.realpath(backup_target)
    with jobs_lock:
        if key in phase2_running_targets:
            return False
        phase2_running_targets.add(key)
        return True


def release_phase2_target(backup_target):
    key = os.path.realpath(backup_target)
    with jobs_lock:
        phase2_running_targets.discard(key)


def update_task(job_id, slot=None, status=None, phase=None, message=None,
                phase1_complete=None, phase1=None, phase2_running=None,
                progress=None):
    """Update task state. slot=None updates the overall state."""
    force = False
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        if slot is None:
            if status is not None:
                job["overall_status"] = status
                if status in config.CRITICAL_STATES:
                    force = True
            if message is not None:
                job["overall_message"] = message
        else:
            if slot not in job["tasks"]:
                return
            task = job["tasks"][slot]
            if status is not None:
                task["status"] = status
                if status in config.CRITICAL_STATES:
                    force = True
            if phase is not None:
                task["phase"] = phase
            if message is not None:
                task["message"] = message
            if phase1_complete is not None:
                task["phase1_complete"] = phase1_complete
            if phase1 is not None:
                task["phase1"] = phase1
            if phase2_running is not None:
                task["phase2_running"] = phase2_running
            if progress is not None:
                task["progress"] = progress

    notify_job_update(job_id, force=force)


def _serialize_job(job):
    """Convert a job into a JSON-serializable structure."""
    result = {
        "overall_status": job["overall_status"],
        "overall_message": job["overall_message"],
        "tasks": {},
    }
    for sid, task in job["tasks"].items():
        result["tasks"][sid] = {
            "status": task["status"],
            "phase": task["phase"],
            "message": task["message"],
            "phase1_complete": task.get("phase1_complete", False),
            "phase1": task.get("phase1", {}),
            "phase2_targets": task.get("phase2_targets", []),
            "name": task.get("name", ""),
            "progress": task.get("progress"),
            "logs": list(task["logs"])[-50:],
        }
    return result


# ---------------------------------------------------------------------------
# SSE (Server-Sent Events)
# ---------------------------------------------------------------------------
class SseSubscriber:
    """One SSE subscriber.

    A slot of None means subscribing to the whole job (all slots); otherwise
    only that slot's data is delivered. The frontend opens one SSE connection
    per slot; without per-slot filtering, the logs of one slot would be
    broadcast to every connection of the same job, causing cross-talk and
    wasted bandwidth.
    """

    __slots__ = ("queue", "slot")

    def __init__(self, slot=None):
        self.queue = queue.Queue(maxsize=200)
        self.slot = slot

    def accepts(self, slot):
        """Whether a message for slot should be received.

        A slot of None means an overall broadcast (such as an overall_status
        change or a full job snapshot) and every subscriber should receive it;
        otherwise it is only delivered to subscribers of the same slot.
        """
        if slot is None:
            return True
        return self.slot is None or self.slot == slot


def sse_connect(job_id, slot=None):
    """SSE client connect, returns the subscription object. slot=None subscribes to the whole job."""
    sub = SseSubscriber(slot)
    with jobs_lock:
        if job_id not in job_queues:
            job_queues[job_id] = []
        job_queues[job_id].append(sub)
    return sub


def sse_disconnect(job_id, sub):
    """SSE client disconnect, clean up the subscription."""
    with jobs_lock:
        if job_id in job_queues:
            try:
                job_queues[job_id].remove(sub)
            except ValueError:
                pass


def _broadcast(job_id, data, slot=None):
    """Deliver data to the subscribers that accept slot; subscribers whose
    delivery fails are removed.

    When data is a dict each subscriber gets its own shallow copy, so several
    queues never share the same object.
    """
    with jobs_lock:
        subs = list(job_queues.get(job_id, []))
    dead = []
    for sub in subs:
        if not sub.accepts(slot):
            continue
        try:
            sub.queue.put_nowait(data)
        except queue.Full:
            dead.append(sub)
    if dead:
        with jobs_lock:
            lst = job_queues.get(job_id, [])
            for sub in dead:
                try:
                    lst.remove(sub)
                except ValueError:
                    pass


def notify_job_update(job_id, force=False, delta=None):
    """Push a state update to all SSE clients of the job."""
    now = time.time()
    last_time = last_notify_time.get(job_id, 0)
    if not force and now - last_time < NOTIFY_INTERVAL:
        return
    last_notify_time[job_id] = now

    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        if delta:
            data = {
                "job_id": job_id,
                "overall_status": job["overall_status"],
                "overall_message": job["overall_message"],
                "delta": delta,
            }
        else:
            data = _serialize_job(job)
            data["job_id"] = job_id

    # The overall state goes to every subscriber (including the global status bar)
    _broadcast(job_id, data, slot=None)


def push_log_to_sse(job_id, slot, log_message):
    """Log system callback: push a log line to the frontend.
    The line is appended to the in-memory task["logs"] first, then the whole
    logs list is read and sent.
    """
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        task = job["tasks"].get(slot)
        if not task:
            return
        # Append to the in-memory log queue (deque)
        task["logs"].append(log_message)
        # Build a message compatible with updateSlotUI (including the tasks field)
        task_data = {}
        for key in ("status", "message", "logs", "phase", "phase1_complete",
                     "phase2_running", "phase2_targets", "files", "name",
                     "phase1", "progress"):
            val = task.get(key)
            if val is not None:
                if isinstance(val, collections.deque):
                    # Push only the newest 200 lines: sending the full
                    # deque(3000) on every log line would cause O(n^2) SSE
                    # traffic; the frontend only shows the newest lines, so
                    # truncation has no visible effect.
                    task_data[key] = list(val)[-200:]
                else:
                    task_data[key] = val
        data = {
            "job_id": job_id,
            "overall_status": job["overall_status"],
            "overall_message": job["overall_message"],
            "tasks": {slot: task_data},
            "slot": slot,
        }

    # Only push to connections subscribed to this slot (or to the whole job),
    # to avoid cross-slot mixing
    _broadcast(job_id, data, slot=slot)


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------
def cleanup_old_jobs(max_age_hours=24, completed_idle_minutes=60):
    """Remove expired jobs. Running jobs are never removed (their threads are
    still writing; deleting them would lose the task from the UI)."""
    now = time.time()
    expired = []
    active = {
        config.STATE_PENDING, config.STATE_PHASE1_CHECKING,
        config.STATE_PHASE1_SYNCING, config.STATE_PHASE1_HASHING,
        config.STATE_PHASE2_DISTRIBUTING, config.STATE_PHASE2_COPYING,
        config.STATE_PHASE2_VERIFYING, config.STATE_PHASE2_LOGGING,
        config.STATE_RUNNING, config.STATE_RESUMING,
    }
    with jobs_lock:
        for jid, ctime in list(job_create_time.items()):
            age_hours = (now - ctime) / 3600
            if age_hours <= max_age_hours:
                continue
            job = jobs.get(jid)
            if job and any(t.get("status") in active
                           for t in job["tasks"].values()):
                continue   # still running, keep it
            expired.append(jid)

        for jid in expired:
            jobs.pop(jid, None)
            job_create_time.pop(jid, None)
            job_queues.pop(jid, None)
            last_notify_time.pop(jid, None)

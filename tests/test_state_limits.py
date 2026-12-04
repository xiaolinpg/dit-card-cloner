"""
state.py regression (F12/F13):
- SSE log payload truncation (no longer pushing the full 3000-line deque with every log)
- cleanup_old_jobs does not clean up running jobs
"""

import time

import pytest

from dit import config, state


@pytest.fixture(autouse=True)
def clean_state():
    with state.jobs_lock:
        state.jobs.clear()
        state.job_queues.clear()
        state.last_notify_time.clear()
        state.job_create_time.clear()
    yield
    with state.jobs_lock:
        state.jobs.clear()
        state.job_queues.clear()
        state.last_notify_time.clear()
        state.job_create_time.clear()


class TestSseLogCap:
    def test_push_payload_capped(self):
        jid = state.create_job("1", "/s", "/d", "T", True)
        sub = state.sse_connect(jid, slot="1")
        last = None
        for i in range(300):
            state.push_log_to_sse(jid, "1", f"line {i}")
            # Consume promptly so a full queue does not mark the subscriber as dead
            if i % 50 == 0:
                while not sub.queue.empty():
                    last = sub.queue.get_nowait()
        while not sub.queue.empty():
            last = sub.queue.get_nowait()
        assert last is not None
        logs = last["tasks"]["1"]["logs"]
        assert len(logs) <= 200, f"SSE payload was not truncated: {len(logs)}"
        assert logs[-1] == "line 299"


class TestCleanupProtectsRunning:
    def _age(self, jid, hours):
        state.job_create_time[jid] = time.time() - hours * 3600

    def test_running_job_not_cleaned(self):
        jid = state.create_job("1", "/s", "/d", "T", True)
        state.update_task(jid, "1", status=config.STATE_PHASE1_SYNCING)
        self._age(jid, 48)
        state.cleanup_old_jobs()
        assert jid in state.jobs, "a running job was wrongly cleaned up"

    def test_terminal_old_job_cleaned(self):
        jid = state.create_job("1", "/s", "/d", "T", True)
        state.update_task(jid, "1", status=config.STATE_SUCCESS)
        self._age(jid, 48)
        state.cleanup_old_jobs()
        assert jid not in state.jobs

    def test_recent_job_not_cleaned(self):
        jid = state.create_job("1", "/s", "/d", "T", True)
        state.update_task(jid, "1", status=config.STATE_SUCCESS)
        state.cleanup_old_jobs()
        assert jid in state.jobs
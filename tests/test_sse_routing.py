"""
state.py tests: SSE subscriptions filtered by slot.

The frontend opens one SSE connection per slot. Without slot filtering on
the server, one slot's log is broadcast to every connection on the same
job (cross-talk plus wasted bandwidth).
"""

import pytest

from dit import state


@pytest.fixture(autouse=True)
def clean_state():
    """Clear global state before each test to keep them isolated."""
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


def _drain(sub):
    out = []
    while not sub.queue.empty():
        out.append(sub.queue.get_nowait())
    return out


def _kind(data):
    """Tell "slot log" messages apart from "whole-job state" messages."""
    if "tasks" in data and "slot" in data:
        return "log", data["slot"]
    return "full", None


class TestSubscriberFiltering:
    def test_accepts_own_slot(self):
        sub = state.SseSubscriber("1")
        assert sub.accepts("1") is True

    def test_rejects_other_slot(self):
        sub = state.SseSubscriber("1")
        assert sub.accepts("2") is False

    def test_accepts_global_broadcast(self):
        """Whole-job state broadcasts (slot=None) must reach every subscriber."""
        sub = state.SseSubscriber("1")
        assert sub.accepts(None) is True

    def test_global_subscriber_accepts_everything(self):
        sub = state.SseSubscriber(None)
        assert sub.accepts("1") is True
        assert sub.accepts("2") is True
        assert sub.accepts(None) is True


class TestLogRouting:
    def test_log_only_reaches_matching_slot(self):
        job_id = state.create_job("1", "/s", "/d", "T", True)
        sub1 = state.sse_connect(job_id, slot="1")
        sub2 = state.sse_connect(job_id, slot="2")

        state.push_log_to_sse(job_id, "2", "log from slot 2")

        assert _drain(sub1) == [], "slot 1 must not receive slot 2\"s log"
        got = _drain(sub2)
        assert len(got) == 1
        assert _kind(got[0]) == ("log", "2")

    def test_log_reaches_global_subscriber(self):
        job_id = state.create_job("1", "/s", "/d", "T", True)
        sub_all = state.sse_connect(job_id)  # subscribe to the whole job

        state.push_log_to_sse(job_id, "1", "log")

        got = _drain(sub_all)
        assert len(got) == 1
        assert _kind(got[0]) == ("log", "1")

    def test_no_crosstalk_between_three_slots(self):
        job_id = state.create_job("1", "/s", "/d", "T", True)
        subs = {s: state.sse_connect(job_id, slot=s) for s in ("1", "2", "3")}

        state.push_log_to_sse(job_id, "2", "belongs to slot 2 only")

        assert _drain(subs["1"]) == []
        assert len(_drain(subs["2"])) == 1
        assert _drain(subs["3"]) == []

    def test_log_payload_contains_single_slot(self):
        job_id = state.create_job("1", "/s", "/d", "T", True)
        sub = state.sse_connect(job_id, slot="1")
        state.push_log_to_sse(job_id, "1", "x")

        data = _drain(sub)[0]
        assert list(data["tasks"].keys()) == ["1"]
        assert data["slot"] == "1"


class TestNotifyJobUpdate:
    def test_full_state_reaches_slot_subscribers(self):
        """Whole-job state broadcasts must reach slot subscribers, or the global status bar never updates."""
        job_id = state.create_job("1", "/s", "/d", "T", True)
        sub1 = state.sse_connect(job_id, slot="1")
        sub2 = state.sse_connect(job_id, slot="2")

        state.notify_job_update(job_id, force=True)

        for sub in (sub1, sub2):
            got = _drain(sub)
            assert len(got) == 1, "whole-job state did not reach slot subscribers"
            assert _kind(got[0]) == ("full", None)

    def test_throttle_suppresses_non_forced(self):
        job_id = state.create_job("1", "/s", "/d", "T", True)
        sub = state.sse_connect(job_id, slot="1")

        state.notify_job_update(job_id, force=True)
        _drain(sub)
        state.notify_job_update(job_id, force=False)  # should be throttled within 0.5s

        assert _drain(sub) == []


class TestDisconnect:
    def test_disconnect_stops_delivery(self):
        job_id = state.create_job("1", "/s", "/d", "T", True)
        sub = state.sse_connect(job_id, slot="1")
        state.sse_disconnect(job_id, sub)

        state.push_log_to_sse(job_id, "1", "x")
        assert _drain(sub) == []

    def test_disconnect_unknown_is_safe(self):
        job_id = state.create_job("1", "/s", "/d", "T", True)
        sub = state.SseSubscriber("1")
        state.sse_disconnect(job_id, sub)  # must not raise even when unregistered
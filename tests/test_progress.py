"""
Live progress while a large file is being copied (v0.10.2).

Progress travels through task["progress"] and is pushed over SSE; nothing is
written to the log and no sidecar file is created. The parent process stats
the target file directly and counts the in-flight bytes toward the percentage.
"""

import multiprocessing as mp
import os
import shutil
import tempfile
from unittest import mock

import pytest

from dit import config, copy_pipeline, state
from dit.copy_pipeline import (_publish_progress, _sample_pending_bytes,
                               copy_files_parallel)


DEST_INFO = {"type": "hdd", "bus": "usb", "filesystem": "apfs"}


@pytest.fixture(autouse=True)
def clean_state():
    with state.jobs_lock:
        state.jobs.clear()
        state.job_queues.clear()
        state.phase2_running_targets.clear()
    yield
    with state.jobs_lock:
        state.jobs.clear()
        state.job_queues.clear()
        state.phase2_running_targets.clear()


def _layout():
    base = tempfile.mkdtemp()
    src = os.path.join(base, "src")
    dst = os.path.join(base, "dst")
    os.makedirs(src)
    os.makedirs(dst)
    return base, src, dst


class _SeqIt:
    def __init__(self, items):
        self.items = list(items)

    def next(self, timeout=None):
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _FakePool:
    def __init__(self, it):
        self._it = it

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def imap_unordered(self, fn, tasks):
        return self._it

    def terminate(self):
        pass


class _FakeCtx:
    def __init__(self, it):
        self._it = it

    def Pool(self, processes=None):
        return _FakePool(self._it)


class TestSamplePendingBytes:
    def test_sums_only_unfinished_and_returns_largest(self):
        base, src, dst = _layout()
        try:
            with open(os.path.join(dst, "a.mxf"), "wb") as f:
                f.write(b"x" * 100)
            with open(os.path.join(dst, "b.mxf"), "wb") as f:
                f.write(b"y" * 300)
            total, cur, size = _sample_pending_bytes(
                dst, ["a.mxf", "b.mxf", "missing.mxf"], {"b.mxf"})
            assert total == 100, "completed files must not be counted"
            assert cur == "a.mxf"
            assert size == 100
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_all_done(self):
        base, src, dst = _layout()
        try:
            assert _sample_pending_bytes(dst, ["a.mxf"], {"a.mxf"}) == \
                (0, None, 0)
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestStateProgress:
    def test_update_task_stores_and_serializes(self):
        jid = state.create_job("1", "/s", "/d", "T", True)
        prog = {"done": 3, "total": 62, "bytes_done": 100, "bytes_total": 200}
        state.update_task(jid, "1", progress=prog)
        assert state.get_job(jid)["tasks"]["1"]["progress"] == prog

        with state.jobs_lock:
            data = state._serialize_job(state.jobs[jid])
        assert data["tasks"]["1"]["progress"] == prog, \
            "SSE serialization is whitelist-based, so it must include progress"

    def test_publish_progress_writes_fields(self):
        jid = state.create_job("1", "/s", "/d", "T", True)
        _publish_progress(jid, "1", 3, 62, 12750000000, 59300000000,
                          91.2, 520, "a.mxf", 3435973836, 8697308774)
        p = state.get_job(jid)["tasks"]["1"]["progress"]
        assert p["done"] == 3 and p["total"] == 62
        assert p["bytes_done"] == 12750000000
        assert p["speed"] == 91.2
        assert p["eta"] == 520
        assert p["current"] == "a.mxf"
        assert p["current_total"] == 8697308774


class TestTimeoutPublishesInflight:
    def test_publishes_bytes_without_any_completion(self):
        base, src, dst = _layout()
        try:
            with open(os.path.join(dst, "big.mxf"), "wb") as f:
                f.truncate(50 * 1024 * 1024)
            it = _SeqIt([mp.TimeoutError(), StopIteration()])
            calls = []
            with mock.patch.object(copy_pipeline, "PROGRESS_INTERVAL", 0), \
                 mock.patch.object(copy_pipeline, "_publish_progress",
                                   side_effect=lambda *a, **k: calls.append(a)), \
                 mock.patch.object(copy_pipeline.mp, "get_context",
                                   return_value=_FakeCtx(it)):
                copy_files_parallel(
                    "j", "1", src, dst, ["big.mxf"],
                    {"big.mxf": 200 * 1024 * 1024}, DEST_INFO,
                    cancel_path=os.path.join(base, "no.flag"),
                )
            # Timeout publishes after the initial zero publish should include the 50MB in flight
            assert any(a[4] == 50 * 1024 * 1024 for a in calls), \
                f"in-flight bytes should be published even with no completion event: {[a[4] for a in calls]}"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_start_publishes_zero(self):
        base, src, dst = _layout()
        try:
            it = _SeqIt([StopIteration()])
            calls = []
            with mock.patch.object(copy_pipeline, "PROGRESS_INTERVAL", 0), \
                 mock.patch.object(copy_pipeline, "_publish_progress",
                                   side_effect=lambda *a, **k: calls.append(a)), \
                 mock.patch.object(copy_pipeline.mp, "get_context",
                                   return_value=_FakeCtx(it)):
                copy_files_parallel(
                    "j", "1", src, dst, ["a.mxf"], {"a.mxf": 10}, DEST_INFO)
            assert calls[0][2] == 0 and calls[0][4] == 0, \
                "each directory should first publish a zeroed progress record"
        finally:
            shutil.rmtree(base, ignore_errors=True)


class _GrowIt:
    """Appends bytes to the target file on each call, then reports a timeout."""

    def __init__(self, path, times):
        self.path = path
        self.times = times
        self.n = 0

    def next(self, timeout=None):
        if self.n >= self.times:
            raise StopIteration()
        self.n += 1
        with open(self.path, "ab") as f:
            f.write(b"x" * (1024 * 1024))
        raise mp.TimeoutError()


class TestStallDetection:
    def test_bytes_growth_resets_stall(self):
        base, src, dst = _layout()
        try:
            path = os.path.join(dst, "big.mxf")
            open(path, "wb").close()
            it = _GrowIt(path, times=4)
            with mock.patch.object(config, "POOL_TASK_TIMEOUT", 0.001), \
                 mock.patch.object(config, "POOL_STALL_TIMEOUTS", 2), \
                 mock.patch.object(copy_pipeline, "PROGRESS_INTERVAL", 0), \
                 mock.patch.object(copy_pipeline.mp, "get_context",
                                   return_value=_FakeCtx(it)):
                copy_files_parallel(
                    "j", "1", src, dst, ["big.mxf"],
                    {"big.mxf": 200 * 1024 * 1024}, DEST_INFO,
                    cancel_path=os.path.join(base, "no.flag"),
                )
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_no_growth_still_raises(self):
        base, src, dst = _layout()
        try:
            it = _SeqIt([mp.TimeoutError()])
            with mock.patch.object(config, "POOL_TASK_TIMEOUT", 0.001), \
                 mock.patch.object(config, "POOL_STALL_TIMEOUTS", 2), \
                 mock.patch.object(copy_pipeline, "PROGRESS_INTERVAL", 0), \
                 mock.patch.object(copy_pipeline.mp, "get_context",
                                   return_value=_FakeCtx(it)):
                with pytest.raises(copy_pipeline.CopyFailedError):
                    copy_files_parallel(
                        "j", "1", src, dst, ["big.mxf"],
                        {"big.mxf": 200 * 1024 * 1024}, DEST_INFO,
                        cancel_path=os.path.join(base, "no.flag"),
                    )
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestFrontendProgress:
    def _html(self):
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "templates", "index.html")
        return open(path, encoding="utf-8").read()

    def test_bar_prefers_task_progress(self):
        html = self._html()
        assert "const hasProgress = isCopying && prog && prog.bytes_total > 0;" in html
        assert "let pct = hasProgress ? currentPct : null;" in html
        assert "progressFill.style.width = pct + '%';" in html

    def test_footer_no_duplicate_percentage(self):
        html = self._html()
        # Literal is the Chinese "whole batch" footer text the frontend no longer emits;
        # kept escaped to stay CJK-free (see test_english_only).
        assert "\u6574\u6279 ${overall.pct" not in html
        assert "directory ${overall.index}/${overall.total}" in html

    def test_current_file_in_tooltip_only(self):
        html = self._html()
        assert "progressBar.title" in html
        assert "${humanBytes(prog.current_done)}" in html
        # No second progress bar is added
        assert html.count("class=\"progress-bar\"") == 3

    def test_cancel_dialog_prefers_progress(self):
        html = self._html()
        assert "function lastProgressDetail(logs, progress)" in html
        assert "lastProgressDetail(task && task.logs," in html
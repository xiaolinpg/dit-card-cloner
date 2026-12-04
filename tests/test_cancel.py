"""
Job cancellation (v0.10.0).

Covers: cancel flag, worker chunk checks, parent polling, verification
cancellation, routes, batch interruption, frontend contract.
"""

import os
import shutil
import tempfile
import time
from unittest import mock

import pytest

from dit import cancel, config, state
from dit.app import create_app
from dit.copy_pipeline import (CANCEL_MARK, _copy_and_hash_worker,
                               _copy_file_worker, copy_files_parallel,
                               copy_files_pipeline)
from dit.exceptions import CopyCancelled
from dit.phase1 import _phase1_cancelled
from dit.phase2 import RESULT_CANCELLED, RESULT_SUCCESS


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


@pytest.fixture
def client():
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def _tmp_file(size=1024):
    base = tempfile.mkdtemp()
    src = os.path.join(base, "src")
    dst = os.path.join(base, "dst")
    os.makedirs(src)
    os.makedirs(dst)
    with open(os.path.join(src, "a.mxf"), "wb") as f:
        f.write(b"x" * size)
    return base, src, dst


# ---------------------------------------------------------------------------
# Flag
# ---------------------------------------------------------------------------
class TestCancelFlag:
    def test_request_clear(self):
        jid = "cancel-test-1"
        cancel.clear(jid)
        assert cancel.is_requested(jid) is False
        assert cancel.request(jid) is True
        assert cancel.is_requested(jid) is True
        cancel.clear(jid)
        assert cancel.is_requested(jid) is False

    def test_check_throttles(self):
        jid = "cancel-test-2"
        cancel.clear(jid)
        path = cancel.flag_path(jid)
        hit, _ = cancel.check(path, 0.0)
        assert hit is False
        cancel.request(jid)
        hit, last = cancel.check(path, 0.0)
        assert hit is True
        # A second check at the same instant must be throttled (last was just updated)
        hit2, _ = cancel.check(path, last)
        assert hit2 is False
        cancel.clear(jid)

    def test_empty_path_never_cancels(self):
        assert cancel.check(None, 0.0) == (False, 0.0)
        assert cancel.check("", 0.0) == (False, 0.0)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------
class TestWorkerCancel:
    def test_entry_check_skips_without_touching_dest(self):
        base, src, dst = _tmp_file()
        try:
            flag = os.path.join(base, "flag")
            open(flag, "w").close()
            # The target already holds an old file: cancellation must not delete it (it is not our data)
            old = os.path.join(dst, "a.mxf")
            with open(old, "wb") as f:
                f.write(b"old")

            rel, h, err, method = _copy_and_hash_worker(
                ("a.mxf", src, dst, config.BLOCK_SIZE, False, flag))
            assert err == CANCEL_MARK
            assert method == "cancelled"
            assert os.path.exists(old), "entry-point cancellation must not delete an existing target file"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_mid_copy_cancel_removes_partial(self):
        base, src, dst = _tmp_file(200 * 1024)
        try:
            flag = os.path.join(base, "flag")
            with mock.patch("dit.copy_pipeline.cancel.check",
                            return_value=(True, time.monotonic())):
                rel, h, err, method = _copy_and_hash_worker(
                    ("a.mxf", src, dst, config.BLOCK_SIZE, False, flag))
            assert err == CANCEL_MARK
            assert method == "cancelled"
            assert not os.path.exists(os.path.join(dst, "a.mxf")), \
                "the partial file must be removed"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_phase2_large_file_cancel_removes_partial(self):
        base, src, dst = _tmp_file(200 * 1024)
        try:
            flag = os.path.join(base, "flag")
            with mock.patch.object(config, "CANCEL_CHUNK_THRESHOLD", 0), \
                 mock.patch("dit.copy_pipeline.cancel.check",
                            return_value=(True, time.monotonic())):
                rel, err, size = _copy_file_worker(
                    ("a.mxf", src, dst, flag))
            assert err == CANCEL_MARK
            assert not os.path.exists(os.path.join(dst, "a.mxf"))
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_small_file_uses_copyfile_path(self):
        base, src, dst = _tmp_file(1024)
        try:
            with mock.patch("dit.copy_pipeline.shutil.copyfile") as cp:
                _copy_file_worker(("a.mxf", src, dst, None))
            assert cp.called, "small files must go through shutil.copyfile"
        finally:
            shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# Parent polling
# ---------------------------------------------------------------------------
class _FakeIt:
    def __init__(self, seq):
        self._seq = list(seq)

    def next(self, timeout=None):
        if not self._seq:
            raise StopIteration
        item = self._seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakePool:
    def __init__(self, it):
        self._it = it
        self.terminated = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def imap_unordered(self, fn, tasks):
        return self._it

    def terminate(self):
        self.terminated = True

    def join(self):
        pass


class _FakeCtx:
    def __init__(self, it):
        self._it = it

    def Pool(self, processes=None):
        return _FakePool(self._it)


class TestParentPolling:
    def test_pipeline_raises_on_cancel_mark(self):
        base, src, dst = _tmp_file()
        try:
            it = _FakeIt([("a.mxf", None, CANCEL_MARK, "cancelled")])
            with mock.patch.object(copy_files_pipeline.__globals__["mp"],
                                   "get_context",
                                   return_value=_FakeCtx(it)):
                with pytest.raises(CopyCancelled):
                    copy_files_pipeline(
                        "j", "1", src, dst, ["a.mxf"],
                        {"type": "ssd", "bus": "usb", "filesystem": "apfs"},
                        size_map={"a.mxf": 1}, cancel_path="/tmp/x.flag",
                    )
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_parallel_raises_on_cancel_mark(self):
        base, src, dst = _tmp_file()
        try:
            it = _FakeIt([("a.mxf", CANCEL_MARK, 0)])
            with mock.patch.object(copy_files_parallel.__globals__["mp"],
                                   "get_context",
                                   return_value=_FakeCtx(it)):
                with pytest.raises(CopyCancelled):
                    copy_files_parallel(
                        "j", "1", src, dst, ["a.mxf"], {"a.mxf": 1},
                        {"type": "ssd", "bus": "usb", "filesystem": "apfs"},
                        cancel_path="/tmp/x.flag",
                    )
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestForceStop:
    def test_terminate_after_grace_when_workers_silent(self):
        """When a worker hangs without returning, the pool is terminated after the grace period and cancellation is raised."""
        import multiprocessing as mp
        base, src, dst = _tmp_file()
        try:
            jid = "force-stop"
            cancel.clear(jid)
            cancel.request(jid)

            class _AlwaysTimeout:
                def next(self, timeout=None):
                    raise mp.TimeoutError()

            fake_ctx = _FakeCtx(_AlwaysTimeout())
            with mock.patch.object(config, "CANCEL_GRACE_SECONDS", 0.05), \
                 mock.patch.object(copy_files_parallel.__globals__["mp"],
                                   "get_context", return_value=fake_ctx):
                with pytest.raises(CopyCancelled):
                    copy_files_parallel(
                        jid, "1", src, dst, ["a.mxf"], {"a.mxf": 1},
                        {"type": "hdd", "bus": "usb", "filesystem": "apfs"},
                        cancel_path=cancel.flag_path(jid),
                    )
            cancel.clear(jid)
        finally:
            shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# Verification cancellation
# ---------------------------------------------------------------------------
class TestHashCancel:
    def test_generate_manifest_cancelled(self):
        from dit import hasher
        base = tempfile.mkdtemp()
        try:
            src = os.path.join(base, "src")
            os.makedirs(src)
            with open(os.path.join(src, "a.mxf"), "wb") as f:
                f.write(b"x" * 10)
            out = os.path.join(base, "m.md5")
            with mock.patch("dit.hasher.cancel.check",
                            return_value=(True, time.monotonic())):
                with pytest.raises(CopyCancelled):
                    hasher.generate_manifest(
                        src, True, out, workers=1, cancel_path="/tmp/x.flag")
            assert not os.path.exists(out), "cancellation must not produce a partial manifest"
        finally:
            shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
class TestCancelRoute:
    def _job(self):
        jid = state.create_job("1", "/s", "/d", "T", True)
        state.update_task(jid, "1", status=config.STATE_PHASE1_SYNCING)
        return jid

    def test_cancel_ok(self, client):
        jid = self._job()
        try:
            r = client.post("/api/cancel", json={"job_id": jid, "slot": "1"})
            assert r.status_code == 200
            assert cancel.is_requested(jid) is True
            assert state.get_job(jid)["tasks"]["1"]["status"] == \
                config.STATE_CANCELLING
            # Idempotent
            r2 = client.post("/api/cancel", json={"job_id": jid, "slot": "1"})
            assert r2.status_code == 200
        finally:
            cancel.clear(jid)

    def test_cancel_unknown_job(self, client):
        r = client.post("/api/cancel", json={"job_id": "nope", "slot": "1"})
        assert r.status_code == 404

    def test_cancel_finished_rejected(self, client):
        jid = state.create_job("1", "/s", "/d", "T", True)
        state.update_task(jid, "1", status=config.STATE_SUCCESS)
        r = client.post("/api/cancel", json={"job_id": jid, "slot": "1"})
        assert r.status_code == 409


# ---------------------------------------------------------------------------
# Cancellation cleanup
# ---------------------------------------------------------------------------
class TestPhase1CancelCleanup:
    def test_marks_cancelled_and_saves_paused(self):
        base = tempfile.mkdtemp()
        try:
            ft = os.path.join(base, "GOLD")
            os.makedirs(ft)
            jid = state.create_job("1", "/s", base, "GOLD", True)
            state.update_task(jid, "1", status=config.STATE_PHASE1_SYNCING)
            from dit import resume
            st = resume.new_job_state(jid, "phase1", "/s", base, "GOLD")
            cancel.request(jid)

            logs = []
            _phase1_cancelled(jid, "1", st, ft, logs.append)

            assert state.get_job(jid)["tasks"]["1"]["status"] == \
                config.STATE_CANCELLED
            assert st["state"] == "paused"
            assert st.get("cancel_reason") == "user"
            assert cancel.is_requested(jid) is False, "cleanup must clear the flag"
            saved = resume.load(ft)
            assert saved and saved["state"] == "paused"
        finally:
            shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# Batch interruption
# ---------------------------------------------------------------------------
class TestBatchCancel:
    def test_second_dir_cancelled_stops_batch(self, client):
        base = tempfile.mkdtemp()
        try:
            parent = os.path.join(base, "SRC")
            os.makedirs(parent)
            dirs = []
            for n in ("A", "B", "C"):
                d = os.path.join(parent, n)
                os.makedirs(d)
                with open(os.path.join(d, "f.mxf"), "wb") as f:
                    f.write(b"x")
                dirs.append(d)
            dst = os.path.join(base, "BACKUP")
            os.makedirs(dst)

            calls = []

            def fake(job_id, slot, src, manifest, bdest, bname, **kw):
                name = os.path.basename(src)
                calls.append(name)
                if name == "B":
                    return RESULT_CANCELLED
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                payload = {"slot": "1", "backup_dest": dst, "dirs": dirs}
                first = client.post("/api/start_phase2_batch", json=payload)
                r = client.post("/api/start_phase2_batch",
                                json={**payload,
                                      "plan": first.get_json()["plan"]})
                jid = r.get_json()["job_id"]
                for _ in range(400):
                    st = state.get_job(jid)["tasks"]["1"]["status"]
                    if st in (config.STATE_CANCELLED, config.STATE_SUCCESS,
                              config.STATE_PARTIAL, config.STATE_ERROR):
                        break
                    time.sleep(0.01)

            assert calls == ["A", "B"], f"C must not start after cancellation: {calls}"
            assert state.get_job(jid)["tasks"]["1"]["status"] == \
                config.STATE_CANCELLED
        finally:
            shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# Frontend contract
# ---------------------------------------------------------------------------
class TestFrontendCancel:
    def _html(self):
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "templates", "index.html")
        return open(path, encoding="utf-8").read()

    def test_stop_buttons_in_headers(self):
        html = self._html()
        for n in (1, 2, 3):
            assert f'id="btnStop{n}"' in html
        assert "slot-head-right" in html

    def test_stop_modal_safe_default(self):
        html = self._html()
        assert "Keep running" in html
        assert "Stop job" in html
        assert "keep.focus()" in html, "default focus must be on the safe option"
        assert "if (ev.key === 'Escape') { ev.preventDefault(); close(); }" in html

    def test_stop_states(self):
        html = self._html()
        assert "const STOPPABLE_STATES" in html
        assert "cancelling: { cls: 'badge-running', text: 'Stopping' }" in html
        assert "cancelled: { cls: 'badge-waiting', text: 'Cancelled' }" in html
        assert "'cancelled'" in html.split("const isFinal = [")[1][:300]

    def test_shows_progress_in_modal(self):
        html = self._html()
        assert "lastProgressDetail" in html
        assert "${detail.done} / ${detail.total} files done" in html
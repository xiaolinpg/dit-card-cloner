"""
v0.8.6 batch robustness regression tests.

Covers the defects found in the audit:
1. Target claim lock leak (the variable was reassigned after claiming,
   so finally released a different path)
2. phase2_running stuck when the claim fails
3. "Directory already exists" misreported as a failure
4. Duplicate directories silently backed up only once
5. Wrong batch final status (reported "phase 1 complete")
6. Batch does not record phase2_targets
7. Resume could only find _BACKUP1
"""

import os
import shutil
import tempfile
import time
from unittest import mock

import pytest

from dit import config, state
from dit.app import create_app
from dit.phase2 import (RESULT_CONFLICT, RESULT_FAILED,
                        RESULT_SKIPPED, RESULT_SUCCESS)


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


def _setup(base, names=("A",), files=("f.mxf",)):
    parent = os.path.join(base, "SRC")
    os.makedirs(parent, exist_ok=True)
    srcs = []
    for n in names:
        d = os.path.join(parent, n)
        os.makedirs(d, exist_ok=True)
        for fn in files:
            with open(os.path.join(d, fn), "wb") as f:
                f.write(b"X" * 100)
        srcs.append(d)
    dst = os.path.join(base, "BACKUP")
    os.makedirs(dst, exist_ok=True)
    return srcs, dst


_TERMINAL = {config.STATE_SUCCESS, config.STATE_PARTIAL,
             config.STATE_ERROR, config.STATE_FAILED,
             config.STATE_SKIPPED, config.STATE_CONFLICT}


def _wait_terminal(jid, timeout=8.0):
    """Wait for the batch thread to finish (status reaches a terminal state)."""
    def done():
        task = state.get_job(jid)["tasks"]["1"]
        return task.get("status") in _TERMINAL
    return _wait(done, timeout)


def _wait(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _batch(client, dst, dirs, allow=True):
    """Two-step start: fetch the plan, then start with the plan (the API is plan-confirmation based)."""
    payload = {"slot": "1", "backup_dest": dst, "dirs": dirs}
    first = client.post("/api/start_phase2_batch", json=payload)
    body = first.get_json()
    if not body.get("need_confirm"):
        return first
    return client.post("/api/start_phase2_batch",
                       json={**payload, "plan": body["plan"]})


class TestLockNoLeak:
    """claim and release must point at the same path."""

    def test_repeat_batch_not_blocked_by_stale_lock(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base)
            # The target still holds an incomplete backup marker (the old implementation
            # renamed the target and therefore leaked the original lock)
            bt = os.path.join(dst, "A_BACKUP1")
            os.makedirs(bt)
            with open(os.path.join(bt, ".dit-job-running.json"), "w") as f:
                f.write('{"phase":"phase2"}')

            calls = []

            def fake(job_id, slot, src, manifest, bdest, bname, **kw):
                calls.append(bname)
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                for round_no in range(3):
                    _batch(client, dst, srcs)
                    assert _wait(lambda: len(calls) >= round_no + 1), \
                        f"round {round_no + 1} did not actually distribute (probable lock leak)"

            assert len(calls) == 3, f"repeated batch was blocked by a lock: {calls}"
            assert state.phase2_running_targets == set(), \
                f"lock was not released: {state.phase2_running_targets}"
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestRunningFlagReset:
    """A failed claim must reset phase2_running, otherwise the slot is stuck forever."""

    def test_claim_failure_resets_flag(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base, names=("DAY01",))
            dest, name = os.path.dirname(srcs[0]), "DAY01"
            ft = os.path.join(dst, name)
            os.makedirs(ft)
            with open(os.path.join(ft, f"{name}_FINAL_MANIFEST.md5"), "w") as f:
                f.write("h f.mxf\n")

            with mock.patch("dit.routes.phase1.phase1_clone"), \
                 mock.patch("dit.routes.phase1.disk_utils.get_volume_identity",
                            return_value={"volume_uuid": "U1", "disk_id": "disk8"}), \
                 mock.patch("dit.routes.phase1.disk_utils.is_same_volume",
                            return_value=False):
                r = client.post("/api/start_phase1", json={
                    "slot": "1", "src": srcs[0], "dest": dst, "name": name})
            jid = r.get_json()["job_id"]
            state.update_task(jid, "1", phase1_complete=True,
                              phase1={"first_target": ft,
                                      "manifest": os.path.join(
                                          ft, f"{name}_FINAL_MANIFEST.md5")})

            target = os.path.join(dst, f"{name}_BACKUP1")
            assert state.claim_phase2_target(target)
            try:
                r2 = client.post("/api/start_phase2",
                                 json={"slot": "1", "job_id": jid,
                                       "backup_dest": dst})
                assert r2.status_code == 409
                # Key point: the flag must already be reset, so the next call
                # gets 409 (target claimed), not 400 (phase 2 already running)
                r3 = client.post("/api/start_phase2",
                                 json={"slot": "1", "job_id": jid,
                                       "backup_dest": dst})
                assert r3.status_code == 409, r3.get_json()
                # Literal is the Chinese "already running" phrase the product no
                # longer emits; kept escaped to stay CJK-free (see test_english_only).
                assert "\u6b63\u5728\u6267\u884c\u4e2d" not in r3.get_json().get("error", "")
            finally:
                state.release_phase2_target(target)
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestSkipVsFail:
    """An existing directory should be reported as "skipped", not "failed"."""

    def test_existing_target_reports_skipped(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base)
            bt = os.path.join(dst, "A_BACKUP1")
            os.makedirs(bt)
            # It needs our marker plus matching content to count as "backed up, safe to skip"
            with open(os.path.join(bt, "f.mxf"), "wb") as f:
                f.write(b"X" * 100)
            with open(os.path.join(bt, ".dit-job-done.json"), "w") as f:
                f.write("{}")

            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, srcs)
            jid = r.get_json()["job_id"]
            assert _wait_terminal(jid), \
                f"did not reach a terminal state: {state.get_job(jid)['tasks']['1'].get('status')}"

            task = state.get_job(jid)["tasks"]["1"]
            msg = task.get("message", "")
            assert "skipped 1" in msg, f"should be recorded as skipped, not failed: {msg}"
            assert "\u5931\u8d25" not in msg, f"must not contain a failure count: {msg}"
            # All skipped is neither a failure nor a disguised success
            assert task["status"] == config.STATE_SKIPPED, task["status"]
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_phase2_distribute_returns_skipped(self):
        """Backed up by us with matching content: SKIPPED."""
        base = tempfile.mkdtemp()
        try:
            from dit.phase2 import phase2_distribute
            srcs, dst = _setup(base)
            src_file = os.path.join(srcs[0], "f.mxf")
            bt = os.path.join(dst, "A_BACKUP1")
            os.makedirs(bt)
            shutil.copy2(src_file, os.path.join(bt, "f.mxf"))
            with open(os.path.join(bt, ".dit-job-done.json"), "w") as f:
                f.write("{}")

            out = phase2_distribute("j", "1", srcs[0], None, dst, "A_BACKUP1")
            assert out == RESULT_SKIPPED, out
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestDuplicateNames:
    def test_same_basename_rejected(self, client):
        base = tempfile.mkdtemp()
        try:
            d1 = os.path.join(base, "P1", "DAY01")
            d2 = os.path.join(base, "P2", "DAY01")
            os.makedirs(d1)
            os.makedirs(d2)
            for d in (d1, d2):
                with open(os.path.join(d, "f.mxf"), "wb") as f:
                    f.write(b"x")
            dst = os.path.join(base, "BACKUP")
            os.makedirs(dst)

            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, [d1, d2])
            assert r.status_code == 400, r.get_json()
            assert "Duplicate" in r.get_json()["error"]
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestBatchFinalStatus:
    def test_all_success_marks_success(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base, names=("A", "B"))
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=RESULT_SUCCESS), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, srcs)
                jid = r.get_json()["job_id"]
                # Must wait for the thread before leaving the patch: the batch
                # runs on a background thread, and an early patch teardown would
                # let later directories run the real distribution.
                assert _wait_terminal(jid), \
                    f"did not reach a terminal state: {state.get_job(jid)['tasks']['1'].get('status')}"
            task = state.get_job(jid)["tasks"]["1"]
            assert task["status"] == config.STATE_SUCCESS, task["status"]
            assert "\u7b2c\u4e00\u6bb5\u5b8c\u6210" not in task.get("message", "")
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_mixed_marks_partial(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base, names=("A", "B"))

            def fake(job_id, slot, src, manifest, bdest, bname, **kw):
                return RESULT_SUCCESS if os.path.basename(src) == "A" \
                    else RESULT_FAILED

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, srcs)
                jid = r.get_json()["job_id"]
                assert _wait_terminal(jid)
            assert state.get_job(jid)["tasks"]["1"]["status"] == config.STATE_PARTIAL
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_all_failed_marks_error(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base, names=("A", "B"))
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=RESULT_FAILED), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, srcs)
                jid = r.get_json()["job_id"]
                assert _wait_terminal(jid)
            assert state.get_job(jid)["tasks"]["1"]["status"] == config.STATE_ERROR
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestBatchRecordsTargets:
    def test_phase2_targets_populated(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base, names=("A", "B"))
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=RESULT_SUCCESS), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, srcs)
                jid = r.get_json()["job_id"]
                assert _wait(lambda: len(state.get_job(jid)["tasks"]["1"]
                                         .get("phase2_targets", [])) == 2)
            names = [t["name"] for t in
                     state.get_job(jid)["tasks"]["1"]["phase2_targets"]]
            assert sorted(names) == ["A_BACKUP1", "B_BACKUP1"]
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestResumeFindsAnyBackupIndex:
    def test_resume_backup2(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base)
            ft = srcs[0]
            bt = os.path.join(dst, "A_BACKUP2")
            os.makedirs(bt)
            with open(os.path.join(bt, ".dit-job-running.json"), "w") as f:
                f.write('{"phase":"phase2"}')

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=RESULT_SUCCESS) as pd, \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = client.post("/api/resume_phase2", json={
                    "slot": "1", "first_target": ft, "backup_dest": dst})
                # Must wait for the thread call while the patch is active, otherwise the thread runs the real function
                for _ in range(300):
                    if pd.called:
                        break
                    time.sleep(0.01)
            assert r.status_code == 200, r.get_json()
            assert r.get_json()["backup_name"] == "A_BACKUP2"
            assert pd.call_args[0][5] == "A_BACKUP2"
        finally:
            shutil.rmtree(base, ignore_errors=True)

class TestPreviewTellsTargetExists:
    """An existing target gets skipped; the preview/confirm dialog must say so up front."""

    def test_build_preview_flags_exists(self):
        from dit.routes.phase2 import build_preview
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base)
            bt = os.path.join(dst, "A_BACKUP1")
            os.makedirs(bt)
            with open(os.path.join(bt, "old.mxf"), "wb") as f:
                f.write(b"o")
            pv = build_preview(srcs[0], dst)
            assert pv["target"]["exists"] is True
            assert pv["target"]["path"].endswith("A_BACKUP1"), \
                "preview must show the real target, not silently rename it to _BACKUP2"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_batch_preview_flags_exists(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base)
            bt = os.path.join(dst, "A_BACKUP1")
            os.makedirs(bt)
            with open(os.path.join(bt, "old.mxf"), "wb") as f:
                f.write(b"o")
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                # The first call always returns the plan (allow_unsealed is no longer needed)
                r = client.post("/api/start_phase2_batch", json={
                    "slot": "1", "backup_dest": dst, "dirs": srcs})
            body = r.get_json()
            assert body["need_confirm"] is True
            assert body["plan"]["dirs"][0]["target_exists"] is True
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_frontend_renders_exists_tag(self):
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "templates", "index.html")
        html = open(path, encoding="utf-8").read()
        assert "tag-exists" in html
        assert "Target exists · will skip" in html
        assert "The target already exists and is not empty; distribution will be skipped" in html


class TestSkipSummaryNamesDirs:
    """The summary must name the skipped directories, and "all skipped" is not a success."""

    def test_summary_lists_skipped_names(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base, names=("A", "B", "C"))
            # A is already our verified backup, so it is skipped; B and C proceed normally
            bt = os.path.join(dst, "A_BACKUP1")
            os.makedirs(bt)
            shutil.copy2(os.path.join(base, "SRC", "A", "f.mxf"),
                         os.path.join(bt, "f.mxf"))
            with open(os.path.join(bt, ".dit-job-done.json"), "w") as f:
                f.write("{}")

            def fake(job_id, slot, src, manifest, bdest, bname, **kw):
                tgt = os.path.join(bdest, bname)
                if os.path.isdir(tgt) and os.listdir(tgt):
                    return RESULT_SKIPPED
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, srcs)
                jid = r.get_json()["job_id"]
                assert _wait_terminal(jid)
            task = state.get_job(jid)["tasks"]["1"]
            msg = task["message"]
            assert "skipped 1" in msg
            assert "A" in msg.split("skipped 1")[1], f"skipped directory not named: {msg}"
            assert task["status"] == config.STATE_PARTIAL, task["status"]
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_all_skipped_is_not_success(self, client):
        base = tempfile.mkdtemp()
        try:
            srcs, dst = _setup(base, names=("A", "B"))
            for n in ("A", "B"):
                bt = os.path.join(dst, f"{n}_BACKUP1")
                os.makedirs(bt)
                shutil.copy2(os.path.join(base, "SRC", n, "f.mxf"),
                             os.path.join(bt, "f.mxf"))
                with open(os.path.join(bt, ".dit-job-done.json"), "w") as f:
                    f.write("{}")

            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, srcs)
                jid = r.get_json()["job_id"]
                assert _wait_terminal(jid)
            task = state.get_job(jid)["tasks"]["1"]
            assert task["status"] == config.STATE_SKIPPED, \
                f"all skipped must not be marked successful: {task['status']}"
            assert "skipped 2" in task["message"]
            assert "distribute again" in task["message"], "should explain how to redistribute"
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestExistingTargetClassification:
    """A duplicate target is not a backup: the three cases must be told apart."""

    def _mk(self, base, name="CLIP"):
        parent = os.path.join(base, "SRC")
        os.makedirs(parent, exist_ok=True)
        src = os.path.join(parent, name)
        os.makedirs(src, exist_ok=True)
        with open(os.path.join(src, "A015C001.mxf"), "wb") as f:
            f.write(b"NEW" * 100)
        dst = os.path.join(base, "BACKUP")
        os.makedirs(dst, exist_ok=True)
        return src, dst, os.path.join(dst, f"{name}_BACKUP1")

    def test_unrelated_same_name_is_conflict(self):
        """A duplicate old directory on the backup disk must never count as backed up."""
        from dit.phase2 import phase2_distribute
        base = tempfile.mkdtemp()
        try:
            src, dst, bt = self._mk(base)
            os.makedirs(bt)
            with open(os.path.join(bt, "OLD_PROJECT_2019.mov"), "wb") as f:
                f.write(b"OLD" * 50)

            out = phase2_distribute("j", "1", src, None, dst, "CLIP_BACKUP1")
            assert out == RESULT_CONFLICT, out
            # Nothing was written
            assert not os.path.exists(os.path.join(bt, "A015C001.mxf"))
            assert os.path.exists(os.path.join(bt, "OLD_PROJECT_2019.mov"))
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_ours_identical_is_skipped(self):
        from dit.phase2 import phase2_distribute
        base = tempfile.mkdtemp()
        try:
            src, dst, bt = self._mk(base)
            os.makedirs(bt)
            shutil.copy2(os.path.join(src, "A015C001.mxf"),
                         os.path.join(bt, "A015C001.mxf"))
            with open(os.path.join(bt, ".dit-job-done.json"), "w") as f:
                f.write("{}")

            out = phase2_distribute("j", "1", src, None, dst, "CLIP_BACKUP1")
            assert out == RESULT_SKIPPED, out
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_ours_but_source_updated_is_conflict(self):
        from dit.phase2 import phase2_distribute
        base = tempfile.mkdtemp()
        try:
            src, dst, bt = self._mk(base)
            os.makedirs(bt)
            # The target holds only an old file; the source has one more new file
            with open(os.path.join(bt, "OLD.mxf"), "wb") as f:
                f.write(b"o" * 10)
            with open(os.path.join(bt, ".dit-job-done.json"), "w") as f:
                f.write("{}")

            out = phase2_distribute("j", "1", src, None, dst, "CLIP_BACKUP1")
            assert out == RESULT_CONFLICT, out
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_conflict_does_not_count_as_success(self, client):
        base = tempfile.mkdtemp()
        try:
            src, dst, bt = self._mk(base)
            os.makedirs(bt)
            with open(os.path.join(bt, "OLD.mov"), "wb") as f:
                f.write(b"o" * 10)

            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _batch(client, dst, [src])
                jid = r.get_json()["job_id"]
                assert _wait_terminal(jid)
            task = state.get_job(jid)["tasks"]["1"]
            assert task["status"] == config.STATE_CONFLICT, task["status"]
            msg = task["message"]
            assert "conflicts 1" in msg and "CLIP" in msg
            assert "not written" in msg
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_frontend_has_conflict_badge(self):
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "templates", "index.html")
        html = open(path, encoding="utf-8").read()
        assert "conflict: { cls: 'badge-failed', text: 'Conflict' }" in html
        assert "conflict: 'ind-error'" in html

    def test_state_constant_exists(self):
        assert config.STATE_CONFLICT == "conflict"

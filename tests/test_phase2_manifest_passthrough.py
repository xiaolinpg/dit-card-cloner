"""
Seal pass-through regression (v0.10.3).

Background: `_find_manifest()` did find the seal, but the single-directory,
resume, and batch entry points all hardcoded `None` when calling
`phase2_distribute()`, so phase 2 always treated the source as unsealed: the
MD5 was not copied and the log said `Seal: none`.
"""

import os
import shutil
import tempfile
import time
from unittest import mock

import pytest

from dit import config, state
from dit.app import create_app
from dit.phase2 import RESULT_SUCCESS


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


def _layout(sealed=True):
    base = tempfile.mkdtemp()
    src = os.path.join(base, "GOLD")
    dst = os.path.join(base, "BACKUP")
    os.makedirs(src)
    os.makedirs(dst)
    with open(os.path.join(src, "a.mxf"), "wb") as f:
        f.write(b"x" * 100)
    seal = None
    if sealed:
        seal = os.path.join(src, "GOLD_FINAL_MANIFEST.md5")
        with open(seal, "w", encoding="utf-8") as f:
            f.write("abc123  a.mxf\n")
    return base, src, dst, seal


class TestSingleFlow:
    def test_route_and_thread_pass_seal(self, client):
        base, src, dst, seal = _layout()
        try:
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=RESULT_SUCCESS) as pd, \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False), \
                 mock.patch("dit.routes.phase2.disk_utils.get_volume_uuid",
                            return_value="uuid"), \
                 mock.patch("dit.routes.phase2.disk_utils.get_device_id",
                            return_value="dev"):
                r = client.post("/api/start_phase2", json={
                    "slot": "1", "first_target": src, "backup_dest": dst})
                assert r.status_code == 200
                for _ in range(300):
                    if pd.called:
                        break
                    time.sleep(0.01)
            assert pd.called, "the phase 2 thread never started"
            assert pd.call_args.args[3] == seal, \
                f"the seal was not passed to phase2_distribute: {pd.call_args.args[3]!r}"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_unsealed_passes_none(self, client):
        base, src, dst, _ = _layout(sealed=False)
        try:
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=RESULT_SUCCESS) as pd, \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False), \
                 mock.patch("dit.routes.phase2.disk_utils.get_volume_uuid",
                            return_value="uuid"), \
                 mock.patch("dit.routes.phase2.disk_utils.get_device_id",
                            return_value="dev"):
                r = client.post("/api/start_phase2", json={
                    "slot": "1", "first_target": src, "backup_dest": dst,
                    "allow_unsealed": True})
                assert r.status_code == 200
                for _ in range(300):
                    if pd.called:
                        break
                    time.sleep(0.01)
            assert pd.called
            assert pd.call_args.args[3] is None
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestBatchFlow:
    def test_batch_passes_seal(self, client):
        base, src, dst, seal = _layout()
        try:
            calls = []

            def fake(job_id, slot, s, manifest, bdest, bname, **kw):
                calls.append(manifest)
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                payload = {"slot": "1", "backup_dest": dst, "dirs": [src]}
                first = client.post("/api/start_phase2_batch", json=payload)
                plan = first.get_json()["plan"]
                r = client.post("/api/start_phase2_batch",
                                json={**payload, "plan": plan})
                jid = r.get_json()["job_id"]
                for _ in range(400):
                    st = state.get_job(jid)["tasks"]["1"]["status"]
                    if st in (config.STATE_SUCCESS, config.STATE_PARTIAL,
                              config.STATE_ERROR, config.STATE_CANCELLED):
                        break
                    time.sleep(0.01)
            assert calls == [seal], f"the batch did not pass the seal: {calls}"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_batch_unsealed_passes_none(self, client):
        base, src, dst, _ = _layout(sealed=False)
        try:
            calls = []

            def fake(job_id, slot, s, manifest, bdest, bname, **kw):
                calls.append(manifest)
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                payload = {"slot": "1", "backup_dest": dst, "dirs": [src]}
                first = client.post("/api/start_phase2_batch", json=payload)
                plan = first.get_json()["plan"]
                r = client.post("/api/start_phase2_batch",
                                json={**payload, "plan": plan})
                jid = r.get_json()["job_id"]
                for _ in range(400):
                    st = state.get_job(jid)["tasks"]["1"]["status"]
                    if st in (config.STATE_SUCCESS, config.STATE_PARTIAL,
                              config.STATE_ERROR, config.STATE_CANCELLED):
                        break
                    time.sleep(0.01)
            assert calls == [None]
        finally:
            shutil.rmtree(base, ignore_errors=True)
"""
Concurrency guard regression (F5/F6/F7):
- resume_phase1 must run the source-card conflict check (it was previously bypassed)
- one target directory must not be written by two running slots (target-side conflict)
- one backup target must not be started twice concurrently (global phase2 claim guard)
"""

import json
import os
import shutil
import tempfile
from unittest import mock

import pytest

from dit import disk, state
from dit.app import create_app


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


def _ident(whole, uuid=None):
    return {"mount": None, "volume_uuid": uuid, "disk_id": whole,
            "whole_disk": whole, "media_name": ""}


class TestResumeSourceConflict:
    def test_resume_same_card_other_slot_rejected(self, client):
        base = tempfile.mkdtemp()
        try:
            src = os.path.join(base, "CARD")
            os.makedirs(src)
            dest = os.path.join(base, "DEST")
            os.makedirs(dest)
            name = "DAY01"
            ft = os.path.join(dest, name)

            with mock.patch.object(disk, "get_volume_identity",
                                   return_value=_ident("disk8", "U8")), \
                 mock.patch("dit.routes.phase1.phase1_clone"), \
                 mock.patch("dit.routes.phase1.phase1_resume"), \
                 mock.patch("dit.routes.phase1.resume_utils.check_devices",
                            return_value={"status": "resumable"}):
                r1 = client.post("/api/start_phase1",
                                 json={"slot": "1", "src": src, "dest": dest, "name": name})
                assert r1.status_code == 200
                # After starting, write a job_state for the resume entry point to read
                os.makedirs(ft, exist_ok=True)
                with open(os.path.join(ft, ".dit-job-running.json"), "w") as f:
                    json.dump({"phase": "phase1", "job_id": "old", "name": name,
                               "source": {"name": "CARD"}, "first_target": {"name": name},
                               "files": {"done": [], "failed": [], "pending": []}}, f)
                r2 = client.post("/api/resume_phase1",
                                 json={"slot": "2", "src": src, "dest": dest, "name": name})
                assert r2.status_code == 409, r2.get_json()
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestTargetConflict:
    def test_same_dest_name_other_slot_rejected(self, client):
        base = tempfile.mkdtemp()
        try:
            srcA = os.path.join(base, "A"); os.makedirs(srcA)
            srcB = os.path.join(base, "B"); os.makedirs(srcB)
            dest = os.path.join(base, "DEST"); os.makedirs(dest)

            def ident(p):
                rp = os.path.realpath(p)
                return _ident("disk8", "U8") if rp.startswith(os.path.realpath(srcA)) \
                    else _ident("disk9", "U9")

            with mock.patch.object(disk, "get_volume_identity", side_effect=ident), \
                 mock.patch("dit.routes.phase1.phase1_clone"):
                r1 = client.post("/api/start_phase1",
                                 json={"slot": "1", "src": srcA, "dest": dest, "name": "N"})
                assert r1.status_code == 200
                r2 = client.post("/api/start_phase1",
                                 json={"slot": "2", "src": srcB, "dest": dest, "name": "N"})
                assert r2.status_code == 409, r2.get_json()
                # A different name should be allowed
                r3 = client.post("/api/start_phase1",
                                 json={"slot": "2", "src": srcB, "dest": dest, "name": "N2"})
                assert r3.status_code == 200
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestPhase2DoubleStart:
    def test_claim_release(self):
        assert state.claim_phase2_target("/tmp/x") is True
        assert state.claim_phase2_target("/tmp/x") is False
        state.release_phase2_target("/tmp/x")
        assert state.claim_phase2_target("/tmp/x") is True
        state.release_phase2_target("/tmp/x")

    def test_second_start_same_backup_rejected(self, client):
        base = tempfile.mkdtemp()
        try:
            gold = os.path.join(base, "GOLD"); os.makedirs(gold)
            name = "DAY01"
            with open(os.path.join(gold, f"{name}_FINAL_MANIFEST.md5"), "w") as f:
                f.write("x")
            backup = os.path.join(base, "BACKUP"); os.makedirs(backup)
            backup_target = os.path.join(backup, f"{name}_BACKUP1")

            # Claim it up front to simulate a first distribution still running
            assert state.claim_phase2_target(backup_target) is True
            r = client.post("/api/start_phase2",
                            json={"slot": "1", "first_target": gold,
                                  "backup_dest": backup, "name": name})
            assert r.status_code == 409, r.get_json()
            state.release_phase2_target(backup_target)
        finally:
            shutil.rmtree(base, ignore_errors=True)
"""
Batch distribution regression (v0.8.0 G5).

A multi-directory selection goes out serially to the same backup
destination, each subdirectory getting its own {name}_BACKUP1. Serial is
deliberate: concurrent writes to one backup drive contend for bandwidth
and do not match the on-set habit of "one drive at a time".
"""

import os
import shutil
import tempfile
import time
from unittest import mock

import pytest

from dit import state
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


def _start(client, dst, dirs):
    """Two-step start: fetch the plan, then start with it. Returns the final response."""
    payload = {"slot": "1", "backup_dest": dst, "dirs": dirs}
    first = client.post("/api/start_phase2_batch", json=payload)
    body = first.get_json()
    if not body.get("need_confirm"):
        return first
    return client.post("/api/start_phase2_batch",
                       json={**payload, "plan": body["plan"]})


def _setup(base, names, seal_for=()):
    parent = os.path.join(base, "SRC")
    os.makedirs(parent)
    for n in names:
        d = os.path.join(parent, n)
        os.makedirs(d)
        with open(os.path.join(d, "f.mxf"), "wb") as f:
            f.write(b"X" * 10)
        if n in seal_for:
            with open(os.path.join(d, f"{n}_FINAL_MANIFEST.md5"), "w") as f:
                f.write("h f.mxf\n")
    dst = os.path.join(base, "BACKUP")
    os.makedirs(dst)
    return parent, dst


class TestBatchSerial:
    def test_processes_all_dirs_in_one_job(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, dst = _setup(base, ["A", "B", "C"],
                                 seal_for=("A", "B", "C"))
            calls = []

            def fake_distribute(job_id, slot, src, manifest, bdest, bname, **kw):
                calls.append((os.path.basename(src), bname))
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake_distribute), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _start(client, dst,
                           [os.path.join(parent, n) for n in ("A", "B", "C")])
                assert r.status_code == 200, r.get_json()
                assert r.get_json()["queued"] == 3

                for _ in range(100):
                    if len(calls) == 3:
                        break
                    time.sleep(0.02)

            assert len(calls) == 3, calls
            assert [c[0] for c in calls] == ["A", "B", "C"], "order must be preserved"
            assert calls[0][1] == "A_BACKUP1"
            assert calls[1][1] == "B_BACKUP1"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_each_dir_gets_own_backup_name(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, dst = _setup(base, ["DAY01", "DAY02"],
                                 seal_for=("DAY01", "DAY02"))
            names = []

            def fake(job_id, slot, src, manifest, bdest, bname, **kw):
                names.append(bname)
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                _start(client, dst,
                       [os.path.join(parent, n) for n in ("DAY01", "DAY02")])
                for _ in range(100):
                    if len(names) == 2:
                        break
                    time.sleep(0.02)
            assert sorted(names) == ["DAY01_BACKUP1", "DAY02_BACKUP1"]
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_failure_does_not_stop_batch(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, dst = _setup(base, ["A", "B", "C"],
                                 seal_for=("A", "B", "C"))
            seen = []

            def fake(job_id, slot, src, manifest, bdest, bname, **kw):
                n = os.path.basename(src)
                seen.append(n)
                if n == "A":
                    raise RuntimeError("simulated failure")
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                _start(client, dst,
                       [os.path.join(parent, n) for n in ("A", "B", "C")])
                for _ in range(150):
                    if len(seen) == 3:
                        break
                    time.sleep(0.02)
            assert seen == ["A", "B", "C"], f"later directories must still run after a failure: {seen}"
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestBatchValidation:
    def test_unsealed_requires_confirm(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, dst = _setup(base, ["A", "B"], seal_for=("A",))
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = client.post("/api/start_phase2_batch", json={
                    "slot": "1", "backup_dest": dst,
                    "dirs": [os.path.join(parent, n) for n in ("A", "B")],
                })
                assert r.status_code == 200
                body = r.get_json()
                assert body["need_confirm"] is True
                plan = body["plan"]
                assert plan["unsealed_count"] == 1
                by_name = {d["name"]: d for d in plan["dirs"]}
                assert by_name["A"]["sealed"] is True
                assert by_name["B"]["sealed"] is False
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_empty_selection_rejected(self, client):
        base = tempfile.mkdtemp()
        try:
            _, dst = _setup(base, ["A"])
            r = client.post("/api/start_phase2_batch",
                            json={"slot": "1", "backup_dest": dst, "dirs": []})
            assert r.status_code == 400
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_missing_dir_rejected(self, client):
        base = tempfile.mkdtemp()
        try:
            _, dst = _setup(base, ["A"])
            r = client.post("/api/start_phase2_batch", json={
                "slot": "1", "backup_dest": dst,
                "dirs": [os.path.join(base, "NOPE")],
            })
            assert r.status_code == 400
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_same_volume_rejected(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, dst = _setup(base, ["A"])
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=True):
                r = client.post("/api/start_phase2_batch", json={
                    "slot": "1", "backup_dest": dst,
                    "dirs": [os.path.join(parent, "A")],
                    "allow_unsealed": True,
                })
                assert r.status_code == 409
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestCandidateScan:
    def test_lists_subdirs_with_profile(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, _ = _setup(base, ["A", "B"], seal_for=("A",))
            r = client.get(f"/api/scan_distribution_candidates?parent={parent}")
            assert r.status_code == 200
            body = r.get_json()
            by_name = {c["name"]: c for c in body["candidates"]}
            assert set(by_name) == {"A", "B"}
            assert by_name["A"]["has_manifest"] is True
            assert by_name["A"]["verify_level"] == "md5_sealed"
            assert by_name["B"]["has_manifest"] is False
            assert by_name["B"]["verify_level"] == "quick_only"
            assert by_name["A"]["file_count"] == 1
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_missing_parent(self, client):
        r = client.get("/api/scan_distribution_candidates?parent=/nope/xyz")
        assert r.status_code == 400

class TestTrulySerial:
    def test_no_overlapping_execution(self, client):
        """No second distribution may start while one is still running."""
        base = tempfile.mkdtemp()
        try:
            parent, dst = _setup(base, ["A", "B", "C"],
                                 seal_for=("A", "B", "C"))
            active = {"now": 0, "max": 0}
            lock = __import__("threading").Lock()

            def fake(job_id, slot, src, manifest, bdest, bname, **kw):
                with lock:
                    active["now"] += 1
                    active["max"] = max(active["max"], active["now"])
                time.sleep(0.05)
                with lock:
                    active["now"] -= 1
                return RESULT_SUCCESS

            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                _start(client, dst,
                       [os.path.join(parent, n) for n in ("A", "B", "C")])
                for _ in range(200):
                    if active["max"] >= 1 and active["now"] == 0:
                        break
                    time.sleep(0.02)
            assert active["max"] == 1, f"concurrent execution detected: max={active['max']}"
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestCandidateFiltering:
    def test_skips_system_and_cache_dirs(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, _ = _setup(base, ["DAY01"], seal_for=("DAY01",))
            for d in ("__pycache__", "node_modules", ".git"):
                os.makedirs(os.path.join(parent, d))
            with open(os.path.join(parent, "__pycache__", "x.pyc"), "wb") as f:
                f.write(b"z")
            r = client.get(f"/api/scan_distribution_candidates?parent={parent}")
            names = [c["name"] for c in r.get_json()["candidates"]]
            assert names == ["DAY01"], f"system directories leaked into the candidates: {names}"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_hidden_dirs_skipped(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, _ = _setup(base, ["DAY01"], seal_for=("DAY01",))
            os.makedirs(os.path.join(parent, ".hidden"))
            r = client.get(f"/api/scan_distribution_candidates?parent={parent}")
            names = [c["name"] for c in r.get_json()["candidates"]]
            assert ".hidden" not in names
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestDuplicateDirs:
    def test_same_path_submitted_twice_runs_once(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, dst = _setup(base, ["A"], seal_for=("A",))
            calls = []

            def fake(job_id, slot, src, manifest, bdest, bname, **kw):
                calls.append(os.path.basename(src))
                return RESULT_SUCCESS

            target = os.path.join(parent, "A")
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _start(client, dst, [target, target])
                assert r.status_code == 200
                assert r.get_json()["queued"] == 1
                for _ in range(100):
                    if calls:
                        break
                    time.sleep(0.02)
            assert calls == ["A"], f"a duplicate directory was distributed more than once: {calls}"
        finally:
            shutil.rmtree(base, ignore_errors=True)

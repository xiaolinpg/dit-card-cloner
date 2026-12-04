"""
Phase 2 seal-decoupling regression (v0.8.0 G2/G3).

- Phase 2 no longer asks the user for a name: it uses the source directory name.
- The phase 1 seal is no longer a hard requirement: distribution works without
  one too (a second copy of a working drive).
- Without a seal, the file list is folded into DISTRIBUTION.log so the backup
  end only keeps a single log.
"""

import json
import os
import shutil
import tempfile
import time
from unittest import mock

import pytest

from dit import config, state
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


def _make_src_with_manifest(root, name="DAY01"):
    src = os.path.join(root, name)
    os.makedirs(src)
    with open(os.path.join(src, "a.mxf"), "wb") as f:
        f.write(b"A" * 100)
    with open(os.path.join(src, f"{name}_FINAL_MANIFEST.md5"), "w") as f:
        f.write("hash a.mxf\n")
    return src


def _make_src_plain(root, name="ProjectFiles"):
    src = os.path.join(root, name)
    os.makedirs(src)
    with open(os.path.join(src, "project.aep"), "wb") as f:
        f.write(b"P" * 50)
    return src


class TestSourceNameDerived:
    def test_name_comes_from_dir(self, client):
        base = tempfile.mkdtemp()
        try:
            src = _make_src_with_manifest(base, "DAY01")
            dst = os.path.join(base, "BACKUP")
            os.makedirs(dst)
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=True) as pd, \
                 mock.patch("dit.phase1.disk.is_same_volume",
                            return_value=False), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = client.post("/api/start_phase2",
                                json={"slot": "1", "first_target": src,
                                      "backup_dest": dst})
                assert r.status_code == 200, r.get_json()
                assert r.get_json()["backup_name"] == "DAY01_BACKUP1"
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestNoManifestRequired:
    def test_sealed_dir_starts_directly(self, client):
        base = tempfile.mkdtemp()
        try:
            src = _make_src_with_manifest(base)
            dst = os.path.join(base, "BACKUP"); os.makedirs(dst)
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=True), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = client.post("/api/start_phase2",
                                json={"slot": "1", "first_target": src,
                                      "backup_dest": dst})
                assert r.status_code == 200
                assert "need_confirm" not in r.get_json()
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_unsealed_requires_confirm(self, client):
        base = tempfile.mkdtemp()
        try:
            src = _make_src_plain(base)
            dst = os.path.join(base, "BACKUP"); os.makedirs(dst)
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = client.post("/api/start_phase2",
                                json={"slot": "1", "first_target": src,
                                      "backup_dest": dst})
                assert r.status_code == 200
                body = r.get_json()
                assert body.get("need_confirm") is True
                assert body.get("reason") == "unsealed"
                pv = body["preview"]
                # The three elements the dialog needs to show
                assert pv["source"]["label"] == "ProjectFiles"
                assert pv["source"]["file_count"] == 1
                assert pv["source"]["total_human"]
                assert pv["target"]["path"].endswith("ProjectFiles_BACKUP1")
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_unsealed_with_confirm_starts(self, client):
        base = tempfile.mkdtemp()
        try:
            src = _make_src_plain(base)
            dst = os.path.join(base, "BACKUP"); os.makedirs(dst)
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=True) as pd, \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = client.post("/api/start_phase2",
                                json={"slot": "1", "first_target": src,
                                      "backup_dest": dst,
                                      "allow_unsealed": True})
                assert r.status_code == 200
                assert r.get_json()["backup_name"] == "ProjectFiles_BACKUP1"
                # Distribution runs in a thread, so wait until it is actually called
                for _ in range(200):
                    if pd.called:
                        break
                    time.sleep(0.01)
                # The manifest must be passed as None
                assert pd.call_args[0][3] is None
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_same_volume_rejected(self, client):
        base = tempfile.mkdtemp()
        try:
            src = _make_src_plain(base)
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=True):
                r = client.post("/api/start_phase2",
                                json={"slot": "1", "first_target": src,
                                      "backup_dest": src,
                                      "allow_unsealed": True})
                assert r.status_code == 409
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestDistributionLog:
    """Without a seal the file list is folded into DISTRIBUTION.log, leaving a single log on the backup end."""

    def _write(self, sealed=False):
        base = tempfile.mkdtemp()
        target = os.path.join(base, "B")
        os.makedirs(target)
        from dit.phase2 import _write_distribution_log
        rels = ["a.mxf", "b/c.mxf"]
        path = _write_distribution_log(
            target, "B", "/src",
            {"type": "ssd", "bus": "usb", "filesystem": "apfs"},
            len(rels), 300, sealed, rels, {r: 100 for r in rels})
        content = open(path, encoding="utf-8").read()
        return base, target, content

    def test_unsealed_single_log_with_file_list(self):
        base, target, content = self._write(sealed=False)
        try:
            logs = [f for f in os.listdir(target) if f.endswith(".log")]
            assert logs == ["B_DISTRIBUTION.log"], f"there should be exactly one log: {logs}"
            assert "Seal: none" in content
            assert "a.mxf" in content and "b/c.mxf" in content
            assert "Total Size:" in content
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_sealed_no_file_list(self):
        base, target, content = self._write(sealed=True)
        try:
            assert "File List" not in content
            assert "Seal: none" not in content
            assert "a.mxf" not in content
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_quick_manifest_never_created(self):
        base, target, _ = self._write(sealed=False)
        try:
            assert not any("QUICK_MANIFEST" in f for f in os.listdir(target))
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_old_quick_manifest_still_recognized(self):
        """A QUICK_MANIFEST.log in an older backup must still be treated as a DIT artifact."""
        from dit.phase2 import _is_dit_output
        assert _is_dit_output("B_QUICK_MANIFEST.log", "B")
        assert "_QUICK_MANIFEST.log" in config.DIT_ARTIFACT_SUFFIXES

    def test_human_size_imported(self):
        from dit import phase2
        assert phase2._human_size(1_000_000_000) == "1.0 GB"

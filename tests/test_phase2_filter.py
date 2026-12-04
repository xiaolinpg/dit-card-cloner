"""
phase2.py tests: artifact filtering and quick verification.

Core regression: .md5 / .log files the user placed in the material
directory themselves must be copied; only the reports/manifests DIT
generated for the current task should be excluded.
"""

import os
import tempfile
import shutil

from dit import config, phase2


def _touch(path, content=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


class TestIsDitOutput:
    """_is_dit_output only excludes the current task's own artifacts."""

    def test_final_manifest_excluded(self):
        assert phase2._is_dit_output("DAY01_FINAL_MANIFEST.md5", "DAY01") is True

    def test_dit_report_excluded(self):
        assert phase2._is_dit_output("DAY01_DIT_REPORT.log", "DAY01") is True

    def test_verify_diff_excluded(self):
        assert phase2._is_dit_output("DAY01_verify_diff.txt", "DAY01") is True

    def test_reference_manifest_excluded(self):
        assert phase2._is_dit_output("DAY01_BACKUP1_REFERENCE_MANIFEST.md5",
                                     "DAY01_BACKUP1") is True

    def test_distribution_log_excluded(self):
        assert phase2._is_dit_output("DAY01_BACKUP1_DISTRIBUTION.log",
                                     "DAY01_BACKUP1") is True

    def test_job_metadata_excluded(self):
        assert phase2._is_dit_output(".dit-job-running.json", "DAY01") is True
        assert phase2._is_dit_output(".dit-job-done.json", "DAY01") is True

    def test_user_md5_kept(self):
        """The .md5 checksum files the camera operator put on the card must be kept."""
        assert phase2._is_dit_output("camera.notes.md5", "DAY01") is False
        assert phase2._is_dit_output("CLIP001_A001.md5", "DAY01") is False
        assert phase2._is_dit_output("DCIM/camera.MD5", "DAY01") is False

    def test_user_log_kept(self):
        """The script supervisor's .log files must be kept."""
        assert phase2._is_dit_output("camera_sound.log", "DAY01") is False
        assert phase2._is_dit_output("shotlist.log", "DAY01") is False

    def test_other_task_artifacts_not_excluded(self):
        """Another task's manifest does not belong to the current task and must not be excluded."""
        assert phase2._is_dit_output("DAY02_FINAL_MANIFEST.md5", "DAY01") is False

    def test_empty_task_name_keeps_everything(self):
        assert phase2._is_dit_output("camera.md5", "") is False

    def test_subdirectory_user_file_kept(self):
        assert phase2._is_dit_output("DCIM/notes.log", "DAY01") is False


class TestQuickVerifyFiltering:
    """_quick_verify must not report false failures because of inconsistent filter rules."""

    def test_user_md5_and_log_counted(self):
        src = tempfile.mkdtemp()
        dst = tempfile.mkdtemp()
        try:
            names = ["a.mxf", "b.mxf", "camera.notes.md5", "camera_sound.log"]
            for n in names:
                _touch(os.path.join(src, n), b"1234")
                _touch(os.path.join(dst, n), b"1234")

            files = sorted(names)
            size_map = {n: 4 for n in files}
            ok, msg, sc, st, dc, dt = phase2._quick_verify(
                "j", "1", src, dst, files=files, size_map=size_map,
                job_name="DAY01",
            )
            assert ok is True, f"false failure: {msg}"
            assert sc == 4
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)

    def test_dit_artifacts_on_both_sides_ignored(self):
        """FINAL_MANIFEST on the source and REFERENCE/DISTRIBUTION on the target must not be counted."""
        src = tempfile.mkdtemp()
        dst = tempfile.mkdtemp()
        try:
            _touch(os.path.join(src, "a.mxf"), b"1234")
            _touch(os.path.join(src, "DAY01_FINAL_MANIFEST.md5"), b"md5line")
            _touch(os.path.join(src, "DAY01_DIT_REPORT.log"), b"report")

            _touch(os.path.join(dst, "a.mxf"), b"1234")
            _touch(os.path.join(dst, "DAY01_BACKUP1_REFERENCE_MANIFEST.md5"), b"md5line")
            _touch(os.path.join(dst, "DAY01_BACKUP1_DISTRIBUTION.log"), b"log")

            ok, msg, sc, st, dc, dt = phase2._quick_verify(
                "j", "1", src, dst, files=["a.mxf"], size_map={"a.mxf": 4},
                job_name="DAY01", backup_name="DAY01_BACKUP1",
            )
            assert ok is True, f"false failure: {msg}"
            assert sc == 1 and dc == 1
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)

    def test_size_mismatch_detected(self):
        src = tempfile.mkdtemp()
        dst = tempfile.mkdtemp()
        try:
            _touch(os.path.join(src, "a.mxf"), b"1234")
            _touch(os.path.join(dst, "a.mxf"), b"12")
            ok, msg, *_ = phase2._quick_verify(
                "j", "1", src, dst, files=["a.mxf"], size_map={"a.mxf": 4},
                job_name="DAY01",
            )
            assert ok is False
            assert "size mismatch" in msg
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)
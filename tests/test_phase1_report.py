"""
phase1.py tests: operation report persistence.

The early implementation wrote the report to /tmp, copied it to the target
directory only on the success path, and deleted the tmp file unconditionally
in finally -- when a job failed the log was deleted too, leaving no history.
"""

import os
import tempfile
import shutil

from dit import config
from dit.hasher import generate_manifest
from dit.phase1 import _ReportLog, _write_pipeline_log


class TestReportLog:
    def test_appends_each_line(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "DAY01_DIT_REPORT.log")
            seen = []
            log = _ReportLog(path, seen.append)

            log("first line")
            log("second line")

            assert seen == ["first line", "second line"]
            with open(path, encoding="utf-8") as f:
                lines = f.read().strip().split("\n")
            assert len(lines) == 2
            assert "first line" in lines[0]
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_forwards_to_base_log_func(self):
        """It must also call the original log_func, otherwise SSE/the terminal never receives the log."""
        d = tempfile.mkdtemp()
        try:
            seen = []
            log = _ReportLog(os.path.join(d, "r.log"), seen.append)
            log("hello")
            assert seen == ["hello"]
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_write_failure_does_not_raise(self):
        """A failed report write must not interrupt copying the media."""
        log = _ReportLog("/definitely/not/a/dir/r.log", lambda m: None)
        log("still ok")  # must not raise

    def test_survives_after_process_like_gap(self):
        """The file stays appendable during the job (simulating content written before a failure)."""
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "r.log")
            _ReportLog(path, lambda m: None)("phase one")
            _ReportLog(path, lambda m: None)("phase two")
            with open(path, encoding="utf-8") as f:
                assert "phase one" in f.read()
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestPipelineLog:
    def test_writes_header_without_truncating(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "r.log")
            with open(path, "w", encoding="utf-8") as f:
                f.write("pre-existing log\n")

            _write_pipeline_log(path, "/src", "/dst", ["a.mxf"], {
                "type": "ssd", "bus": "usb", "filesystem": "apfs",
            })

            content = open(path, encoding="utf-8").read()
            assert "pre-existing log" in content, "existing log content must not be overwritten"
            assert "Source: /src" in content
            assert "Files: 1" in content
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestManifestExcludesDitArtifacts:
    """Once the report is written into the target directory the manifest must exclude it, or verification reports false diffs."""

    def _make(self):
        d = tempfile.mkdtemp()
        for n in ("a.mxf", "b.mxf", "DAY01_DIT_REPORT.log",
                  "DAY01_FINAL_MANIFEST.md5", "DAY01_verify_diff.txt"):
            with open(os.path.join(d, n), "wb") as f:
                f.write(b"data")
        return d

    def _manifest_paths(self, d, **kw):
        out = os.path.join(tempfile.mkdtemp(), "m.md5")
        generate_manifest(d, True, out, workers=1, **kw)
        with open(out, encoding="utf-8") as f:
            return sorted(line.split(" ", 1)[1] for line in f.read().strip().split("\n"))

    def test_excludes_own_task_artifacts(self):
        d = self._make()
        try:
            kept = self._manifest_paths(d, task_name="DAY01")
            assert kept == ["a.mxf", "b.mxf"], f"artifacts were not excluded: {kept}"
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_keeps_other_task_artifacts(self):
        """Another task's manifest does not belong to this task and must not be wrongly excluded."""
        d = self._make()
        try:
            with open(os.path.join(d, "DAY02_FINAL_MANIFEST.md5"), "wb") as f:
                f.write(b"other")
            kept = self._manifest_paths(d, task_name="DAY01")
            assert "DAY02_FINAL_MANIFEST.md5" in kept
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_without_task_name_keeps_all(self):
        d = self._make()
        try:
            kept = self._manifest_paths(d)
            assert any("DAY01_DIT_REPORT.log" in k for k in kept)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_keeps_user_log_and_md5(self):
        """The user's own .log/.md5 files must not be excluded as artifacts."""
        d = tempfile.mkdtemp()
        try:
            for n in ("camera.notes.md5", "sound.log", "DAY01_DIT_REPORT.log"):
                with open(os.path.join(d, n), "wb") as f:
                    f.write(b"x")
            kept = self._manifest_paths(d, task_name="DAY01")
            assert "camera.notes.md5" in kept
            assert "sound.log" in kept
            assert "DAY01_DIT_REPORT.log" not in kept
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestArtifactSuffixConfig:
    def test_report_suffix_configured(self):
        assert "_DIT_REPORT.log" in config.DIT_ARTIFACT_SUFFIXES

    def test_all_phase1_outputs_covered(self):
        for s in ("_FINAL_MANIFEST.md5", "_DIT_REPORT.log", "_verify_diff.txt"):
            assert s in config.DIT_ARTIFACT_SUFFIXES
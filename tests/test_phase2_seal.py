"""
Phase 2 carries the phase 1 seal over to the backup (v0.10.1).

Old behaviour: the seal was copied as {backup_name}_REFERENCE_MANIFEST.md5.
The content was there, but _find_manifest only recognizes
_FINAL_MANIFEST.md5, so the backup did not count as sealed and could not
serve directly as the seal source for the next distribution.

New behaviour: it is copied as {backup_name}_FINAL_MANIFEST.md5, so the
backup is self-contained.
"""

import os
import shutil
import tempfile
from unittest import mock

import pytest

from dit import config, phase2, state
from dit.phase2 import RESULT_SUCCESS, _write_distribution_log
from dit.routes.phase2 import _find_manifest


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


def _layout(seal_content=None):
    base = tempfile.mkdtemp()
    first = os.path.join(base, "GOLD")
    backup_parent = os.path.join(base, "BACKUP")
    os.makedirs(first)
    os.makedirs(backup_parent)
    with open(os.path.join(first, "a.mxf"), "wb") as f:
        f.write(b"X" * 100)
    with open(os.path.join(first, "b.mxf"), "wb") as f:
        f.write(b"Y" * 50)
    seal = None
    if seal_content is not None:
        seal = os.path.join(first, "GOLD_FINAL_MANIFEST.md5")
        with open(seal, "w", encoding="utf-8") as f:
            f.write(seal_content)
    return base, first, backup_parent, seal


def _run(first, seal, backup_parent, jid="seal-job", logs=None):
    jid = state.create_job("1", first, backup_parent, "GOLD_BACKUP1", True)
    logs = logs if logs is not None else []
    with mock.patch.object(phase2.disk, "check_disk_space",
                           return_value=(True, 0, 10 ** 12, True)), \
         mock.patch.object(phase2.disk, "detect_storage_info",
                           return_value=DEST_INFO):
        outcome = phase2.phase2_distribute(
            jid, "1", first, seal, backup_parent, "GOLD_BACKUP1",
            skip_junk_clean=True, log_func=logs.append,
        )
    return jid, outcome, logs


class TestSealCopiedAsFinal:
    def test_backup_seal_named_final_and_recognized(self):
        base, first, backup_parent, seal = _layout("abc123  a.mxf\n")
        try:
            jid, outcome, logs = _run(first, seal, backup_parent)
            backup = os.path.join(backup_parent, "GOLD_BACKUP1")
            copied = os.path.join(backup, "GOLD_BACKUP1_FINAL_MANIFEST.md5")

            assert outcome == RESULT_SUCCESS
            assert os.path.exists(copied), "the backup end must have its own FINAL seal"
            with open(copied, encoding="utf-8") as f:
                assert f.read() == "abc123  a.mxf\n"
            # The tool accepts it: with the backup as source the seal is found
            assert _find_manifest(backup, "GOLD_BACKUP1") == copied
            # The old name must no longer appear
            assert not os.path.exists(
                os.path.join(backup, "GOLD_BACKUP1_REFERENCE_MANIFEST.md5"))
            assert any("Seal copied" in l for l in logs)
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_distribution_log_marks_inherited(self):
        base, first, backup_parent, seal = _layout("abc123  a.mxf\n")
        try:
            _run(first, seal, backup_parent)
            log_path = os.path.join(backup_parent, "GOLD_BACKUP1",
                                    "GOLD_BACKUP1_DISTRIBUTION.log")
            text = open(log_path, encoding="utf-8").read()
            assert "Seal: inherited from source (quick verify only)" in text
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_unsealed_source_has_no_final(self):
        base, first, backup_parent, _ = _layout(None)
        try:
            _run(first, None, backup_parent)
            backup = os.path.join(backup_parent, "GOLD_BACKUP1")
            assert not os.path.exists(
                os.path.join(backup, "GOLD_BACKUP1_FINAL_MANIFEST.md5"))
            log_path = os.path.join(backup, "GOLD_BACKUP1_DISTRIBUTION.log")
            text = open(log_path, encoding="utf-8").read()
            assert "Seal: none" in text
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_seal_copy_failure_does_not_fail_backup(self):
        base, first, backup_parent, seal = _layout("abc123  a.mxf\n")
        try:
            with mock.patch.object(phase2.shutil, "copy2",
                                   side_effect=OSError("no space")):
                jid, outcome, logs = _run(first, seal, backup_parent)
            assert outcome == RESULT_SUCCESS, "Failed to copy seal must not make the backup fail"
            assert any("Failed to copy seal" in l for l in logs)
            log_path = os.path.join(backup_parent, "GOLD_BACKUP1",
                                    "GOLD_BACKUP1_DISTRIBUTION.log")
            assert "Seal: copy failed" in open(log_path, encoding="utf-8").read()
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestLogSealLine:
    def test_log_line_variants(self):
        base = tempfile.mkdtemp()
        try:
            out = os.path.join(base, "B_DISTRIBUTION.log")
            _write_distribution_log(
                base, "B", "/src", DEST_INFO, 1, 10, True, ["a"], {},
                seal_copied=True)
            assert "inherited from source" in open(out, encoding="utf-8").read()

            _write_distribution_log(
                base, "B", "/src", DEST_INFO, 1, 10, True, ["a"], {},
                seal_copied=False)
            assert "Seal: copy failed" in open(out, encoding="utf-8").read()
        finally:
            shutil.rmtree(base, ignore_errors=True)
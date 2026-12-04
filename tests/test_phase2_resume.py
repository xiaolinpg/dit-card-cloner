"""
Phase 2 resume regression: "done" files with the wrong size must be recopied.

The old backup_verify_done only called add_failed after reporting corruption
without removing the entries from done, and `f not in done_rels` then
excluded them again: corruption was reported but never recopied, forever.
"""

import os
import shutil
import tempfile
from unittest import mock

from dit import phase2, resume


def _layout():
    base = tempfile.mkdtemp()
    first = os.path.join(base, "GOLD")
    backup_parent = os.path.join(base, "BACKUP")
    os.makedirs(first)
    os.makedirs(backup_parent)
    with open(os.path.join(first, "a.mxf"), "wb") as f:
        f.write(b"X" * 100)
    backup = os.path.join(backup_parent, "GOLD_BACKUP1")
    os.makedirs(backup)
    with open(os.path.join(backup, "a.mxf"), "wb") as f:
        f.write(b"Y" * 50)   # size mismatch = corrupt
    return base, first, backup_parent, backup


class TestPhase2ResumeRecopiesBad:
    def test_remove_from_done_helper(self):
        st = resume.new_job_state("j", "phase2", "/s", "/d", "B")
        resume.add_done(st, "a.mxf", 100, "")
        resume.add_done(st, "b.mxf", 100, "")
        resume.remove_from_done(st, ["a.mxf"])
        rels = [f["rel"] for f in st["files"]["done"]]
        assert rels == ["b.mxf"]

    def test_resume_recopies_size_mismatched_file(self):
        base, first, backup_parent, backup = _layout()
        try:
            st = resume.new_backup_state(
                resume.new_job_state("j", "phase2", first, backup_parent,
                                     "GOLD_BACKUP1"),
                backup_parent, "GOLD_BACKUP1")
            st["files"]["total"] = 1
            st["files"]["pending"] = []
            resume.add_done(st, "a.mxf", 100, "")

            captured = {}

            def fake_copy(job_id, slot, src, dst, files, size_map, dest_info,
                          **kw):
                captured["files"] = list(files)
                return len(files)

            with mock.patch.object(phase2, "copy_files_parallel",
                                   side_effect=fake_copy):
                ok = phase2.phase2_distribute(
                    "j", "1", first, os.path.join(first, "GOLD_FINAL_MANIFEST.md5"),
                    backup_parent, "GOLD_BACKUP1", resume_state=st)

            assert captured.get("files") == ["a.mxf"], \
                f"the corrupt file did not enter the recopy list: {captured}"
        finally:
            shutil.rmtree(base, ignore_errors=True)
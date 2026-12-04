"""
Tests for dit/resume.py — job state persistence and resume helpers.
"""

import json
import os
import tempfile
import shutil

import pytest

from dit import resume as resume_utils


@pytest.fixture
def temp_dir():
    d = tempfile.mkdtemp()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_new_job_state(temp_dir):
    state = resume_utils.new_job_state(
        job_id="abc123",
        phase="phase1",
        src="/Volumes/Untitled",
        dest_parent=temp_dir,
        name="TEST_PROJECT",
        filter_junk=True,
        src_volume_uuid="A1B2C3D4-1111-2222-3333-444444444444",
        src_device_id="disk2s1",
    )
    assert state["job_id"] == "abc123"
    assert state["phase"] == "phase1"
    assert state["name"] == "TEST_PROJECT"
    assert state["source"]["volume_uuid"] == "A1B2C3D4-1111-2222-3333-444444444444"
    assert state["first_target"]["path"] == os.path.join(temp_dir, "TEST_PROJECT")


def test_save_and_load(temp_dir):
    first_target = os.path.join(temp_dir, "project")
    os.makedirs(first_target, exist_ok=True)
    state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    resume_utils.save(first_target, state)

    loaded = resume_utils.load(first_target)
    assert loaded["job_id"] == "j1"
    assert loaded["phase"] == "phase1"
    assert os.path.exists(os.path.join(first_target, ".dit-job-running.json"))


def test_archive(temp_dir):
    first_target = os.path.join(temp_dir, "project")
    os.makedirs(first_target, exist_ok=True)
    state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    resume_utils.save(first_target, state)

    resume_utils.archive(first_target, state)
    assert not os.path.exists(os.path.join(first_target, ".dit-job-running.json"))
    assert os.path.exists(os.path.join(first_target, ".dit-job-done.json"))


def test_file_state_operations(temp_dir):
    first_target = os.path.join(temp_dir, "project")
    os.makedirs(first_target, exist_ok=True)
    state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    resume_utils.set_file_total(state, 3, 300)
    resume_utils.set_pending(state, ["a.mxf", "b.mxf", "c.mxf"])

    resume_utils.add_done(state, "a.mxf", 100, "md5_a")
    resume_utils.add_failed(state, "b.mxf", 100, "io error")

    assert state["files"]["done"][0]["rel"] == "a.mxf"
    assert state["files"]["failed"][0]["rel"] == "b.mxf"
    assert "b.mxf" not in state["files"]["pending"]
    assert state["files"]["pending"] == ["c.mxf"]


def test_find_resumable_tasks(temp_dir):
    # Create two project directories, one with job state
    p1 = os.path.join(temp_dir, "project1")
    p2 = os.path.join(temp_dir, "project2")
    os.makedirs(p1, exist_ok=True)
    os.makedirs(p2, exist_ok=True)

    s1 = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project1")
    resume_utils.save(p1, s1)

    tasks = resume_utils.find_resumable_tasks([temp_dir])
    assert len(tasks) == 1
    assert tasks[0]["job_id"] == "j1"
    assert tasks[0]["location"] == p1


def test_build_pending_files(temp_dir):
    state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    resume_utils.set_pending(state, ["c.mxf"])
    resume_utils.add_failed(state, "b.mxf", 100, "error")
    pending = resume_utils.build_pending_files(state)
    assert pending == ["b.mxf", "c.mxf"]


def test_backup_state(temp_dir):
    job_state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    backup_state = resume_utils.new_backup_state(
        job_state, temp_dir, "project_BACKUP1",
        backup_volume_uuid="X1Y2Z3-...",
    )
    assert backup_state["phase"] == "phase2"
    assert backup_state["backup_target"]["path"] == os.path.join(temp_dir, "project_BACKUP1")
    assert backup_state["files"]["pending"] == []


# ---------------------------------------------------------------------------
# verify_done_files: files missing on the target must be recopied on resume
# ---------------------------------------------------------------------------
def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


def test_verify_done_files_reports_missing(temp_dir):
    """A file deleted on the target must be reported as missing."""
    import hashlib

    first_target = os.path.join(temp_dir, "project")
    files = {"a.mxf": b"aaa", "b.mxf": b"bbb"}
    state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    resume_utils.set_file_total(state, len(files), sum(len(v) for v in files.values()))
    resume_utils.set_pending(state, [])

    for rel, content in files.items():
        _write(os.path.join(first_target, rel), content)
        resume_utils.add_done(state, rel, len(content),
                              hashlib.md5(content).hexdigest())

    # Delete one of them
    os.remove(os.path.join(first_target, "b.mxf"))

    ok, failed, missing = resume_utils.verify_done_files(first_target, state, workers=1)
    assert ok is False
    assert "b.mxf" in missing
    assert "b.mxf" not in failed


def test_missing_files_go_back_to_pending(temp_dir):
    """Core regression: missing files must go back into the pending list (they were dropped before the fix)."""
    import hashlib

    first_target = os.path.join(temp_dir, "project")
    files = {"a.mxf": b"aaa", "b.mxf": b"bbb", "c.mxf": b"ccc"}
    state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    resume_utils.set_file_total(state, len(files), sum(len(v) for v in files.values()))
    resume_utils.set_pending(state, [])

    for rel, content in files.items():
        _write(os.path.join(first_target, rel), content)
        resume_utils.add_done(state, rel, len(content),
                              hashlib.md5(content).hexdigest())

    os.remove(os.path.join(first_target, "a.mxf"))
    os.remove(os.path.join(first_target, "c.mxf"))

    resume_utils.verify_done_files(first_target, state, workers=1)

    pending = resume_utils.build_pending_files(state)
    assert sorted(pending) == ["a.mxf", "c.mxf"], \
        f"missing files did not return to the pending list: {pending}"

    # Files that are still intact must not be recopied
    assert "b.mxf" not in pending
    done_rels = [i["rel"] for i in state["files"]["done"]]
    assert done_rels == ["b.mxf"]


def test_corrupted_files_go_back_to_pending(temp_dir):
    """Files with a hash mismatch must also go back into the pending list."""
    import hashlib

    first_target = os.path.join(temp_dir, "project")
    good = b"good-content"
    state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    resume_utils.set_file_total(state, 1, len(good))
    resume_utils.set_pending(state, ["v.mxf"])

    _write(os.path.join(first_target, "v.mxf"), b"TAMPERED!!!")
    resume_utils.add_done(state, "v.mxf", len(good),
                          hashlib.md5(good).hexdigest())

    ok, failed, missing = resume_utils.verify_done_files(first_target, state, workers=1)
    assert ok is False
    assert "v.mxf" in failed
    assert "v.mxf" in resume_utils.build_pending_files(state)


def test_all_present_no_pending_after_verify(temp_dir):
    """When everything is intact no pending items should be produced."""
    import hashlib

    first_target = os.path.join(temp_dir, "project")
    content = b"intact"
    state = resume_utils.new_job_state("j1", "phase1", "/src", temp_dir, "project")
    resume_utils.set_file_total(state, 1, len(content))
    resume_utils.set_pending(state, [])

    _write(os.path.join(first_target, "ok.mxf"), content)
    resume_utils.add_done(state, "ok.mxf", len(content),
                          hashlib.md5(content).hexdigest())

    ok, failed, missing = resume_utils.verify_done_files(first_target, state, workers=1)
    assert ok is True
    assert failed == [] and missing == []
    assert resume_utils.build_pending_files(state) == []


# ---------------------------------------------------------------------------
# Manifest ordering: must be sorted by path, matching stream_compare's merge precondition
# ---------------------------------------------------------------------------
def test_manifest_sorted_by_path_not_hash(temp_dir):
    """The manifest must be sorted by path, otherwise stream_compare misclassifies differences."""
    from dit.resume import verify_done_files
    import hashlib

    # Build records whose hash order is the reverse of their path order
    first_target = os.path.join(temp_dir, "project")
    os.makedirs(first_target, exist_ok=True)

    state = resume_utils.new_job_state("sortjob", "phase1", "/src", temp_dir, "project")
    resume_utils.set_file_total(state, 2, 0)
    resume_utils.set_pending(state, [])

    contents = {"zeta.mxf": b"zzz", "alpha.mxf": b"aaa"}
    for rel, c in contents.items():
        _write(os.path.join(first_target, rel), c)
        resume_utils.add_done(state, rel, len(c), hashlib.md5(c).hexdigest())

    # Tamper with alpha.mxf so its hash changes
    _write(os.path.join(first_target, "alpha.mxf"), b"TAMPERED")

    ok, failed, missing = verify_done_files(first_target, state, workers=1)
    assert ok is False
    assert "alpha.mxf" in failed, \
        f"should be reported as a hash mismatch; failed={failed} missing={missing}"
    assert missing == [], f"must not falsely report missing files; missing={missing}"

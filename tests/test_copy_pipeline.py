"""
copy_pipeline.py tests: empty directory synchronization.
"""

import os
import tempfile
import shutil

from dit.copy_pipeline import copy_empty_dirs


def test_copy_empty_dirs_creates_empty_directories():
    src = tempfile.mkdtemp()
    dest = tempfile.mkdtemp()
    try:
        # Create a directory with a file (created automatically on the target during copy)
        os.makedirs(os.path.join(src, "A", "B"))
        with open(os.path.join(src, "A", "B", "file.txt"), "w") as f:
            f.write("content")

        # Create an empty directory
        os.makedirs(os.path.join(src, "C", "D"))

        copy_empty_dirs(src, dest)

        # Empty directories must be created
        assert os.path.isdir(os.path.join(dest, "C"))
        assert os.path.isdir(os.path.join(dest, "C", "D"))
        # Directory paths holding files are created too (the files are not copied by this function)
        assert os.path.isdir(os.path.join(dest, "A"))
        assert os.path.isdir(os.path.join(dest, "A", "B"))
    finally:
        shutil.rmtree(src, ignore_errors=True)
        shutil.rmtree(dest, ignore_errors=True)


def test_copy_empty_dirs_skips_system_dirs():
    src = tempfile.mkdtemp()
    dest = tempfile.mkdtemp()
    try:
        # Create a directory that the system excludes
        os.makedirs(os.path.join(src, ".Trashes", "empty"))
        os.makedirs(os.path.join(src, "normal", "empty"))

        copy_empty_dirs(src, dest)

        # System directories must not be copied
        assert not os.path.exists(os.path.join(dest, ".Trashes"))
        # Normal directories must be copied
        assert os.path.isdir(os.path.join(dest, "normal", "empty"))
    finally:
        shutil.rmtree(src, ignore_errors=True)
        shutil.rmtree(dest, ignore_errors=True)


def test_copy_empty_dirs_handles_existing_dest():
    src = tempfile.mkdtemp()
    dest = tempfile.mkdtemp()
    try:
        os.makedirs(os.path.join(src, "existing"))
        os.makedirs(os.path.join(dest, "existing"))

        # Must not raise
        copy_empty_dirs(src, dest)

        assert os.path.isdir(os.path.join(dest, "existing"))
    finally:
        shutil.rmtree(src, ignore_errors=True)
        shutil.rmtree(dest, ignore_errors=True)

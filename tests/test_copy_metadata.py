"""
copy_pipeline.py tests: metadata preservation.

Copying media must preserve mtime and permission bits. On a DIT, a tampered
timestamp is treated as a problem by post and the script supervisor, and a
lost read-only flag also breaks archival checks.
"""

import os
import tempfile
import shutil

import pytest

from dit import config
from dit.copy_pipeline import (_copy_and_hash_worker, _copy_file_worker,
                               _copy_metadata, _prepare_for_write)


def _write(path, content=b"x" * 100):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


class TestMetadataPreserved:
    """The chunked copy path must preserve mtime and permissions."""

    def test_mtime_preserved(self):
        src = tempfile.mkdtemp()
        dst = tempfile.mkdtemp()
        try:
            s = os.path.join(src, "a.mxf")
            _write(s)
            os.utime(s, (1_000_000, 1_000_000))

            rel, h, err, method = _copy_and_hash_worker(
                ("a.mxf", src, dst, config.BLOCK_SIZE, False)
            )
            assert err is None, err
            assert method == "chunked"
            d = os.path.join(dst, "a.mxf")
            assert int(os.stat(d).st_mtime) == 1_000_000
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)

    def test_mode_preserved(self):
        src = tempfile.mkdtemp()
        dst = tempfile.mkdtemp()
        try:
            s = os.path.join(src, "ro.mxf")
            _write(s)
            os.chmod(s, 0o444)

            _, _, err, _ = _copy_and_hash_worker(
                ("ro.mxf", src, dst, config.BLOCK_SIZE, False)
            )
            assert err is None, err
            d = os.path.join(dst, "ro.mxf")
            assert os.stat(d).st_mode & 0o777 == 0o444
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)

    def test_readonly_dest_can_be_recopied(self):
        """Key regression: recopying onto a read-only target must not fail with PermissionError."""
        src = tempfile.mkdtemp()
        dst = tempfile.mkdtemp()
        try:
            s = os.path.join(src, "ro.mxf")
            _write(s, b"original")
            os.chmod(s, 0o444)

            # First copy: the target becomes read-only
            _, _, err, _ = _copy_and_hash_worker(
                ("ro.mxf", src, dst, config.BLOCK_SIZE, False)
            )
            assert err is None, err

            # Change the source content to simulate a second copy (resume/retransfer case)
            os.chmod(s, 0o644)
            _write(s, b"updated-content")
            os.chmod(s, 0o444)

            _, hash_val, err2, _ = _copy_and_hash_worker(
                ("ro.mxf", src, dst, config.BLOCK_SIZE, False)
            )
            assert err2 is None, f"recopy onto a read-only target failed: {err2}"

            with open(os.path.join(dst, "ro.mxf"), "rb") as f:
                assert f.read() == b"updated-content"
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)

    def test_phase2_copy_preserves_mtime(self):
        src = tempfile.mkdtemp()
        dst = tempfile.mkdtemp()
        try:
            s = os.path.join(src, "a.mxf")
            _write(s)
            os.utime(s, (1_500_000, 1_500_000))

            rel, err, size = _copy_file_worker(("a.mxf", src, dst))
            assert err is None, err
            assert int(os.stat(os.path.join(dst, "a.mxf")).st_mtime) == 1_500_000
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)


class TestHelpers:
    def test_prepare_for_write_unlocks_readonly(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "f")
            _write(p)
            os.chmod(p, 0o444)
            assert not os.access(p, os.W_OK)

            _prepare_for_write(p)
            assert os.access(p, os.W_OK)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_prepare_for_write_handles_missing(self):
        # Must not raise when the target does not exist
        _prepare_for_write("/nonexistent/path/file")

    def test_copy_metadata_ignores_missing_source(self):
        # A missing source must be ignored silently, without raising
        _copy_metadata("/nonexistent/src", "/nonexistent/dst")
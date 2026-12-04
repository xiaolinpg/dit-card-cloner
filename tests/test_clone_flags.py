"""
copy_pipeline.py tests: APFS clone flags and the recopy path.

The old implementation used flags=0x7, which is only COPYFILE_METADATA (no
DATA bit, no CLONE bit), and stat(dest_path) silently fell back on OSError
when the target did not exist. The defect therefore only showed up when the
target already existed (resume/recopy): copyfile reported success while the
target kept its empty or stale content.
"""

import ctypes
import hashlib
import os
import shutil
import tempfile
from unittest import mock

from dit import config
from dit.copy_pipeline import (_COPYFILE_ALL, _COPYFILE_CLONE,
                               _copy_and_hash_worker)


def _mk(content=b"V" * 50000):
    src = tempfile.mkdtemp()
    dst = tempfile.mkdtemp()
    with open(os.path.join(src, "a.mxf"), "wb") as f:
        f.write(content)
    return src, dst


class TestCloneFlags:
    def test_flags_include_data_and_clone(self):
        assert _COPYFILE_ALL & (1 << 3), "must include the COPYFILE_DATA bit"
        assert _COPYFILE_CLONE == (1 << 24), "the CLONE bit is 1<<24, not 1<<4"
        assert (_COPYFILE_ALL | _COPYFILE_CLONE) != 0x7

    def test_recopy_with_existing_dest_produces_full_content(self):
        """Core regression: clone must write the full content when the target already exists."""
        src, dst = _mk()
        try:
            with open(os.path.join(dst, "a.mxf"), "wb") as f:
                f.write(b"old")
            rel, h, err, method = _copy_and_hash_worker(
                ("a.mxf", src, dst, config.BLOCK_SIZE, True))
            assert err is None, err
            d = os.path.join(dst, "a.mxf")
            assert os.path.getsize(d) == 50000, f"wrong target size: {os.path.getsize(d)}"
            with open(d, "rb") as f:
                assert f.read() == b"V" * 50000
            assert h == hashlib.md5(b"V" * 50000).hexdigest()
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)

    def test_fresh_copy_still_correct(self):
        src, dst = _mk()
        try:
            rel, h, err, method = _copy_and_hash_worker(
                ("a.mxf", src, dst, config.BLOCK_SIZE, True))
            assert err is None, err
            with open(os.path.join(dst, "a.mxf"), "rb") as f:
                assert f.read() == b"V" * 50000
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)

    def test_size_guard_falls_back_when_clone_writes_nothing(self):
        """When copyfile reports success but writes nothing, the size guard must fall back to chunked."""
        src, dst = _mk()
        try:
            with open(os.path.join(dst, "a.mxf"), "wb") as f:
                f.write(b"old")

            fake_libc = mock.MagicMock()
            fake_libc.copyfile.return_value = 0   # reports success but writes nothing
            with mock.patch("dit.copy_pipeline.ctypes.CDLL",
                            return_value=fake_libc):
                rel, h, err, method = _copy_and_hash_worker(
                    ("a.mxf", src, dst, config.BLOCK_SIZE, True))
            assert err is None, err
            assert method == "chunked", f"should fall back to chunked, got {method}"
            with open(os.path.join(dst, "a.mxf"), "rb") as f:
                assert f.read() == b"V" * 50000
        finally:
            shutil.rmtree(src, ignore_errors=True)
            shutil.rmtree(dst, ignore_errors=True)
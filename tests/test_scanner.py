"""
scanner.py tests: file classification, harmless-error detection, DIT metadata exclusion.
"""

import os
import tempfile
import shutil
from dit.scanner import classify_files, _is_harmless_find_error, get_file_list, scan_files_fast


class TestClassifyFiles:
    """Tests the file-splitting logic of classify_files."""

    def test_small_files(self):
        files = ["a.txt", "b.txt"]
        # Without a size_map it calls os.path.getsize
        # Create the temp files
        tmpdir = tempfile.mkdtemp()
        for f in files:
            path = os.path.join(tmpdir, f)
            with open(path, 'w') as fh:
                fh.write("x" * 1024)  # 1KB
        large, small = classify_files(tmpdir, files)
        assert large == []
        assert sorted(small) == sorted(files)
        for f in files:
            os.unlink(os.path.join(tmpdir, f))
        os.rmdir(tmpdir)

    def test_with_size_map(self):
        files = ["small.txt", "big.bin"]
        size_map = {"small.txt": 1024, "big.bin": 200 * 1024 * 1024}
        large, small = classify_files("/tmp", files, size_map=size_map)
        assert large == ["big.bin"]
        assert small == ["small.txt"]

    def test_empty_list(self):
        large, small = classify_files("/tmp", [])
        assert large == []
        assert small == []

    def test_with_threshold_boundary(self):
        # Above the threshold counts as large; at or below it counts as small
        from dit.config import LARGE_FILE_THRESHOLD
        files = ["small.bin", "big.bin"]
        size_map = {
            "small.bin": LARGE_FILE_THRESHOLD,       # equal to threshold -> small
            "big.bin": LARGE_FILE_THRESHOLD + 1,      # above threshold -> large
        }
        large, small = classify_files("/tmp", files, size_map=size_map)
        assert large == ["big.bin"]
        assert small == ["small.bin"]


class TestIsHarmlessFindError:

    def test_none_empty(self):
        assert _is_harmless_find_error("") is False
        assert _is_harmless_find_error(None) is False

    def test_harmless_trashes(self):
        assert _is_harmless_find_error(
            "find: ./.Trashes: Permission denied"
        ) is True

    def test_harmless_fseventsd(self):
        assert _is_harmless_find_error(
            "find: ./.fseventsd: No such file or directory"
        ) is True

    def test_real_error(self):
        assert _is_harmless_find_error(
            "find: ./some_folder: Permission denied"
        ) is False

    def test_mixed_harmless_and_real(self):
        stderr = (
            "find: ./.Trashes: Permission denied\n"
            "find: ./lost+found: Permission denied\n"
        )
        assert _is_harmless_find_error(stderr) is False


class TestScanFilesFastWeirdNames:
    """Files with newlines, tabs, or quotes in their names must not be lost or truncated."""

    def _make_dir(self, names_and_sizes):
        tmpdir = tempfile.mkdtemp()
        for name, size in names_and_sizes:
            with open(os.path.join(tmpdir, name), "wb") as fh:
                fh.write(b"x" * size)
        return tmpdir

    def test_newline_in_filename_kept(self):
        tmpdir = self._make_dir([("bad\nname.mxf", 10)])
        try:
            files, total, count, size_map = scan_files_fast(tmpdir, True)
            assert files == ["bad\nname.mxf"], f"filename was truncated: {files}"
            assert count == 1
            assert total == 10
            assert size_map["bad\nname.mxf"] == 10
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_tab_in_filename_kept(self):
        tmpdir = self._make_dir([("tab\there.mxf", 5)])
        try:
            files, total, count, size_map = scan_files_fast(tmpdir, True)
            assert files == ["tab\there.mxf"]
            assert size_map["tab\there.mxf"] == 5
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_quotes_in_filename_kept(self):
        tmpdir = self._make_dir([("quote'and\"double.mxf", 7)])
        try:
            files, _, _, size_map = scan_files_fast(tmpdir, True)
            assert files == ["quote'and\"double.mxf"]
            assert size_map["quote'and\"double.mxf"] == 7
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_mixed_normal_and_weird_names(self):
        names = [
            ("normal.mxf", 1),
            ("with space.mxf", 2),
            ("new\nline.mxf", 3),
            ("tab\tname.mxf", 4),
            ("sub_dir_none.txt", 5),
        ]
        tmpdir = self._make_dir(names)
        try:
            files, total, count, size_map = scan_files_fast(tmpdir, True)
            assert count == len(names)
            assert total == sum(s for _, s in names)
            for name, size in names:
                assert name in files, f"lost file: {name!r}"
                assert size_map[name] == size
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_newline_in_subdirectory(self):
        tmpdir = tempfile.mkdtemp()
        try:
            sub = os.path.join(tmpdir, "DCIM")
            os.makedirs(sub)
            with open(os.path.join(sub, "a\nb.mxf"), "wb") as fh:
                fh.write(b"12345")
            files, total, count, size_map = scan_files_fast(tmpdir, True)
            assert files == ["DCIM/a\nb.mxf"]
            assert size_map["DCIM/a\nb.mxf"] == 5
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_empty_file_size_zero(self):
        tmpdir = self._make_dir([("empty.mxf", 0)])
        try:
            files, total, count, size_map = scan_files_fast(tmpdir, True)
            assert files == ["empty.mxf"]
            assert total == 0
            assert size_map["empty.mxf"] == 0
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestDitMetadataExclusion:

    def test_get_file_list_excludes_dit_metadata(self):
        tmpdir = tempfile.mkdtemp()
        try:
            open(os.path.join(tmpdir, "media.mxf"), "w").close()
            open(os.path.join(tmpdir, ".dit-job-running.json"), "w").close()
            open(os.path.join(tmpdir, ".dit-job-done.json"), "w").close()

            files = get_file_list(tmpdir, True)
            assert "media.mxf" in files
            assert ".dit-job-running.json" not in files
            assert ".dit-job-done.json" not in files
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_scan_files_fast_excludes_dit_metadata(self):
        tmpdir = tempfile.mkdtemp()
        try:
            open(os.path.join(tmpdir, "media.mxf"), "w").close()
            open(os.path.join(tmpdir, ".dit-job-running.json"), "w").close()
            open(os.path.join(tmpdir, ".dit-job-done.json"), "w").close()

            files, total, count, size_map = scan_files_fast(tmpdir, True)
            assert "media.mxf" in files
            assert ".dit-job-running.json" not in files
            assert ".dit-job-done.json" not in files
            assert count == 1
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestSymlinkWarning:
    def test_symlink_skipped_but_warned(self):
        tmpdir = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmpdir, "real.mxf"), "wb") as f:
                f.write(b"x")
            os.symlink(os.path.join(tmpdir, "real.mxf"),
                       os.path.join(tmpdir, "link.mxf"))
            logs = []
            files, total, cnt, sm = scan_files_fast(tmpdir, True,
                                                    log_func=logs.append)
            assert "link.mxf" not in files, "a symlink must not be treated as a file to copy"
            assert any("symlinks" in l for l in logs), f"no warning was emitted: {logs}"
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_no_symlink_no_warning(self):
        tmpdir = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmpdir, "a.mxf"), "wb") as f:
                f.write(b"x")
            logs = []
            scan_files_fast(tmpdir, True, log_func=logs.append)
            assert not any("symlinks" in l for l in logs)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

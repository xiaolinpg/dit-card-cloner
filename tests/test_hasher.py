"""
hasher.py tests: MD5 manifest parsing, harmless-error detection, DIT metadata exclusion.
"""

import os
import tempfile
import re
import shutil

import pytest

from dit.hasher import generate_manifest, _is_harmless_find_error


class TestMd5Parsing:
    """Tests the regex parsing of md5 output lines (logic inside generate_manifest)."""

    MD5_PATTERN = re.compile(r'MD5 \((.+)\) = ([a-f0-9]+)')

    def test_normal_line(self):
        line = "MD5 (subdir/file.bin) = abc123def4567890abcdef1234567890ab\n"
        m = self.MD5_PATTERN.match(line)
        assert m is not None
        rel_path = m.group(1)
        if rel_path.startswith("./"):
            rel_path = rel_path[2:]
        assert rel_path == "subdir/file.bin"

    def test_path_with_spaces(self):
        line = "MD5 (my folder/file name.bin) = 11112222333344445555666677778888\n"
        m = self.MD5_PATTERN.match(line)
        assert m is not None
        assert m.group(1) == "my folder/file name.bin"

    def test_invalid_line(self):
        # Not an md5 output format
        assert self.MD5_PATTERN.match("abc123  file.bin") is None
        assert self.MD5_PATTERN.match("some random text") is None

    def test_empty_line(self):
        assert self.MD5_PATTERN.match("") is None


class TestGenerateManifest:

    def test_excludes_dit_metadata_files(self):
        import shutil
        if shutil.which("md5") is None:
            pytest.skip("md5 command not available")

        tmpdir = tempfile.mkdtemp()
        try:
            # Media file
            with open(os.path.join(tmpdir, "video.mxf"), "w") as f:
                f.write("video content")
            # DIT metadata files
            with open(os.path.join(tmpdir, ".dit-job-running.json"), "w") as f:
                f.write('{"job_id": "test"}')
            with open(os.path.join(tmpdir, ".dit-job-done.json"), "w") as f:
                f.write('{"job_id": "test"}')

            out_file = os.path.join(tmpdir, "manifest.md5")
            generate_manifest(tmpdir, True, out_file, workers=1)

            with open(out_file, "r") as f:
                content = f.read()
            assert "video.mxf" in content
            assert ".dit-job-running.json" not in content
            assert ".dit-job-done.json" not in content
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)



    def test_harmless(self):
        assert _is_harmless_find_error(
            "find: ./.Spotlight-V100: Permission denied"
        ) is True

    def test_harmless_dsstore(self):
        assert _is_harmless_find_error(
            "find: ./.DS_Store: No such file or directory"
        ) is True

    def test_real_error(self):
        assert _is_harmless_find_error(
            "find: ./important_data: Input/output error"
        ) is False


class TestNulSafeManifest:
    """Filenames with newlines must reach the manifest; sorting is by code point; read failures raise explicitly."""

    def test_newline_filename_in_manifest(self):
        import hashlib
        tmpdir = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmpdir, "bad\nname.mxf"), "wb") as f:
                f.write(b"A" * 100)
            with open(os.path.join(tmpdir, "normal.mxf"), "wb") as f:
                f.write(b"B" * 100)
            out = os.path.join(tempfile.mkdtemp(), "m.md5")
            generate_manifest(tmpdir, True, out, workers=2)
            content = open(out, encoding="utf-8").read()
            assert "bad\nname.mxf" in content, f"the newline filename was dropped from the manifest:\n{content}"
            assert hashlib.md5(b"A" * 100).hexdigest() in content
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_codepoint_order_not_locale(self):
        tmpdir = tempfile.mkdtemp()
        try:
            for n in ("a.mxf", "B.mxf"):
                with open(os.path.join(tmpdir, n), "wb") as f:
                    f.write(b"x")
            out = os.path.join(tempfile.mkdtemp(), "m.md5")
            generate_manifest(tmpdir, True, out, workers=1)
            paths = [l.split(" ", 1)[1].rstrip("\n")
                     for l in open(out, encoding="utf-8")]
            assert paths == sorted(paths), f"not in code point order: {paths}"
            assert paths == ["B.mxf", "a.mxf"]
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_unreadable_file_raises(self):
        tmpdir = tempfile.mkdtemp()
        try:
            p = os.path.join(tmpdir, "locked.mxf")
            with open(p, "wb") as f:
                f.write(b"x")
            os.chmod(p, 0o000)
            out = os.path.join(tempfile.mkdtemp(), "m.md5")
            with pytest.raises(RuntimeError):
                generate_manifest(tmpdir, True, out, workers=1)
        finally:
            os.chmod(p, 0o644)
            shutil.rmtree(tmpdir, ignore_errors=True)

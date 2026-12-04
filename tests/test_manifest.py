"""
manifest.py tests: streaming manifest comparison.
"""

import os
import tempfile
from dit.manifest import stream_compare, write_diff


def _make_manifest(lines):
    """Create a temporary manifest file and return its path."""
    f = tempfile.NamedTemporaryFile(mode='w', delete=False, encoding='utf-8')
    for line in lines:
        f.write(line + "\n")
    f.close()
    return f.name


class TestStreamCompare:

    def test_exact_match(self):
        lines = [
            "abc123  file1.bin",
            "def456  subdir/file2.bin",
            "789012  file3.bin",
        ]
        a = _make_manifest(lines)
        b = _make_manifest(lines)
        mismatches, missing, extra = stream_compare(a, b)
        assert mismatches == []
        assert missing == []
        assert extra == []
        os.unlink(a)
        os.unlink(b)

    def test_missing_in_dest(self):
        src = _make_manifest([
            "abc  file1.bin",
            "def  file2.bin",
            "ghi  file3.bin",
        ])
        dest = _make_manifest([
            "abc  file1.bin",
            "ghi  file3.bin",
        ])
        mismatches, missing, extra = stream_compare(src, dest)
        assert mismatches == []
        assert missing == ["def  file2.bin"]
        assert extra == []
        os.unlink(src)
        os.unlink(dest)

    def test_extra_in_dest(self):
        src = _make_manifest([
            "abc  file1.bin",
        ])
        dest = _make_manifest([
            "abc  file1.bin",
            "xyz  file_extra.bin",
        ])
        mismatches, missing, extra = stream_compare(src, dest)
        assert mismatches == []
        assert missing == []
        assert extra == ["xyz  file_extra.bin"]
        os.unlink(src)
        os.unlink(dest)

    def test_hash_mismatch(self):
        src = _make_manifest([
            "abc  file1.bin",
            "def  file2.bin",
        ])
        dest = _make_manifest([
            "abc  file1.bin",
            "XXX  file2.bin",  # different hash
        ])
        mismatches, missing, extra = stream_compare(src, dest)
        assert len(mismatches) == 1
        assert "file2.bin" in mismatches[0]
        assert missing == []
        assert extra == []
        os.unlink(src)
        os.unlink(dest)

    def test_empty_both(self):
        src = _make_manifest([])
        dest = _make_manifest([])
        mismatches, missing, extra = stream_compare(src, dest)
        assert mismatches == []
        assert missing == []
        assert extra == []
        os.unlink(src)
        os.unlink(dest)

    def test_src_only_file(self):
        src = _make_manifest(["abc  only_in_src.bin"])
        dest = _make_manifest([])
        mismatches, missing, extra = stream_compare(src, dest)
        assert missing == ["abc  only_in_src.bin"]
        os.unlink(src)
        os.unlink(dest)

    def test_dest_only_file(self):
        src = _make_manifest([])
        dest = _make_manifest(["xyz  only_in_dest.bin"])
        mismatches, missing, extra = stream_compare(src, dest)
        assert extra == ["xyz  only_in_dest.bin"]
        os.unlink(src)
        os.unlink(dest)


class TestWriteDiff:

    def test_returns_0_on_match(self):
        lines = ["abc  f1.bin"]
        src = _make_manifest(lines)
        dest = _make_manifest(lines)
        diff = tempfile.NamedTemporaryFile(delete=False, mode='w').name
        rc = write_diff(src, dest, diff)
        assert rc == 0
        with open(diff) as f:
            assert "Identical" in f.read()
        os.unlink(src)
        os.unlink(dest)
        os.unlink(diff)

    def test_returns_1_on_mismatch(self):
        src = _make_manifest(["abc  f1.bin"])
        dest = _make_manifest(["def  f1.bin"])
        diff = tempfile.NamedTemporaryFile(delete=False, mode='w').name
        rc = write_diff(src, dest, diff)
        assert rc == 1
        with open(diff) as f:
            content = f.read()
            assert "Hash mismatch" in content
        os.unlink(src)
        os.unlink(dest)
        os.unlink(diff)


class TestMalformedLinesNeverPass:
    """Malformed/truncated lines must raise an error, never break out and silently report a match."""

    def _write(self, content):
        import tempfile
        p = os.path.join(tempfile.mkdtemp(), "m.md5")
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        return p

    def test_malformed_first_line_with_later_corruption(self):
        from dit.manifest import stream_compare, write_diff
        a = self._write("badline-no-space\nh1 A.mxf\nh2 b.mxf\n")
        b = self._write("badline-no-space\nh1 A.mxf\nXX b.mxf\n")
        m, mi, ex = stream_compare(a, b)
        assert m, "corruption after a malformed line must still be detected"
        assert any("b.mxf" in x for x in m)

    def test_truncated_manifest_not_pass(self):
        from dit.manifest import write_diff
        import tempfile
        a = self._write("h1 A.mxf\nh2 b.mxf\n")
        b = self._write("h1 A.mxf\nh2 b.mx")   # last line truncated (no space separator)
        diff = os.path.join(tempfile.mkdtemp(), "d.txt")
        assert write_diff(a, b, diff) != 0, "a truncated manifest must not be judged identical"

    def test_clean_manifests_still_pass(self):
        from dit.manifest import write_diff
        import tempfile
        a = self._write("h1 A.mxf\nh2 b.mxf\n")
        b = self._write("h1 A.mxf\nh2 b.mxf\n")
        diff = os.path.join(tempfile.mkdtemp(), "d.txt")
        assert write_diff(a, b, diff) == 0


class TestWriteManifestCodepointOrder:
    def test_write_manifest_codepoint_order(self):
        import tempfile
        from dit.phase1 import _write_manifest
        p = os.path.join(tempfile.mkdtemp(), "m.md5")
        _write_manifest(p, {"a.mxf": "h1", "B.mxf": "h2"})
        paths = [l.split(" ", 1)[1].rstrip("\n") for l in open(p, encoding="utf-8")]
        assert paths == ["B.mxf", "a.mxf"], f"not in code point order: {paths}"

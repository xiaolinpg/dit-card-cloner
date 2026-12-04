"""
disk.py tests: path cleanup, mount point lookup.
"""

import os
from unittest import mock

from dit.disk import (clean_path, get_mount_point, is_same_volume,
                      validate_name)


class TestCleanPath:

    def test_normal_path(self):
        assert clean_path("/Volumes/Untitled") == "/Volumes/Untitled"

    def test_with_quotes(self):
        assert clean_path('"/Volumes/Untitled"') == "/Volumes/Untitled"
        assert clean_path("'/Volumes/Untitled'") == "/Volumes/Untitled"

    def test_with_trailing_slash(self):
        assert clean_path("/Volumes/Untitled/") == "/Volumes/Untitled"

    def test_empty(self):
        assert clean_path("") == ""
        assert clean_path(None) == ""

    def test_whitespace_only(self):
        assert clean_path("   ") == ""

    def test_normpath_applied(self):
        result = clean_path("/Volumes/./Untitled/../Untitled")
        assert result == "/Volumes/Untitled"

    def test_path_with_dot(self):
        assert clean_path("./some_dir") == "some_dir"


class TestValidateName:
    """name is joined after the target directory, so path traversal must be blocked."""

    def test_normal_names_accepted(self):
        for n in ("DAY01_A_CAM_A003", "DAY01", "2026-07-04 Note", "A.B-C_D"):
            ok, cleaned, err = validate_name(n)
            assert ok is True, f"{n!r} should be accepted, but errored: {err}"
            assert cleaned == n
            assert err == ""

    def test_strips_quotes_and_whitespace(self):
        ok, cleaned, _ = validate_name('  "DAY01"  ')
        assert ok is True
        assert cleaned == "DAY01"

    def test_parent_traversal_rejected(self):
        for n in ("../ESCAPED", "..", "a/../../x", "../../../etc/evil"):
            ok, _, err = validate_name(n)
            assert ok is False, f"{n!r} should be rejected"
            assert err

    def test_path_separator_rejected(self):
        for n in ("a/b", "/abs/path", "sub\\dir", "trailing/"):
            ok, _, err = validate_name(n)
            assert ok is False, f"{n!r} should be rejected"
            assert err

    def test_dot_rejected(self):
        ok, _, err = validate_name(".")
        assert ok is False
        assert err

    def test_empty_rejected(self):
        for n in ("", "   ", None, '""'):
            ok, _, err = validate_name(n)
            assert ok is False, f"{n!r} should be rejected"
            assert err == "Name must not be empty"

    def test_normalized_escape_forms_rejected(self):
        # Equivalent forms such as ./.. must not slip through
        for n in ("./..", "../.", "a/.."):
            ok, _, _ = validate_name(n)
            assert ok is False, f"{n!r} should be rejected"


class TestIsSameVolume:
    """Same-volume source and target must be detected, and different volumes must not be blocked."""

    def test_different_volumes_not_flagged(self):
        def fake_uuid(path):
            return "UUID-CARD" if "CARD" in path else "UUID-ARRAY"
        with mock.patch("dit.disk.get_volume_uuid", side_effect=fake_uuid):
            assert is_same_volume("/Volumes/CARD", "/Volumes/ARRAY") is False

    def test_same_uuid_flagged(self):
        with mock.patch("dit.disk.get_volume_uuid", return_value="SAME-UUID"):
            assert is_same_volume("/tmp", "/var/folders") is True

    def test_two_cards_not_flagged(self):
        def fake_uuid(path):
            return "UUID-A" if path.endswith("CARDA") else "UUID-B"
        with mock.patch("dit.disk.get_volume_uuid", side_effect=fake_uuid):
            assert is_same_volume("/Volumes/CARDA", "/Volumes/CARDB") is False

    def test_dest_inside_src_always_flagged(self, tmp_path):
        # Whatever the uuid, a target nested inside the source is always a dangerous setup
        inner = tmp_path / "BACKUP"
        inner.mkdir()
        with mock.patch("dit.disk.get_volume_uuid", return_value="X"):
            assert is_same_volume(str(tmp_path), str(inner)) is True

    def test_falls_back_to_st_dev(self, tmp_path):
        # Falls back to st_dev when no uuid is available; tmp_path is trivially on its own volume
        with mock.patch("dit.disk.get_volume_uuid", return_value=None):
            assert is_same_volume(str(tmp_path), str(tmp_path)) is True

    def test_missing_path_returns_false(self):
        assert is_same_volume("/definitely/not/here", "/tmp") is False

    def test_empty_input_returns_false(self):
        assert is_same_volume("", "/tmp") is False
        assert is_same_volume("/tmp", "") is False


class TestGetMountPoint:

    def test_root_is_mount(self):
        # / is always a mount point
        assert get_mount_point("/") == "/"

    def test_volume_mount(self, tmp_path):
        # tmp_path is not a mount point, so the lookup walks upwards
        mount = get_mount_point(str(tmp_path))
        # Should find / or /tmp or similar
        assert mount and os.path.ismount(mount)

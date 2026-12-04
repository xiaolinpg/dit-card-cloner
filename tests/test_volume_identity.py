"""
Volume identity and duplicate-volume-name tests.

Goal: do not depend on whichever volumes happen to be mounted on this
machine. Instead, use mocks to cover the system configurations actually
encountered in the field, so the code is equally correct on someone
else's machine.

Scenarios covered:
- Duplicate volume names (Untitled / Untitled 1) that are different cards
- Duplicate volume names that are the same card (user picked the wrong one)
- No external volumes at all (system disk only)
- FAT/exFAT volumes without a VolumeUUID
- Mount point changes after the same card is reinserted
- Path prefix trap (/Volumes/CARD vs /Volumes/CARD_evil)
"""

import os
import tempfile
from unittest import mock

import pytest

from dit import disk, state
from dit.app import create_app
from dit.routes import common as common_routes
from dit.routes.phase1 import _find_conflicting_slot


def _ident(whole, uuid=None, disk_id=None):
    return {
        "mount": None,
        "volume_uuid": uuid,
        "disk_id": disk_id or whole,
        "whole_disk": whole,
        "media_name": "",
    }


class TestSamePhysicalVolume:
    """Physical volume comparison: whole-disk identity first, UUID as fallback."""

    def test_same_whole_disk_different_uuid(self):
        """Same card but a different UUID (reformatted): still the same physical volume."""
        assert disk.same_physical_volume(
            _ident("disk8", "AAA"), _ident("disk8", "BBB")) is True

    def test_different_disks_same_uuid(self):
        """Two cards that happen to share a UUID must not be mistaken for one card."""
        assert disk.same_physical_volume(
            _ident("disk8", "AAA"), _ident("disk9", "AAA")) is False

    def test_falls_back_to_uuid(self):
        """Falls back to the UUID when the whole-disk identity is missing."""
        a = {"whole_disk": None, "volume_uuid": "AAA"}
        b = {"whole_disk": None, "volume_uuid": "AAA"}
        assert disk.same_physical_volume(a, b) is True

    def test_no_uuid_no_whole_disk(self):
        """Both missing: cannot decide, so do not block."""
        a = {"whole_disk": None, "volume_uuid": None}
        b = {"whole_disk": None, "volume_uuid": None}
        assert disk.same_physical_volume(a, b) is False

    def test_none_inputs(self):
        assert disk.same_physical_volume(None, _ident("disk8")) is False
        assert disk.same_physical_volume(_ident("disk8"), None) is False
        assert disk.same_physical_volume(None, None) is False


class TestDuplicateVolumeNames:
    """Duplicate volume names are the most likely source of trouble on a DIT set."""

    def test_duplicate_names_are_different_disks(self):
        """Untitled and Untitled 1 pointing at different cards must not conflict."""
        card_a = _ident("disk8", "UUID-A")
        card_b = _ident("disk9", "UUID-B")
        assert disk.same_physical_volume(card_a, card_b) is False

    def test_duplicate_names_same_disk_conflicts(self):
        """Both slots point at /Volumes/Untitled* but are really the same card: flag it."""
        state.jobs.clear()
        state.job_queues.clear()
        jid = state.create_job("1", "/Volumes/Untitled", "/dest", "T", True)
        state.record_source_identity(jid, "1", _ident("disk8", "UUID-A"))

        # Slot 2 also selected this card (even though the path says Untitled 1)
        conflict = _find_conflicting_slot("2", _ident("disk8", "UUID-A"))
        assert conflict == "1"

    def test_without_uuid_still_detects_via_whole_disk(self):
        """exFAT/FAT volumes may have no UUID; whole-disk identity still recognizes the card."""
        state.jobs.clear()
        state.job_queues.clear()
        jid = state.create_job("1", "/Volumes/CARD", "/dest", "T", True)
        state.record_source_identity(jid, "1", _ident("disk8", None))

        assert _find_conflicting_slot("2", _ident("disk8", None)) == "1"


class TestConflictDetectionRules:
    def setup_method(self):
        state.jobs.clear()
        state.job_queues.clear()

    def test_finished_slots_do_not_conflict(self):
        """Finished slots do not block: the same card is reused in rotation on set."""
        jid = state.create_job("1", "/src", "/dest", "T", True)
        state.record_source_identity(jid, "1", _ident("disk8"))
        state.update_task(jid, "1", status="phase1_complete")
        assert _find_conflicting_slot("2", _ident("disk8")) is None

    def test_error_slot_does_not_conflict(self):
        jid = state.create_job("1", "/src", "/dest", "T", True)
        state.record_source_identity(jid, "1", _ident("disk8"))
        state.update_task(jid, "1", status="error")
        assert _find_conflicting_slot("2", _ident("disk8")) is None

    def test_same_slot_never_conflicts(self):
        jid = state.create_job("1", "/src", "/dest", "T", True)
        state.record_source_identity(jid, "1", _ident("disk8"))
        assert _find_conflicting_slot("1", _ident("disk8")) is None

    def test_empty_identity_no_conflict(self):
        assert _find_conflicting_slot("2", None) is None
        assert _find_conflicting_slot("2", {}) is None


class TestListVolumesGenerality:
    """list_volumes must handle any system configuration, not just this machine."""

    def _patch_dir(self, names, sys_names=()):
        """Simulate the given volume names existing under /Volumes.

        list_volumes uses os.path.isdir / os.listdir, so patch those two
        symbols on the dit.disk module (only the references inside that
        module). Anything that is not /Volumes falls through to the real
        implementation, so other path checks are unaffected.
        """
        real_isdir = os.path.isdir
        real_listdir = os.listdir

        def fake_listdir(p="."):
            if p == "/Volumes":
                return list(names)
            return real_listdir(p)

        def fake_isdir(p):
            if p == "/Volumes":
                return True
            if p.startswith("/Volumes/") and p.count("/") == 2:
                return os.path.basename(p) in names
            return real_isdir(p)

        def fake_info(p):
            return {"total": "100 GB", "free": "50 GB", "device": "/dev/disk9s1"}

        def fake_system(p):
            return os.path.basename(p) in sys_names

        fake_path = mock.MagicMock(wraps=os.path)
        fake_path.isdir = fake_isdir
        fake_os = mock.MagicMock(wraps=os)
        fake_os.path = fake_path
        fake_os.listdir = fake_listdir
        fake_os.path.isdir = fake_isdir

        return mock.patch.multiple(
            "dit.disk",
            os=fake_os,
            _volume_info=fake_info,
            is_system_volume_path=fake_system,
        )

    def test_no_external_volumes(self):
        """With only the system disk, do not crash and keep places available."""
        with self._patch_dir(["Macintosh HD"], sys_names=("Macintosh HD",)):
            spots = disk.list_volumes()
        devices = [s for s in spots if s["group"] == "devices"]
        assert len(devices) == 1
        assert devices[0]["system"] is True
        assert any(s["group"] == "places" for s in spots)

    def test_duplicate_names_both_listed(self):
        """Duplicate volume names must be listed separately, never deduplicated."""
        with self._patch_dir(["Untitled", "Untitled 1"]):
            spots = disk.list_volumes()
        devices = [s for s in spots if s["group"] == "devices"]
        labels = [d["label"] for d in devices]
        assert labels == ["Untitled", "Untitled 1"]

    def test_no_volumes_dir(self):
        """Do not crash when not on macOS or when /Volumes does not exist."""
        with mock.patch("dit.disk.os.path.isdir", return_value=False):
            spots = disk.list_volumes()
        assert all(s["group"] == "places" for s in spots)


class TestPathPrefixSafety:
    """'/Volumes/CARD' must not treat '/Volumes/CARD_evil' as its own child."""

    def test_sibling_with_common_prefix_rejected(self):
        assert common_routes._is_within("/Volumes/CARD_evil/x", "/Volumes/CARD") is False

    def test_duplicate_name_sibling_rejected(self):
        """Untitled 1 does not belong to Untitled."""
        assert common_routes._is_within(
            "/Volumes/Untitled 1/file.md5", "/Volumes/Untitled") is False

    def test_real_child_accepted(self):
        d = tempfile.mkdtemp()
        try:
            child = os.path.join(d, "sub", "f.txt")
            os.makedirs(os.path.dirname(child))
            open(child, "w").close()
            assert common_routes._is_within(child, d) is True
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)

    def test_self_accepted(self):
        assert common_routes._is_within("/tmp", "/tmp") is True

    def test_escape_rejected(self):
        assert common_routes._is_within("/etc/passwd", "/tmp") is False


class TestDownloadRouteUsesSafeCheck:
    def test_route_has_is_within_helper(self):
        import inspect
        src = inspect.getsource(common_routes.api_download_file)
        assert "_is_within" in src, "download route must use _is_within for ownership checks"
        assert "filepath.startswith(first_target)" not in src

class TestResumeVolumeMatching:
    """Reconnect check on resume: duplicate names must not be mixed up."""

    def _state(self, uuid=None, device=None):
        from dit import resume
        return resume.new_job_state(
            "j", "phase1", "/Volumes/Untitled", "/dest", "T",
            src_volume_uuid=uuid, src_device_id=device,
        )

    def test_match_by_whole_disk(self):
        from dit import resume
        st = self._state(device="disk8")
        with mock.patch("dit.disk.get_volume_identity",
                        return_value=_ident("disk8", "OTHER")):
            assert resume._same_volume_as_recorded("/Volumes/X", st["source"]) is True

    def test_mismatch_when_different_disk(self):
        from dit import resume
        st = self._state(device="disk8")
        with mock.patch("dit.disk.get_volume_identity",
                        return_value=_ident("disk9", "SAME")):
            assert resume._same_volume_as_recorded("/Volumes/X", st["source"]) is False

    def test_duplicate_name_different_card_detected(self):
        """On resume the user picked a same-named but different card: treat as a mismatch."""
        from dit import resume
        st = self._state(uuid="UUID-A", device="disk8")
        with mock.patch("dit.disk.get_volume_identity",
                        return_value=_ident("disk9", "UUID-B")):
            assert resume._same_volume_as_recorded(
                "/Volumes/Untitled 1", st["source"]) is False

    def test_unknown_returns_none(self):
        """No device information in the record: None (do not block)."""
        from dit import resume
        st = self._state()
        assert resume._same_volume_as_recorded("/Volumes/X", st["source"]) is None

    def test_falls_back_to_uuid(self):
        from dit import resume
        st = self._state(uuid="UUID-A")
        with mock.patch("dit.disk.get_volume_identity",
                        return_value={"whole_disk": None, "volume_uuid": "UUID-A"}):
            assert resume._same_volume_as_recorded("/Volumes/X", st["source"]) is True


class TestSubdirectoryOverlap:
    """Subdirectory scenarios: same volume is always rejected, overlapping or not.

    Real-world triggers:
      - Source is /Volumes/CARD/DCIM/100CANON and the target parent is
        accidentally another place on the card
      - Source is a subdirectory and the target is accidentally the card root
      - The target happens to fall inside the source subtree (infinite recursive copy)
    """

    def _layout(self):
        base = tempfile.mkdtemp()
        card = os.path.join(base, "CARD")
        for d in ("DCIM/100CANON", "DCIM/101CANON", "BACKUP"):
            os.makedirs(os.path.join(card, d))
        array = os.path.join(base, "ARRAY")
        os.makedirs(array)
        return base, card, array

    def _patch_volumes(self, card):
        real_card = os.path.realpath(card)

        def fake_uuid(p):
            rp = os.path.realpath(p)
            try:
                inside = os.path.commonpath([rp, real_card]) == real_card
            except ValueError:
                inside = False
            return "VOL-CARD" if inside else "VOL-ARRAY"

        return mock.patch("dit.disk.get_volume_uuid", side_effect=fake_uuid)

    def test_subdir_to_sibling_subdir_rejected(self):
        """Source is a card subdirectory and target is another card subdirectory: reject."""
        base, card, _ = self._layout()
        try:
            src = os.path.join(card, "DCIM", "100CANON")
            dst = os.path.join(card, "DCIM", "101CANON")
            with self._patch_volumes(card):
                assert disk.is_same_volume(src, dst) is True
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)

    def test_subdir_to_card_root_rejected(self):
        """Source is a card subdirectory and target is the card root: reject."""
        base, card, _ = self._layout()
        try:
            src = os.path.join(card, "DCIM", "100CANON")
            with self._patch_volumes(card):
                assert disk.is_same_volume(src, card) is True
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)

    def test_subdir_to_unrelated_dir_on_card_rejected(self):
        """Source is a subdirectory and target is an unrelated BACKUP on the card: still reject (same volume)."""
        base, card, _ = self._layout()
        try:
            src = os.path.join(card, "DCIM", "100CANON")
            dst = os.path.join(card, "BACKUP")
            with self._patch_volumes(card):
                assert disk.is_same_volume(src, dst) is True
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)

    def test_card_root_to_subdir_rejected(self):
        base, card, _ = self._layout()
        try:
            dst = os.path.join(card, "DCIM")
            with self._patch_volumes(card):
                assert disk.is_same_volume(card, dst) is True
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)

    def test_subdir_to_other_volume_allowed(self):
        """Source is a card subdirectory and target is another disk: allow."""
        base, card, array = self._layout()
        try:
            src = os.path.join(card, "DCIM", "100CANON")
            with self._patch_volumes(card):
                assert disk.is_same_volume(src, array) is False
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)

    def test_target_inside_source_detected(self):
        """A target inside the source subtree must produce a precise recursive-copy hint."""
        base, card, _ = self._layout()
        try:
            src = os.path.join(card, "DCIM")
            inner = os.path.join(card, "DCIM", "100CANON")
            assert disk.target_inside_source(src, inner) is True
            assert disk.target_inside_source(inner, src) is False
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)

    def test_similar_prefix_not_treated_as_nested(self):
        """/a/CARD and /a/CARD 2 are not in a containing relationship."""
        base, card, _ = self._layout()
        try:
            twin = card + " 2"
            os.makedirs(twin)
            assert disk.target_inside_source(card, twin) is False
            assert disk.paths_overlap(card, twin) is False
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)


class TestPathsOverlap:
    def test_equal_paths_overlap(self):
        assert disk.paths_overlap("/a/b", "/a/b") is True

    def test_parent_child_overlap(self):
        assert disk.paths_overlap("/a", "/a/b") is True
        assert disk.paths_overlap("/a/b", "/a") is True

    def test_siblings_do_not_overlap(self):
        assert disk.paths_overlap("/a/b", "/a/c") is False

    def test_prefix_trap(self):
        assert disk.paths_overlap("/a/CARD", "/a/CARD 2") is False
        assert disk.paths_overlap("/a/CARD", "/a/CARD_evil") is False

    def test_empty(self):
        assert disk.paths_overlap("", "/a") is False
        assert disk.paths_overlap(None, "/a") is False

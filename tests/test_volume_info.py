"""
Sidebar volume capacity readings (v0.9.2).

Problem: on macOS statvfs returns wrong block counts for exFAT volumes larger
than 2TB; in practice "free space greater than total capacity" was observed.
The sidebar used shutil.disk_usage (statvfs) while the pre-copy space check
used df -kP, so the display was wrong even though the copy was right.

Fix: _volume_info prefers df -kP and only falls back to statvfs when parsing
fails.
"""

import os
from types import SimpleNamespace
from unittest import mock

from dit import disk


HEADER = "Filesystem 1024-blocks Used Available Capacity Mounted on"

# The three samples below are real output captured from df -kP on this machine
EXFAT_12T = (
    HEADER + "\n"
    "/dev/disk17s2 11719654656 1760371712 9959282944 16% /Volumes/backup-01\n"
)
EXFAT_6T_SPACE = (
    HEADER + "\n"
    "/dev/disk16s1 5860372736 3010023424 2850349312 52% /Volumes/Elements SE\n"
)
APFS_2T = (
    HEADER + "\n"
    "/dev/disk15s1 1953309744 1614875944 338140992 83% /Volumes/WD_BLACK\n"
)


def _df_result(stdout, returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


class TestDfUsage:
    def test_parses_exfat_12t(self):
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result(EXFAT_12T)):
            total, free, device = disk._df_usage("/Volumes/backup-01")
        assert device == "/dev/disk17s2"
        assert total == 11719654656 * 1024
        assert free == 9959282944 * 1024

    def test_parses_mount_point_with_space(self):
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result(EXFAT_6T_SPACE)):
            total, free, device = disk._df_usage("/Volumes/Elements SE")
        assert device == "/dev/disk16s1"
        assert total == 5860372736 * 1024
        assert free == 2850349312 * 1024

    def test_returns_none_on_failure(self):
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result("", returncode=1)):
            assert disk._df_usage("/Volumes/x") is None

    def test_returns_none_on_garbage(self):
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result(HEADER + "\ngarbage\n")):
            assert disk._df_usage("/Volumes/x") is None

    def test_returns_none_on_exception(self):
        with mock.patch.object(disk.subprocess, "run",
                               side_effect=OSError("boom")):
            assert disk._df_usage("/Volumes/x") is None


class TestVolumeInfoUsesDf:
    def test_exfat_no_longer_reports_free_greater_than_total(self):
        """Core regression for this fix: free space must not exceed total capacity."""
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result(EXFAT_12T)):
            info = disk._volume_info("/Volumes/backup-01")
        assert info["total"] == "12.0 TB"
        assert info["free"] == "10.2 TB"
        # The old implementation showed total=1.0 TB / free=1.4 TB
        assert info["free"] != "1.4 TB"
        assert info["device"] == "/dev/disk17s2"

    def test_apfs_unchanged(self):
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result(APFS_2T)):
            info = disk._volume_info("/Volumes/WD_BLACK")
        assert info["total"] == "2.0 TB"
        assert info["free"] == "346.3 GB"

    def test_elements_se(self):
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result(EXFAT_6T_SPACE)):
            info = disk._volume_info("/Volumes/Elements SE")
        assert info["total"] == "6.0 TB"
        assert info["free"] == "2.9 TB"


class TestFallback:
    def test_df_failure_falls_back_to_statvfs(self):
        fake = SimpleNamespace(total=500_000_000_000, free=100_000_000_000)
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result("", returncode=1)), \
             mock.patch.object(disk.shutil, "disk_usage",
                               return_value=fake):
            info = disk._volume_info("/Volumes/x")
        assert info["total"] == "500.0 GB"
        assert info["free"] == "100.0 GB"
        assert info["device"] == ""

    def test_statvfs_failure_returns_empty(self):
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result("", returncode=1)), \
             mock.patch.object(disk.shutil, "disk_usage",
                               side_effect=OSError("gone")):
            info = disk._volume_info("/Volumes/x")
        assert info == {"total": "", "free": "", "device": ""}


class TestListVolumesUsesDf:
    def test_spots_carry_df_values(self):
        with mock.patch.object(disk.subprocess, "run",
                               return_value=_df_result(EXFAT_12T)), \
             mock.patch.object(disk.os, "listdir",
                               return_value=["backup-01"]), \
             mock.patch.object(disk.os.path, "isdir", return_value=True), \
             mock.patch.object(disk, "is_system_volume_path",
                               return_value=False):
            spots = disk.list_volumes()
        devices = [s for s in spots if s["group"] == "devices"]
        assert devices and devices[0]["free"] == "10.2 TB"
        assert devices[0]["total"] == "12.0 TB"
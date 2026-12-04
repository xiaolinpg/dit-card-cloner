"""
Regression for how free space is displayed (G1).

Problem: _human_size computed in 1024-based units but labelled them "GB",
which differs by about 7% from the 1000-based units macOS Finder / df -H
use (59.7 GB was shown as 55.6 GB), so people on set thought the tool
miscalculated.

Also fixed: the phase 1 low-space log divided a KB value by //1024//1024 and
labelled it GB, which actually yields MB (55 GB was shown as 0 GB).
"""

import re
import inspect

from dit import disk, phase1


class TestHumanSizeUsesDecimal:
    def test_matches_finder_style(self):
        """59.7 GB must display as 59.7 GB (1000-based), not 55.6."""
        assert disk._human_size(59_709_149_184) == "59.7 GB"

    def test_one_gigabyte_decimal(self):
        assert disk._human_size(1_000_000_000) == "1.0 GB"

    def test_1024_cubed_is_not_one_gb(self):
        """1024 cubed bytes is slightly more than 1.0 GB in 1000-based units."""
        assert disk._human_size(1024 ** 3) == "1.1 GB"

    def test_terabyte(self):
        assert disk._human_size(2_500_000_000_000) == "2.5 TB"

    def test_bytes_value(self):
        assert disk._human_size(512) == "512 B"

    def test_invalid_input(self):
        assert disk._human_size(None) == ""
        assert disk._human_size("abc") == ""


class TestHumanSizeKb:
    def test_kb_to_decimal(self):
        kb = 59_709_149_184 / 1024
        assert disk.human_size_kb(kb) == "59.7 GB"

    def test_zero(self):
        assert disk.human_size_kb(0) == "0 B"

    def test_invalid(self):
        assert disk.human_size_kb(None) == ""


class TestPhase1UnitBugFixed:
    def test_space_log_uses_kb_helper(self):
        src = inspect.getsource(phase1)
        # The low-space log must go through human_size_kb, not a raw //1024//1024
        assert "disk.human_size_kb(buffered)" in src
        assert "disk.human_size_kb(dest_free)" in src
        assert "dest_free // 1024 // 1024}GB" not in src

    def test_no_wrong_gb_label(self):
        src = inspect.getsource(phase1)
        assert not re.search(r"\{[a-z_]+ // 1024 // 1024\}GB", src), \
            "a KB value must no longer be labelled GB directly"
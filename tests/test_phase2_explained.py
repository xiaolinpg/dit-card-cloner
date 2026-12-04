"""
The UI must explain what Phase 2 does differently from Phase 1.

Without this, users see two phases that both say "copy" and cannot tell that
Phase 1 verifies every MD5 while Phase 2 only checks file count and size.

Regression note: an earlier version inserted the note with a loop that used
str.replace(old, new, 1); because the replacement contains the search text,
all three copies landed in slot 1. Counting notes alone missed it, so these
tests assert position, not just totals.
"""

import os
import re

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
TEMPLATE = os.path.join(ROOT, "dit", "templates", "index.html")

NOTE_RE = re.compile(r'<div class="section-note">(.*?)</div>', re.S)


def _html():
    with open(TEMPLATE, encoding="utf-8") as f:
        return f.read()


def _slot_sections(html):
    """Return the HTML slice of each slot's Phase 2 content block."""
    parts = html.split('<div class="phase2-content">')
    assert len(parts) == 4, f"expected 3 slot blocks, found {len(parts) - 1}"
    return parts[1:]


class TestPhase2IsExplained:
    def test_each_slot_has_exactly_one_note(self):
        slots = _slot_sections(_html())
        for i, block in enumerate(slots, 1):
            count = len(NOTE_RE.findall(block))
            assert count == 1, f"slot {i} has {count} notes, expected 1"

    def test_note_sits_at_the_top_of_each_phase2_block(self):
        """The note must precede the first form group, not follow it."""
        for i, block in enumerate(_slot_sections(_html()), 1):
            note_at = block.find('<div class="section-note">')
            form_at = block.find('<div class="form-group">')
            assert note_at != -1, f"slot {i} has no note"
            assert form_at != -1, f"slot {i} has no form group"
            assert note_at < form_at, \
                f"slot {i} note should come before the inputs"

    def test_note_states_the_verification_difference(self):
        for i, block in enumerate(_slot_sections(_html()), 1):
            note = NOTE_RE.search(block).group(1)
            assert "checks file count and size" in note, f"slot {i}"
            assert "MD5" in note, f"slot {i}"
            assert "md5 -c" in note, f"slot {i}"

    def test_note_does_not_claim_full_verification(self):
        for i, block in enumerate(_slot_sections(_html()), 1):
            note = NOTE_RE.search(block).group(1).lower()
            for misleading in ("verifies every file", "byte-for-byte",
                               "fully verified", "md5 verified"):
                assert misleading not in note, f"slot {i}: {misleading}"

    def test_total_note_count_matches_slot_count(self):
        html = _html()
        assert html.count('<div class="section-note">') == 3
        assert html.count('<div class="phase2-content">') == 3

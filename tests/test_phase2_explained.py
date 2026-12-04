"""
The UI must explain what Phase 2 does differently from Phase 1.

Without this, users see two phases that both say "copy" and cannot tell that
Phase 1 verifies every MD5 while Phase 2 only checks file count and size.
"""

import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
TEMPLATE = os.path.join(ROOT, "dit", "templates", "index.html")


def _html():
    with open(TEMPLATE, encoding="utf-8") as f:
        return f.read()


class TestPhase2IsExplained:
    def test_every_slot_shows_the_note(self):
        html = _html()
        assert html.count('class="section-note"') == 3, \
            "each of the three slots needs the Phase 2 explanation"

    def test_note_states_the_verification_difference(self):
        html = _html()
        idx = html.index('class="section-note"')
        note = html[idx:idx + 700]
        assert "checks file count and size" in note
        assert "MD5" in note
        assert "md5 -c" in note

    def test_note_does_not_claim_full_verification(self):
        html = _html()
        idx = html.index('class="section-note"')
        note = html[idx:idx + 700].lower()
        for misleading in ("verifies every file", "byte-for-byte",
                           "fully verified", "md5 verified"):
            assert misleading not in note

"""
Browse multi-select contract (structural check).

The phase 2 "golden copy" browser supports multi-select within one directory
level; changing directories clears the selection, so duplicate names or
parent/child nesting cannot occur. The selection is shown as a list of chips,
and the distribute button switches to the serial batch API at two or more
items, so there is no separate batch button any more.
"""

import os


def _html():
    path = os.path.join(os.path.dirname(__file__), "..", "dit",
                        "templates", "index.html")
    return open(path, encoding="utf-8").read()


class TestMultiSelectContract:
    def test_first_target_browse_enables_multi(self):
        html = _html()
        assert html.count("browseFolder('firstTarget") == 3
        assert html.count(", true)\">Browse… (multi-select)</button>") == 3, \
            "the golden-copy browse button of all three slots must enable multi-select"

    def test_other_browse_stays_single(self):
        html = _html()
        # src / dest / backupDest must not carry the multi-select argument
        for field in ("src1", "dest1", "backupDest1"):
            marker = f"browseFolder('{field}',"
            idx = html.index(marker)
            tail = html[idx:idx + 160]
            assert ", true)" not in tail, f"{field} must not enable multi-select"

    def test_multi_mode_renders_checkbox(self):
        html = _html()
        assert "finder-check" in html
        assert "browserTarget.picked" in html

    def test_navigation_clears_selection(self):
        html = _html()
        assert "moved && browserTarget.multi" in html
        assert "browserTarget.picked = new Set()" in html

    def test_confirm_returns_all_picked(self):
        html = _html()
        assert "paths = [...bt.picked]" in html

    def test_chips_rendered_per_slot(self):
        html = _html()
        for n in (1, 2, 3):
            assert f'id="srcChips{n}"' in html
        assert "renderSourceChips" in html

    def test_old_batch_button_removed(self):
        html = _html()
        assert "btnBatch_" not in html
        assert "openBatchModal" not in html

    def test_two_or_more_goes_batch(self):
        html = _html()
        assert "if (dirs.length >= 2)" in html
        assert "startBatchForSlot(slot, backupDest, dirs)" in html

    def test_single_selection_uses_normal_flow(self):
        html = _html()
        # A single selection still writes back to the input, keeping resume and unsealed confirmation
        assert "paths.length > 1" in html
        assert "input.value = paths[0] || ''" in html

class TestChipsDropdown:
    """The multi-select summary shows in the original input and the dropdown hangs below it."""

    def test_combo_wrapper_exists(self):
        html = _html()
        for n in (1, 2, 3):
            assert f'id="comboWrap{n}"' in html
            assert f'id="srcChips{n}"' in html

    def test_dropdown_inside_combo(self):
        html = _html()
        # srcChips must sit inside comboWrap (absolutely positioned relative to the input)
        i = html.index('id="comboWrap1"')
        j = html.index('id="srcChips1"', i)
        k = html.index('</div>', j)
        seg = html[i:k]
        assert 'id="srcChips1"' in seg

    def test_dropdown_is_absolute(self):
        html = _html()
        css = html[html.index('.source-chips {'):html.index('.source-chips.open')]
        assert "position: absolute" in css
        assert "top: calc(100% + 6px)" in css

    def test_input_shows_summary_when_multi(self):
        html = _html()
        assert "${dirs.length} directories selected" in html
        assert "inp.readOnly = true" in html

    def test_click_input_toggles(self):
        html = _html()
        assert "onclick=\"toggleCombo(1)\"" in html
        assert "function toggleCombo(slot)" in html

    def test_outside_click_closes(self):
        html = _html()
        assert "source-chips.open" in html
        assert "el.parentElement.contains(ev.target)" in html

    def test_old_details_removed(self):
        html = _html()
        assert "src-details" not in html

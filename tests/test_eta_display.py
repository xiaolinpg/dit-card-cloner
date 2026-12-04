"""
Remaining-time display in the footer (v0.8.9).

Frontend display only: the backend writes the ETA into the [P1]/[P2]
progress line every 2 seconds, and this code parses it and appends it to
the slot footer text. The verification stage has no reliable progress
callback, so the ETA only shows during copying.
"""

import os


def _html():
    path = os.path.join(os.path.dirname(__file__), "..", "dit",
                        "templates", "index.html")
    return open(path, encoding="utf-8").read()


class TestEtaParsing:
    def test_helper_exists(self):
        html = _html()
        assert "function lastEtaSeconds(logs)" in html
        assert "function formatEta(seconds)" in html

    def test_regex_covers_p1_and_p2(self):
        html = _html()
        assert "\\[P[12]\\]" in html, "must match both P1 and P2"
        assert "ETA\\s+(\\d+)s" in html, "must capture the ETA seconds"
        assert "MB\\/s" in html, "must match the speed segment too, to avoid matching other log lines"

    def test_takes_latest_progress_line(self):
        """Scan backwards and take the most recent progress line (the log keeps scrolling)."""
        html = _html()
        idx = html.index("function lastEtaSeconds")
        body = html[idx:idx + 500]
        assert "for (let i = logs.length - 1; i >= 0; i--)" in body


class TestEtaFormatting:
    def test_branches_present(self):
        html = _html()
        idx = html.index("function formatEta")
        body = html[idx:idx + 900]
        assert "Calculating remaining time…" in body, "ETA=0 (insufficient samples) needs fallback text"
        assert "about ${seconds}s left" in body
        assert "about ${m}m ${s}s left" in body
        assert "about ${h}h ${m}m left" in body

    def test_zero_eta_is_computing(self):
        html = _html()
        idx = html.index("function formatEta")
        body = html[idx:idx + 400]
        assert "seconds <= 0" in body


class TestFooterIntegration:
    def test_only_copy_stages_show_eta(self):
        html = _html()
        idx = html.index("function updateSlotUI")
        body = html[idx:idx + 1200]
        assert "task.status === 'phase1_syncing'" in body
        assert "task.status === 'phase2_copying'" in body
        # Verification / completed states must not show an ETA
        assert "phase2_verifying" not in body
        assert "phase1_hashing" not in body

    def test_appends_to_existing_message(self):
        html = _html()
        assert "footerText += ' · ' + formatEta(eta);" in html

    def test_missing_eta_keeps_original_text(self):
        html = _html()
        assert "if (eta !== null)" in html, \
            "append nothing when no ETA is available"

    def test_progress_bar_untouched(self):
        """The progress bar is left unchanged here (it already exists and the log already shows speed)."""
        html = _html()
        # The progress bar still parses only the percentage; no speed/ETA was added
        assert "match(/\\[P2\\]\\s+(\\d+)\\/(\\d+)\\s+([\\d.]+)%\\s*\\|/)" in html

class TestBatchPosition:
    """During a batch the footer shows "directory N/M"."""

    def test_helper_exists(self):
        html = _html()
        assert "function lastBatchPosition(logs)" in html

    def test_regex_matches_batch_marker(self):
        html = _html()
        idx = html.index("function lastBatchPosition")
        body = html[idx:idx + 400]
        assert "Batch" in body
        assert "/Batch\\s+(\\d+)\\/(\\d+):/" in body

    def test_cached_to_survive_log_rolling(self):
        """On slow directories the marker line is pushed out by the 200-line log cap, so it must be cached."""
        html = _html()
        assert "let slotBatchPos = {};" in html
        assert "if (pos) slotBatchPos[slot] = pos;" in html

    def test_cleared_on_new_job(self):
        html = _html()
        idx = html.index("function connectSlotSSE")
        body = html[idx:idx + 500]
        assert "delete slotBatchPos[slot]" in body

    def test_cleared_on_final_status(self):
        html = _html()
        idx = html.index("const isFinal = [")
        body = html[idx:idx + 300]
        assert "delete slotBatchPos[slot]" in body

    def test_only_shown_for_multi_dir_batch(self):
        html = _html()
        idx = html.index("const p = slotBatchPos[slot];")
        body = html[idx:idx + 300]
        assert "p.total > 1" in body, "a single directory must not show \"1/1\""

    def test_shown_before_eta(self):
        html = _html()
        idx = html.index("const p = slotBatchPos[slot];")
        body = html[idx:idx + 400]
        assert body.index("directory ${p.index}/${p.total}") < body.index("formatEta(eta)")

    def test_final_states_unlock_inputs(self):
        """partial / conflict must also re-enable the inputs, otherwise nothing can be done after the job ends."""
        html = _html()
        idx = html.index("const isFinal = [")
        body = html[idx:idx + 200]
        assert "'partial'" in body and "'conflict'" in body

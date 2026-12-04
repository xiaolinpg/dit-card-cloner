"""
resume.py tests: throttled writes in StateFlusher.

Rewriting the whole job state after every completed file produces a lot of
pointless writes at tens of thousands of files. Once throttled it must still
guarantee a forced flush at the end, so no progress record is lost.
"""

import os
import tempfile
import shutil
import time

from dit import resume as resume_utils


class TestStateFlusher:
    def _mk(self, every=200, interval=999.0):
        """Set interval very high so only the every-count triggers a flush in this test."""
        d = tempfile.mkdtemp()
        state = {"files": {"done": [], "failed": [], "pending": []}}
        calls = []

        def fake_save(target, st):
            calls.append(target)

        flusher = resume_utils.StateFlusher(
            d, state, fake_save, every=every, interval=interval,
        )
        return d, flusher, calls, fake_save

    def test_batches_writes(self):
        d, flusher, calls, _ = self._mk(every=200)
        try:
            for i in range(1000):
                flusher.mark_dirty()
            # 1000 changes / flush every 200 = 5 flushes
            assert len(calls) == 5, f"actually flushed {len(calls)} times"
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_no_write_below_threshold(self):
        d, flusher, calls, _ = self._mk(every=200)
        try:
            for i in range(199):
                flusher.mark_dirty()
            assert len(calls) == 0
            assert flusher.pending == 199
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_force_flush_writes_remaining(self):
        """Force a flush at the end so even a sub-batch remainder is not lost."""
        d, flusher, calls, _ = self._mk(every=200)
        try:
            for i in range(250):
                flusher.mark_dirty()
            assert len(calls) == 1
            assert flusher.pending == 50

            flusher.flush(force=True)
            assert len(calls) == 2
            assert flusher.pending == 0
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_force_flush_when_empty(self):
        """force also flushes when nothing is pending (to guarantee the final state is written)."""
        d, flusher, calls, _ = self._mk(every=200)
        try:
            flusher.flush(force=True)
            assert len(calls) == 1
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_interval_triggers_write(self):
        """Time-interval trigger: flush even when the batch threshold is not reached."""
        d = tempfile.mkdtemp()
        calls = []
        flusher = resume_utils.StateFlusher(
            d, {}, lambda t, s: calls.append(t), every=10_000, interval=0.0,
        )
        try:
            flusher.mark_dirty()
            assert len(calls) == 1
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestFlusherIntegration:
    """With the real save: state can be read back after a forced flush."""

    def test_force_flush_persists_state(self):
        d = tempfile.mkdtemp()
        try:
            first_target = os.path.join(d, "project")
            os.makedirs(first_target)
            state = resume_utils.new_job_state(
                "j", "phase1", "/src", d, "project"
            )
            resume_utils.set_file_total(state, 3, 300)
            resume_utils.set_pending(state, ["a", "b", "c"])

            flusher = resume_utils.StateFlusher(
                first_target, state, resume_utils.save, every=1000,
            )
            resume_utils.add_done(state, "a", 100, "hash_a")
            flusher.mark_dirty()

            # Below the threshold, so the record is not on disk yet
            loaded = resume_utils.load(first_target)
            assert loaded is None or loaded["files"]["done"] == []

            flusher.flush(force=True)
            loaded = resume_utils.load(first_target)
            assert loaded is not None
            assert [i["rel"] for i in loaded["files"]["done"]] == ["a"]
        finally:
            shutil.rmtree(d, ignore_errors=True)
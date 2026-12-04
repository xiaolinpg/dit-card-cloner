"""
Stall detection regression in copy_pipeline (F9).

The old implementation killed the whole job as soon as it.next(timeout=3600)
timed out: with workers=1 on an HDD, a single file of several hundred GB
legitimately takes over an hour and was misjudged as a timeout. It now only
declares a stall after N consecutive windows with zero completions, and the
counter resets whenever a file still completes.

Fake Pool/iterators drive the result-consuming loop, so no real subprocess
is started.
"""

import multiprocessing as mp
from unittest import mock

import pytest

from dit import config, copy_pipeline
from dit.exceptions import CopyFailedError


class _FakeIt:
    def __init__(self, seq):
        self._seq = list(seq)

    def next(self, timeout=None):
        if not self._seq:
            raise StopIteration
        item = self._seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakePool:
    def __init__(self, it):
        self._it = it

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def imap_unordered(self, fn, tasks):
        return self._it

    def terminate(self):
        pass

    def join(self):
        pass


class _FakeCtx:
    def __init__(self, it):
        self._it = it

    def Pool(self, processes=None):
        return _FakePool(self._it)


def _run(seq, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.mxf").write_bytes(b"x" * 10)
    dst = tmp_path / "dst"
    dst.mkdir()
    it = _FakeIt(seq)
    with mock.patch.object(copy_pipeline.mp, "get_context",
                           return_value=_FakeCtx(it)):
        return copy_pipeline.copy_files_pipeline(
            "j", "1", str(src), str(dst), ["a.mxf"],
            {"type": "ssd", "bus": "usb", "filesystem": "apfs"},
            size_map={"a.mxf": 10}, log_func=lambda m: None)


class TestStallDetection:
    def test_single_stall_then_result_succeeds(self, tmp_path):
        """One window with no completion but a result right after: do not abort (a large file is still copying)."""
        seq = [mp.TimeoutError(), ("a.mxf", "h", None, "chunked")]
        out = _run(seq, tmp_path)
        assert out == {"a.mxf": "h"}

    def test_consecutive_stalls_abort(self, tmp_path):
        seq = [mp.TimeoutError() for _ in range(config.POOL_STALL_TIMEOUTS)]
        with pytest.raises(CopyFailedError):
            _run(seq, tmp_path)

    def test_stall_counter_resets_between_results(self, tmp_path):
        """Alternating timeouts and results must not accumulate to the threshold."""
        seq = []
        for i in range(config.POOL_STALL_TIMEOUTS + 1):
            seq.append(mp.TimeoutError())
            seq.append((f"f{i}.mxf", "h", None, "chunked"))
        # size_map must cover these names; _run hardcodes a.mxf, so build a custom run
        src = tmp_path / "src"; src.mkdir()
        dst = tmp_path / "dst"; dst.mkdir()
        names = [f"f{i}.mxf" for i in range(config.POOL_STALL_TIMEOUTS + 1)]
        for n in names:
            (src / n).write_bytes(b"x")
        it = _FakeIt(seq)
        with mock.patch.object(copy_pipeline.mp, "get_context",
                               return_value=_FakeCtx(it)):
            out = copy_pipeline.copy_files_pipeline(
                "j", "1", str(src), str(dst), names,
                {"type": "ssd", "bus": "usb", "filesystem": "apfs"},
                size_map={n: 1 for n in names}, log_func=lambda m: None)
        assert len(out) == len(names)
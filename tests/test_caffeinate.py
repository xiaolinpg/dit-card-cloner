"""
caffeinate regression (F10/F11):
- Bind to the parent PID (-w) so caffeinate exits when the service is killed and no longer leaks
- The verification stages (phase1 target-side MD5 / resume verification) are wrapped in Caffeinate too
"""

import inspect
import os
from unittest import mock

from dit import caffeinate, phase1, resume


class TestCaffeinateBindPid:
    def test_args_include_w_pid(self):
        with mock.patch.object(caffeinate.platform, "system", return_value="Darwin"), \
             mock.patch.object(caffeinate.shutil, "which", return_value="/usr/bin/caffeinate"), \
             mock.patch.object(caffeinate.subprocess, "Popen") as popen:
            with caffeinate.Caffeinate():
                pass
            args = popen.call_args[0][0]
            assert "-w" in args
            assert str(os.getpid()) in args
            assert "-i" in args and "-m" in args


class TestVerifyPhasesCovered:
    """The verification stages no longer hold their own guard; the phase 1 task boundary covers them."""

    def test_phase1_boundary_covers_verify(self):
        src = inspect.getsource(phase1)
        assert "with Caffeinate(log_func=log_func):" in src
        assert "_phase1_run_impl(" in src
        impl = src[src.index("def _phase1_run_impl"):]
        assert "hasher.generate_manifest" in impl, \
            "verification must live inside the guarded implementation body"

    def test_resume_verify_has_no_own_guard(self):
        """Resume verification is covered by the _phase1_run boundary guard and no longer wraps its own layer."""
        src = inspect.getsource(resume)
        assert "Caffeinate" not in src


class TestGuardAtTaskBoundary:
    def test_phase2_threads_guarded(self):
        """Both the single-directory and batch task threads hold the guard (it is not released between directories)."""
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "routes", "phase2.py")
        src = open(path, encoding="utf-8").read()
        assert src.count("with Caffeinate(log_func=lambda m: log.write(job_id, slot, m)):") == 2

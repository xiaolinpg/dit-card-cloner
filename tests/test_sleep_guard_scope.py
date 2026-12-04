"""
Scope constraints for the sleep guard (v0.8.11).

Principle: `with Caffeinate` may only appear at **task boundaries**, never
inside leaf functions. The guard belongs to the fact that "a task is
running", not to "this function is copying".

Background: holding the guard inside the copy function releases it as soon
as copying ends, but the later verification, cleanup, and scan of the next
directory still take a long time. If the display is already off and the
idle timer is past its threshold, the system sleeps the moment the guard is
released and the remaining work freezes.

Allowed locations (and only these):
  - phase1._phase1_run        phase 1 task boundary (copy + verify)
  - the two _run functions in routes/phase2.py   phase 2 task boundaries
    (single directory / whole batch)

The other modules (copy_pipeline / resume / hasher) must not hold the guard,
otherwise a second nested caffeinate process is started.
"""

import ast
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "dit")


def _guard_functions(rel_path):
    """Return the qualified names of functions holding Caffeinate (in order)."""
    path = os.path.join(ROOT, rel_path)
    tree = ast.parse(open(path, encoding="utf-8").read())
    found = []
    stack = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_With(self, node):
            for item in node.items:
                ce = item.context_expr
                if (isinstance(ce, ast.Call)
                        and isinstance(ce.func, ast.Name)
                        and ce.func.id == "Caffeinate"):
                    found.append(".".join(stack) if stack else "<module>")
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


class TestGuardsOnlyAtTaskBoundary:
    def test_leaf_modules_have_no_guard(self):
        assert _guard_functions("copy_pipeline.py") == [], \
            "the copy function must not hold the guard: task boundaries hold it centrally"
        assert _guard_functions("resume.py") == [], \
            "resume verification must not hold the guard"
        assert _guard_functions("hasher.py") == []

    def test_phase1_boundary_guarded(self):
        assert _guard_functions("phase1.py") == ["_phase1_run"]

    def test_phase2_boundaries_guarded(self):
        # Single-directory distribution plus the whole batch, one task boundary each
        assert _guard_functions("routes/phase2.py") == [
            "_start_batch_thread._run",
            "_start_phase2_thread._run",
        ]

    def test_phase2_distribute_not_guarded(self):
        """The callers (the two _run functions) hold the guard; it does not wrap another layer itself."""
        assert "phase2_distribute" not in _guard_functions("phase2.py")

    def test_no_nested_guard_possible(self):
        """No two guard layers may appear on one call chain, to avoid a second caffeinate process."""
        for rel in ("phase1.py", "phase2.py", "copy_pipeline.py",
                    "resume.py", "routes/phase2.py"):
            qualified = _guard_functions(rel)
            assert len(qualified) == len(set(qualified)), \
                f"{rel} has a duplicated guard in one function: {qualified}"
            # No ancestor function of any guard may hold the guard either
            for name in qualified:
                parts = name.split(".")
                for depth in range(1, len(parts)):
                    ancestor = ".".join(parts[:depth])
                    assert ancestor not in qualified, \
                        f"{rel} has a nested guard: {ancestor} contains {name}"

# ---------------------------------------------------------------------------
# Behaviour checks: the guard opens once for the whole batch and is not
# released when switching directories
# ---------------------------------------------------------------------------
import shutil
import tempfile
import time

import pytest

from dit import config, state
from dit.app import create_app
from dit.phase2 import RESULT_SUCCESS


class _FakeGuard:
    """Stand-in for Caffeinate that records enter/exit."""

    instances = []

    def __init__(self, log_func=None):
        self.active = False
        self.log_func = log_func
        _FakeGuard.instances.append(self)

    def __enter__(self):
        self.active = True
        return self

    def __exit__(self, *exc):
        self.active = False
        return False


@pytest.fixture
def clean_state():
    with state.jobs_lock:
        state.jobs.clear()
        state.job_queues.clear()
        state.phase2_running_targets.clear()
    _FakeGuard.instances.clear()
    yield
    with state.jobs_lock:
        state.jobs.clear()
        state.job_queues.clear()
        state.phase2_running_targets.clear()
    _FakeGuard.instances.clear()


def _make_dirs(n=2):
    base = tempfile.mkdtemp()
    parent = os.path.join(base, "SRC")
    os.makedirs(parent)
    dirs = []
    for i in range(n):
        d = os.path.join(parent, f"D{i}")
        os.makedirs(d)
        with open(os.path.join(d, "f.mxf"), "wb") as f:
            f.write(b"x" * 10)
        dirs.append(d)
    dst = os.path.join(base, "BACKUP")
    os.makedirs(dst)
    return base, dirs, dst


class TestGuardHeldAcrossBatch:
    def test_one_guard_for_whole_batch(self, clean_state):
        """Two directories in one batch: only one guard starts and both calls run inside it."""
        from unittest import mock
        base, dirs, dst = _make_dirs(2)
        try:
            active_during = []

            def fake_distribute(*a, **kw):
                active_during.append(any(g.active for g in _FakeGuard.instances))
                time.sleep(0.05)
                return RESULT_SUCCESS

            app = create_app()
            app.config["TESTING"] = True
            client = app.test_client()
            with mock.patch("dit.routes.phase2.Caffeinate", _FakeGuard), \
                 mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=fake_distribute), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                payload = {"slot": "1", "backup_dest": dst, "dirs": dirs}
                first = client.post("/api/start_phase2_batch", json=payload)
                assert first.get_json()["need_confirm"] is True
                r = client.post("/api/start_phase2_batch",
                                json={**payload, "plan": first.get_json()["plan"]})
                assert r.status_code == 200, r.get_json()
                jid = r.get_json()["job_id"]
                for _ in range(400):
                    if state.get_job(jid)["tasks"]["1"]["status"] in (
                            config.STATE_SUCCESS, config.STATE_PARTIAL,
                            config.STATE_ERROR):
                        break
                    time.sleep(0.01)

            assert len(_FakeGuard.instances) == 1, \
                f"the whole batch should start exactly 1 guard, got {len(_FakeGuard.instances)}"
            assert active_during == [True, True], \
                f"the guard was released while switching directories: {active_during}"
            assert _FakeGuard.instances[0].active is False, "must be released at the end"
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_guard_released_on_exception(self, clean_state):
        """It must also be released when distribution raises; never leak caffeinate."""
        from unittest import mock
        base, dirs, dst = _make_dirs(1)
        try:
            app = create_app()
            app.config["TESTING"] = True
            client = app.test_client()
            with mock.patch("dit.routes.phase2.Caffeinate", _FakeGuard), \
                 mock.patch("dit.routes.phase2.phase2_distribute",
                            side_effect=RuntimeError("boom")), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                payload = {"slot": "1", "backup_dest": dst, "dirs": dirs}
                first = client.post("/api/start_phase2_batch", json=payload)
                r = client.post("/api/start_phase2_batch",
                                json={**payload, "plan": first.get_json()["plan"]})
                jid = r.get_json()["job_id"]
                for _ in range(400):
                    if state.get_job(jid)["tasks"]["1"]["status"] in (
                            config.STATE_ERROR, config.STATE_PARTIAL):
                        break
                    time.sleep(0.01)

            assert _FakeGuard.instances, "the guard should have been created"
            assert all(not g.active for g in _FakeGuard.instances), \
                "the guard was not released on the exception path"
        finally:
            shutil.rmtree(base, ignore_errors=True)

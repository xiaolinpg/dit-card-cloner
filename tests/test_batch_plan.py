"""
Batch "plan" contract (v0.9.0).

Two-phase:
1. Without a plan: scan every directory and return the plan (sealed or not)
2. With a plan matching dirs: start; the plan is only used for logs and
   the frontend ETA

The client echoes the plan back; the server keeps no state.
"""

import os
import shutil
import tempfile
import time
from unittest import mock

import pytest

from dit import config, state
from dit.app import create_app
from dit.phase2 import RESULT_SUCCESS


@pytest.fixture(autouse=True)
def clean_state():
    with state.jobs_lock:
        state.jobs.clear()
        state.job_queues.clear()
        state.phase2_running_targets.clear()
    yield
    with state.jobs_lock:
        state.jobs.clear()
        state.job_queues.clear()
        state.phase2_running_targets.clear()


@pytest.fixture
def client():
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def _setup(base, specs):
    """specs: [(name, file count)]; returns (directories, backup destination)."""
    parent = os.path.join(base, "SRC")
    os.makedirs(parent, exist_ok=True)
    dirs = []
    for name, count in specs:
        d = os.path.join(parent, name)
        os.makedirs(d, exist_ok=True)
        for i in range(count):
            with open(os.path.join(d, f"f{i}.mxf"), "wb") as f:
                f.write(b"x" * 10)
        dirs.append(d)
    dst = os.path.join(base, "BACKUP")
    os.makedirs(dst, exist_ok=True)
    return dirs, dst


def _first(client, dst, dirs):
    return client.post("/api/start_phase2_batch", json={
        "slot": "1", "backup_dest": dst, "dirs": dirs,
    })


def _confirm(client, dst, dirs, plan):
    return client.post("/api/start_phase2_batch", json={
        "slot": "1", "backup_dest": dst, "dirs": dirs, "plan": plan,
    })


class TestPlanAlwaysReturned:
    def test_sealed_batch_also_needs_confirm(self, client):
        """A fully sealed batch still gets a plan first (the old logic only prompted when unsealed)."""
        base = tempfile.mkdtemp()
        try:
            dirs, dst = _setup(base, [("A", 1)])
            # Create a seal so the directory counts as "sealed"
            with open(os.path.join(dirs[0], "A_FINAL_MANIFEST.md5"), "w") as f:
                f.write("h f0.mxf\n")
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _first(client, dst, dirs)
            body = r.get_json()
            assert body["need_confirm"] is True
            assert body["plan"]["unsealed_count"] == 0
            assert body["plan"]["dirs"][0]["sealed"] is True
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_no_job_created_before_confirm(self, client):
        """Fetching the plan without confirming must not create any job."""
        base = tempfile.mkdtemp()
        try:
            dirs, dst = _setup(base, [("A", 1)])
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                _first(client, dst, dirs)
            assert state.jobs == {}
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestPlanContents:
    def test_totals_match_dirs(self, client):
        base = tempfile.mkdtemp()
        try:
            dirs, dst = _setup(base, [("A", 2), ("B", 5)])
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                plan = _first(client, dst, dirs).get_json()["plan"]
            assert [d["files"] for d in plan["dirs"]] == [2, 5]
            assert plan["total_files"] == 7
            assert plan["total_bytes"] == sum(d["bytes"] for d in plan["dirs"])
            assert plan["total_bytes"] > 0
            assert plan["target"]["enough"] is True
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_target_exists_flagged(self, client):
        base = tempfile.mkdtemp()
        try:
            dirs, dst = _setup(base, [("A", 1)])
            tgt = os.path.join(dst, "A_BACKUP1")
            os.makedirs(tgt)
            with open(os.path.join(tgt, "old.mxf"), "wb") as f:
                f.write(b"o")
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                plan = _first(client, dst, dirs).get_json()["plan"]
            assert plan["dirs"][0]["target_exists"] is True
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestPlanConfirmation:
    def test_matching_plan_starts(self, client):
        base = tempfile.mkdtemp()
        try:
            dirs, dst = _setup(base, [("A", 1), ("B", 2)])
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=RESULT_SUCCESS), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                plan = _first(client, dst, dirs).get_json()["plan"]
                r = _confirm(client, dst, dirs, plan)
            assert r.status_code == 200
            assert r.get_json()["queued"] == 2
            assert len(state.jobs) == 1
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_mismatched_plan_regenerates(self, client):
        """dirs changed but the old plan is reused: return a new plan, no error, no start."""
        base = tempfile.mkdtemp()
        try:
            dirs, dst = _setup(base, [("A", 1), ("B", 1)])
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                old_plan = _first(client, dst, dirs).get_json()["plan"]
                r = _confirm(client, dst, dirs[:1], old_plan)
            body = r.get_json()
            assert body["need_confirm"] is True
            assert len(body["plan"]["dirs"]) == 1
            assert state.jobs == {}
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_plan_logs_are_emitted(self, client):
        """The thread should log the whole-batch plan and the per-directory cumulative progress."""
        base = tempfile.mkdtemp()
        try:
            dirs, dst = _setup(base, [("A", 1), ("B", 2)])
            with mock.patch("dit.routes.phase2.phase2_distribute",
                            return_value=RESULT_SUCCESS), \
                 mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                plan = _first(client, dst, dirs).get_json()["plan"]
                r = _confirm(client, dst, dirs, plan)
                jid = r.get_json()["job_id"]
                for _ in range(400):
                    if state.get_job(jid)["tasks"]["1"]["status"] in (
                            config.STATE_SUCCESS, config.STATE_PARTIAL,
                            config.STATE_ERROR):
                        break
                    time.sleep(0.01)
            logs = "\n".join(state.get_job(jid)["tasks"]["1"]["logs"])
            assert "📦 Batch plan: 2 directories" in logs
            assert "cumulative" in logs
            assert "🏁 2/2 done" in logs
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_validation_still_precedes_plan(self, client):
        """Duplicate / same-volume / empty selections are still rejected before the plan is built."""
        base = tempfile.mkdtemp()
        try:
            dirs, dst = _setup(base, [("A", 1)])
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = _first(client, dst, [])
            assert r.status_code == 400
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestFrontendPlanWiring:
    def _html(self):
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "templates", "index.html")
        return open(path, encoding="utf-8").read()

    def test_plan_cached_for_eta(self):
        html = self._html()
        assert "let slotBatchPlan = {};" in html
        assert "slotBatchPlan[slot] = plan;" in html

    def test_batch_overall_uses_plan(self):
        html = self._html()
        assert "function batchOverall(slot, logs, currentPct, currentSpeed)" in html
        assert "before += (plan.dirs[k].bytes || 0);" in html
        assert "currentBytes * (curPct / 100)" in html

    def test_footer_shows_position_not_duplicate_pct(self):
        html = self._html()
        assert "folder ${overall.index} of ${overall.total}" in html
        # The percentage lives only in the progress bar; the footer no longer repeats "whole batch 42%"
        # Literal is the Chinese "whole batch" footer text the frontend no longer emits;
        # kept escaped to stay CJK-free (see test_english_only).
        assert "\u6574\u6279 ${overall.pct" not in html

    def test_progress_bar_uses_overall(self):
        html = self._html()
        assert "if (batchOverallPct !== null) pct = batchOverallPct;" in html

    def test_fallback_without_plan(self):
        html = self._html()
        idx = html.index("const overall = batchOverall(")
        body = html[idx:idx + 1500]
        assert "lastEtaSeconds" in body, "without a plan it should fall back to the current-directory ETA"

class TestHelpersDefined:
    """Frontend helper functions must really be defined, not merely called.

    humanBytes was once removed during a refactor while the plan dialog
    still called it, producing "Batch start failed: humanBytes is not defined".
    """

    HELPERS = [
        "humanBytes",
        "batchOverall",
        "lastCopyProgress",
        "lastEtaSeconds",
        "lastBatchPosition",
        "formatEta",
        "showBatchPlanConfirm",
        "startBatchForSlot",
        "postBatch",
        "renderSourceChips",
        "syncSourceInput",
        "toggleCombo",
    ]

    def test_each_helper_has_definition(self):
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "templates", "index.html")
        html = open(path, encoding="utf-8").read()
        for name in self.HELPERS:
            assert f"function {name}(" in html, f"missing function definition: {name}"

    def test_human_bytes_matches_backend_units(self):
        """Frontend and backend both use 1000-based units so one disk never shows two different values."""
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "templates", "index.html")
        html = open(path, encoding="utf-8").read()
        idx = html.index("function humanBytes")
        body = html[idx:idx + 500]
        assert "v >= 1000" in body
        assert "v /= 1000" in body

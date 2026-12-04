"""
Batch unsealed-confirmation dialog regression (v0.8.5).

The native confirm() had uncontrollable styling, stayed pinned to the top of
the page, and blew up on long lists, so it was replaced by an in-app
centered dark dialog. The backend need_confirm response must include a
per-directory preview and the target free space, and the frontend renders a
scrollable list from it and disables confirmation when space is short.
"""

import os
import shutil
import tempfile
from unittest import mock

import pytest

from dit import state
from dit.app import create_app


def _html():
    path = os.path.join(os.path.dirname(__file__), "..", "dit",
                        "templates", "index.html")
    return open(path, encoding="utf-8").read()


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


def _setup(base):
    parent = os.path.join(base, "SRC")
    os.makedirs(parent)
    for n in ("A", "B"):
        d = os.path.join(parent, n)
        os.makedirs(d)
        with open(os.path.join(d, "f.mxf"), "wb") as f:
            f.write(b"X" * 100)
    dst = os.path.join(base, "BACKUP")
    os.makedirs(dst)
    return parent, dst


class TestBackendConfirmPayload:
    def test_payload_has_previews_and_target(self, client):
        base = tempfile.mkdtemp()
        try:
            parent, dst = _setup(base)
            with mock.patch("dit.routes.phase2.disk_utils.is_same_volume",
                            return_value=False):
                r = client.post("/api/start_phase2_batch", json={
                    "slot": "1", "backup_dest": dst,
                    "dirs": [os.path.join(parent, n) for n in ("A", "B")],
                })
            assert r.status_code == 200
            body = r.get_json()
            assert body["need_confirm"] is True
            plan = body["plan"]
            assert [d["name"] for d in plan["dirs"]] == ["A", "B"]
            for d in plan["dirs"]:
                assert d["files"] == 1
                assert isinstance(d["bytes"], int)
                assert d["sealed"] is False
            assert plan["total_files"] == 2
            assert plan["total_bytes"] == sum(d["bytes"] for d in plan["dirs"])
            assert plan["unsealed_count"] == 2
            assert "free_human" in plan["target"]
            assert "enough" in plan["target"]
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestFrontendConfirmModal:
    def test_no_native_confirm(self):
        assert "= confirm(" not in _html()

    def test_custom_modal_function_exists(self):
        html = _html()
        assert "function showBatchPlanConfirm(plan)" in html
        assert "batch-confirm-overlay" in html

    def test_list_scrolls(self):
        html = _html()
        css = html[html.index(".batch-confirm-list {"):
                   html.index(".batch-confirm-list .batch-row")]
        assert "max-height: 40vh" in css
        assert "overflow-y: auto" in css

    def test_rows_show_seal_tag(self):
        html = _html()
        assert "tag-sealed" in html and "tag-unsealed" in html

    def test_insufficient_space_disables_confirm(self):
        html = _html()
        assert "${enough ? '' : 'disabled'}>Start distribution</button>" in html

    def test_escape_cancels(self):
        html = _html()
        assert "if (ev.key === 'Escape') { ev.preventDefault(); close(false); }" in html

    def test_plan_mismatch_retries_once(self):
        """When the plan does not match dirs the server returns a new plan; the frontend retries only once."""
        html = _html()
        assert "attempt < 2" in html
        assert "The backup plan is out of date. Reload the page and try again." in html

    def test_dialog_always_shown(self):
        """Sealed or not, a batch always confirms the plan first."""
        html = _html()
        assert "Distribute ${dirs.length} folders" in html
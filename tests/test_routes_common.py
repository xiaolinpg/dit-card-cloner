"""
routes/common.py tests: /api/sysinfo field contract.

The frontend reads several /api/sysinfo fields during initialization; a
missing field throws and causes the later loadResumableTasks() call to be
skipped, breaking the resume panel. These tests lock the frontend/backend
field contract.
"""

import os
import re

import pytest

from dit.app import create_app

TEMPLATE = os.path.join(os.path.dirname(__file__), "..", "dit",
                        "templates", "index.html")


@pytest.fixture
def client():
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


class TestSysinfoContract:
    def test_returns_version(self, client):
        data = client.get("/api/sysinfo").get_json()
        assert data["version"]
        assert re.match(r"^\d+\.\d+\.\d+", data["version"])

    def test_returns_prune_dirs_as_list(self, client):
        data = client.get("/api/sysinfo").get_json()
        assert isinstance(data["prune_dirs"], list)
        assert len(data["prune_dirs"]) > 0

    def test_returns_copy_engine(self, client):
        data = client.get("/api/sysinfo").get_json()
        assert data["copy_engine"] == "multiprocessing"

    def test_returns_apfs_clone_flag(self, client):
        data = client.get("/api/sysinfo").get_json()
        assert isinstance(data["apfs_clone"], bool)

    def test_no_obsolete_rsync_fields(self, client):
        """The project stopped using rsync at v5.0, so no related fields should remain."""
        data = client.get("/api/sysinfo").get_json()
        assert "rsync_version" not in data
        assert "protect_args" not in data

    def test_all_frontend_fields_present(self, client):
        """Every info.* field the frontend reads must be provided by the backend."""
        if not os.path.exists(TEMPLATE):
            pytest.skip("template does not exist")
        html = open(TEMPLATE, encoding="utf-8").read()
        used = set(re.findall(r"info\.([a-zA-Z_][a-zA-Z0-9_]*)", html))
        assert used, "could not parse any info.* fields from the template"

        data = client.get("/api/sysinfo").get_json()
        missing = sorted(f for f in used if f not in data)
        assert not missing, f"fields read by the frontend but not returned by the backend: {missing}"


class TestIndexPage:
    def test_index_renders(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert b"<html" in r.data.lower() or b"<!doctype" in r.data.lower()

    def test_template_has_no_rsync_label(self):
        """The header must no longer show 'rsync', to avoid misleading the on-set operator."""
        if not os.path.exists(TEMPLATE):
            pytest.skip("template does not exist")
        html = open(TEMPLATE, encoding="utf-8").read()
        assert ">rsync <" not in html
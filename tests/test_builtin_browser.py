"""
disk.py / routes tests: the built-in directory browser.

The macOS Finder picker depends on the Automation permission. In practice
two failures were observed: -10004 (permission denied) and -1708 (Finder
could not be activated); the user only saw "nothing happens when I click".
The built-in browser bypasses AppleScript and lists directories directly,
serving as the fallback.
"""

import os
import tempfile
import shutil

import pytest

from dit import disk
from dit.app import create_app


class TestListDirectory:
    def _mk(self):
        d = tempfile.mkdtemp()
        for name in ("alpha", "Beta", "gamma"):
            os.makedirs(os.path.join(d, name))
        # Files must not appear in the result
        with open(os.path.join(d, "file.mxf"), "wb") as f:
            f.write(b"x")
        # Hidden directories must be skipped
        os.makedirs(os.path.join(d, ".hidden"))
        return d

    def test_lists_only_directories(self):
        d = self._mk()
        try:
            r = disk.list_directory(d)
            assert r["ok"] is True
            names = [e["name"] for e in r["entries"]]
            assert "alpha" in names and "gamma" in names
            assert "file.mxf" not in names, "files must not be listed"
            assert ".hidden" not in names, "hidden directories must not be listed"
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_sorted_case_insensitive(self):
        d = self._mk()
        try:
            r = disk.list_directory(d)
            names = [e["name"] for e in r["entries"]]
            assert names == sorted(names, key=str.lower)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_entries_have_absolute_paths(self):
        d = self._mk()
        try:
            r = disk.list_directory(d)
            for e in r["entries"]:
                assert os.path.isabs(e["path"])
                assert e["path"] == os.path.join(d, e["name"])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_parent_chain(self):
        d = self._mk()
        try:
            r = disk.list_directory(d)
            assert r["parent"] == os.path.dirname(d)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_root_has_no_parent(self):
        r = disk.list_directory("/")
        assert r["ok"] is True
        assert r["parent"] is None

    def test_missing_path(self):
        r = disk.list_directory("/definitely/not/here")
        assert r["ok"] is False
        assert r["error"]
        assert r["entries"] == []

    def test_empty_path(self):
        r = disk.list_directory("")
        assert r["ok"] is False

    def test_file_path_rejected(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "f.txt")
            open(p, "w").close()
            r = disk.list_directory(p)
            assert r["ok"] is False
            assert r["error"]
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_symlink_dir_listed(self):
        """Volume entries under /Volumes are usually symlinks and must be listed."""
        d = tempfile.mkdtemp()
        try:
            real = os.path.join(d, "real")
            os.makedirs(real)
            link = os.path.join(d, "link")
            os.symlink(real, link)
            r = disk.list_directory(d)
            names = [e["name"] for e in r["entries"]]
            assert "link" in names, "symlinked directories must be listed"
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_tilde_expanded(self):
        r = disk.list_directory("~")
        assert r["ok"] is True
        assert r["path"] == os.path.expanduser("~")


class TestListVolumes:
    def test_returns_spots(self):
        spots = disk.list_volumes()
        assert isinstance(spots, list)
        assert spots
        for s in spots:
            assert "path" in s and "label" in s
            assert os.path.isdir(s["path"])

    def test_lists_each_mounted_volume(self):
        """The sidebar must list each mounted volume, not one aggregated "all volumes" entry."""
        if not os.path.isdir("/Volumes"):
            pytest.skip("no /Volumes")
        spots = disk.list_volumes()
        devices = [s for s in spots if s["group"] == "devices"]
        expected = [
            os.path.join("/Volumes", n) for n in os.listdir("/Volumes")
            if not n.startswith(".") and os.path.isdir(os.path.join("/Volumes", n))
        ]
        got = [s["path"] for s in devices]
        assert sorted(got) == sorted(expected), f"volume lists differ: {got} vs {expected}"
        # There must be no aggregated entry any more
        assert "/Volumes" not in [s["path"] for s in spots]

    def test_devices_carry_capacity(self):
        spots = disk.list_volumes()
        for s in spots:
            if s["group"] != "devices":
                continue
            assert "total" in s and "free" in s
            assert s["free"], f"{s['path']} is missing free-space information"
            assert "system" in s

    def test_places_grouped_separately(self):
        spots = disk.list_volumes()
        for s in spots:
            assert s["group"] in ("devices", "places")
            if s["group"] == "places":
                assert "total" not in s or not s.get("total")

    def test_system_volume_flagged(self):
        """The system disk must be flagged so the frontend can de-emphasize it and avoid confusion with cards."""
        spots = disk.list_volumes()
        devices = [s for s in spots if s["group"] == "devices"]
        if not devices:
            pytest.skip("no mounted volumes")
        assert any("system" in s for s in devices)


class TestListDirRoute:
    @pytest.fixture
    def client(self):
        app = create_app()
        app.config["TESTING"] = True
        return app.test_client()

    def test_no_path_returns_spots(self, client):
        data = client.get("/api/list_dir").get_json()
        assert data["ok"] is True
        assert data["spots"]
        assert data["entries"] == []

    def test_lists_directory(self, client):
        d = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(d, "sub"))
            data = client.get("/api/list_dir?path=" + d).get_json()
            assert data["ok"] is True
            assert [e["name"] for e in data["entries"]] == ["sub"]
            assert data["parent"]
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_invalid_path_reports_error(self, client):
        data = client.get("/api/list_dir?path=/nope/xyz").get_json()
        assert data["ok"] is False
        assert data["error"]

    def test_always_includes_spots(self, client):
        data = client.get("/api/list_dir?path=/nope/xyz").get_json()
        assert data["spots"], "return the starting points even on failure so the user can navigate again"


class TestBrowseFallbackContract:
    """When the system picker fails the frontend must fall back to the built-in browser (structural check)."""

    def _html(self):
        path = os.path.join(os.path.dirname(__file__), "..", "dit",
                            "templates", "index.html")
        return open(path, encoding="utf-8").read()

    def test_browse_modal_exists(self):
        html = self._html()
        assert 'id="browseModal"' in html
        assert 'id="browseList"' in html

    def test_browse_calls_list_dir(self):
        html = self._html()
        assert "/api/list_dir" in html

    def test_browse_uses_builtin_browser(self):
        """The "Browse..." button opens the built-in browser directly and no longer tries the system picker."""
        html = self._html()
        # Phase 2 supports multi-select, so openBrowser takes a multi flag; still the built-in browser
        assert "openBrowser(inputId, undefined, !!multi)" in html, \
            "the browse button must open the built-in browser directly"

    def test_no_native_picker_call_from_frontend(self):
        """The frontend must no longer call /api/browse (so it does not fail once every time)."""
        html = self._html()
        assert "/api/browse" not in html

    def test_no_leftover_failure_notice(self):
        """The fallback notice was removed together with the Finder attempt."""
        html = self._html()
        assert "showBrowseNotice" not in html
        assert "browseNotice" not in html
"""
disk.py tests: classifying directory picker failures.

Previously browse_macos_folder always did `except: pass; return None`, and the
frontend did nothing with None -- the user clicking "Browse..." just saw
"nothing happens" with no way to tell a permission problem from a user
cancel or a stuck Finder.
"""

import json
from unittest import mock

import pytest

from dit import disk
from dit.app import create_app


class TestClassifyOsascriptError:
    def test_finder_permission_denied(self):
        stderr = ("67:99: execution error: Finder got an error: "
                  "A privilege violation occurred. (-10004)")
        code, err = disk._classify_osascript_error(1, stderr)
        assert code == disk.BROWSE_PERMISSION_DENIED
        assert "Finder" in err
        assert "-10004" in err

    def test_system_events_permission_denied(self):
        stderr = ("73:105: execution error: System Events got an error: "
                  "A privilege violation occurred. (-10004)")
        code, err = disk._classify_osascript_error(1, stderr)
        assert code == disk.BROWSE_PERMISSION_DENIED
        assert "System Events" in err

    def test_user_cancelled(self):
        code, _ = disk._classify_osascript_error(
            1, "execution error: User canceled. (-128)")
        assert code == disk.BROWSE_CANCELLED

    def test_user_cancelled_chinese(self):
        # OS-localized cancel message, kept as escapes to stay CJK-free
        # (see test_english_only); the English "User canceled." case is above.
        code, _ = disk._classify_osascript_error(
            1, "execution error: \u7528\u6237\u53d6\u6d88")
        assert code == disk.BROWSE_CANCELLED

    def test_unknown_error_is_failed(self):
        code, err = disk._classify_osascript_error(1, "something unexpected")
        assert code == disk.BROWSE_FAILED
        assert "something unexpected" in err

    def test_empty_stderr_is_failed(self):
        code, err = disk._classify_osascript_error(3, "")
        assert code == disk.BROWSE_FAILED
        assert "3" in err


class TestBrowseResultShape:
    """The return value must be a structured dict with every field present."""

    def _assert_shape(self, r):
        assert set(r) == {"ok", "code", "path", "error", "hint"}
        assert isinstance(r["ok"], bool)
        assert r["ok"] is (r["code"] == disk.BROWSE_OK)
        if r["ok"]:
            assert r["path"]
            assert r["error"] is None
        else:
            assert r["path"] is None
            assert r["error"]

    def test_permission_denied_shape(self):
        stderr = "execution error: Finder got an error: A privilege violation occurred. (-10004)"
        with mock.patch("dit.disk.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=1, stdout="", stderr=stderr)
            r = disk.browse_macos_folder("t")
        self._assert_shape(r)
        assert r["code"] == disk.BROWSE_PERMISSION_DENIED
        assert r["hint"], "a permission failure must give the user advice"

    def test_success_shape(self):
        with mock.patch("dit.disk.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="/Volumes/CARD/\n", stderr="")
            r = disk.browse_macos_folder("t")
        self._assert_shape(r)
        assert r["ok"] is True
        assert r["path"] == "/Volumes/CARD"

    def test_cancelled_shape(self):
        with mock.patch("dit.disk.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=1, stdout="",
                                         stderr="execution error: User canceled. (-128)")
            r = disk.browse_macos_folder("t")
        self._assert_shape(r)
        assert r["code"] == disk.BROWSE_CANCELLED

    def test_empty_stdout_is_failed(self):
        with mock.patch("dit.disk.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="  \n", stderr="")
            r = disk.browse_macos_folder("t")
        assert r["ok"] is False
        assert r["code"] == disk.BROWSE_FAILED

    def test_timeout(self):
        import subprocess
        with mock.patch("dit.disk.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("osascript", 60)):
            r = disk.browse_macos_folder("t")
        self._assert_shape(r)
        assert r["code"] == disk.BROWSE_TIMEOUT

    def test_non_macos(self):
        with mock.patch.object(disk.sys, "platform", "linux"):
            r = disk.browse_macos_folder("t")
        self._assert_shape(r)
        assert r["code"] == disk.BROWSE_UNAVAILABLE

    def test_osascript_missing(self):
        with mock.patch.object(disk.sys, "platform", "darwin"), \
             mock.patch("dit.disk.shutil.which", return_value=None):
            r = disk.browse_macos_folder("t")
        self._assert_shape(r)
        assert r["code"] == disk.BROWSE_UNAVAILABLE

    def test_app_parameter_used(self):
        with mock.patch("dit.disk.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="/tmp\n", stderr="")
            disk.browse_macos_folder("t", app="System Events")
            script = run.call_args[0][0][2]
            assert "System Events" in script


class TestBrowseRoute:
    """The HTTP layer must pass the failure reason through to the frontend."""

    @pytest.fixture
    def client(self):
        app = create_app()
        app.config["TESTING"] = True
        return app.test_client()

    def test_permission_denied_payload(self, client):
        fake = {"ok": False, "code": "permission_denied",
                "path": None, "error": "macOS refused to let us control Finder",
                "hint": "grant permission in System Settings"}
        with mock.patch("dit.disk.browse_macos_folder", return_value=fake):
            data = client.get("/api/browse?prompt=t").get_json()
        assert data["code"] == "permission_denied"
        assert data["ok"] is False
        assert data["error"]
        assert data["hint"]
        assert data["path"] is None

    def test_success_payload(self, client):
        fake = {"ok": True, "code": "ok", "path": "/Volumes/CARD",
                "error": None, "hint": None}
        with mock.patch("dit.disk.browse_macos_folder", return_value=fake):
            data = client.get("/api/browse?prompt=t").get_json()
        assert data["path"] == "/Volumes/CARD"
        assert data["ok"] is True

    def test_invalid_app_falls_back_to_finder(self, client):
        fake = {"ok": False, "code": "failed", "path": None,
                "error": "x", "hint": None}
        with mock.patch("dit.disk.browse_macos_folder", return_value=fake) as m:
            client.get("/api/browse?prompt=t&app=EvilCorp")
        assert m.call_args.kwargs.get("app") == "Finder"

    def test_all_result_codes_serializable(self, client):
        for code in ("ok", "cancelled", "permission_denied", "timeout",
                     "unavailable", "failed"):
            fake = {"ok": code == "ok", "code": code,
                    "path": "/x" if code == "ok" else None,
                    "error": None if code == "ok" else "e", "hint": None}
            with mock.patch("dit.disk.browse_macos_folder", return_value=fake):
                r = client.get("/api/browse?prompt=t")
            assert r.status_code == 200
            json.dumps(r.get_json())

class TestActivateFailed:
    """-1708 "Can't continue activate": triggered when activate and choose folder share one block."""

    def test_classified_as_activate_failed(self):
        stderr = ("39:47: execution error: Finder got an error: "
                  "Can't continue activate. (-1708)")
        code, err = disk._classify_osascript_error(1, stderr)
        assert code == disk.BROWSE_ACTIVATE_FAILED
        assert "-1708" in err

    def test_activate_not_in_same_tell_block(self):
        """activate must be its own statement, otherwise Finder reports -1708."""
        with mock.patch("dit.disk.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="/tmp\n", stderr="")
            disk.browse_macos_folder("t", app="Finder")
            script = run.call_args[0][0][2]

        assert 'tell application "Finder" to activate' in script
        # activate must not appear inside the block that contains choose folder
        choose_block = script[script.index("choose folder"):]
        assert "activate" not in choose_block

    def test_activate_failed_gives_hint(self):
        stderr = "execution error: Finder got an error: Can't continue activate. (-1708)"
        with mock.patch("dit.disk.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=1, stdout="", stderr=stderr)
            r = disk.browse_macos_folder("t")
        assert r["code"] == disk.BROWSE_ACTIVATE_FAILED
        assert r["hint"], "-1708 must give the user advice"
        assert r["ok"] is False

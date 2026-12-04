"""macOS sleep prevention support.

Wraps the `caffeinate` command: prevents the system from entering idle sleep and
disk sleep during long copy/hash operations. On non-macOS platforms or when
`caffeinate` is unavailable it silently falls back without affecting anything.

Usage:

    with Caffeinate(log_func=log_func):
        # long IO operation
        pass

 caffeinate flags:
    -i  prevent the system from idle sleeping
    -m  prevent disk sleep (the disk subset of idle sleep)
"""

import os
import platform
import shutil
import subprocess


class Caffeinate:
    """Context manager that prevents macOS sleep inside its scope.

    Provides a safe fallback for non-macOS: nothing happens when caffeinate is
    unavailable.
    """

    def __init__(self, log_func=None):
        self._proc = None
        self._log_func = log_func
        self._available = self._check_available()

    def _check_available(self):
        if platform.system() != 'Darwin':
            return False
        return shutil.which('caffeinate') is not None

    def __enter__(self):
        if not self._available:
            if self._log_func:
                self._log_func("⚠️ caffeinate not found, system sleep cannot be prevented during the copy")
            return self

        if self._log_func:
            self._log_func("☕ Enabling sleep prevention (caffeinate)")
        # -w <pid>: bind to the lifetime of the parent process. If the service is
        # force-killed or crashes, __exit__ never runs and a bare caffeinate would
        # keep the machine awake forever; with the binding it exits on its own
        # when the parent dies.
        self._proc = subprocess.Popen(
            ['caffeinate', '-i', '-m', '-w', str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5)
            finally:
                self._proc = None
            if self._log_func:
                self._log_func("☕ Sleep prevention disabled")
        return False

    @property
    def active(self):
        return self._proc is not None

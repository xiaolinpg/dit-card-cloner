"""
Guard: the project must stay English-only.

Any CJK character (Han, CJK punctuation, full-width forms, kana, hangul)
in source, templates, or docs is a translation miss.
"""

import os
import re
import subprocess

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
TEXT_SUFFIXES = (".py", ".html", ".md", ".txt", ".json", ".sh", ".js", ".css")

FORBIDDEN = re.compile(
    r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff"
    r"\uac00-\ud7af\uff00-\uffef]"
)


def _tracked_text_files():
    try:
        out = subprocess.check_output(
            ["git", "ls-files"], cwd=ROOT, stderr=subprocess.DEVNULL
        ).decode("utf-8")
    except (OSError, subprocess.CalledProcessError):
        out = ""
    if out.strip():
        paths = [os.path.join(ROOT, p) for p in out.splitlines()]
    else:
        paths = []
        for base, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs
                       if d not in (".git", "venv", "__pycache__")]
            paths.extend(os.path.join(base, f) for f in files)
    for path in paths:
        if path.endswith(TEXT_SUFFIXES):
            yield path


class TestEnglishOnly:
    def test_no_cjk_in_tracked_text_files(self):
        offenders = []
        for path in _tracked_text_files():
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    for lineno, line in enumerate(f, 1):
                        if FORBIDDEN.search(line):
                            offenders.append(
                                f"{os.path.relpath(path, ROOT)}:{lineno}")
            except OSError:
                continue
        assert not offenders, (
            "CJK characters found (translate to English):\n  "
            + "\n  ".join(offenders[:40]))

    def test_html_declares_english(self):
        path = os.path.join(ROOT, "dit", "templates", "index.html")
        with open(path, encoding="utf-8") as f:
            head = f.read(400)
        assert '<html lang="en">' in head

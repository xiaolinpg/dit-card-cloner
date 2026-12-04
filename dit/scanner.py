"""
File scanning utilities.
Scanning, classification, and file list retrieval.
Dependencies: config, exceptions
"""

import os
import subprocess

from . import config


# ---------------------------------------------------------------------------
# Fast scan with find + stat
# ---------------------------------------------------------------------------
def scan_files_fast(cwd, filter_junk, log_func=None):
    """Get the file list and sizes with a single find traversal.

    Uses find -print0 for NUL-separated paths, then os.lstat to read the sizes
    in bulk. DIT metadata files are excluded automatically.

    Note: an earlier implementation used stat -f '%z\\n%N\\n' and paired even
    and odd lines; a filename containing a newline shifted the pairing, the file
    was truncated to a prefix, and the real file was silently skipped. With NUL
    separation any legal filename is handled correctly (BSD stat has no NUL
    output option, so sizes are read on the Python side with lstat).

    Returns (sorted_paths, total_bytes, file_count, size_map)
    """
    cmd = ["find", "."]
    prune_dirs = config.SYSTEM_EXCLUDES
    if prune_dirs:
        cmd.append("(")
        for i, d in enumerate(prune_dirs):
            if i > 0:
                cmd.append("-o")
            cmd.extend(["-path", f"./{d}"])
        cmd.extend([")", "-prune", "-o"])
    cmd.extend(["-type", "f"])
    if filter_junk:
        cmd.extend(["!", "-name", ".DS_Store", "!", "-name", "._*"])
    for meta in config.DIT_METADATA_FILES:
        cmd.extend(["!", "-name", meta])
    cmd.extend(["-print0"])

    try:
        result = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
            timeout=300,
        )
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace").strip() \
                if result.stderr else ""
            if err and not _is_harmless_find_error(err):
                raise RuntimeError(f"find failed: {err}")

        files = []
        sizes = {}
        total = 0
        log_interval = 500
        last_log = 0

        # NUL separated: newlines, tabs, and quotes in filenames no longer
        # affect parsing
        for raw in result.stdout.split(b"\0"):
            if not raw:
                continue
            rel = os.fsdecode(raw)
            if rel.startswith("./"):
                rel = rel[2:]
            if not rel:
                continue
            try:
                st = os.lstat(os.path.join(cwd, rel))
            except OSError:
                continue
            files.append(rel)
            sizes[rel] = st.st_size
            total += st.st_size

            if len(files) >= last_log + log_interval:
                if log_func:
                    log_func(f"🔍 Scanning... {len(files)} files")
                last_log = len(files)

        _warn_skipped_symlinks(cwd, log_func)
        return sorted(files), total, len(files), sizes

    except Exception as e:
        if log_func:
            log_func(f"⚠️ Fast scan failed, falling back to find+getsize: {e}")
        files = get_file_list(cwd, filter_junk)
        sizes = {}
        total = 0
        for f in files:
            try:
                s = os.lstat(os.path.join(cwd, f)).st_size
                sizes[f] = s
                total += s
            except OSError:
                pass
        _warn_skipped_symlinks(cwd, log_func)
        return sorted(files), total, len(files), sizes


def _warn_skipped_symlinks(cwd, log_func):
    """find -type f does not match symlinks: material stored as a symlink on the
    source would be silently skipped.

    A separate metadata-only -type l traversal gives an explicit warning when
    symlinks are found, so a backup is never believed complete when link files
    were actually missed.
    """
    if not log_func:
        return
    try:
        r = subprocess.run(
            ["find", ".", "-type", "l", "-print0"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=cwd, timeout=60,
        )
        links = [os.fsdecode(p) for p in r.stdout.split(b"\0") if p]
    except Exception:
        return
    if links:
        sample = ", ".join(links[:5])
        log_func(f"⚠️ {len(links)} symlinks on the source were not copied"
                 f" (find -type f does not match symlinks): {sample}")


# ---------------------------------------------------------------------------
# File list (find -print0)
# ---------------------------------------------------------------------------
def get_file_list(cwd, filter_junk):
    """Get the relative paths of all files under the directory. DIT metadata files are excluded automatically."""
    cmd = ["find", "."]
    prune_dirs = config.SYSTEM_EXCLUDES
    if prune_dirs:
        cmd.append("(")
        for i, d in enumerate(prune_dirs):
            if i > 0:
                cmd.append("-o")
            cmd.extend(["-path", f"./{d}"])
        cmd.extend([")", "-prune", "-o"])
    cmd.extend(["-type", "f"])
    if filter_junk:
        cmd.extend(["!", "-name", ".DS_Store", "!", "-name", "._*"])
    for meta in config.DIT_METADATA_FILES:
        cmd.extend(["!", "-name", meta])
    cmd.extend(["-print0"])

    try:
        result = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd, timeout=300,
        )
        if result.returncode != 0:
            return []
        paths = result.stdout.decode('utf-8', errors='replace').strip('\0').split('\0')
        clean = []
        for p in paths:
            p = p.strip()
            if not p:
                continue
            if p.startswith("./"):
                p = p[2:]
            clean.append(p)
        return sorted(clean)
    except Exception:
        return []


# ---------------------------------------------------------------------------
# File classification
# ---------------------------------------------------------------------------
def classify_files(src, files, size_map=None):
    """Classify files by size into large (>100MB) and small files.

    Reuses size_map when given, otherwise calls os.path.getsize.
    Returns (large_files, small_files)
    """
    large = []
    small = []
    for rel in files:
        if size_map and rel in size_map:
            size = size_map[rel]
        else:
            try:
                size = os.path.getsize(os.path.join(src, rel))
            except OSError:
                continue
        if size > config.LARGE_FILE_THRESHOLD:
            large.append(rel)
        else:
            small.append(rel)
    return large, small


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Internal
# ---------------------------------------------------------------------------
def _is_harmless_find_error(stderr_text):
    """Whether stderr contains only harmless permission errors."""
    if not stderr_text:
        return False
    for line in stderr_text.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        if not any(d in line for d in config.SYSTEM_EXCLUDES):
            return False
    return True

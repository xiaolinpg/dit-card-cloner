"""
MD5 hash generation.
find -print0 enumeration + thread-pool hashlib parallel hashing; NUL-safe and
without parsing external text output.
Dependencies: config
"""

import hashlib
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

from . import cancel
from . import config
from .exceptions import CopyCancelled


# ---------------------------------------------------------------------------
# Manifest generation (find -print0 + thread-pool hashlib)
# ---------------------------------------------------------------------------
def _hash_file(abs_path, cancel_path=None):
    """Read a file and compute its MD5. hashlib releases the GIL during update,
    so the thread pool really can run in parallel.

    When cancel_path is set the cancel flag is checked per chunk; on a hit it
    raises CopyCancelled and the caller cleans up the thread pool and lets it
    propagate.
    """
    h = hashlib.md5()
    last = 0.0
    with open(abs_path, "rb") as f:
        while True:
            chunk = f.read(config.BLOCK_SIZE)
            if not chunk:
                break
            hit, last = cancel.check(cancel_path, last)
            if hit:
                raise CopyCancelled("Verification cancelled by the user")
            h.update(chunk)
    return h.hexdigest()


def generate_manifest(cwd, filter_junk, out_file, label=None, workers=4,
                      task_name=None, cancel_path=None):
    """Generate an MD5 manifest sorted by path.

    DIT metadata files (.dit-job-running.json / .dit-job-done.json) are
    excluded automatically.

    When task_name is set, the artifacts for that task are excluded as well
    ({name}_FINAL_MANIFEST.md5, {name}_DIT_REPORT.log, etc.). DIT reports are
    written inside the first target directory; without this exclusion the target
    manifest would contain files the source does not have, and bidirectional
    verification would falsely report them as "target only".

    Implementation note: an earlier version used `xargs -P md5` and parsed its
    output with a line regex. A filename containing a newline made the output
    span lines, the parse failed, and the file was silently dropped from the
    manifest, so bidirectional verification always reported it as missing. It
    now uses find -print0 for NUL-separated paths plus in-process hashlib, which
    is safe for any legal filename. Sorting uses Python code-point order, which
    matches the merge assumption of manifest.stream_compare (an external sort is
    locale-dependent and may differ from code-point order).
    """
    find_cmd = ["find", "."]
    prune_dirs = config.SYSTEM_EXCLUDES
    if prune_dirs:
        find_cmd.append("(")
        for i, d in enumerate(prune_dirs):
            if i > 0:
                find_cmd.append("-o")
            find_cmd.extend(["-path", f"./{d}"])
        find_cmd.extend([")", "-prune", "-o"])
    find_cmd.extend(["-type", "f"])
    if filter_junk:
        find_cmd.extend(["!", "-name", ".DS_Store", "!", "-name", "._*"])
    for meta in config.DIT_METADATA_FILES:
        find_cmd.extend(["!", "-name", meta])
    if task_name:
        for suffix in config.DIT_ARTIFACT_SUFFIXES:
            find_cmd.extend(["!", "-name", f"{task_name}{suffix}"])
    find_cmd.extend(["-print0"])

    result = subprocess.run(
        find_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=cwd, timeout=300,
    )
    if result.returncode != 0:
        err_text = result.stderr.decode("utf-8", errors="replace") \
            if result.stderr else ""
        if err_text and not _is_harmless_find_error(err_text):
            raise RuntimeError(f"{label} find failed: {err_text}")

    rels = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        rel = os.fsdecode(raw)
        if rel.startswith("./"):
            rel = rel[2:]
        if rel:
            rels.append(rel)

    def _work(rel):
        return rel, _hash_file(os.path.join(cwd, rel), cancel_path)

    ex = ThreadPoolExecutor(max_workers=max(1, int(workers)))
    try:
        pairs = list(ex.map(_work, rels))
    except CopyCancelled:
        # Cancelled: stop waiting for queued files and return to the caller ASAP
        ex.shutdown(wait=False, cancel_futures=True)
        raise
    except OSError as e:
        # A file that cannot be read must fail explicitly; it must not be
        # silently dropped from the manifest and produce a false "missing"
        ex.shutdown(wait=False, cancel_futures=True)
        raise RuntimeError(f"{label} hashing failed: {e}") from e
    else:
        ex.shutdown()

    pairs.sort(key=lambda p: p[0])
    with open(out_file, "w", encoding="utf-8") as f:
        for rel, digest in pairs:
            f.write(f"{digest} {rel}\n")

    return out_file


# ---------------------------------------------------------------------------
# Helpers (reuse the decision logic from scanner)
# ---------------------------------------------------------------------------
def _is_harmless_find_error(stderr_text):
    if not stderr_text:
        return False
    for line in stderr_text.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        if not any(d in line for d in config.SYSTEM_EXCLUDES):
            return False
    return True

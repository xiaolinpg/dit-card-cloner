"""
MD5 manifest comparison and diff report.
"""



def stream_compare(source_md5, dest_md5):
    """Stream-compare two sorted MD5 manifest files.

    Returns (mismatches, missing, extra).
    """
    mismatches = []
    missing = []
    extra = []

    with open(source_md5, "r") as f1, open(dest_md5, "r") as f2:
        line1 = f1.readline()
        line2 = f2.readline()

        while line1 or line2:
            if line1 and not line1.strip():
                line1 = f1.readline()
                continue
            if line2 and not line2.strip():
                line2 = f2.readline()
                continue

            if not line1:
                extra.append(line2.strip())
                line2 = f2.readline()
            elif not line2:
                missing.append(line1.strip())
                line1 = f1.readline()
            else:
                p1 = line1.strip().split(' ', 1)
                p2 = line2.strip().split(' ', 1)
                if len(p1) < 2 or len(p2) < 2:
                    # Malformed/truncated lines (e.g., a half-written manifest when the
                    # backup filled up) must never be treated as identical: record an error,
                    if len(p1) < 2:
                        mismatches.append(f"Malformed line in source manifest: {line1.strip()!r}")
                        line1 = f1.readline()
                    if len(p2) < 2:
                        mismatches.append(f"Malformed line in target manifest: {line2.strip()!r}")
                        line2 = f2.readline()
                    continue

                hash1, path1 = p1[0], p1[1]
                hash2, path2 = p2[0], p2[1]

                if path1 == path2:
                    if hash1 != hash2:
                        mismatches.append(f"{path1}: source {hash1} != target {hash2}")
                    line1 = f1.readline()
                    line2 = f2.readline()
                elif path1 < path2:
                    missing.append(line1.strip())
                    line1 = f1.readline()
                else:
                    extra.append(line2.strip())
                    line2 = f2.readline()

    return mismatches, missing, extra


def write_diff(source_md5, dest_md5, diff_file):
    """Compare and write the diff report. Returns 0=identical, 1=differences."""
    mismatches, missing, extra = stream_compare(source_md5, dest_md5)

    with open(diff_file, "w") as f:
        if mismatches:
            f.write("Hash mismatch:\n")
            for m in mismatches:
                f.write(f"  {m}\n")
        if missing:
            f.write("Only in source (missing from target):\n")
            for m in missing:
                f.write(f"  {m}\n")
        if extra:
            f.write("Only in target (missing from source):\n")
            for m in extra:
                f.write(f"  {m}\n")
        if not mismatches and not missing and not extra:
            f.write("✅ Identical\n")

    return 0 if not (mismatches or missing or extra) else 1

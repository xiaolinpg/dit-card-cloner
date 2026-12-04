"""
macOS disk detection and free space checking utilities.
Dependencies: config, exceptions
"""

import os
import plistlib
import re
import shutil
import subprocess
import sys

from . import config
from .exceptions import DeviceConflictError


# ---------------------------------------------------------------------------
# Mount points
# ---------------------------------------------------------------------------
def get_mount_point(path):
    """Get the mount point of the path."""
    path = os.path.abspath(path)
    while not os.path.ismount(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path


# ---------------------------------------------------------------------------
# Storage media detection
# ---------------------------------------------------------------------------
DEFAULT_STORAGE_INFO = {
    'filesystem': 'unknown',
    'removable': False,
    'solid_state': False,
    'protocol': 'unknown',
    'device_identifier': 'unknown',
    'bus': 'unknown',
    'type': 'unknown',
}


def detect_storage_info(path):
    """Detect the storage media type with diskutil info -plist.

    Returns:
        type: 'nvme' | 'ssd' | 'hdd' | 'unknown'
        bus: 'usb' | 'thunderbolt' | 'sata' | 'pci' | 'unknown'
        filesystem: 'apfs' | 'exfat' | 'ntfs' | 'hfs+' | 'unknown'
        device_identifier: 'disk2s1'
    """
    mount = get_mount_point(path)
    try:
        result = subprocess.run(
            ['diskutil', 'info', '-plist', mount],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return dict(DEFAULT_STORAGE_INFO)

        plist = plistlib.loads(result.stdout.encode())
        protocol = (
            plist.get('BusProtocol', plist.get('Protocol', 'unknown'))
            or 'unknown'
        )
        filesystem = (
            plist.get('FilesystemType', plist.get('FileSystemType', 'unknown'))
            or 'unknown'
        )
        info = {
            'filesystem': filesystem.lower(),
            'removable': bool(plist.get('Removable', False)),
            'solid_state': bool(plist.get('SolidState', False)),
            'protocol': protocol.lower(),
            'device_identifier': plist.get('DeviceIdentifier', 'unknown'),
            'bus': 'unknown',
            'type': 'unknown',
        }

        proto = info['protocol']
        if 'usb' in proto:
            info['bus'] = 'usb'
        elif 'thunderbolt' in proto:
            info['bus'] = 'thunderbolt'
        elif 'pci' in proto or 'nvme' in proto:
            info['bus'] = 'pci'
        elif 'sata' in proto:
            info['bus'] = 'sata'
        elif 'apple fabric' in proto:
            info['bus'] = 'pci'

        if info['solid_state']:
            if 'nvme' in proto or info['bus'] == 'pci':
                info['type'] = 'nvme'
            else:
                info['type'] = 'ssd'
        else:
            info['type'] = 'hdd'

        if info['type'] == 'unknown' and info['removable']:
            info['type'] = 'hdd'
        if info['type'] == 'unknown':
            info['type'] = 'ssd' if info['bus'] != 'usb' else 'hdd'

        return info

    except Exception:
        return dict(DEFAULT_STORAGE_INFO)


# ---------------------------------------------------------------------------
# Free space checks
# ---------------------------------------------------------------------------
def get_volume_used_kb(path):
    """Get the used space of a volume with diskutil info (millisecond range)."""
    try:
        mount = get_mount_point(path)
        result = subprocess.run(
            ['diskutil', 'info', '-plist', mount],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return None
        plist = plistlib.loads(result.stdout.encode())
        total = (
            plist.get('TotalSize', 0)
            or plist.get('TotalSpace', 0)
        )
        free = (
            plist.get('FilesystemFreeSize', 0)
            or plist.get('FreeSpace', 0)
            or plist.get('TotalFreeSpace', 0)
        )
        if total > 0 and free > 0 and total >= free:
            return (total - free) // 1024
        return None
    except Exception:
        return None


def get_dest_free_kb(dest_parent):
    """Get the free space (KB) of the volume that dest_parent is on.
    Uses df -kP (portable, works on both macOS and Linux).
    Falls back to shutil.disk_usage.
    """
    try:
        result = subprocess.run(
            ["df", "-kP", dest_parent],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            lines = result.stdout.strip().split("\n")
            if len(lines) >= 2:
                parts = lines[1].split()
                for i, part in enumerate(parts):
                    if "%" in part:
                        return int(parts[i - 1])
                if len(parts) >= 4:
                    return int(parts[3])
    except Exception:
        pass

    # Fallback: shutil.disk_usage
    try:
        import shutil
        return shutil.disk_usage(dest_parent).free // 1024
    except Exception:
        return 0


def check_disk_space(src, dest_parent, src_size_kb=None):
    """Check disk space.

    Returns (ok, src_size_kb, dest_free_kb, buffered_kb)
        ok=None means dest_parent does not exist
    """
    if not os.path.isdir(dest_parent):
        return None, 0, 0, 0

    try:
        if src_size_kb is None:
            mount = get_mount_point(src)
            if mount and mount == os.path.abspath(src):
                used = get_volume_used_kb(src)
                if used is not None:
                    src_size_kb = used

        if src_size_kb is None:
            # Fallback to du -sk
            cmd = ["du", "-sk"]
            for pat in config.SYSTEM_EXCLUDES:
                cmd.extend(["-I", pat])
            cmd.append(src)
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=60,
            )
            if result.returncode != 0:
                return False, 0, 0, 0
            src_size_kb = int(result.stdout.split()[0])

        dest_free_kb = get_dest_free_kb(dest_parent)
        buffered_kb = int(src_size_kb * 1.1)
        return buffered_kb <= dest_free_kb, src_size_kb, dest_free_kb, buffered_kb

    except Exception:
        return False, 0, 0, 0


# ---------------------------------------------------------------------------
# Device identity (used for conflict detection)
# ---------------------------------------------------------------------------
def _diskutil_info(path):
    """Read diskutil info -plist for the mount point; returns an empty dict on failure."""
    mount = get_mount_point(path)
    try:
        result = subprocess.run(
            ['diskutil', 'info', '-plist', mount],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return plistlib.loads(result.stdout.encode())
    except Exception:
        pass
    return {}


def get_device_id(path):
    """Get the physical device identifier, e.g. 'disk2s1'."""
    return _diskutil_info(path).get('DeviceIdentifier')


def get_volume_uuid(path):
    """Get the VolumeUUID."""
    return _diskutil_info(path).get('VolumeUUID')


def get_volume_identity(path):
    """Get the full identity of a volume, used to decide "is this the same card
    / the same drive".

    Returns a dict:
        mount       mount point
        volume_uuid volume UUID (may or may not be present on FAT/exFAT)
        disk_id     partition identifier, e.g. disk8s1
        whole_disk  whole-disk identifier, e.g. disk8 - unchanged when the same
                    card is remounted at a different path
        media_name  media name
        identity    stable identifier for comparison: whole_disk first, then
                    volume_uuid

    Why whole_disk is needed: same-name volumes (Untitled / Untitled 1) have
    different paths but may be the same underlying card; and on some cards
    formatted by cameras the VolumeUUID is duplicated or missing, so UUID alone
    cannot reliably distinguish them. The whole-disk identifier is assigned by
    macOS on insertion and is more stable than the path.
    """
    info = _diskutil_info(path)
    return {
        "mount": get_mount_point(path),
        "volume_uuid": info.get("VolumeUUID"),
        "disk_id": info.get("DeviceIdentifier"),
        "whole_disk": info.get("ParentWholeDisk") or info.get("DeviceIdentifier"),
        "media_name": info.get("MediaName"),
    }


def same_physical_volume(identity_a, identity_b):
    """Whether two volume identities point at the same physical volume.

    Returns False when either is None / empty (when it cannot be decided we do
    not block, and leave it to the other checks).
    """
    if not identity_a or not identity_b:
        return False
    a_whole = identity_a.get("whole_disk")
    b_whole = identity_b.get("whole_disk")
    if a_whole and b_whole:
        return a_whole == b_whole
    a_uuid = identity_a.get("volume_uuid")
    b_uuid = identity_b.get("volume_uuid")
    if a_uuid and b_uuid:
        return a_uuid == b_uuid
    return False


# ---------------------------------------------------------------------------
# Path safety
# ---------------------------------------------------------------------------
def clean_path(path):
    """Clean a path: strip quotes, whitespace, and trailing separators."""
    if not path:
        return ""
    path = path.strip().strip("'\"").strip()
    if not path:
        return ""
    return os.path.normpath(path)


def validate_name(name):
    """Validate whether the job name identifier (name) is safe.

    name is joined directly after the target parent directory
    (os.path.join(dest, name)); a path separator or .. in it could escape the
    target drive. clean_path only normalizes with normpath and offers no
    boundary protection, so a separate validation is mandatory.

    Returns (ok, cleaned_name, error_message).
    """
    if name is None:
        return False, "", "Name must not be empty"

    raw = name.strip().strip("'\"").strip()
    if not raw:
        return False, "", "Name must not be empty"

    # Normalize before checking so equivalent forms like ./../ cannot slip through
    normalized = os.path.normpath(raw)

    if normalized in (".", ".."):
        return False, "", "Name must not be '.' or '..'"
    if "/" in raw or "\\" in raw or "/" in normalized or "\\" in normalized:
        return False, "", "Name must not contain path separators"
    if ".." in normalized:
        return False, "", "Name must not contain '..'"
    if normalized != raw:
        return False, "", "Name is not valid"

    return True, normalized, ""


def is_same_volume(path_a, path_b):
    """Whether two paths are on the same volume.

    DIT's safety policy is "same volume means reject": the job is not allowed to
    start whenever the target is on the same physical drive as the source, no
    matter whether the two paths overlap. This covers these subdirectory cases:

        src=CARD/DCIM/100CANON  dest=CARD/DCIM/101CANON   same volume -> reject
        src=CARD/DCIM/100CANON  dest=CARD                    same volume -> reject
        src=CARD                dest=CARD/DCIM               same volume -> reject
        src=CARD/DCIM/100CANON  dest=ARRAY                   different volumes -> allow

    Why reject even non-overlapping paths on the same volume: a target anywhere
    on the source card would
      - write data to the camera card (the cardinal sin on set)
      - change the source after scanning, making bidirectional verification
        meaningless
      - and if the target happens to be inside the source subtree, copy
        recursively forever

    Tradeoff: copying the card to the system drive first and then distributing
    from the system drive (same drive, different directories) is also rejected.
    That is the price paid for safety; on set, attach a separate backup drive.

    Decision order: path overlap (after realpath, one is an ancestor of the
    other) -> VolumeUUID -> st_dev. Returns False when either path does not
    exist (when it cannot be decided we do not block, and leave it to the other
    checks).
    """
    if not path_a or not path_b:
        return False
    try:
        real_a = os.path.realpath(path_a)
        real_b = os.path.realpath(path_b)
    except OSError:
        return False

    # Path overlap: dest inside src or vice versa is definitely the same volume
    # and dangerous
    if paths_overlap(real_a, real_b):
        return True

    if not (os.path.isdir(path_a) and os.path.isdir(path_b)):
        return False

    uuid_a = get_volume_uuid(path_a)
    uuid_b = get_volume_uuid(path_b)
    if uuid_a and uuid_b:
        return uuid_a == uuid_b

    try:
        return os.stat(path_a).st_dev == os.stat(path_b).st_dev
    except OSError:
        return False


def paths_overlap(path_a, path_b):
    """Whether either path contains the other (equality included).

    Compares commonpath after realpath, so that unrelated paths that share a
    prefix, such as /Volumes/CARD and /Volumes/CARD 2, are not misclassified as
    containing each other.
    """
    if not path_a or not path_b:
        return False
    try:
        if os.path.commonpath([path_a, path_b]) == path_a:
            return True
        if os.path.commonpath([path_a, path_b]) == path_b:
            return True
    except (ValueError, OSError):
        return False
    return False


def target_inside_source(src, target_path):
    """Whether the target path falls inside the source directory (which would
    copy recursively forever).

    Separate from is_same_volume: the latter is the hard gate for "may we copy
    at all", while this function is used to give a more precise error message.
    """
    if not src or not target_path:
        return False
    try:
        real_src = os.path.realpath(src)
        real_tgt = os.path.realpath(target_path)
    except OSError:
        return False
    if real_src == real_tgt:
        return True
    return real_tgt.startswith(real_src.rstrip(os.sep) + os.sep)


def _human_size(num_bytes):
    """Format a byte count as a human-readable string.

    Uses base 1000 consistently (GB = 10^9 bytes) to match the display of macOS
    Finder / df -H. An earlier version computed in base 1024 while still
    labelling the result "GB", which was about 7% off from Finder (59.7 GB
    showed as 55.6 GB) and made users on set think the tool had miscalculated
    the free space.
    """
    try:
        size = float(num_bytes)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return ""


def human_size_kb(kb):
    """Format a KB count as a human-readable string (base 1000, see _human_size)."""
    try:
        return _human_size(float(kb) * 1024)
    except (TypeError, ValueError):
        return ""


# A df -kP line: device total used available percent mountpoint
# The device name contains no spaces; the mount point may contain spaces, so it
# is matched through to the end of the line.
_DF_LINE_RE = re.compile(
    r"^(\S+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)%\s+(.*)$"
)


def _df_usage(path):
    """Read a volume's total and available size with df -kP.

    Returns (total_bytes, free_bytes, device); returns None when parsing fails.

    macOS statvfs returns wrong block counts for exFAT volumes larger than 2TB;
    we observed "available larger than total" (backup-01: total 1.01TB /
    available 1.40TB, while df reported total 12TB / available 10.2TB). df
    agrees with Finder, so df is authoritative.
    """
    try:
        result = subprocess.run(
            ["df", "-kP", path], capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    lines = result.stdout.strip().splitlines()
    if len(lines) < 2:
        return None
    m = _DF_LINE_RE.match(lines[1])
    if not m:
        return None
    device = m.group(1)
    total_kb = int(m.group(2))
    avail_kb = int(m.group(4))
    return total_kb * 1024, avail_kb * 1024, device


def _volume_info(path):
    """Read the capacity information of a mount point; returns empty fields on
    failure.

    Prefers df -kP: macOS statvfs returns wrong block counts for exFAT volumes
    over 2TB, which makes the sidebar show "available greater than total". df
    agrees with Finder.
    Falls back to shutil (statvfs) when df is unavailable or parsing fails.
    """
    info = {"total": "", "free": "", "device": ""}

    usage = _df_usage(path)
    if usage is None:
        try:
            u = shutil.disk_usage(path)
            usage = (u.total, u.free, "")
        except OSError:
            usage = None

    if usage is not None:
        total_bytes, free_bytes, device = usage
        info["total"] = _human_size(total_bytes)
        info["free"] = _human_size(free_bytes)
        info["device"] = device
    return info


def is_system_volume_path(path):
    """Whether the path is the macOS system drive mount point."""
    try:
        result = subprocess.run(
            ["diskutil", "info", "-plist", path],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            plist = plistlib.loads(result.stdout.encode())
            return bool(plist.get("SystemImage")) or plist.get("VolumeName") in (
                "Macintosh HD",)
    except Exception:
        pass
    return os.path.basename(path) in ("Macintosh HD",)


def list_volumes():
    """List the locations usable as browsing roots.

    Returns entries grouped by group, so the sidebar can show sections:
        group = "devices"  mounted volumes (external drives, storage cards, ...)
        group = "places"   common places (home directory, Desktop, ...)

    Each entry contains:
        path / label / group
        total / free / device  only present for devices (human-readable capacity
                               and device name)
        system                 whether it is the system drive (the frontend may
                               de-emphasize it)

    Design rationale: in a DIT workflow both the source card and the backup
    drive are mounted under /Volumes, and users want to see and click them
    directly in the sidebar instead of entering "all volumes" first.
    """
    spots = []
    volumes_dir = "/Volumes"
    if os.path.isdir(volumes_dir):
        try:
            names = sorted(os.listdir(volumes_dir), key=str.lower)
        except OSError:
            names = []
        for name in names:
            if name.startswith("."):
                continue
            full = os.path.join(volumes_dir, name)
            if not os.path.isdir(full):
                continue
            info = _volume_info(full)
            spots.append({
                "path": full,
                "label": name,
                "group": "devices",
                "total": info["total"],
                "free": info["free"],
                "device": info["device"],
                "system": is_system_volume_path(full),
            })

    home = os.path.expanduser("~")
    if os.path.isdir(home):
        spots.append({"path": home, "label": "Home", "group": "places"})
    for name in ("Desktop", "Documents", "Downloads", "Movies", "Pictures"):
        p = os.path.join(home, name)
        if os.path.isdir(p):
            spots.append({"path": p, "label": name, "group": "places"})
    if os.path.isdir("/tmp"):
        spots.append({"path": "/tmp", "label": "/tmp", "group": "places"})
    return spots


def list_directory(path):
    """List the subdirectories under path for the built-in browser.

    Returns a dict:
        ok     whether listing succeeded
        path   normalized absolute path
        parent parent directory (None at the root)
        entries [{"name","path"}], directories only, sorted by name
        error  failure reason
    Only directories are returned (the purpose of this tool is picking a
    directory); file contents are never read.
    """
    if not path:
        return {"ok": False, "path": None, "parent": None,
                "entries": [], "error": "No path specified"}

    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(path):
        return {"ok": False, "path": path, "parent": None,
                "entries": [], "error": "Directory does not exist or is not a directory"}

    entries = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    # Follow symlinks: volume entries under /Volumes are often
                    # symlinks (e.g. "Macintosh HD" -> /); not following them
                    # would drop the whole volume list
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                # Skip hidden directories to reduce noise
                if entry.name.startswith("."):
                    continue
                entries.append({
                    "name": entry.name,
                    "path": os.path.join(path, entry.name),
                })
    except PermissionError:
        return {"ok": False, "path": path, "parent": _parent_of(path),
                "entries": [], "error": "Permission denied while reading the directory"}
    except OSError as e:
        return {"ok": False, "path": path, "parent": _parent_of(path),
                "entries": [], "error": f"Failed to read directory: {e}"}

    entries.sort(key=lambda e: e["name"].lower())
    return {"ok": True, "path": path, "parent": _parent_of(path),
            "entries": entries, "error": None}


def _parent_of(path):
    """Parent directory; returns None when already at the root."""
    parent = os.path.dirname(path)
    if not parent or parent == path:
        return None
    return parent

# Result codes for browse_macos_folder
BROWSE_OK = "ok"                         # the user selected a directory
BROWSE_CANCELLED = "cancelled"           # the user clicked cancel (a normal action, no error needed)
BROWSE_PERMISSION_DENIED = "permission_denied"  # macOS automation permission denied (-10004)
BROWSE_ACTIVATE_FAILED = "activate_failed"      # the target app cannot be activated (-1708)
BROWSE_TIMEOUT = "timeout"               # osascript timed out
BROWSE_UNAVAILABLE = "unavailable"       # not macOS / osascript not found
BROWSE_FAILED = "failed"                 # other errors

_APPLE_EVENT_DENIED = -10004   # kAEEventNotPermitted: Apple Events denied by TCC
_APPLESCRIPT_CANCELLED = -128  # kUserCanceledErr
_APPLESCRIPT_CANNOT_ACTIVATE = -1708  # errAEEventNotHandled class: target app cannot be activated


def _classify_osascript_error(returncode, stderr):
    """Classify an osascript failure into a readable failure reason."""
    text = (stderr or "").strip()
    if not text:
        return BROWSE_FAILED, f"osascript exited with code {returncode} and no error output"

    if f"({_APPLE_EVENT_DENIED})" in text or "-10004" in text:
        app = "Finder"
        if "System Events" in text:
            app = "System Events"
        return BROWSE_PERMISSION_DENIED, (
            f"macOS denied control of {app} (error -10004, automation permission)"
        )
    if f"({_APPLESCRIPT_CANNOT_ACTIVATE})" in text or "-1708" in text:
        return BROWSE_ACTIVATE_FAILED, (
            "Finder could not be activated (error -1708); usually Finder is not in the foreground or is unresponsive"
        )
    if f"({_APPLESCRIPT_CANCELLED})" in text or "-128" in text:
        return BROWSE_CANCELLED, "Cancelled by the user"
    # The second pattern is osascript's Chinese-locale wording for a user
    # cancel; it is kept as unicode escapes to keep the source pure ASCII.
    if "User canceled" in text or "\u7528\u6237\u53d6\u6d88" in text:
        return BROWSE_CANCELLED, "Cancelled by the user"
    return BROWSE_FAILED, text


def browse_macos_folder(prompt="Choose Folder", app="Finder"):
    """Show the macOS folder picker and return a structured result.

    Returns a dict:
        ok:   whether a directory was selected (equivalent to checking code)
        code: BROWSE_OK / BROWSE_CANCELLED / BROWSE_PERMISSION_DENIED /
              BROWSE_TIMEOUT / BROWSE_UNAVAILABLE / BROWSE_FAILED
        path: the selected absolute path (only set when code == ok)
        error: human-readable failure reason (None when ok)
        hint:  suggested remedy for that failure (optional)

    Why Finder instead of System Events:
    System Events' choose folder returns the wrong path for same-name volumes,
    while Finder distinguishes /Volumes/Untitled from /Volumes/Untitled 1
    correctly. Both need the macOS "Automation" permission, but permission is
    granted per app, so callers can retry with a different app.
    """
    def _result(code, path=None, error=None, hint=None):
        return {
            "ok": code == BROWSE_OK,
            "code": code,
            "path": path,
            "error": error,
            "hint": hint,
        }

    if sys.platform != "darwin":
        return _result(BROWSE_UNAVAILABLE,
                       error="This system is not macOS; the system folder picker is unavailable")

    if shutil.which("osascript") is None:
        return _result(BROWSE_UNAVAILABLE, error="osascript command not found")

    safe = prompt.replace("\\", "\\\\").replace('"', '\\"')
    safe = safe.replace("\n", " ").replace("\r", " ")

    if app == "Finder":
        body = ('return POSIX path of '
                f'((choose folder with prompt "{safe}") as alias)')
    else:
        body = f'return POSIX path of (choose folder with prompt "{safe}")'

    # activate must be a separate statement: inside the same tell block as
    # choose folder, Finder raises -1708 "Can't continue activate" and the
    # dialog never appears.
    script = (
        f'tell application "{app}" to activate\n'
        f'tell application "{app}"\n'
        f'    {body}\n'
        f'end tell'
    )

    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        return _result(BROWSE_TIMEOUT,
                       error="Folder picker timed out (no response in 60 seconds)",
                       hint="The permission dialog may be hidden; check the system dialogs on screen")
    except Exception as e:
        return _result(BROWSE_FAILED, error=f"Failed to call osascript: {e}")

    if result.returncode == 0:
        path = clean_path((result.stdout or "").strip())
        if path:
            return _result(BROWSE_OK, path=path)
        return _result(BROWSE_FAILED, error="The picker returned no path")

    code, error = _classify_osascript_error(result.returncode, result.stderr)
    hint = None
    if code == BROWSE_PERMISSION_DENIED:
        hint = ("Open \"System Settings -> Privacy & Security -> Automation\" and tick "
                f"\"{app}\" for the terminal you launched this program from; "
                "or add that terminal under \"Full Disk Access\", then restart it. "
                "You can also type the path directly into the input box.")
    elif code == BROWSE_ACTIVATE_FAILED:
        hint = ("Switch to Finder manually first (click the desktop or the Finder icon in the Dock), then retry; "
                "if it still fails, wait a few seconds and retry, or restart the terminal and retry. "
                "You can also type the path directly into the input box.")
    return _result(code, error=error, hint=hint)

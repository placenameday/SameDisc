"""Open the verified latest DVD session using macOS's read-only ISO mount."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp
from unicodedata import normalize

from cd_device import DVD_CAPACITIES, DiscStatusError, current_disc, disk_info
from cli_plan import CliError
from dedicated_cd import _capture, _read_track
from physical import _application_root, _drive_lock
from udf import is_udf_metadata


def _same_disc(expected):
    if current_disc(allow_dvd_plus=True) != expected:
        raise DiscStatusError("DISC_CHANGED", "The DVD changed while preparing the Finder view.")


def _verified_mount(mount, entries):
    if not os.path.ismount(mount) or not os.statvfs(mount).f_flag & os.ST_RDONLY:
        return False
    expected = {normalize("NFC", name): entry for name, entry in entries.items()}
    for path in mount.rglob("*"):
        entry = expected.pop(normalize("NFC", path.relative_to(mount).as_posix()), None)
        if entry is None:
            return False
        if entry.directory:
            if not path.is_dir():
                return False
        elif not path.is_file() or path.stat().st_size != entry.size:
            return False
    return not expected


def _run(*command):
    try:
        return subprocess.run(command, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _mount_latest(snapshot, device, address, entries, existing, target, *, administrator=False):
    unmounted = mounted = verified = False
    try:
        _same_disc(snapshot)
        if existing is not None:
            if not _run("/usr/sbin/diskutil", "unmount", device):
                raise CliError("FINDER_VOLUME_BUSY", "macOS is keeping the current DVD view open. "
                               "Unlock the Mac, close any files open from the DVD, then retry samedisc open.")
            unmounted = True
        _same_disc(snapshot)
        command = ["/sbin/mount_cd9660", "-r", "-o", "rdonly,nodev,noexec,nosuid", "-s", str(address), device, str(target)]
        if administrator:
            command = ["/usr/bin/sudo", "-n", *command]
        try:
            result = subprocess.run(command, capture_output=True, timeout=30, env={**os.environ, "LC_ALL": "C"})
        except (OSError, subprocess.SubprocessError):
            mounted = os.path.ismount(target)
            raise CliError("MOUNT_FAILED", "macOS could not complete the read-only DVD mount.") from None
        if result.returncode:
            if not administrator and any(msg in result.stderr for msg in (b"Operation not permitted", b"Permission denied")):
                raise CliError("MOUNT_AUTH_REQUIRED", "macOS requires administrator approval for this device.")
            raise CliError("MOUNT_FAILED", "macOS could not mount the latest DVD session.")
        mounted = True
        _same_disc(snapshot)
        if not _verified_mount(target, entries):
            raise CliError("MOUNT_MISMATCH", "The mounted folder did not match the latest DVD session.")
        verified = True
    finally:
        if not verified:
            if mounted:
                _run("/usr/sbin/diskutil", "unmount", str(target))
            if unmounted:
                try:
                    _same_disc(snapshot)
                except DiscStatusError:
                    pass
                else:
                    if not _run("/usr/sbin/diskutil", "mount", "readOnly", device):
                        print("macOS could not restore the previous DVD view.", file=sys.stderr)
            if not os.path.ismount(target):
                try:
                    target.rmdir()
                except OSError:
                    pass


def open_latest_dvd():
    with _drive_lock():
        snapshot = current_disc(allow_dvd_plus=True)
        media, tracks, _ = snapshot
        if media["medium"] not in DVD_CAPACITIES:
            raise CliError("UNSUPPORTED_MEDIA", "Opening a specific session in Finder is available for data DVDs.")
        source = max((track for track in tracks if not track.blank), key=lambda track: track.session, default=None)
        if source is None:
            raise CliError("BLANK_DISC", "The DVD has no recorded session to open.")
        with _read_track(snapshot, source, source.blocks) as read:
            metadata, entries, _ = _capture(media, tracks, source.session, read)
        node = media["whole_disk"]
        device = "/dev/" + node
        info = disk_info(node)
        existing = info.get("MountPoint")
        root = _application_root()
        prefix = f"DVD {node} session {source.session} LBA {source.start} "
        mount = Path(existing) if existing else None
        udf = is_udf_metadata(metadata, source.start)
        if udf and not (info.get("FilesystemType") == "udf" and mount and _verified_mount(mount, entries)):
            raise CliError("MOUNT_MISMATCH", "Finder has not mounted the latest UDF directory.")
        known_session = mount and (udf or source.start == 0 or (mount.parent == root and mount.name.startswith(prefix)))
        if not (known_session and _verified_mount(mount, entries)):
            mount = Path(mkdtemp(prefix=prefix, dir=root))
            try:
                _mount_latest(snapshot, device, source.start, entries, existing, mount)
            except CliError as error:
                if error.reason != "MOUNT_AUTH_REQUIRED":
                    raise
                if not sys.stdin.isatty():
                    raise CliError("TERMINAL_REQUIRED", "Open a terminal for this device's macOS administrator prompt.") from None
                print(error, file=sys.stderr, flush=True)
                if subprocess.run(["/usr/bin/sudo", "-v"], stdout=sys.stderr).returncode:
                    raise
                _same_disc(snapshot)
                existing = disk_info(node).get("MountPoint")
                mount = Path(mkdtemp(prefix=prefix, dir=root))
                _mount_latest(snapshot, device, source.start, entries, existing, mount, administrator=True)
        _same_disc(snapshot)
        if not _run("/usr/bin/open", "-a", "Finder", str(mount)):
            raise CliError("FINDER_OPEN_FAILED", "The latest DVD session is mounted, but Finder could not open its window.")
        return {"status": "opened", "session": source.session, "files": sum(not entry.directory for entry in entries.values()),
                "mount": str(mount), "read_only": True}

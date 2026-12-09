"""Read-only directory checks. Reports contain counts and reasons, never disc paths."""

import os
import stat

from cd_device import DiscStatusError, current_cd, read_raw_sector, write_blocker
from cli_plan import MODE_NAMES
from iso9660 import InvalidImage, UnsupportedFilesystem
from joliet_names import JolietNameError
from session_image import capture_session_metadata


def _probe_session(tracks, source, fd):
    if source.damaged:
        return {"reason": "DAMAGED_TRACK", "message": "The drive reports this session's track as damaged."}
    if source.mode not in MODE_NAMES:
        return {"reason": "UNSUPPORTED_FORMAT", "message": "This session uses an unsupported track format."}
    try:
        _, entries, _ = capture_session_metadata(
            tracks, lambda lba: read_raw_sector(fd, lba), source_session=source.session,
            expected_files=None, added_name=None,
        )
    except OSError:
        return {"reason": "DISC_READ_FAILED", "message": "The drive could not read this session's directory sectors."}
    except (UnsupportedFilesystem, JolietNameError):
        return {"reason": "UNSUPPORTED_FORMAT", "message": "This session uses directory features outside the supported format."}
    except InvalidImage:
        return {"reason": "DIRECTORY_UNVERIFIED", "message": "The ISO9660/Joliet directory could not be verified."}
    return {"reason": None, "files": sum(not entry.directory for entry in entries.values()),
            "source_format": MODE_NAMES[source.mode], "filesystems": ["ISO9660", "Joliet"]}


def inspect_disc(*, history=False):
    snapshot = current_cd()
    media, tracks, _ = snapshot
    recorded = sorted({track.session: track for track in tracks if not track.blank}.values(),
                      key=lambda track: track.session)
    addresses = media["nwa"]
    report = {"status": "inspected", "drive": media["drive"]["model"], "medium": media["medium"],
              "appendable": False, "free_blocks": media["free_blocks"],
              "next_writable_lba": addresses[0] if len(addresses) == 1 else None}
    if not recorded:
        return {**report, "reason": "BLANK_DISC", "message": "No recorded data session found."}
    selected = recorded if history else recorded[-1:]
    try:
        device = "/dev/r" + media["whole_disk"]
        with os.fdopen(os.open(device, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            fd = handle.fileno()
            if not stat.S_ISCHR(os.fstat(fd).st_mode):
                raise DiscStatusError("DEVICE_UNAVAILABLE", "Expected a raw CD-R device.")
            probes = [{"session": source.session, **_probe_session(tracks, source, fd)} for source in selected]
    except OSError:
        raise DiscStatusError("DISC_READ_FAILED", "The drive could not open the disc for reading.") from None
    if current_cd() != snapshot:
        raise DiscStatusError("DISC_CHANGED", "The disc changed during inspection.")

    report.update(probes[-1])
    blocker = write_blocker(media, tracks)
    if blocker and (report["reason"] is None or blocker.reason == "DAMAGED_TRACK"):
        report.update(reason=blocker.reason, message=str(blocker))
    report["appendable"] = report["reason"] is None
    if history:
        report["history"] = probes
    return report

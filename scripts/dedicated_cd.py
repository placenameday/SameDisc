"""Read-only authorization and readback checks for the synthetic CD-01."""

from contextlib import contextmanager
from dataclasses import asdict, replace
from hashlib import sha256
import os
from pathlib import PurePosixPath
import re
import stat

from cd_device import DiscStatusError, current_cd, read_raw_sector, write_blocker
from check_cd01 import SESSIONS, initial_track
from iso9660 import CD_DATA_PAYLOAD, RAW_BLOCK, InvalidImage, UnsupportedFilesystem, hash_entry
from joliet_names import JolietNameError
from session_image import capture_session_metadata, validate_range


class ReadbackError(InvalidImage):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def binding(snapshot):
    """Describe the selected appendable CD-R without exposing its raw identity."""
    status, tracks, identity = snapshot
    device = status.get("whole_disk")
    drive = status.get("drive")
    if (not isinstance(device, str) or not re.fullmatch(r"disk[0-9]+", device)
            or not isinstance(drive, dict) or drive.get("bus") != "USB"
            or status.get("medium") != "CD-R" or status.get("reported_block_bytes") != RAW_BLOCK):
        raise InvalidImage("CD-01 requires one USB CD-R drive with 2352-byte raw sectors")
    if not isinstance(identity, str) or not identity.strip():
        raise InvalidImage("the CD-R has no usable disc identity")

    if blocker := write_blocker(status, tracks):
        raise blocker
    recorded = [track for track in tracks if not track.blank]
    blanks = [track for track in tracks if track.blank]
    if (not recorded or len(blanks) != 1 or any(track.start < 0 or track.blocks <= 0 for track in recorded)):
        raise InvalidImage("the CD-R has no usable appendable track layout")
    next_lba = blanks[0].next_lba
    if (type(next_lba) is not int or status.get("nwa") != [next_lba]
            or next_lba < max(track.start + track.blocks for track in recorded)):
        raise InvalidImage("the CD-R has no unambiguous next writable address")

    return {"identity_sha256": sha256(identity.encode("utf-8")).hexdigest(), "device": device,
            "drive": drive.copy(), "medium": status["medium"], "free_blocks": status["free_blocks"],
            "next_lba": next_lba, "tracks": [asdict(track) for track in tracks],
            "session": max(track.session for track in recorded)}


def _require_same_snapshot(snapshot):
    if current_cd() != snapshot:
        raise DiscStatusError("DISC_CHANGED", "The drive or disc changed during verification.")


@contextmanager
def _read_track(snapshot, track, blocks):
    ranges = [(track.start, track.start + blocks)]
    device = "/dev/r" + snapshot[0]["whole_disk"]
    try:
        with os.fdopen(os.open(device, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
            fd = handle.fileno()
            if not stat.S_ISCHR(os.fstat(fd).st_mode):
                raise InvalidImage("expected a raw CD-R character device")
            _require_same_snapshot(snapshot)

            def read_raw(lba):
                validate_range(lba, 1, ranges)
                return read_raw_sector(fd, lba)

            yield read_raw
    except OSError:
        raise ReadbackError("READBACK_FAILED", "Could not read the approved CD-R track.") from None
    _require_same_snapshot(snapshot)


def prepare_source(snapshot):
    """Capture metadata and confirm that the only recorded track is synthetic session A."""
    binding(snapshot)
    status, tracks, _ = snapshot
    source = initial_track(status, tracks)
    metadata, previous, old_ranges = _verify_session_a(snapshot, source)
    return source, metadata, previous, old_ranges


def prepare_data_source(snapshot):
    """Read a verified directory from the latest supported data session."""
    binding(snapshot)
    _, tracks, _ = snapshot
    recorded = [track for track in tracks if not track.blank]
    numbers = list(range(1, len(recorded) + 1))
    if ([track.number for track in recorded] != numbers or [track.session for track in recorded] != numbers
            or any(track.mode not in CD_DATA_PAYLOAD for track in recorded)
            or any(left.start + left.blocks > right.start for left, right in zip(recorded, recorded[1:]))):
        raise DiscStatusError("UNSUPPORTED_FORMAT", "The disc must have one supported data track per session in order.")
    source = recorded[-1]
    with _read_track(snapshot, source, source.blocks) as read_raw:
        metadata, previous, old_ranges = _capture(tracks, source.session, read_raw)
    return source, metadata, previous, old_ranges


def _capture(tracks, session, read_raw):
    try:
        return capture_session_metadata(tracks, read_raw, source_session=session, expected_files=None, added_name=None)
    except (UnsupportedFilesystem, JolietNameError):
        raise DiscStatusError("UNSUPPORTED_FORMAT", "The session has unsupported directory features.") from None
    except InvalidImage:
        raise DiscStatusError("DIRECTORY_UNVERIFIED", "The session's ISO9660/Joliet directory could not be verified.") from None


def _verify_session_a(snapshot, source):
    _, tracks, _ = snapshot
    fixture = SESSIONS[0]

    with _read_track(snapshot, source, source.blocks) as read_raw:
        metadata, previous, old_ranges = _capture(tracks, source.session, read_raw)
        directories = {path for path, entry in previous.items() if entry.directory}
        expected_dirs = {str(parent) for path in fixture for parent in PurePosixPath(path).parents if parent.parts}
        files = {path: entry for path, entry in previous.items() if not entry.directory}
        if directories != expected_dirs or files.keys() != fixture.keys():
            raise InvalidImage("paths differ from the known CD-01 session A fixture")
        if any(entry.size != len(fixture[path]) for path, entry in files.items()):
            raise InvalidImage("file sizes differ from the known CD-01 session A fixture")

        _require_same_snapshot(snapshot)
        decode = CD_DATA_PAYLOAD[source.mode]

        def read(lba):
            return decode(read_raw(lba), lba)

        for path, entry in files.items():
            if hash_entry(read, entry) != sha256(fixture[path]).hexdigest():
                raise InvalidImage("file contents differ from the known CD-01 session A fixture")

    return metadata, previous, old_ranges


def verify_written(snapshot, expected_binding, image_blocks, image_sha256, *, check_fixture=True):
    """Verify one new session and all prior track boundaries against the plan."""
    if (type(image_blocks) is not int or image_blocks < 19 or not isinstance(image_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", image_sha256)):
        raise InvalidImage("invalid verified image length or SHA-256")

    status, tracks, identity = snapshot
    disc_id = expected_binding.get("identity_sha256")
    if status.get("drive") != expected_binding["drive"] or status.get("medium") != expected_binding["medium"]:
        raise ReadbackError("DISC_CHANGED", "The drive or medium does not match the approved plan.")
    if expected_binding["session"] and (not isinstance(identity, str) or sha256(identity.encode("utf-8")).hexdigest() != disc_id):
        raise ReadbackError("DISC_CHANGED", "The drive or disc does not match the approved plan.")
    current = binding(snapshot)
    recorded = [track for track in tracks if not track.blank]
    previous, latest = recorded[:-1], recorded[-1]
    prior_layout = expected_binding.get("tracks", [])
    if (any(not isinstance(track, dict) for track in prior_layout)
            or [asdict(track) for track in previous] != [track for track in prior_layout if track.get("blank") is False]):
        raise ReadbackError("SESSION_GEOMETRY_MISMATCH", "Expected one new track with the original track unchanged.")

    prior_number = previous[-1].number if previous else 0
    if (latest.session != expected_binding["session"] + 1 or latest.number != prior_number + 1
            or latest.start != expected_binding["next_lba"]
            or latest.mode not in CD_DATA_PAYLOAD or latest.blocks < image_blocks):
        raise ReadbackError("SESSION_GEOMETRY_MISMATCH", "The new session does not match the planned track geometry.")

    digest = sha256()
    with _read_track(snapshot, latest, image_blocks) as read_raw:
        decode = CD_DATA_PAYLOAD[latest.mode]
        for lba in range(latest.start, latest.start + image_blocks):
            digest.update(decode(read_raw(lba), lba))
        if digest.hexdigest() != image_sha256:
            raise ReadbackError("READBACK_MISMATCH", "The recorded session differs from the approved image SHA-256.")
        _, entries, _ = _capture([*previous, replace(latest, blocks=image_blocks)], latest.session, read_raw)

    if check_fixture:
        _verify_session_a(snapshot, recorded[0])
    return {"session": latest.session, "next_lba": current["next_lba"], "free_blocks": current["free_blocks"],
            "files": sum(not entry.directory for entry in entries.values()), "image_sha256": image_sha256}

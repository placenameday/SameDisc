"""Read-only authorization and readback checks for optical data discs."""

from contextlib import contextmanager
from dataclasses import asdict, replace
import errno
from hashlib import sha256
import os
from pathlib import PurePosixPath
import re
import stat

from cd_device import DVD_CAPACITIES, MEDIA_BLOCKS, READ_ONLY_BLOCKS, DiscStatusError, current_disc, read_sector, write_blocker
from check_cd01 import SESSIONS, initial_track
from iso9660 import BLOCK, CD_DATA_PAYLOAD, DirectoryLimitExceeded, InvalidImage, UnsupportedFilesystem, data_sector_reader, hash_entry
from joliet_names import DiscNameError
from session_image import UnsupportedHybridDVD, UnsupportedRockRidge, capture_session_metadata, validate_range
from udf import MEDIA as UDF_MEDIA, is_udf_metadata


class ReadbackError(InvalidImage):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def binding(snapshot):
    """Describe the selected appendable disc without exposing its raw identity."""
    status, tracks, identity = snapshot
    device = status.get("whole_disk")
    drive = status.get("drive")
    medium = status.get("medium")
    if (not isinstance(device, str) or not re.fullmatch(r"disk[0-9]+", device)
            or not isinstance(drive, dict) or drive.get("bus") != "USB"
            or medium not in MEDIA_BLOCKS or status.get("reported_block_bytes") != MEDIA_BLOCKS[medium]):
        raise InvalidImage("expected a USB optical drive with matching media and sector size")
    has_id = isinstance(identity, str) and bool(identity.strip())
    if not has_id and medium == "CD-R":
        raise InvalidImage("the CD-R has no usable disc identity")

    if blocker := write_blocker(status, tracks):
        raise blocker
    recorded = [track for track in tracks if not track.blank]
    blanks = [track for track in tracks if track.blank]
    if (not recorded or len(blanks) != 1 or any(track.start < 0 or track.blocks <= 0 for track in recorded)):
        raise InvalidImage("the disc has no usable appendable track layout")
    next_lba = blanks[0].next_lba
    if (type(next_lba) is not int or status.get("nwa") != [next_lba]
            or next_lba < max(track.start + track.blocks for track in recorded)):
        raise InvalidImage("the disc has no unambiguous next writable address")

    result = {"identity_sha256": sha256(identity.encode("utf-8")).hexdigest() if has_id else None,
              "device": device, "drive": drive.copy(), "medium": medium, "free_blocks": status["free_blocks"],
              "next_lba": next_lba, "tracks": [asdict(track) for track in tracks],
              "session": max(track.session for track in recorded)}
    if medium in DVD_CAPACITIES:
        numbers = list(range(1, len(tracks) + 1))
        if (tracks[-1] != blanks[0] or blanks[0].start != next_lba or [track.number for track in tracks] != numbers
                or [track.session for track in tracks] != numbers or recorded[0].start != 0
                or any(track.mode != 1 or track.next_lba is not None for track in recorded)
                or any(left.start + left.blocks > right.start for left, right in zip(recorded, recorded[1:]))):
            raise DiscStatusError("UNSUPPORTED_FORMAT", f"{medium} requires one sequential data track per session, starting at LBA 0.")
        insertion = status.get("insertion_sha256")
        if not isinstance(insertion, str) or not re.fullmatch(r"[a-f0-9]{64}", insertion):
            raise DiscStatusError("DISC_ID_UNAVAILABLE", f"The inserted {medium} could not be bound to a write plan.")
        result["insertion_sha256"] = insertion
    return result


def _require_same_snapshot(snapshot):
    medium = snapshot[0]["medium"]
    options = {"allow_dvd_plus": True} if medium == "DVD+R" else {}
    if medium in READ_ONLY_BLOCKS:
        options["allow_read_only"] = True
    observed = current_disc(**options)
    if observed != snapshot:
        raise DiscStatusError("DISC_CHANGED", "The drive or disc changed during verification.")


@contextmanager
def _read_track(snapshot, track, blocks):
    ranges = [(track.start, track.start + blocks)]
    if snapshot[0].get("medium") in UDF_MEDIA:
        # Nero can leave file entries in older recorded UDF sessions.
        ranges.extend((earlier.start, earlier.start + earlier.blocks) for earlier in snapshot[1]
                      if (not earlier.blank and not earlier.damaged and earlier.mode == 1
                          and earlier.session < track.session
                          and 0 <= earlier.start < earlier.start + earlier.blocks <= track.start))
    device = "/dev/r" + snapshot[0]["whole_disk"]
    block_bytes = snapshot[0]["reported_block_bytes"]
    try:
        with os.fdopen(os.open(device, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
            fd = handle.fileno()
            if not stat.S_ISCHR(os.fstat(fd).st_mode):
                raise InvalidImage("expected a raw optical character device")
            _require_same_snapshot(snapshot)

            def read_raw(lba, count=1):
                validate_range(lba, count, ranges)
                try:
                    return read_sector(fd, lba, block_bytes, count)
                except OSError as error:
                    if count == 1 or error.errno not in (errno.EINVAL, errno.ENOTSUP):
                        raise
                    return b"".join(read_sector(fd, sector, block_bytes) for sector in range(lba, lba + count))

            yield read_raw
    except OSError:
        raise ReadbackError("READBACK_FAILED", "Could not read the approved optical track.") from None
    _require_same_snapshot(snapshot)


def prepare_source(snapshot):
    """Confirm the test fixture and capture the directory to be carried forward."""
    status, tracks, _ = snapshot
    if status["medium"] == "DVD+R":
        source, metadata, previous, old_ranges = prepare_data_source(snapshot)
        _, first, _ = _verify_session_a(snapshot, tracks[0])
        for path, entry in first.items():
            current = previous.get(path)
            if (current is None or current.directory != entry.directory
                    or (not entry.directory and (current.size != entry.size or (entry.size and current.lba != entry.lba)))):
                raise InvalidImage("the latest directory does not preserve the known session A files")
        return source, metadata, previous, old_ranges
    binding(snapshot)
    source = initial_track(status, tracks)
    metadata, previous, old_ranges = _verify_session_a(snapshot, source)
    return source, metadata, previous, old_ranges


def data_source_track(snapshot):
    """Locate the latest track only if the disc has an appendable layout."""
    binding(snapshot)
    status, tracks, _ = snapshot
    recorded = [track for track in tracks if not track.blank]
    numbers = list(range(1, len(recorded) + 1))
    if ([track.number for track in recorded] != numbers or [track.session for track in recorded] != numbers
            or any(track.mode not in CD_DATA_PAYLOAD for track in recorded)
            or any(left.start + left.blocks > right.start for left, right in zip(recorded, recorded[1:]))):
        raise DiscStatusError("UNSUPPORTED_FORMAT", "The disc must have one supported data track per session in order.")
    # ECMA-349 §23.2 requires finalization when closing session 191.
    if status["medium"] == "DVD+R" and recorded[-1].session >= 190:
        raise DiscStatusError("SESSION_LIMIT", "Another session would finalize this DVD+R.")
    return recorded[-1]


def prepare_data_source(snapshot):
    """Read a verified directory from the latest supported data session."""
    status, tracks, _ = snapshot
    source = data_source_track(snapshot)
    with _read_track(snapshot, source, source.blocks) as read_raw:
        metadata, previous, old_ranges = _capture(status, tracks, source.session, read_raw)
    return source, metadata, previous, old_ranges


def _hash_dvd_file(read_raw, entry):
    digest = sha256()
    for offset in range(0, entry.blocks, 32):
        data = read_raw(entry.lba + offset, min(32, entry.blocks - offset))
        digest.update(data[:entry.size - offset * BLOCK])
    return digest.hexdigest()


def hash_source_files(snapshot, source, files):
    """Hash only the requested file extents using the track that recorded each one."""
    status, tracks, _ = snapshot
    recorded = [track for track in tracks if not track.blank and not track.damaged
                and track.session <= source.session and track.mode in CD_DATA_PAYLOAD]
    by_track = {}
    hashes = {}
    try:
        for path, entry in files.items():
            if not entry.size:
                hashes[path] = sha256(b"").hexdigest()
                continue
            owners = [track for track in recorded
                      if track.start <= entry.lba < entry.lba + entry.blocks <= track.start + track.blocks]
            if len(owners) != 1:
                raise InvalidImage("The file extent does not belong to one recorded track.")
            by_track.setdefault(owners[0], {}).setdefault(entry, []).append(path)
        for track, extents in by_track.items():
            with _read_track(snapshot, track, track.blocks) as read_raw:
                read = data_sector_reader(read_raw, track.mode, status["reported_block_bytes"])
                for entry in sorted(extents, key=lambda entry: entry.lba):
                    if status["reported_block_bytes"] == BLOCK:
                        digest = _hash_dvd_file(read_raw, entry)
                    else:
                        digest = hash_entry(read, entry)
                    hashes.update(dict.fromkeys(extents[entry], digest))
    except DiscStatusError:
        raise
    except InvalidImage as error:
        raise DiscStatusError("DISC_READ_FAILED", "The drive could not verify an existing file on the disc.") from error
    return hashes


def _capture(status, tracks, session, read_raw):
    try:
        return capture_session_metadata(tracks, read_raw, source_session=session, expected_files=None,
                                        added_name=None, block_bytes=status["reported_block_bytes"],
                                        allow_udf=status.get("medium") in UDF_MEDIA)
    except DirectoryLimitExceeded as error:
        raise DiscStatusError(error.reason, str(error)) from None
    except (UnsupportedRockRidge, UnsupportedHybridDVD) as error:
        raise DiscStatusError("UNSUPPORTED_FORMAT", str(error)) from None
    except (UnsupportedFilesystem, DiscNameError):
        raise DiscStatusError("UNSUPPORTED_FORMAT", "The session has unsupported directory features.") from None
    except InvalidImage:
        raise DiscStatusError("DIRECTORY_UNVERIFIED", "The session's data directory could not be verified.") from None


def _verify_session_a(snapshot, source):
    status, tracks, _ = snapshot
    fixture = SESSIONS[0]

    with _read_track(snapshot, source, source.blocks) as read_raw:
        metadata, previous, old_ranges = _capture(status, tracks, source.session, read_raw)
        directories = {path for path, entry in previous.items() if entry.directory}
        expected_dirs = {str(parent) for path in fixture for parent in PurePosixPath(path).parents if parent.parts}
        files = {path: entry for path, entry in previous.items() if not entry.directory}
        if directories != expected_dirs or files.keys() != fixture.keys():
            raise InvalidImage("paths differ from the known CD-01 session A fixture")
        if any(entry.size != len(fixture[path]) for path, entry in files.items()):
            raise InvalidImage("file sizes differ from the known CD-01 session A fixture")

        _require_same_snapshot(snapshot)
        read = data_sector_reader(read_raw, source.mode, status["reported_block_bytes"])

        for path, entry in files.items():
            if hash_entry(read, entry) != sha256(fixture[path]).hexdigest():
                raise InvalidImage("file contents differ from the known CD-01 session A fixture")

    return metadata, previous, old_ranges


def metadata_digest(metadata):
    digest = sha256()
    for lba, block in sorted(metadata.items()):
        digest.update(lba.to_bytes(8, "big"))
        digest.update(block)
    return digest.hexdigest()


def readback_tracks(snapshot, expected_binding, *, historical=False):
    """Find the approved track prefix and the recordings that follow it."""
    status, tracks, identity = snapshot
    disc_id = expected_binding.get("identity_sha256")
    medium = expected_binding["medium"]
    observed = status.get("medium")
    read_only_variant = "CD-ROM" if medium == "CD-R" else "DVD-ROM"
    reclassified = historical and observed == read_only_variant
    if (status.get("drive") != expected_binding["drive"]
            or (observed != medium and not reclassified)
            or status.get("reported_block_bytes") != MEDIA_BLOCKS[medium]):
        raise ReadbackError("DISC_CHANGED", "The drive or medium does not match the approved plan.")
    if disc_id and (not isinstance(identity, str) or sha256(identity.encode("utf-8")).hexdigest() != disc_id):
        raise ReadbackError("DISC_CHANGED", "The drive or disc does not match the approved plan.")
    prior_layout = expected_binding.get("tracks", [])
    if any(not isinstance(track, dict) for track in prior_layout):
        raise ReadbackError("SESSION_GEOMETRY_MISMATCH", "The plan has no valid recorded track layout.")
    expected_recorded = [track for track in prior_layout if track.get("blank") is False]
    recorded = [track for track in tracks if not track.blank]
    previous = recorded[:len(expected_recorded)]
    if [asdict(track) for track in previous] != expected_recorded:
        raise ReadbackError("SESSION_GEOMETRY_MISMATCH", "The original recorded tracks differ from the approved plan.")
    return previous, recorded[len(expected_recorded):]


def verify_written(snapshot, expected_binding, image_blocks, image_sha256, *, check_fixture=True,
                   source_metadata_sha256=None, progress=None, checking_directory=None, historical=False,
                   filesystem=None):
    """Verify the planned session and its preceding tracks."""
    if (type(image_blocks) is not int or image_blocks < 19 or not isinstance(image_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", image_sha256)):
        raise InvalidImage("invalid verified image length or SHA-256")

    status = snapshot[0]
    previous, later = readback_tracks(snapshot, expected_binding, historical=historical)
    if not later or (not historical and len(later) != 1):
        raise ReadbackError("SESSION_GEOMETRY_MISMATCH", "The expected new track could not be identified.")
    target = later[0]
    if target.damaged:
        raise ReadbackError("DAMAGED_TRACK", "The drive reports damage in the planned track.")
    current = None
    if not historical:
        current = binding(snapshot)
    elif status["medium"] in MEDIA_BLOCKS:
        try:
            current = binding(snapshot)
        except InvalidImage:
            # An old session can still be checked without a usable write address.
            pass

    prior_number = previous[-1].number if previous else 0
    if (target.session != expected_binding["session"] + 1 or target.number != prior_number + 1
            or target.start != expected_binding["next_lba"]
            or target.mode not in CD_DATA_PAYLOAD or target.blocks < image_blocks
            or (len(later) > 1 and later[1].session <= target.session)):
        raise ReadbackError("SESSION_GEOMETRY_MISMATCH", "The new session does not match the planned track geometry.")

    if source_metadata_sha256 is not None:
        source = previous[-1]
        with _read_track(snapshot, source, source.blocks) as read_raw:
            metadata, _, _ = _capture(status, previous, source.session, read_raw)
        if metadata_digest(metadata) != source_metadata_sha256:
            raise ReadbackError("READBACK_MISMATCH", "The previous DVD session directory differs from the approved source.")

    digest = sha256()
    limit = target.blocks if filesystem == "UDF" else image_blocks
    with _read_track(snapshot, target, limit) as read_raw:
        read = data_sector_reader(read_raw, target.mode, status["reported_block_bytes"])
        interval = max(1, min(image_blocks // 100, 4096))
        for done, lba in enumerate(range(target.start, target.start + image_blocks), 1):
            digest.update(read(lba))
            if progress and (done == image_blocks or done % interval == 0):
                progress(done, image_blocks)
        if digest.hexdigest() != image_sha256:
            raise ReadbackError("READBACK_MISMATCH", "The recorded session differs from the approved image SHA-256.")
        if checking_directory is not None:
            checking_directory()
        metadata, entries, _ = _capture(status, [*previous, replace(target, blocks=limit)], target.session, read_raw)
        if is_udf_metadata(metadata, target.start) != (filesystem == "UDF"):
            raise ReadbackError("READBACK_MISMATCH", "The recorded session does not match the approved filesystem.")

    if check_fixture:
        _verify_session_a(snapshot, previous[0] if previous else target)
    return {"session": target.session, "appendable": current is not None,
            "next_lba": current["next_lba"] if current else None,
            "free_blocks": current["free_blocks"] if current else status["free_blocks"],
            "files": sum(not entry.directory for entry in entries.values()), "image_sha256": image_sha256}

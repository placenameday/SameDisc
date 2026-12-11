"""Read-only directory checks with an optional local terminal listing."""

import os
import stat

from cd_device import READ_ONLY_BLOCKS, DiscStatusError, blank_disc, current_disc, read_sector, write_blocker
from cli_plan import MODE_NAMES
from dedicated_cd import ReadbackError, data_source_track, prepare_source
from iso9660 import BLOCK, DirectoryLimitExceeded, InvalidImage, UnsupportedFilesystem
from joliet_names import JolietNameError
from session_image import UnsupportedRockRidge, capture_session_metadata
from udf import MEDIA as UDF_MEDIA, is_udf_metadata


def _probe_session(tracks, source, fd, block_bytes, *, include_paths=False, medium=None):
    if source.damaged:
        return {"reason": "DAMAGED_TRACK", "message": "The drive reports this session's track as damaged."}
    if source.mode not in MODE_NAMES or (block_bytes == BLOCK and source.mode != 1):
        return {"reason": "UNSUPPORTED_FORMAT", "message": "This session uses an unsupported track format."}
    try:
        metadata, entries, _ = capture_session_metadata(
            tracks, lambda lba: read_sector(fd, lba, block_bytes), source_session=source.session,
            expected_files=None, added_name=None, block_bytes=block_bytes, allow_udf=medium in UDF_MEDIA,
        )
    except OSError:
        return {"reason": "DISC_READ_FAILED", "message": "The drive could not read this session's directory sectors."}
    except DirectoryLimitExceeded as error:
        return {"reason": error.reason, "message": str(error)}
    except UnsupportedRockRidge as error:
        return {"reason": "UNSUPPORTED_FORMAT", "message": str(error)}
    except (UnsupportedFilesystem, JolietNameError):
        return {"reason": "UNSUPPORTED_FORMAT", "message": "This session uses directory features outside the supported format."}
    except InvalidImage:
        return {"reason": "DIRECTORY_UNVERIFIED", "message": "The data directory could not be verified."}
    result = {"reason": None, "files": sum(not entry.directory for entry in entries.values()),
              "source_format": "DVD 2048-byte sectors" if block_bytes == BLOCK else MODE_NAMES[source.mode],
              "filesystems": ["UDF"] if is_udf_metadata(metadata, source.start) else ["ISO9660", "Joliet"]}
    if include_paths:
        result["directory_listing"] = sorted((path, entry.directory, entry.size) for path, entry in entries.items())
    return result


def inspect_disc(*, history=False, include_paths=False, accept_blank=False, allow_read_only=False):
    def observe():
        return current_disc(allow_read_only=allow_read_only, allow_dvd_plus=True)

    try:
        snapshot = observe()
    except DiscStatusError as error:
        if not accept_blank or error.reason != "BLANK_DISC":
            raise
        disc = blank_disc(allow_dvd_plus=True) if error.medium == "DVD+R" else blank_disc()
        if error.medium and disc["medium"] != error.medium:
            raise DiscStatusError("DISC_CHANGED", "The medium changed during inspection.")
        test_only = disc["medium"] == "DVD+R"
        report = {"status": "inspected", "drive": disc["drive"]["model"], "medium": disc["medium"],
                  "recorded_sessions": 0, "recorded_blocks": 0, "files": 0, "blank": True, "appendable": not test_only,
                  "reason": "DVD_PLUS_R_TEST_ONLY" if test_only else None,
                  "free_blocks": disc["free_blocks"], "next_writable_lba": 0}
        if history:
            report["history"] = []
        return report
    media, tracks, _ = snapshot
    recorded = sorted({track.session: track for track in tracks if not track.blank}.values(),
                      key=lambda track: track.session)
    addresses = media["nwa"]
    report = {"status": "inspected", "drive": media["drive"]["model"], "medium": media["medium"],
              "recorded_sessions": len(recorded), "recorded_blocks": sum(t.blocks for t in tracks if not t.blank),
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
                raise DiscStatusError("DEVICE_UNAVAILABLE", "Expected a raw optical device.")
            if observe() != snapshot:
                raise DiscStatusError("DISC_CHANGED", "The disc changed before inspection.")
            probes = [{"session": source.session, **_probe_session(tracks, source, fd, media["reported_block_bytes"], medium=media["medium"],
                                                                  include_paths=include_paths and source == recorded[-1])}
                      for source in selected]
    except OSError:
        raise DiscStatusError("DISC_READ_FAILED", "The drive could not open the disc for reading.") from None
    if observe() != snapshot:
        raise DiscStatusError("DISC_CHANGED", "The disc changed during inspection.")

    report.update(probes[-1])
    blocker = write_blocker(media, tracks)
    if media["medium"] in READ_ONLY_BLOCKS and blocker and blocker.reason == "DISC_CLOSED":
        blocker = DiscStatusError("READ_ONLY_MEDIA", "This disc reports read-only media.")
    if blocker and (report["reason"] is None or blocker.reason == "DAMAGED_TRACK"):
        report.update(reason=blocker.reason, message=str(blocker))
    if report["reason"] is None:
        dvd_plus = media["medium"] == "DVD+R"
        try:
            if dvd_plus:
                prepare_source(snapshot)
            else:
                data_source_track(snapshot)
        except DiscStatusError as error:
            report.update(reason=error.reason, message=str(error))
        except ReadbackError:
            report.update(reason="DISC_READ_FAILED", message="The drive could not verify the test files.")
        except InvalidImage:
            if dvd_plus:
                report.update(reason="DVD_PLUS_R_TEST_ONLY", message="DVD+R test append requires the original Session A files.")
            else:
                report.update(reason="UNSUPPORTED_FORMAT", message="The optical disc cannot be safely appended.")
    report["appendable"] = report["reason"] is None
    if history:
        report["history"] = probes
    return report

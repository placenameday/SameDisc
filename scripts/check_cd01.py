#!/usr/bin/env python3
"""Read-only intake check for the dedicated CD-01 session A fixture."""

from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET

from cd_device import current_cd
from iso9660 import CD_DATA_PAYLOAD, RAW_BLOCK, InvalidImage, descriptors, hash_entry, tree, verify_path_tables

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fixtures"))
from sessions import SESSIONS


def initial_track(status, tracks):
    written = [track for track in tracks if not track.blank]
    if len(written) != 1:
        raise InvalidImage(f"CD-01 requires exactly one recorded track; found {len(written)}")
    first, = written
    if first.number != 1 or first.session != 1 or first.start != 0 or first.mode not in CD_DATA_PAYLOAD or first.damaged:
        raise InvalidImage("CD-01 requires an undamaged first Mode 1 or Mode 2 data track at LBA 0")
    blank = [track for track in tracks if track.blank]
    if (not status["appendable"] or status["free_blocks"] <= 0 or len(blank) != 1
            or blank[0].next_lba is None or blank[0].next_lba < first.start + first.blocks):
        raise InvalidImage("CD-01 has no usable next writable address")
    return first


def verify_fixture(read, validate, start, fixture, *, allow_unpadded_directories=False):
    _, joliet = descriptors(read, start)
    if not joliet:
        raise InvalidImage("missing Joliet descriptor")
    descriptor = joliet[max(joliet)]
    root, entries = tree(read, validate, descriptor, joliet=True, max_directory_blocks=64,
                         allow_unpadded_directories=allow_unpadded_directories)
    expected_dirs = {str(parent) for path in fixture for parent in PurePosixPath(path).parents
                     if str(parent) != "."}
    directories = {path for path, entry in entries.items() if entry.directory}
    files = {path: entry for path, entry in entries.items() if not entry.directory}
    if directories != expected_dirs or files.keys() != fixture.keys():
        raise InvalidImage("directory or file paths differ from the known session A fixture")
    if any(entry.size != len(fixture[path]) for path, entry in files.items()):
        raise InvalidImage("file sizes differ from the known session A fixture")
    verify_path_tables(read, descriptor, root, entries, joliet=True)
    for path, entry in files.items():
        if hash_entry(read, entry) != sha256(fixture[path]).hexdigest():
            raise InvalidImage("file contents differ from the known session A fixture")
    return len(files)


def main():
    before = current_cd()
    status, tracks, _ = before
    track = initial_track(status, tracks)

    def validate(lba, count):
        if not track.start <= lba < lba + count <= track.start + track.blocks:
            raise InvalidImage("extent lies outside the recorded CD-01 track")

    fd = os.open("/dev/r" + status["whole_disk"], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISCHR(os.fstat(fd).st_mode):
            raise InvalidImage("expected a raw character device")

        def read(lba):
            validate(lba, 1)
            return CD_DATA_PAYLOAD[track.mode](os.pread(fd, RAW_BLOCK, lba * RAW_BLOCK), lba)

        files = verify_fixture(read, validate, track.start, SESSIONS[0], allow_unpadded_directories=track.mode == 2)
    finally:
        os.close(fd)
    if current_cd() != before:
        raise InvalidImage("drive or media changed while reading")
    print(json.dumps({"files_matched": files, "recorded_track_start": track.start,
                      "recorded_track_blocks": track.blocks, "media": status}, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, AttributeError, ET.ParseError, subprocess.SubprocessError) as error:
        sys.exit(f"CD-01 intake stopped: {error}")

"""Construct ordinary file-backed, synthetic CD-R input for the CLI and tests."""

from contextlib import contextmanager
from hashlib import file_digest
import os
import stat
import subprocess

from cd_device import Track
from iso9660 import BLOCK, RAW_BLOCK, SYNC, InvalidImage, record
from session_image import capture_session_metadata, read_trees, validate_range
from sessions import SESSIONS, make_source


FIXTURES = {"nero": 1, "windows": 2}
NEXT_LBA = 12008
FREE_BLOCKS = 200000


class FixtureChanged(InvalidImage):
    pass


def directory_records(block):
    offset = 0
    while offset < BLOCK and block[offset]:
        end = offset + block[offset]
        _, entry = record(block[offset:end], 0)
        yield offset, end, entry
        offset = end


def use_unpadded_directory_lengths(image, start, versions):
    """Write the used directory bytes into descriptors and all directory records."""
    for descriptor_offset, root, entries in versions:
        directories = [root, *(entry for entry in entries.values() if entry.directory)]
        sectors = {}
        used_lengths = {}
        for entry in directories:
            offset = (entry.lba - start) * BLOCK
            assert entry.blocks == 1
            found = list(directory_records(image[offset:offset + BLOCK]))
            sectors[offset] = found
            used_lengths[entry.lba] = found[-1][1]

        def set_length(offset, length):
            image[offset + 10:offset + 18] = length.to_bytes(4, "little") + length.to_bytes(4, "big")

        set_length(descriptor_offset + 156, used_lengths[root.lba])
        for offset, records in sectors.items():
            for first, _, entry in records:
                if entry.directory:
                    set_length(offset + first, used_lengths[entry.lba])


def raw_sector(lba, payload, mode):
    minute, rest = divmod(lba + 150, 75 * 60)
    second, frame = divmod(rest, 75)
    address = bytes((value // 10 << 4) | value % 10 for value in (minute, second, frame))
    subheader = b"\x00\x00\x08\x00" * 2 if mode == 2 else b""
    return (SYNC + address + bytes([mode]) + subheader + payload).ljust(RAW_BLOCK, b"\0")


def make_disc(work, fixture, *, volume_id="SAMEDISC_FIXTURE"):
    image = work / "fixture.iso"
    directory = work / "fixture-source"
    make_source(directory, SESSIONS[0])
    result = subprocess.run(
        ["xorriso", "-no_rc", "-as", "mkisofs", "-J", "--norock", "-V", volume_id,
         "-o", str(image), str(directory)], capture_output=True, timeout=60,
    )
    if result.returncode:
        raise InvalidImage("xorriso could not build the synthetic source")
    if FIXTURES[fixture] == 2:
        data = bytearray(image.read_bytes())

        def read(lba):
            validate_range(lba, 1, ranges)
            return bytes(data[lba * BLOCK:(lba + 1) * BLOCK])

        ranges = [(0, len(data) // BLOCK)]
        roots, iso, joliet = read_trees(read, lambda lba, count: validate_range(lba, count, ranges), 0)
        use_unpadded_directory_lengths(data, 0, [(16 * BLOCK, roots[0], iso), (17 * BLOCK, roots[1], joliet)])
        image.write_bytes(data)
    return image


@contextmanager
def open_disc(image, fixture, *, expected_sha256=None):
    with os.fdopen(os.open(image, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        info = os.fstat(handle.fileno())
        length = info.st_size
        if not stat.S_ISREG(info.st_mode):
            raise InvalidImage("the synthetic source is not a regular file")
        if expected_sha256 is not None:
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise FixtureChanged("The synthetic source is not private to its owner.")
            if file_digest(handle, "sha256").hexdigest() != expected_sha256:
                raise FixtureChanged("The synthetic source image changed after planning.")
        if length == 0 or length % BLOCK:
            raise InvalidImage("invalid synthetic image length")
        source = Track(1, 1, 0, length // BLOCK, FIXTURES[fixture], False, False, None)

        def read_payload(lba):
            validate_range(lba, 1, [(source.start, source.start + source.blocks)])
            handle.seek(lba * BLOCK)
            payload = handle.read(BLOCK)
            if len(payload) != BLOCK:
                raise InvalidImage("short read from synthetic source")
            return payload

        metadata, original, ranges = capture_session_metadata(
            [source], lambda lba: raw_sector(lba, read_payload(lba), source.mode),
            source_session=1, expected_files=len(SESSIONS[0]), added_name=None,
        )
        yield source, metadata, original, ranges, read_payload
        after = os.fstat(handle.fileno())
        if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise FixtureChanged("The synthetic source changed while it was being read.")


def read_disc(image, fixture, *, expected_sha256=None):
    with open_disc(image, fixture, expected_sha256=expected_sha256) as (source, metadata, original, ranges, _):
        return source, metadata, original, ranges

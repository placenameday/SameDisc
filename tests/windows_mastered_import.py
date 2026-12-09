#!/usr/bin/env python3
"""Exercise Nero-style Mode 1 and Windows-style XA sources with file-backed appends."""

from pathlib import Path
import tempfile

from offline_sessions import (
    BLOCK, NWA, ROOT, SESSIONS, append_image, image_blocks, make_source, read_image,
    reader, reject, verify, write_addon, write_initial,
)
from cd_device import Track
from iso9660 import RAW_BLOCK, SYNC, mode2_form1_payload, record
from session_image import capture_session_metadata, generate_image, read_trees, verify_image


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


def test(work, mode):
    old, latest, _ = SESSIONS
    make_source(work / "A", old)
    make_source(work / "B", latest)
    first, second = work / "A.iso", work / "B.iso"
    combined = work / "combined.iso"
    start, next_lba = NWA[1:]
    write_initial(work / "A", first)
    write_addon("xorriso", work / "B", first, second, 0, start)
    combined.touch()
    ranges = append_image(combined, first, 0, [])
    ranges = append_image(combined, second, start, ranges)
    previous, _ = read_image(combined, start, ranges)
    blocks = image_blocks(second)
    if mode == 2:
        with reader(combined, ranges) as (read, validate):
            roots, iso, joliet = read_trees(read, validate, start)
        image = bytearray(second.read_bytes())
        use_unpadded_directory_lengths(image, start, [(16 * BLOCK, roots[0], iso), (17 * BLOCK, roots[1], joliet)])
        second.write_bytes(image)
        ranges = append_image(combined, second, start, ranges[:1])

    new_name, new_data = "追加验证.txt", b"File-backed continuation\n"
    prior_track = Track(1, 1, 0, image_blocks(first), 3 - mode, False, False, None)
    source = Track(2, 2, start, blocks, mode, False, False, None)
    with reader(combined, ranges) as (read, validate):
        def read_raw(lba):
            assert start <= lba < start + blocks
            return raw_sector(lba, read(lba), mode)

        metadata, imported, imported_ranges = capture_session_metadata(
            [prior_track, source], read_raw, source_session=2, expected_files=len(previous), added_name=new_name,
        )
        assert ranges == imported_ranges
        if mode == 2:
            reject("strict ISO directory lengths", lambda: read_trees(read, validate, start), "oversized directory")
            sector = bytearray(read_raw(start + 16))
            reject("wrong XA address", lambda: mode2_form1_payload(sector, start + 17), "header address mismatch")
            sector[18] |= 0x20
            reject("mismatched XA subheaders", lambda: mode2_form1_payload(sector, start + 16),
                   "not a CD-ROM XA Form 1")
            sector[22] |= 0x20
            reject("XA Form 2", lambda: mode2_form1_payload(sector, start + 16), "not a CD-ROM XA Form 1")

    output = work / "C.iso"
    generate_image(output, work, metadata, source, next_lba, added_name=new_name, added_data=new_data)
    verify_image(output, imported, ranges, next_lba, added_name=new_name, added_data=new_data)
    ranges = append_image(combined, output, next_lba, ranges)
    files, directories = read_image(combined, next_lba, ranges)
    verify(files, directories, old | latest | {new_name: new_data}, previous, ranges[-1])
    label = "Nero-style Mode 1" if mode == 1 else "Windows-style XA Form 1"
    print(f"PASS synthetic {label} import and append: {len(previous)} old records retained, "
          f"{len(files)} paths and SHA-256 verified")


if __name__ == "__main__":
    work_root = ROOT / "work"
    work_root.mkdir(exist_ok=True)
    for mode in (1, 2):
        with tempfile.TemporaryDirectory(dir=work_root, prefix="cd-source-") as folder:
            test(Path(folder), mode)

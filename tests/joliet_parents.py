#!/usr/bin/env python3
"""Test Joliet parent pointers and native traversal on disposable ISO images."""

from hashlib import sha256
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import mock

from macos_visibility import check_session_mount
from offline_sessions import BLOCK, NWA, append_image, image_blocks, make_source, reader, reject
from append_image import build_append_image, build_initial_image, verify_append_image, verify_initial_files
from cd_device import Track
from session_image import (
    APPEND_VOLUME_ID, _repair_joliet_parents, capture_session_metadata, read_trees, validate_range,
)


def read_session(data, start, ranges, *, strict):
    def validate(lba, count):
        validate_range(lba, count, ranges)

    def read(lba):
        validate_range(lba, 1, [ranges[-1]])
        offset = (lba - start) * BLOCK
        return data[offset:offset + BLOCK]

    return read_trees(read, validate, start, allow_joliet_self_parent=not strict)


def parent_fields(data, start, ranges):
    (_, root), _, entries = read_session(data, start, ranges, strict=False)
    directories = {"": root, **{path: entry for path, entry in entries.items() if entry.directory}}
    for path, child in directories.items():
        parent = directories[path.rpartition("/")[0]]
        offset = (child.lba - start) * BLOCK
        offset += data[offset]
        assert data[offset + 32:offset + 34] == b"\x01\x01"
        yield path, offset + 2, child, parent


def encoded(entry):
    return (entry.lba.to_bytes(4, "little") + entry.lba.to_bytes(4, "big")
            + entry.size.to_bytes(4, "little") + entry.size.to_bytes(4, "big"))


def build_with_controls(path, start, old_ranges, build, verify):
    legacy = path.with_name(path.stem + "-legacy.iso")

    def check_repair(image, lba):
        assert lba == start
        before = image.read_bytes()
        ranges = [*old_ranges, (start, start + len(before) // BLOCK)]
        expected = bytearray(before)
        old = bytearray(before)
        for name, offset, child, parent in parent_fields(before, start, ranges):
            assert before[offset:offset + 16] in (encoded(child), encoded(parent)), name
            old[offset:offset + 16] = encoded(child)
            expected[offset:offset + 16] = encoded(parent)
        legacy.write_bytes(old)
        _repair_joliet_parents(image, lba)
        assert image.read_bytes() == expected, "repair changed bytes outside the expected parent fields"

    with mock.patch("session_image._repair_joliet_parents", side_effect=check_repair):
        blocks, digest = build(path)
    assert verify(path) == (blocks, digest)
    legacy_bytes = legacy.read_bytes()
    legacy_digest = sha256(legacy_bytes).hexdigest()
    assert verify(legacy) == (blocks, legacy_digest)
    assert legacy.read_bytes() == legacy_bytes
    ranges = [*old_ranges, (start, start + blocks)]
    read_session(path.read_bytes(), start, ranges, strict=True)
    reject("strict verification rejects a legacy self-parent",
           lambda: read_session(legacy_bytes, start, ranges, strict=True), "inconsistent self or parent record")

    # Inject an old image at the repair boundary to test that the separate publishing gate catches it.
    with mock.patch("session_image._repair_joliet_parents", side_effect=lambda image, _: image.write_bytes(legacy_bytes)):
        rejected = path.with_name(path.stem + "-rejected.iso")
        reject("legacy image cannot be newly published", lambda: build(rejected), "inconsistent self or parent record")
        assert not rejected.exists()

    fields = list(parent_fields(legacy_bytes, start, ranges))
    _, root_offset, root, _ = fields[0]
    _, nested_offset, child, parent = next(field for field in fields if field[0] == "Old Folder/Nested")
    assert parent.size > BLOCK and child.size == BLOCK and child.lba != root.lba != parent.lba
    corrupt = path.with_name(path.stem + "-conflict.iso")
    for offset, target in ((nested_offset, root), (root_offset, child)):
        data = bytearray(legacy_bytes)
        data[offset:offset + 16] = encoded(target)
        corrupt.write_bytes(data)
        reject("saved-plan verification rejects a conflicting pointer", lambda: verify(corrupt),
               "inconsistent self or parent record")
        reject("repair rejects a conflicting pointer", lambda: _repair_joliet_parents(corrupt, start),
               "inconsistent self or parent record")
        assert corrupt.read_bytes() == data

    # Point the single named file in Nested at the block that would be repaired.
    data = bytearray(legacy_bytes)
    file_offset = (child.lba - start) * BLOCK
    file_offset += data[file_offset]
    file_offset += data[file_offset]
    data[file_offset + 2:file_offset + 10] = encoded(child)[:8]
    corrupt.write_bytes(data)
    reject("repair protects file extents", lambda: _repair_joliet_parents(corrupt, start), "overlaps a file extent")
    assert corrupt.read_bytes() == data
    return legacy


def check_openat(mount):
    directories = [path for path in mount.rglob("*") if path.is_dir()]
    for path in directories:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            up = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            try:
                assert os.path.samestat(os.fstat(up), path.parent.stat()), path.relative_to(mount)
                assert sorted(os.listdir(up)) == sorted(os.listdir(path.parent)), path.relative_to(mount)
            finally:
                os.close(up)
        finally:
            os.close(fd)
    print(f"PASS openat(child, '..') resolved the real parent of all {len(directories)} directories", flush=True)


def test(work):
    originals = {"at-root.txt": b"root", "Old Folder/Nested/child.txt": b"old nested",
                 **{f"Old Folder/long-parent-entry-{index:02}.txt": b"" for index in range(48)}}
    added = {"New Folder/子目录/child.txt": b"new nested", "New Folder/marker.txt": b"new parent"}

    def inputs(name, files):
        source = work / name
        make_source(source, files)
        return {path: (source / path, sha256(payload).hexdigest()) for path, payload in files.items()}

    old_inputs, new_inputs = inputs("old", originals), inputs("new", added)
    first, addon = work / "first.iso", work / "addon.iso"
    legacy = build_with_controls(first, 0, [],
                                 lambda path: build_initial_image(path, old_inputs, set(), volume_id=APPEND_VOLUME_ID),
                                 lambda path: verify_initial_files(path, old_inputs, set(), APPEND_VOLUME_ID))
    start = NWA[1]
    source = Track(1, 1, 0, image_blocks(legacy), 1, False, False, start)
    legacy_bytes = legacy.read_bytes()
    with reader(legacy, [(0, source.blocks)]) as (read, _):
        metadata, original, ranges = capture_session_metadata([source], read, source_session=1,
                                                              expected_files=len(originals), added_name=None,
                                                              block_bytes=BLOCK)
    before = metadata.copy()
    build_with_controls(addon, start, ranges,
                        lambda path: build_append_image(path, metadata, source, start, original, ranges, new_inputs, set()),
                        lambda path: verify_append_image(path, start, original, ranges, new_inputs, set()))
    assert legacy.read_bytes() == legacy_bytes and metadata == before
    combined = work / "combined.iso"
    combined.touch()
    append_image(combined, addon, start, append_image(combined, legacy, 0, []))
    if sys.platform == "darwin":
        check_session_mount(first, 0, work / "mount-first", originals, check=check_openat)
        check_session_mount(combined, start, work / "mount-append", originals | added, check=check_openat)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="samedisc-joliet-parents-") as temp:
        test(Path(temp).resolve())

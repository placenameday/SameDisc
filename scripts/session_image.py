"""Build and verify a local CD-R append image from inspected session metadata."""

from collections import Counter
from functools import lru_cache
from hashlib import file_digest, sha256
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unicodedata

from iso9660 import BLOCK, CD_DATA_PAYLOAD, InvalidImage, descriptors, hash_entry, tree, verify_path_tables


def validate_range(lba, count, ranges):
    if not any(first <= lba < lba + count <= end for first, end in ranges):
        raise InvalidImage(f"extent LBA {lba}, blocks {count} is outside the allowed track ranges")


def read_trees(read, validate, start, *, allow_unpadded_directories=False):
    iso, joliet = descriptors(read, start)
    if not joliet:
        raise InvalidImage("missing Joliet descriptor")
    supplementary = joliet[max(joliet)]
    iso_root, primary_entries = tree(read, validate, iso, joliet=False, max_directory_blocks=128,
                                     allow_unpadded_directories=allow_unpadded_directories)
    joliet_root, joliet_entries = tree(read, validate, supplementary, joliet=True, max_directory_blocks=128,
                                      allow_unpadded_directories=allow_unpadded_directories)
    verify_path_tables(read, iso, iso_root, primary_entries, joliet=False)
    verify_path_tables(read, supplementary, joliet_root, joliet_entries, joliet=True)
    return (iso_root, joliet_root), primary_entries, joliet_entries


def payload_extents(entries):
    return Counter((entry.lba if entry.size else None, entry.size)
                   for entry in entries.values() if not entry.directory)


def capture_session_metadata(tracks, read_raw, *, source_session, expected_files, added_name):
    recorded = [track for track in tracks if not track.blank and not track.damaged]
    candidates = [track for track in recorded if track.session == source_session]
    if len(candidates) != 1 or candidates[0].mode not in CD_DATA_PAYLOAD:
        raise InvalidImage("the source must have one recorded Mode 1 or Mode 2 data track")
    source, = candidates
    source_range = [(source.start, source.start + source.blocks)]
    old_ranges = sorted((track.start, track.start + track.blocks) for track in recorded
                        if track.session <= source_session and track.mode in CD_DATA_PAYLOAD)
    metadata = {}

    def validate(lba, count):
        validate_range(lba, count, old_ranges)

    def read(lba):
        validate_range(lba, 1, source_range)
        if lba not in metadata:
            metadata[lba] = CD_DATA_PAYLOAD[source.mode](read_raw(lba), lba)
        return metadata[lba]

    _, iso, joliet = read_trees(read, validate, source.start, allow_unpadded_directories=source.mode == 2)
    if payload_extents(iso) != payload_extents(joliet):
        raise InvalidImage("the original ISO and Joliet reference different file data")
    if expected_files is not None and sum(not entry.directory for entry in joliet.values()) != expected_files:
        raise InvalidImage(f"unexpected number of files in session {source_session}")
    for entries in (iso, joliet):
        for entry in entries.values():
            if not entry.directory and any(entry.lba <= lba < entry.lba + entry.blocks for lba in metadata):
                raise InvalidImage("a captured metadata block overlaps a file extent")
    if added_name is not None and any(
        unicodedata.normalize("NFC", path.split("/")[0]).casefold() == added_name.casefold() for path in joliet
    ):
        raise InvalidImage("the synthetic test file name conflicts with an existing path")
    return metadata, joliet, old_ranges


def _write_metadata_source(source_map, metadata, source):
    with source_map.open("xb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.truncate((source.start + source.blocks) * BLOCK)
        for lba, block in sorted(metadata.items()):
            handle.seek(lba * BLOCK)
            handle.write(block)
        # libburn recognizes the sparse input as an ISO before it loads the selected session.
        # Give it an initial descriptor set as well as the set at the real session address.
        handle.seek(16 * BLOCK)
        for lba in range(source.start + 16, source.start + 48):
            descriptor = metadata[lba]
            handle.write(descriptor)
            if descriptor[0] == 255:
                break


def _run_xorriso(output, source_map, source, next_lba, mapped, destination, volume_id):
    command = [
        "xorriso", "-no_rc", "-abort_on", "FAILURE", "-local_charset", "UTF-8",
        "-read_fs", "norock", "-load", "sbsector", str(source.start),
        "-grow_blindly", str(next_lba), "-indev", f"stdio:{source_map}",
        "-outdev", f"stdio:{output}", "-rockridge", "off", "-joliet", "on",
        "-volid", volume_id, "-map", str(mapped), destination, "-commit", "-end",
    ]
    result = subprocess.run(command, capture_output=True, timeout=60)
    if result.returncode:
        known = [signal for signal in
                 ("No ISO image", "Cannot read", "Cannot retrieve", "FAILURE", "FATAL",
                  "SORRY", "NOTE : Loading ISO image tree", "Media status : is blank",
                  "Cannot create", "File name collision", "Failed to load")
                 if signal.lower().encode() in result.stderr.lower()]
        raise InvalidImage(f"xorriso failed (exit {result.returncode}); diagnostic categories: {known}")
    output.chmod(0o600)


def generate_image(output, private, metadata, source, next_lba, *, added_name, added_data, volume_id="SAMEDISC"):
    with TemporaryDirectory(dir=private) as temp:
        source_map = Path(temp) / "metadata.iso"
        synthetic = Path(temp) / added_name
        _write_metadata_source(source_map, metadata, source)
        synthetic.write_bytes(added_data)
        _run_xorriso(output, source_map, source, next_lba, synthetic, "/" + added_name, volume_id)


def verify_image(output, previous, old_ranges, start, *, added_name, added_data):
    length = output.stat().st_size
    if not length or length % BLOCK:
        raise InvalidImage("image length is not a positive multiple of 2048 bytes")
    blocks = length // BLOCK
    new_range = (start, start + blocks)
    if start < old_ranges[-1][1]:
        raise InvalidImage("new session layout overlaps an existing session")

    with output.open("rb") as handle:
        def validate(lba, count):
            validate_range(lba, count, [*old_ranges, new_range])

        @lru_cache(maxsize=512)
        def read(lba):
            validate_range(lba, 1, [new_range])
            handle.seek((lba - start) * BLOCK)
            block = handle.read(BLOCK)
            if len(block) != BLOCK:
                raise InvalidImage(f"short session image read at LBA {lba}")
            return block

        roots, iso, joliet = read_trees(read, validate, start)
        if any(not start <= root.lba < start + blocks for root in roots):
            raise InvalidImage("session root does not lie inside the add-on")
        if set(joliet) != set(previous) | {added_name}:
            raise InvalidImage("the new Joliet tree does not contain exactly the original paths and test file")
        if any(entry.directory != joliet[path].directory
               or (not entry.directory and entry != joliet[path]) for path, entry in previous.items()):
            raise InvalidImage("an original file record or directory type changed")
        if payload_extents(iso) != payload_extents(joliet):
            raise InvalidImage("the produced ISO and Joliet reference different file data")
        test_entry = joliet[added_name]
        if (test_entry.directory or test_entry.size != len(added_data)
                or hash_entry(read, test_entry) != sha256(added_data).hexdigest()):
            raise InvalidImage("new file data differ")
    with output.open("rb") as handle:
        return blocks, file_digest(handle, "sha256").hexdigest()

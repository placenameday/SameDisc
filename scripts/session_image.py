"""Build and verify a local append image from inspected session metadata."""

from bisect import bisect_left
from collections import Counter
import errno
from functools import lru_cache
from hashlib import file_digest, sha256
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory

from iso9660 import (
    BLOCK, RAW_BLOCK, CD_DATA_PAYLOAD, InvalidImage, UnsupportedFilesystem, data_sector_reader,
    both, descriptors, hash_entry, record, tree, verify_path_tables,
)
from joliet_names import check_name, validate_names


APPEND_VOLUME_ID = "SAMEDISC"
MAX_DIRECTORY_BLOCKS = 4096


class UnsupportedRockRidge(UnsupportedFilesystem):
    pass


class UnsupportedHybridDVD(UnsupportedFilesystem):
    pass


def validate_range(lba, count, ranges):
    if not any(first <= lba < lba + count <= end for first, end in ranges):
        raise InvalidImage(f"extent LBA {lba}, blocks {count} is outside the allowed track ranges")


def read_trees(read, validate, start, *, allow_unpadded_directories=False, allow_joliet_self_parent=True):
    iso, joliet = descriptors(read, start, data_only=True)
    if not joliet:
        raise UnsupportedFilesystem("missing Joliet descriptor")
    supplementary = joliet[max(joliet)]
    iso_root, primary_entries = tree(read, validate, iso, joliet=False, max_directory_blocks=MAX_DIRECTORY_BLOCKS,
                                     allow_unpadded_directories=allow_unpadded_directories, reject_hidden=True)
    joliet_root, joliet_entries = tree(read, validate, supplementary, joliet=True, max_directory_blocks=MAX_DIRECTORY_BLOCKS,
                                      allow_unpadded_directories=allow_unpadded_directories, reject_hidden=True,
                                      allow_joliet_self_parent=allow_joliet_self_parent)
    verify_path_tables(read, iso, iso_root, primary_entries, joliet=False)
    verify_path_tables(read, supplementary, joliet_root, joliet_entries, joliet=True)
    return (iso_root, joliet_root), primary_entries, joliet_entries


def payload_extents(entries):
    return Counter((entry.lba if entry.size else None, entry.size)
                   for entry in entries.values() if not entry.directory)


def capture_session_metadata(tracks, read_raw, *, source_session, expected_files, added_name,
                             block_bytes=RAW_BLOCK, allow_udf=False):
    recorded = [track for track in tracks if not track.blank and not track.damaged]
    modes = {1} if block_bytes == BLOCK else CD_DATA_PAYLOAD
    candidates = [track for track in recorded if track.session == source_session]
    if len(candidates) != 1 or candidates[0].mode not in modes:
        raise InvalidImage("the source must have one supported recorded data track")
    source, = candidates
    read_payload = data_sector_reader(read_raw, source.mode, block_bytes)
    source_range = [(source.start, source.start + source.blocks)]
    old_ranges = sorted((track.start, track.start + track.blocks) for track in recorded
                        if track.session <= source_session and track.mode in modes)
    metadata = {}

    def validate(lba, count):
        validate_range(lba, count, old_ranges)

    def read(lba):
        validate_range(lba, 1, source_range)
        if lba not in metadata:
            metadata[lba] = read_payload(lba)
        return metadata[lba]

    if block_bytes == BLOCK:
        # An HFS catalog can contain files deliberately absent from the ISO trees.
        # Probe without retaining the system area in existing plans' metadata hashes.
        system = read_payload(source.start)
        if (system[1024:1026] == b"BD" or system[1024:1028] in (b"H+\x00\x04", b"HX\x00\x05")
                or (system[:2] == b"ER" and int.from_bytes(system[2:4], "big") in (512, 1024, 2048, 4096))):
            raise UnsupportedHybridDVD("This DVD has a Mac filesystem or partition map that SameDisc cannot preserve.")
        if allow_udf:
            from udf import encode_name, has_udf, read_udf

            if has_udf(read(source.start + 16)):
                udf = read_udf(read_payload, source.start, source.blocks, old_ranges)
                if expected_files is not None and sum(not entry.directory for entry in udf.entries.values()) != expected_files:
                    raise InvalidImage("Unexpected number of files in the UDF session.")
                if added_name is not None:
                    validate_names([*udf.entries, added_name], check_component=encode_name)
                return udf.metadata, udf.entries, old_ranges
        # A UDF bridge puts its extended recognition area alongside the ISO descriptors.
        limit = min(source.start + 49, source.start + source.blocks)
        for lba in range(source.start + 16, limit):
            block = read_payload(lba)
            if block[1:6] in (b"BEA01", b"NSR02", b"NSR03", b"TEA01") and block[6] == 1:
                raise UnsupportedFilesystem("UDF and UDF bridge discs are outside the DVD-R append format")
            if block[1:7] != b"CD001\x01":
                break
    (iso_root, _), iso, joliet = read_trees(read, validate, source.start, allow_unpadded_directories=source.mode == 2)
    block = read(iso_root.lba)
    root_record = block[:block[0]]
    # SUSP advertises itself in the ISO root's self record, sometimes after the XA fields.
    if any(root_record[offset:offset + 6] == b"SP\x07\x01\xbe\xef" for offset in (34, 48)):
        raise UnsupportedRockRidge("Rock Ridge/SUSP metadata cannot be safely imported for appending.")
    validate_names(joliet)
    if payload_extents(iso) != payload_extents(joliet):
        raise InvalidImage("the original ISO and Joliet reference different file data")
    if expected_files is not None and sum(not entry.directory for entry in joliet.values()) != expected_files:
        raise InvalidImage(f"unexpected number of files in session {source_session}")
    metadata_lbas = sorted(metadata)
    for entries in (iso, joliet):
        for entry in entries.values():
            if not entry.directory and entry.blocks:
                index = bisect_left(metadata_lbas, entry.lba)
                if index < len(metadata_lbas) and metadata_lbas[index] < entry.lba + entry.blocks:
                    raise InvalidImage("a captured metadata block overlaps a file extent")
    if added_name is not None:
        check_name(added_name)
        validate_names([*joliet, added_name])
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


def _repair_joliet_parents(image, start):
    """Fix libisofs self-parent records in a newly generated local session."""
    fd = os.open(image, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r+b") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not info.st_size or info.st_size % BLOCK:
            raise InvalidImage("image length is not a positive multiple of 2048 bytes")
        end_lba = start + info.st_size // BLOCK
        new_ranges = [(start, end_lba)]
        addressable = [(0, end_lba)]
        protected = set(range(start, start + 16))

        def read(lba):
            # Directory records carry absolute LBAs. The output file starts at the new session.
            validate_range(lba, 1, new_ranges)
            handle.seek((lba - start) * BLOCK)
            block = handle.read(BLOCK)
            if len(block) != BLOCK:
                raise InvalidImage(f"short session image read at LBA {lba}")
            return block

        def protect(lba):
            protected.add(lba)
            return read(lba)

        def validate(lba, count):
            # Old file data can precede this session. Verification checks the actual track ranges.
            validate_range(lba, count, addressable)

        primary, joliet = descriptors(protect, start, data_only=True)
        if len(joliet) != 1:
            raise InvalidImage("expected exactly one Joliet descriptor in the generated image")
        supplementary, = joliet.values()
        iso_root, iso = tree(protect, validate, primary, joliet=False, max_directory_blocks=MAX_DIRECTORY_BLOCKS,
                             reject_hidden=True)
        root, entries = tree(read, validate, supplementary, joliet=True, max_directory_blocks=MAX_DIRECTORY_BLOCKS,
                             reject_hidden=True)
        for descriptor, table_root, table_entries, is_joliet in (
            (primary, iso_root, iso, False), (supplementary, root, entries, True),
        ):
            verify_path_tables(protect, descriptor, table_root, table_entries, joliet=is_joliet)
            # Reserve optional path tables too, even though the reader uses the mandatory pair.
            blocks = (both(descriptor[132:140], 4) + BLOCK - 1) // BLOCK
            for offset, order in ((144, "little"), (152, "big")):
                lba = int.from_bytes(descriptor[offset:offset + 4], order)
                if lba:
                    validate_range(lba, blocks, new_ranges)
                    protected.update(range(lba, lba + blocks))

        directories = {"": root, **{path: entry for path, entry in entries.items() if entry.directory}}
        extents = sorted((entry.lba, entry.lba + entry.blocks) for entry in directories.values())
        if any(end > next_lba for (_, end), (next_lba, _) in zip(extents, extents[1:])):
            raise InvalidImage("generated Joliet directory extents overlap")

        patches = []
        for path, directory in directories.items():
            if not path:
                continue
            parent = directories[path.rpartition("/")[0]]
            block = read(directory.lba)
            offset = block[0]
            marker, current = record(block[offset:offset + block[offset]], 0)
            if marker != b"\1" or current not in (parent, directory):
                raise InvalidImage(f"directory at LBA {directory.lba}: inconsistent parent record")
            if current == directory:
                # Replace only the extent and data length in their two byte orders.
                fields = b"".join(value.to_bytes(4, order) for value in (parent.lba, parent.size)
                                  for order in ("little", "big"))
                patches.append((directory.lba, offset + 2, fields))

        patched_lbas = sorted(lba for lba, _, _ in patches)
        if protected.intersection(patched_lbas):
            raise InvalidImage("Joliet parent repair overlaps other image metadata")
        for lba, size in payload_extents(iso).keys() | payload_extents(entries).keys():
            if size:
                index = bisect_left(patched_lbas, lba)
                if index < len(patched_lbas) and patched_lbas[index] < lba + (size + BLOCK - 1) // BLOCK:
                    raise InvalidImage("Joliet parent repair overlaps a file extent")

        for lba, offset, fields in patches:
            handle.seek((lba - start) * BLOCK + offset)
            handle.write(fields)


def _run_iso_builder(command):
    result = subprocess.run(command, capture_output=True)
    if result.returncode and any(
        line.startswith(b"libburn : ") and line.endswith(b" : " + os.fsencode(os.strerror(errno.ENOSPC)))
        and (b" : Cannot write desired amount of " in line
             or b" : Failed to open device (a pseudo-drive) : " in line)
        for line in result.stderr.splitlines()
    ):
        raise OSError(errno.ENOSPC, "The local ISO image could not be written.")
    return result


def write_initial_iso(output, directory, volume_id):
    """Generate a first-session ISO9660/Joliet image from a local staging directory."""
    command = ["xorriso", "-no_rc", "-abort_on", "FAILURE", "-local_charset", "UTF-8",
               "-as", "mkisofs", "-J", "--norock", "-V", volume_id,
               "-o", str(output), str(directory)]
    result = _run_iso_builder(command)
    if result.returncode:
        raise InvalidImage(f"xorriso could not build the first-session image (exit {result.returncode})")
    output.chmod(0o600)
    _repair_joliet_parents(output, 0)


def _run_xorriso(output, source_map, source, next_lba, mapped, destination, volume_id):
    command = [
        "xorriso", "-no_rc", "-abort_on", "FAILURE", "-local_charset", "UTF-8",
        "-read_fs", "norock", "-load", "sbsector", str(source.start),
        "-grow_blindly", str(next_lba), "-indev", f"stdio:{source_map}",
        "-outdev", f"stdio:{output}", "-rockridge", "off", "-joliet", "on",
        "-volid", volume_id, "-map", str(mapped), destination, "-commit", "-end",
    ]
    result = _run_iso_builder(command)
    if b"el-torito" in result.stderr.lower():
        raise InvalidImage("xorriso reported boot metadata outside supported append formats")
    if result.returncode:
        known = [signal for signal in
                 ("No ISO image", "Cannot read", "Cannot retrieve", "FAILURE", "FATAL",
                  "SORRY", "NOTE : Loading ISO image tree", "Media status : is blank",
                  "Cannot create", "File name collision", "Failed to load")
                 if signal.lower().encode() in result.stderr.lower()]
        raise InvalidImage(f"xorriso failed (exit {result.returncode}); diagnostic categories: {known}")
    output.chmod(0o600)
    _repair_joliet_parents(output, next_lba)


def generate_image(output, private, metadata, source, next_lba, *, added_name, added_data, volume_id=APPEND_VOLUME_ID):
    check_name(added_name)
    with TemporaryDirectory(dir=private) as temp:
        source_map = Path(temp) / "metadata.iso"
        synthetic = Path(temp) / added_name
        _write_metadata_source(source_map, metadata, source)
        synthetic.write_bytes(added_data)
        _run_xorriso(output, source_map, source, next_lba, synthetic, "/" + added_name, volume_id)


def verify_image(output, previous, old_ranges, start, *, added_name, added_data):
    if start < old_ranges[-1][1]:
        raise InvalidImage("new session layout overlaps an existing session")

    with output.open("rb") as handle:
        before = os.fstat(handle.fileno())
        if not before.st_size or before.st_size % BLOCK:
            raise InvalidImage("image length is not a positive multiple of 2048 bytes")
        blocks = before.st_size // BLOCK
        new_range = (start, start + blocks)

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

        roots, iso, joliet = read_trees(read, validate, start, allow_joliet_self_parent=False)
        validate_names(joliet)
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
        return blocks, verified_digest(handle, before)


def verified_digest(handle, before):
    handle.seek(0)
    digest = file_digest(handle, "sha256").hexdigest()
    after = os.fstat(handle.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise InvalidImage("append image changed during verification")
    return digest

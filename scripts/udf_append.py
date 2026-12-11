"""Write a verified UDF session image that references the preceding tracks."""

from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import stat
from struct import pack, pack_into, unpack_from
from tempfile import TemporaryDirectory

from append_image import _append_layout, _unused_output
from cli_plan import ensure_workspace_space
from iso9660 import BLOCK, DirectoryLimitExceeded, Entry, InvalidImage, hash_entry
from session_image import MAX_DIRECTORY_BLOCKS, validate_range, verified_digest
from udf import (
    ANCHOR, FILE_ENTRY_HEADER, FILE_ID_HEADER, FILE_SET, INTEGRITY, MAX_EXTENT, VOLUME_SEQUENCES, VOLUME_TAGS, VRS,
    blocks, check_tag, encode_name, read_udf, u16, write_tag,
)


# VRS, two volume sequences, the integrity and file-set descriptor pairs,
# the first anchor, and the minimum tail needed to place the N-256 anchor.
MIN_UDF_HEADER_BYTES = (
    len(VRS) + len(VOLUME_SEQUENCES) * len(VOLUME_TAGS) + 4 + 1 + ANCHOR + 1
) * BLOCK


def _block_reader(handle, start, count):
    def read(lba):
        validate_range(lba, 1, [(start, start + count)])
        handle.seek((lba - start) * BLOCK)
        return handle.read(BLOCK)
    return read


def verify_udf_append(image, start, previous, old_ranges, additions, directories, *, expected_volume):
    """Verify the tree and new bytes without reading any old file payload."""
    _, expected = _append_layout(start, previous, old_ranges, additions, directories, check_component=encode_name)
    with os.fdopen(os.open(image, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or not before.st_size or before.st_size % BLOCK:
            raise InvalidImage("The UDF session image must contain complete blocks.")
        count = before.st_size // BLOCK
        read = _block_reader(handle, start, count)
        new_range = [(start, start + count)]
        udf = read_udf(read, start, count, [*old_ranges, *new_range], allow_track_padding=False)
        if udf.volume_label != expected_volume:
            raise InvalidImage("The new UDF volume label differs from the source.")
        current = udf.entries
        if {name: entry.directory for name, entry in current.items()} != expected:
            raise InvalidImage("The new UDF directory differs from the planned paths or types.")
        for path, old in previous.items():
            if not old.directory and current[path] != Entry(old.lba if old.size else 0, old.size, False):
                raise InvalidImage("An old UDF file extent changed.")
        for path, (_, expected_hash) in additions.items():
            entry = current[path]
            if entry.blocks:
                validate_range(entry.lba, entry.blocks, new_range)
            if hash_entry(read, entry) != expected_hash:
                raise InvalidImage("A new UDF file differs from the planned SHA-256.")
        return count, verified_digest(handle, before)


def _fid(location, unique_id, name=None, *, directory=True):
    encoded = b"" if name is None else encode_name(name)
    size = (FILE_ID_HEADER + len(encoded) + 3) & ~3
    result = bytearray(size)
    flags = 10 if name is None else 2 if directory else 0
    pack_into("<HBBIIH", result, 16, 1, flags, len(encoded), BLOCK, location, 0)
    pack_into("<I", result, 32, unique_id & 0xFFFFFFFF)
    result[FILE_ID_HEADER:FILE_ID_HEADER + len(encoded)] = encoded
    return result


def _directory(children, addresses, ids, expected, name, relative_lba):
    parent = name.rpartition("/")[0]
    records = [_fid(addresses[parent], ids[parent])]
    for child in children[name]:
        records.append(_fid(addresses[child], ids[child], child.rpartition("/")[2], directory=expected[child]))
    data = bytearray()
    for record in records:
        write_tag(record, 257, relative_lba + len(data) // BLOCK, len(record))
        data.extend(record)
    return data


def _next_unique_id(candidate, used):
    while (candidate & 0xFFFFFFFF) < 16 or (candidate & 0xFFFFFFFF) in used:
        candidate += 1
    if candidate >= 1 << 64:
        raise InvalidImage("The UDF unique ID space is exhausted.")
    return candidate


def _short_ads(size, location):
    data = bytearray()
    while size:
        span = size if size <= MAX_EXTENT else MAX_EXTENT // BLOCK * BLOCK
        data.extend(pack("<II", span, location))
        location += blocks(span)
        size -= span
    return data


def _file_entry(header, location, data_lba, size, unique_id, links, *, timestamp=None):
    entry = bytearray(header)
    pack_into("<H", entry, 34, u16(entry, 34) & ~7)
    pack_into("<H", entry, 48, links)
    pack_into("<QQ", entry, 56, size, blocks(size))
    if timestamp is not None:
        entry[72:108] = timestamp * 3
    pack_into("<Q", entry, 160, unique_id)
    allocation = _short_ads(size, data_lba)
    pack_into("<I", entry, 172, len(allocation))
    if len(header) > FILE_ENTRY_HEADER:
        ea = entry[FILE_ENTRY_HEADER:]
        write_tag(ea, 262, location, 24)
        entry[FILE_ENTRY_HEADER:] = ea
    entry.extend(allocation)
    if len(entry) > BLOCK:
        raise InvalidImage("The UDF file entry exceeds one block.")
    write_tag(entry, 261, location, len(entry))
    return entry


def _write_blocks(handle, base, lba, data):
    handle.seek((lba - base) * BLOCK)
    handle.write(data)


def _write_headers(handle, old, source_lba, start, partition_end, end, root, ids, expected):
    base = old.partition
    length = partition_end - base

    def transplant(original_lba, offset, kind, update=None, *, from_partition=False, to_partition=False):
        original = old.metadata[original_lba]
        previous = original_lba - (base if from_partition else 0)
        size = check_tag(original, kind, previous)
        data = bytearray(original)
        if update:
            update(data)
        destination = start + offset - (base if to_partition else 0)
        write_tag(data, kind, destination, size)
        _write_blocks(handle, start, start + offset, data)

    for i in range(16, 16 + len(VRS)):
        _write_blocks(handle, start, start + i, old.metadata[source_lba + i])

    def volume_update(data):
        pack_into("<II", data, 248, 2 * BLOCK, start + FILE_SET - base)
        pack_into("<II", data, 432, 2 * BLOCK, start + INTEGRITY)

    for offset in VOLUME_SEQUENCES:
        for index, kind in enumerate(VOLUME_TAGS):
            update = {5: lambda data: pack_into("<I", data, 192, length), 6: volume_update}.get(kind)
            transplant(old.volume_sequence + index, offset + index, kind, update)

    def integrity_update(data):
        pack_into("<Q", data, 40, _next_unique_id(max(ids.values()) + 1, {value & 0xFFFFFFFF for value in ids.values()}))
        pack_into("<I", data, 84, length)
        pack_into("<II", data, 120, sum(not is_dir for is_dir in expected.values()), sum(expected.values()))

    transplant(old.integrity_lba, INTEGRITY, 9, integrity_update)
    terminator_lba = old.integrity_lba + 1
    transplant(terminator_lba, INTEGRITY + 1, 8)
    transplant(old.fileset_lba, FILE_SET, 256, lambda data: pack_into("<I", data, 404, root),
               from_partition=True, to_partition=True)
    transplant(terminator_lba, FILE_SET + 1, 8, to_partition=True)

    # Cover N-256 both at the image boundary and after up to 256 padded sectors.
    anchor = bytearray(old.metadata[source_lba + ANCHOR])
    pack_into("<IIII", anchor, 16, 16 * BLOCK, start + 32, 16 * BLOCK, start + 48)
    for lba in (start + ANCHOR, *range(partition_end, end)):
        write_tag(anchor, 2, lba, 512)
        _write_blocks(handle, start, lba, anchor)


def _copy_payload(out, path, size, expected_hash):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise InvalidImage("A selected UDF source changed size or file type.")
        digest = sha256()
        remaining = size
        while remaining:
            chunk = source.read(min(1024 * 1024, remaining))
            if not chunk:
                raise InvalidImage("A selected UDF source became shorter.")
            out.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        if source.read(1) or digest.hexdigest() != expected_hash:
            raise InvalidImage("A selected UDF source changed while preparing the image.")


def build_udf_append(output, metadata, source, start, previous, ranges, additions, directories, *, check_capacity):
    """Publish a verified session image with only new data and rebuilt directories."""
    output = _unused_output(output)
    _, expected = _append_layout(start, previous, ranges, additions, directories, check_component=encode_name)
    expected = {"": True, **expected}
    if len(expected) + 20 > MAX_DIRECTORY_BLOCKS:
        raise DirectoryLimitExceeded("The new UDF directory exceeds the metadata block limit.")
    if start % 16:
        raise InvalidImage("DVD+R UDF append requires a 16-sector aligned write address.")
    old = read_udf(metadata.__getitem__, source.start, source.blocks, ranges)
    if old.entries != previous:
        raise InvalidImage("The captured UDF directory differs from the append source.")
    base = old.partition
    children = defaultdict(list)
    addresses = {}
    ids = {name: unpack_from("<Q", entry, 160)[0] for name, entry in old.file_entries.items()}
    used_ids = {value & 0xFFFFFFFF for value in ids.values()}
    next_id = max(16, max(ids.values()) + 1)
    for i, name in enumerate(sorted(expected)):
        addresses[name] = start + FILE_SET + 2 + i - base
        if name:
            children[name.rpartition("/")[0]].append(name)
        if name not in ids:
            next_id = _next_unique_id(next_id, used_ids)
            ids[name] = next_id
            used_ids.add(next_id & 0xFFFFFFFF)
            next_id += 1

    offset = start + FILE_SET + 2 + len(expected)
    data_extents, dir_data = {}, {}
    for name, is_dir in expected.items():
        if is_dir:
            data = _directory(children, addresses, ids, expected, name, offset - base)
            dir_data[name] = data
            data_extents[name] = (offset, len(data))
            offset += blocks(len(data))
    if offset - (start + FILE_SET + 2) + 20 > MAX_DIRECTORY_BLOCKS:
        raise DirectoryLimitExceeded("The new UDF directory exceeds the metadata block limit.")
    for name, entry in previous.items():
        if not entry.directory:
            data_extents[name] = (entry.lba, entry.size)
    for name, (path, _) in additions.items():
        size = path.lstat().st_size
        data_extents[name] = (offset, size)
        offset += blocks(size)

    end = (offset + ANCHOR + 1 + 15) // 16 * 16
    check_capacity(end - start)
    # Count actual written regions. The image also contains unwritten gaps
    # between headers and sector-aligned data extents.
    required = (MIN_UDF_HEADER_BYTES + (end - offset - ANCHOR - 1) * BLOCK
                + len(expected) * FILE_ENTRY_HEADER + sum(map(len, dir_data.values()))
                + sum(data_extents[name][1] for name in additions))
    ensure_workspace_space(output.parent, required)
    moment = datetime.now(timezone.utc)
    timestamp = pack("<HH8B", 0x1000, moment.year, moment.month, moment.day,
                     moment.hour, moment.minute, moment.second, 0, 0, 0)
    regular = next((entry for name, entry in old.file_entries.items() if not expected[name]), old.file_entries[""])

    with TemporaryDirectory(dir=output.parent, prefix=".udf-append-") as directory:
        image = Path(directory) / "append.iso"
        with image.open("xb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.truncate((end - start) * BLOCK)
            _write_headers(handle, old, source.start, start, offset, end, addresses[""], ids, expected)
            for name, is_dir in expected.items():
                original = old.file_entries.get(name)
                if original is None:
                    header = bytearray((old.file_entries[""] if is_dir else regular)[:FILE_ENTRY_HEADER])
                    header[27] = 4 if is_dir else 5
                    pack_into("<I", header, 168, 0)
                else:
                    header = original
                lba, size = data_extents[name]
                links = 1 + sum(expected[child] for child in children[name])
                entry = _file_entry(header, addresses[name], lba - base, size, ids[name], links,
                                    timestamp=timestamp if original is None else None)
                _write_blocks(handle, start, base + addresses[name], entry)
            for name, data in dir_data.items():
                _write_blocks(handle, start, data_extents[name][0], data)
            for name, (path, expected_hash) in additions.items():
                lba, size = data_extents[name]
                handle.seek((lba - start) * BLOCK)
                _copy_payload(handle, path, size, expected_hash)
        result = verify_udf_append(image, start, previous, ranges, additions, directories, expected_volume=old.volume_label)
        os.link(image, output)
    return result

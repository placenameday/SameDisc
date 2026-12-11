"""Read sequential DVD+R UDF 1.02 sessions from SameDisc and Nero.

This reader only accepts one read-only physical partition, regular files with
contiguous recorded extents, and directories in the target track. Regular file
entries and data can be shared with earlier recorded tracks.
VRS, descriptor tags and allocation descriptors follow ECMA-167 and UDF 1.02.
"""

from binascii import crc_hqx
from bisect import bisect_left
from dataclasses import dataclass
from struct import pack_into, unpack_from

from iso9660 import BLOCK, DirectoryLimitExceeded, Entry, InvalidImage, UnsupportedFilesystem
from joliet_names import DiscNameError, check_windows_name, validate_names
from session_image import MAX_DIRECTORY_BLOCKS, validate_range


VRS = (b"BEA01\x01", b"NSR02\x01", b"TEA01\x01")
MEDIA = {"DVD+R", "DVD-ROM"}
VOLUME_TAGS = (1, 4, 5, 6, 7, 8)
VOLUME_SIZES = (512, 512, 512, 446, 24, 512)
VOLUME_SEQUENCES = (32, 48)
INTEGRITY = 64
ANCHOR = 256
# Only inspect a bounded, zero-filled recording tail when the usual anchor slot is blank.
MAX_TRACK_PADDING = 1024
ZERO_SECTOR = bytes(BLOCK)
FILE_SET = 257
FILE_ENTRY_HEADER = 176
FILE_ID_HEADER = 38
MAX_FILE_ID_BYTES = 255
MAX_EXTENT = (1 << 30) - 1


def blocks(size):
    return (size + BLOCK - 1) // BLOCK


def u16(data, offset):
    return unpack_from("<H", data, offset)[0]


def u32(data, offset):
    return unpack_from("<I", data, offset)[0]


def check_tag(data, kind, lba, *, size=None):
    if len(data) < 16:
        raise InvalidImage("Short UDF descriptor.")
    tag, version, checksum, reserved, _, crc, length, address = unpack_from("<HHBBHHHI", data)
    if (tag != kind or version != 2 or reserved or address != lba or length > len(data) - 16
            or (size is not None and length + 16 != size) or (sum(data[:16]) - checksum) % 256 != checksum
            or crc_hqx(data[16:16 + length], 0) != crc):
        raise InvalidImage("Invalid UDF descriptor tag or checksum.")
    return length + 16


def write_tag(data, kind, lba, size):
    pack_into("<HHBBHHHI", data, 0, kind, 2, 0, 0, 0, crc_hqx(data[16:size], 0), size - 16, lba)
    data[4] = sum(data[:16]) % 256


def has_udf(first_descriptor):
    return first_descriptor[1:7] in (VRS[0], VRS[1], b"NSR03\x01")


def is_udf_metadata(metadata, start):
    return has_udf(metadata.get(start + 16, b""))


def encode_name(name):
    """Encode one filename component as an OSTA CS0 file identifier."""
    check_windows_name(name, filesystem="UDF")
    try:
        payload = name.encode("latin-1")
        compression_id = 8
    except UnicodeEncodeError:
        payload = name.encode("utf-16-be")
        compression_id = 16
    encoded_size = 1 + len(payload)
    if encoded_size > MAX_FILE_ID_BYTES:
        max_chars = (MAX_FILE_ID_BYTES - 1) // (compression_id // 8)
        raise DiscNameError(
            "UNSUPPORTED_NAME",
            f"This name needs {encoded_size} encoded bytes in UDF 1.02, "
            f"which allows {MAX_FILE_ID_BYTES} including the compression ID. "
            f"Shorten it to {max_chars} characters for {compression_id}-bit encoding.",
        )
    return bytes([compression_id]) + payload


def decode_name(encoded):
    if not encoded or encoded[0] not in (8, 16):
        raise UnsupportedFilesystem("Unsupported UDF file name encoding.")
    if len(encoded) > MAX_FILE_ID_BYTES:
        raise InvalidImage(f"The UDF file identifier exceeds {MAX_FILE_ID_BYTES} encoded bytes.")
    try:
        name = encoded[1:].decode("latin-1" if encoded[0] == 8 else "utf-16-be")
    except UnicodeError as error:
        raise InvalidImage("Invalid UDF file name.") from error
    if name in (".", ".."):
        raise InvalidImage("Invalid UDF path component.")
    check_windows_name(name, filesystem="UDF")
    return name


def allocation(data, position, length, size, base, mode):
    """Decode contiguous recorded short or long allocation descriptors."""
    width = 16 if mode == 1 else 8
    if length % width or position + length > len(data):
        raise InvalidImage("Invalid UDF allocation descriptor length.")
    if mode == 1 and any(u32(data, offset + 8) for offset in range(position, position + length, width)):
        raise UnsupportedFilesystem("Unsupported UDF long allocation partition or flags.")
    if not size:
        if length not in (0, width) or (length and u32(data, position)):
            raise InvalidImage("Invalid allocation for an empty UDF file.")
        return 0
    first = None
    remaining = size
    for offset in range(position, position + length, width):
        span, location = unpack_from("<II", data, offset)
        if not 0 < span <= min(remaining, MAX_EXTENT) or (span != remaining and span % BLOCK):
            raise UnsupportedFilesystem("Only contiguous recorded UDF extents are supported.")
        expected = (size - remaining) // BLOCK
        if first is None:
            first = location
        if location != first + expected:
            raise UnsupportedFilesystem("Only contiguous recorded UDF extents are supported.")
        remaining -= span
    if first is None or remaining:
        raise InvalidImage("UDF allocation does not cover its file size.")
    return base + first


@dataclass
class UdfTree:
    metadata: dict
    entries: dict
    file_entries: dict
    partition: int
    volume_label: str
    volume_sequence: int
    integrity_lba: int
    fileset_lba: int


def captured_volume_label(metadata, start):
    """Read the logical volume identifier from an already verified capture."""
    main = u32(metadata[start + ANCHOR], 20)
    return volume_label(metadata[main + VOLUME_TAGS.index(6)])


def volume_label(descriptor):
    field = descriptor[84:212]
    size = field[-1]
    if not 2 <= size < len(field) or any(field[size:-1]):
        raise InvalidImage("Invalid UDF logical volume identifier.")
    try:
        if field[0] == 8:
            label = field[1:size].decode("latin-1")
        elif field[0] == 16:
            label = field[1:size].decode("utf-16-be")
        else:
            raise UnsupportedFilesystem("Unsupported UDF volume identifier encoding.")
    except UnicodeError as error:
        raise InvalidImage("Invalid UDF logical volume identifier.") from error
    if not label.isprintable():
        raise InvalidImage("Invalid UDF logical volume identifier.")
    return label


def _trailing_anchors(read, start, end, allow_track_padding):
    expected = end - 1 - ANCHOR
    if not allow_track_padding:
        # SameDisc writes both trailing anchors into every new session image.
        return end, (expected, end - 1)
    if read(expected) != ZERO_SECTOR:
        return end, (expected,)

    # A drive may include padding after the last sector of the authored image.
    # Probe ECC block ends first, then read the proposed padding sequentially.
    # Both N and N-256 at the inferred volume end must identify this volume.
    minimum = max(start + 2 * ANCHOR + 2, end - MAX_TRACK_PADDING)
    aligned_end = start + (end - start - 1) // 16 * 16
    for logical_end in range(aligned_end, minimum - 1, -16):
        last = logical_end - 1
        if read(last) == ZERO_SECTOR:
            continue
        if all(read(lba) == ZERO_SECTOR for lba in range(logical_end, end)):
            return logical_end, (last - ANCHOR, last)
        break
    raise InvalidImage("No verified UDF end anchor before the DVD recording padding.")


def read_udf(read_sector, start, count, ranges, *, allow_track_padding=True):
    """Verify and capture a UDF directory and its referenced file entries."""
    if count <= 2 * ANCHOR:
        raise UnsupportedFilesystem("The UDF session has no supported anchor layout.")
    end = start + count
    metadata = {}
    padding = 0
    track_range = [(start, end)]
    control_ranges = [(start + 16, start + 19)]

    def read(lba, *, regular_file=False):
        validate_range(lba, 1, ranges if regular_file else track_range)
        if lba not in metadata:
            if len(metadata) >= MAX_DIRECTORY_BLOCKS + padding:
                raise DirectoryLimitExceeded("The UDF directory exceeds the metadata block limit.")
            sector = read_sector(lba)
            if len(sector) != BLOCK:
                raise InvalidImage("Short UDF sector.")
            metadata[lba] = ZERO_SECTOR if sector == ZERO_SECTOR else sector
        return metadata[lba]

    def reserve_extent(lba, length, *, minimum, maximum=MAX_DIRECTORY_BLOCKS):
        count = length // BLOCK
        if length % BLOCK or not minimum <= count <= maximum:
            raise UnsupportedFilesystem("Unsupported UDF metadata extent length.")
        validate_range(lba, count, track_range)
        if any(lba < last and first < lba + count for first, last in control_ranges):
            raise InvalidImage("UDF metadata extents overlap.")
        control_ranges.append((lba, lba + count))

    if tuple(read(start + i)[1:7] for i in (16, 17, 18)) != VRS:
        raise UnsupportedFilesystem("Only pure UDF 1.02 recording is supported for append.")
    first = start + ANCHOR
    anchor = read(first)
    check_tag(anchor, 2, first, size=512)
    logical_end, tail = _trailing_anchors(read, start, end, allow_track_padding)
    padding = end - logical_end
    end = logical_end
    track_range = [(start, end)]
    if first in tail:
        raise InvalidImage("The UDF volume has no independent trailing anchor.")
    for lba in tail:
        copy = read(lba)
        check_tag(copy, 2, lba, size=512)
        if copy[16:32] != anchor[16:32]:
            raise InvalidImage("UDF anchors disagree on volume descriptor extents.")
    control_ranges.extend((lba, lba + 1) for lba in (first, *tail))
    main_length, main, reserve_length, reserve = unpack_from("<IIII", anchor, 16)
    reserve_extent(main, main_length, minimum=16)
    reserve_extent(reserve, reserve_length, minimum=16)

    for index, (kind, size) in enumerate(zip(VOLUME_TAGS, VOLUME_SIZES)):
        primary_lba, backup_lba = main + index, reserve + index
        primary, backup = read(primary_lba), read(backup_lba)
        check_tag(primary, kind, primary_lba, size=size)
        check_tag(backup, kind, backup_lba, size=size)
        if primary[16:] != backup[16:]:
            raise InvalidImage("UDF volume descriptor copies disagree.")
    partition, volume = read(main + 2), read(main + 3)
    if (u16(partition, 22) != 0 or partition[24] not in (0, 2) or partition[25:56].rstrip(b"\0") != b"+NSR02"
            or any(partition[56:184])
            or u32(partition, 184) != 1 or u32(volume, 212) != BLOCK or u16(volume, 240) != 0x0102
            or volume[217:240].rstrip(b"\0") != b"*OSTA UDF Compliant"
            or unpack_from("<II", volume, 264) != (6, 1) or volume[440:446] != b"\x01\x06\x01\x00\x00\x00"):
        raise UnsupportedFilesystem("Only one read-only UDF 1.02 physical partition is supported.")
    base, length = unpack_from("<II", partition, 188)
    fileset_length, fileset_location, fileset_partition = unpack_from("<IIH", volume, 248)
    fileset_lba = base + fileset_location
    if fileset_partition != 0:
        raise UnsupportedFilesystem("Unsupported UDF file set location.")
    if not 0 <= base <= fileset_lba < base + length <= end:
        raise InvalidImage("The UDF partition lies outside the session bounds.")
    reserve_extent(fileset_lba, fileset_length, minimum=1, maximum=2)
    validate_range(fileset_lba, fileset_length // BLOCK, [(base, base + length)])
    integrity_length, integrity_lba = unpack_from("<II", volume, 432)
    reserve_extent(integrity_lba, integrity_length, minimum=2)
    integrity = read(integrity_lba)
    check_tag(integrity, 9, integrity_lba, size=134)
    check_tag(read(integrity_lba + 1), 8, integrity_lba + 1, size=512)
    if (u32(integrity, 28) != 1 or any(integrity[32:40])
            or unpack_from("<IIII", integrity, 72) != (1, 46, 0, length)):
        raise UnsupportedFilesystem("Unsupported UDF partition integrity information.")

    fileset = read(fileset_lba)
    check_tag(fileset, 256, fileset_location, size=512)
    if fileset_length == 2 * BLOCK:
        check_tag(read(fileset_lba + 1), 8, fileset_location + 1, size=512)
    root_length, root, root_partition = unpack_from("<IIH", fileset, 400)
    if root_length != BLOCK or root_partition or any(fileset[448:480]):
        raise UnsupportedFilesystem("Unsupported UDF root or another file set.")

    entries, templates, seen = {}, {}, set()
    file_ranges = []
    pending = [("", root, root, True)]
    while pending:
        path, location, parent, directory = pending.pop()
        if location in seen or path in templates or path.count("/") >= 64:
            raise InvalidImage("Duplicate or recursive UDF file entry.")
        lba = base + location
        validate_range(lba, 1, [(base, base + length)])
        if any(first <= lba < last for first, last in control_ranges):
            raise InvalidImage("A UDF file entry overlaps volume descriptors.")
        block = read(lba, regular_file=not directory)
        seen.add(location)
        checksum_end = check_tag(block, 261, location)
        attributes, alloc = unpack_from("<II", block, 168)
        offset = FILE_ENTRY_HEADER + attributes
        size, recorded = unpack_from("<QQ", block, 56)
        mode = u16(block, 34) & 7
        if (block[27] != (4 if directory else 5) or u16(block, 20) != 4 or u16(block, 24) != 1
                or any(block[28:34]) or mode not in (0, 1)
                or any(block[112:128]) or attributes % 4 or offset + alloc != checksum_end):
            raise UnsupportedFilesystem("Unsupported UDF file entry or allocation flags.")
        if attributes:
            check_tag(block[FILE_ENTRY_HEADER:offset], 262, location, size=24)
        data_lba = allocation(block[:checksum_end], offset, alloc, size, base, mode)
        count = blocks(size)
        if recorded != count:
            raise InvalidImage("UDF file length and recorded block count disagree.")
        if path:
            entries[path] = Entry(data_lba, size, directory)
        templates[path] = block[:offset]
        if not directory:
            if count:
                validate_range(data_lba, count, ranges)
                validate_range(data_lba, count, [(base, base + length)])
                file_ranges.append((data_lba, data_lba + count))
            continue
        validate_range(data_lba, count, [(max(start, base), base + length)])
        if any(data_lba < last and first < data_lba + count for first, last in control_ranges):
            raise InvalidImage("A UDF directory overlaps volume descriptors.")
        if count > MAX_DIRECTORY_BLOCKS:
            raise DirectoryLimitExceeded("The UDF directory exceeds the metadata block limit.")
        data = b"".join(read(data_lba + i) for i in range(count))[:size]
        for child in _directory_children(data, data_lba - base, path, location, parent):
            if len(seen) + len(pending) >= MAX_DIRECTORY_BLOCKS:
                raise DirectoryLimitExceeded("The UDF directory exceeds the metadata block limit.")
            pending.append(child)

    validate_names(entries, check_component=encode_name)
    descriptor_lbas = sorted(metadata)
    for first, last in file_ranges:
        index = bisect_left(descriptor_lbas, first)
        if ((index < len(descriptor_lbas) and descriptor_lbas[index] < last)
                or any(first < stop and begin < last for begin, stop in control_ranges)):
            raise InvalidImage("A UDF file extent overlaps filesystem metadata.")
    file_count, dir_count = unpack_from("<II", integrity, 120)
    if (file_count, dir_count) != (sum(not entry.directory for entry in entries.values()),
                                   1 + sum(entry.directory for entry in entries.values())):
        raise InvalidImage("The UDF integrity descriptor disagrees with its directory tree.")
    return UdfTree(metadata, entries, templates, base, volume_label(volume), main, integrity_lba, fileset_lba)


def _directory_children(data, relative_lba, path, directory, parent):
    data = memoryview(data)
    offset = 0
    while offset < len(data):
        tag = data[offset:]
        if len(tag) < FILE_ID_HEADER or u16(tag, 16) != 1:
            raise InvalidImage("Invalid UDF file identifier.")
        flags, length = tag[18:20]
        if u16(tag, 36) or flags not in (0, 2, 10):
            raise UnsupportedFilesystem("Unsupported UDF directory entry flags.")
        size = (FILE_ID_HEADER + length + 3) & ~3
        check_tag(tag[:size], 257, relative_lba + offset // BLOCK, size=size)
        entry_length, location, partition = unpack_from("<IIH", tag, 20)
        if entry_length != BLOCK or partition:
            raise UnsupportedFilesystem("Unsupported UDF file entry pointer.")
        if offset == 0:
            if flags != 10 or length or location != parent:
                raise InvalidImage("Invalid UDF directory parent pointer.")
        elif flags == 10:
            raise InvalidImage("Duplicate UDF directory parent pointer.")
        else:
            name = decode_name(bytes(tag[FILE_ID_HEADER:FILE_ID_HEADER + length]))
            yield (f"{path}/{name}" if path else name), location, directory, flags == 2
        offset += size

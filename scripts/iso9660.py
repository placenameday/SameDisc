"""Small independent ISO9660/Joliet reader for the project's diagnostics."""

from dataclasses import dataclass
import hashlib
import re


BLOCK = 2048
RAW_BLOCK = 2352
SYNC = b"\x00" + b"\xff" * 10 + b"\x00"
JOLIET_LEVELS = {b"%/@": 1, b"%/C": 2, b"%/E": 3}


class InvalidImage(ValueError):
    pass


class UnsupportedFilesystem(InvalidImage):
    pass


class DirectoryLimitExceeded(InvalidImage):
    reason = "DIRECTORY_LIMIT"


def check_raw_header(sector, lba, mode):
    if len(sector) != RAW_BLOCK or sector[:12] != SYNC or sector[15] != mode:
        raise InvalidImage(f"LBA {lba}: not a complete raw Mode {mode} sector")
    msf = lba + 150
    minute, remainder = divmod(msf, 60 * 75)
    second, frame = divmod(remainder, 75)
    address = bytes((value // 10 << 4) | value % 10 for value in (minute, second, frame))
    if sector[12:15] != address:
        raise InvalidImage(f"LBA {lba}: raw header address mismatch")


def mode1_payload(sector, lba):
    check_raw_header(sector, lba, 1)
    return sector[16:16 + BLOCK]


def mode2_form1_payload(sector, lba):
    check_raw_header(sector, lba, 2)
    if sector[16:20] != sector[20:24] or sector[18] & 0x20:
        raise InvalidImage(f"LBA {lba}: not a CD-ROM XA Form 1 sector")
    return sector[24:24 + BLOCK]


CD_DATA_PAYLOAD = {1: mode1_payload, 2: mode2_form1_payload}


def data_sector_reader(read_sector, mode, block_bytes):
    if block_bytes == BLOCK and mode == 1:
        return read_sector
    if block_bytes == RAW_BLOCK and mode in CD_DATA_PAYLOAD:
        return lambda lba: CD_DATA_PAYLOAD[mode](read_sector(lba), lba)
    raise UnsupportedFilesystem("unsupported data track mode or device sector size")


def both(data, width):
    little = int.from_bytes(data[:width], "little")
    big = int.from_bytes(data[width:2 * width], "big")
    if len(data) != 2 * width or little != big:
        raise InvalidImage("invalid both-endian integer")
    return little


@dataclass(frozen=True)
class Entry:
    lba: int
    size: int
    directory: bool

    @property
    def blocks(self):
        return (self.size + BLOCK - 1) // BLOCK


def record(data, bias, *, reject_hidden=False):
    length = len(data)
    if length < 34 or data[0] != length or 33 + data[32] > length or not data[32]:
        raise InvalidImage("invalid directory record length")
    if data[1] or data[25] & 0xA0 or data[26] or data[27] or both(data[28:32], 2) != 1:
        raise UnsupportedFilesystem("unsupported extended, interleaved, multi-extent or multi-volume record")
    if reject_hidden and data[25] & 0x01:
        raise UnsupportedFilesystem("hidden directory records cannot be preserved for append")
    entry = Entry(both(data[2:10], 4) + bias, both(data[10:18], 4), bool(data[25] & 2))
    return data[33:33 + data[32]], entry


def descriptors(read, session, *, data_only=False):
    primary = None
    joliet = {}
    for lba in range(session + 16, session + 48):
        block = read(lba)
        if len(block) != BLOCK or block[1:7] != b"CD001\x01":
            raise InvalidImage(f"LBA {lba}: invalid volume descriptor signature")
        if block[0] == 255:
            if primary is None:
                raise InvalidImage("missing primary volume descriptor")
            return primary, joliet
        if block[0] == 1:
            if primary is not None:
                raise InvalidImage("duplicate primary volume descriptor")
            primary = block
        if block[0] == 2 and block[88:91] in JOLIET_LEVELS:
            level = JOLIET_LEVELS[block[88:91]]
            if level in joliet:
                raise InvalidImage("duplicate Joliet volume descriptor at one level")
            joliet[level] = block
        elif data_only and block[0] != 1:
            raise UnsupportedFilesystem(f"LBA {lba}: unsupported volume descriptor type {block[0]} for append")
    raise InvalidImage("missing descriptor terminator within probe limit")


def entry_name(identifier, joliet, is_directory):
    try:
        if joliet:
            name = identifier.decode("utf-16-be")
        else:
            name = identifier.decode("ascii")
    except UnicodeError as error:
        raise InvalidImage("invalid name encoding") from error
    if joliet and any(ord(char) > 0xFFFF for char in name):
        raise InvalidImage("Joliet identifier outside UCS-2")
    if not is_directory:
        name = re.sub(r";[0-9]+$", "", name)
        if not joliet and name.endswith("."):
            name = name[:-1]
    if name in ("", ".", "..") or "/" in name or "\x00" in name:
        raise InvalidImage("invalid path component")
    return name


def tree(read, validate, descriptor, *, joliet, bias=0, max_directory_blocks=4096,
         allow_unpadded_directories=False, reject_hidden=False, allow_joliet_self_parent=True):
    if both(descriptor[128:132], 2) != BLOCK:
        raise UnsupportedFilesystem("unsupported logical block size")
    marker, root = record(descriptor[156:190], bias, reject_hidden=reject_hidden)
    if marker != b"\0" or not root.directory:
        raise InvalidImage("invalid root directory record")

    entries = {}
    visited = set()
    pending = [("", root, root)]
    directory_blocks = 0
    while pending:
        path, directory, parent = pending.pop()
        directory_blocks += directory.blocks
        if (directory.lba in visited or not directory.size
                or (directory.size % BLOCK and not allow_unpadded_directories)):
            raise InvalidImage("repeated or invalid directory")
        visited.add(directory.lba)
        validate(directory.lba, directory.blocks)
        if directory_blocks > max_directory_blocks:
            raise DirectoryLimitExceeded(f"The directory tree exceeds the {max_directory_blocks:,}-block inspection limit.")
        specials = []
        for lba in range(directory.lba, directory.lba + directory.blocks):
            block = read(lba)
            offset = 0
            limit = min(BLOCK, directory.size - (lba - directory.lba) * BLOCK)
            while offset < limit and block[offset]:
                end = offset + block[offset]
                if end > limit:
                    raise InvalidImage("directory record crosses its sector or declared directory end")
                identifier, entry = record(block[offset:end], bias, reject_hidden=reject_hidden)
                offset = end
                if identifier in (b"\0", b"\1"):
                    specials.append((identifier, entry))
                    continue
                name = entry_name(identifier, joliet, entry.directory)
                child = f"{path}/{name}" if path else name
                if child in entries:
                    raise InvalidImage("duplicate path after decoding ISO identifiers")
                if entry.blocks:
                    validate(entry.lba, entry.blocks)
                entries[child] = entry
                if entry.directory:
                    pending.append((child, entry, directory))
        # libisofs-generated Joliet records can point ".." at the directory itself.
        # Traversal follows the named child records; neither special record is followed.
        valid_specials = [[(b"\0", directory), (b"\1", parent)]]
        if joliet and allow_joliet_self_parent:
            valid_specials.append([(b"\0", directory), (b"\1", directory)])
        if specials not in valid_specials:
            raise InvalidImage(f"directory at LBA {directory.lba}: inconsistent self or parent record")
    return root, entries


def hash_entry(read, entry):
    digest = hashlib.sha256()
    remaining = entry.size
    for lba in range(entry.lba, entry.lba + entry.blocks):
        chunk = read(lba)[:remaining]
        digest.update(chunk)
        remaining -= len(chunk)
    if remaining:
        raise InvalidImage("short file extent")
    return digest.hexdigest()


def verify_path_tables(read, descriptor, root, entries, *, joliet):
    expected = {"": root.lba, **{path: entry.lba for path, entry in entries.items() if entry.directory}}
    size = both(descriptor[132:140], 4)
    if size < 10:
        raise InvalidImage("invalid path table size")
    if size > 128 * BLOCK:
        raise DirectoryLimitExceeded("The path table exceeds the 128-block inspection limit.")
    for field, order in ((140, "little"), (148, "big")):
        start = int.from_bytes(descriptor[field:field + 4], order)
        count = (size + BLOCK - 1) // BLOCK
        data = b"".join(read(lba) for lba in range(start, start + count))[:size]
        paths = []
        directory_lbas = {}
        offset = 0
        while offset < size:
            length = data[offset]
            end = offset + 8 + length + length % 2
            if not length or end > size or data[offset + 1]:
                raise InvalidImage("invalid path table record")
            lba = int.from_bytes(data[offset + 2:offset + 6], order)
            parent = int.from_bytes(data[offset + 6:offset + 8], order)
            identifier = data[offset + 8:offset + 8 + length]
            if not paths:
                if identifier != b"\0" or parent != 1:
                    raise InvalidImage("invalid path table root")
                path = ""
            else:
                if not 1 <= parent <= len(paths):
                    raise InvalidImage("invalid path table parent")
                name = entry_name(identifier, joliet, True)
                prefix = paths[parent - 1]
                path = f"{prefix}/{name}" if prefix else name
                if path in directory_lbas:
                    raise InvalidImage("duplicate directory in path table")
            paths.append(path)
            directory_lbas[path] = lba
            offset = end
        if directory_lbas != expected:
            raise InvalidImage("path table disagrees with directory hierarchy")

#!/usr/bin/env python3
"""Exercise UDF continuation with an independent source and file-backed DVD+R."""

from hashlib import sha256
from pathlib import Path
from struct import pack_into
import subprocess
from tempfile import TemporaryDirectory
from unittest import mock

from dedicated_workflow import run_inline
from dvd_r_workflow import FileDVD, changed_bytes, run_cli
from dvd_udf_visibility_probe import mount_image
from iso9660 import BLOCK, InvalidImage, hash_entry
from joliet_names import DiscNameError
from offline_sessions import append_image, reader
from sessions import make_source
from udf import (
    ANCHOR, FILE_ENTRY_HEADER, FILE_ID_HEADER, VOLUME_TAGS, check_tag, decode_name, read_udf, u16, u32, write_tag,
)
from udf_append import _fid


ORIGINALS = {"原有/正文.txt": b"Original file with payload.\n", "原有/空白.txt": b"", "plain.txt": b"Plain contents.\n"}
ADDITIONS = {f"第二段/中文测试文件 {i:02}.txt": f"Fixture body {i:02}.\n".encode() for i in range(50)}
ADDITIONS.update({"文" * 60 + ".txt": b"Full length Chinese name\n", "第二段/新空白.txt": b""})
LONG_DIRECTORY = "ø" + "d" * 79
ASCII_254 = "a" * 250 + ".txt"
# One CJK character forces 16-bit compression while the UTF-8 path stays under 255 bytes.
WIDE_127 = "文" + "w" * 122 + ".txt"
LONG_ADDITIONS = {ASCII_254: b"254 ASCII characters\n", f"{LONG_DIRECTORY}/{WIDE_127}": b"127 wide characters\n"}
LONG_ORIGINALS = {"原有/文" + "o" * 95 + ".txt": b"100 characters mastered by mkisofs\n"}


def independent_source(work, originals):
    paths = work / "source"
    make_source(paths, originals)
    image = work / "first.iso"
    subprocess.run(["mkisofs", "-quiet", "-udf", "-J", "-input-charset", "UTF-8", "-V", "UDF_TEST",
                    "-o", str(image), str(paths)], check=True, capture_output=True)
    data = bytearray(image.read_bytes())
    assert [data[i*BLOCK+1:i*BLOCK+6] for i in (19, 20, 21)] == [b"BEA01", b"NSR02", b"TEA01"]
    data[16 * BLOCK:22 * BLOCK] = data[19 * BLOCK:22 * BLOCK] + bytes(3 * BLOCK)
    for index in range(len(data) // BLOCK, 640):
        anchor = data[ANCHOR * BLOCK:(ANCHOR + 1) * BLOCK]
        write_tag(anchor, 2, index, 512)
        data.extend(anchor)
    image.write_bytes(data)
    return image


def check_filename_records():
    # Pure CJK names of these lengths cannot be created as local paths on macOS.
    for name, encoded in ((ASCII_254, b"\x08" + ASCII_254.encode("ascii")),
                          ("ø" * 254, b"\x08" + b"\xf8" * 254),
                          ("文" * 100, b"\x10" + b"\x65\x87" * 100),
                          ("文" * 127, b"\x10" + b"\x65\x87" * 127)):
        record = _fid(1, 16, name, directory=False)
        assert record[19] == len(encoded)
        assert record[FILE_ID_HEADER:FILE_ID_HEADER + len(encoded)] == encoded
        assert decode_name(encoded) == name
    assert decode_name(b"\x10\x00A\x00B") == "AB"  # Earlier SameDisc images used 16-bit encoding for ASCII too.
    for name, encoded_size, limit in (("a" * 255, 256, 254), ("文" * 128, 257, 127)):
        try:
            _fid(1, 16, name)
        except DiscNameError as error:
            assert error.reason == "UNSUPPORTED_NAME"
            assert f"{encoded_size} encoded bytes" in str(error) and f"{limit} characters" in str(error)
        else:
            raise AssertionError("A UDF file identifier exceeded its one-byte length field")
    print("PASS OSTA CS0 file identifier bytes and both length boundaries")


def assert_tree(read, start, count, ranges, expected):
    tree = read_udf(read, start, count, ranges).entries
    files = {path: entry for path, entry in tree.items() if not entry.directory}
    assert files.keys() == expected.keys()
    assert all(hash_entry(read, entry) == sha256(expected[path]).hexdigest() for path, entry in files.items())
    return files


def check_recording_tail(work):
    source = independent_source(work, ORIGINALS).read_bytes()
    blocks = len(source) // BLOCK
    last = blocks - 1
    zero = bytes(BLOCK)

    def inspect(padding, replacements=None, *, strict=False):
        changes = replacements or {}
        def sector(lba):
            assert 0 <= lba < blocks + padding
            if lba in changes:
                return changes[lba]
            return source[lba * BLOCK:(lba + 1) * BLOCK] if lba < blocks else zero
        return read_udf(sector, 0, blocks + padding, [(0, blocks + padding)], allow_track_padding=not strict)

    normal = inspect(0, strict=True)
    for padding in (1, 16, 255, 256, 257, 272, 276, 1024):
        assert inspect(padding).entries == normal.entries

    final = bytearray(source[last * BLOCK:])
    final[20] ^= 1
    wrong_extents = bytearray(final)
    write_tag(wrong_extents, 2, last, 512)
    for padding, changes, strict in (
        (1025, {}, False),
        (272, {}, True),
        (0, {last: zero}, True),
        (272, {last: bytes(final)}, False),
        (272, {last: bytes(wrong_extents)}, False),
        (272, {last - ANCHOR: zero}, False),
        (272, {blocks + 5: b"unexpected".ljust(BLOCK, b"\0")}, False),
        (272, {last: source[ANCHOR * BLOCK:(ANCHOR + 1) * BLOCK]}, False),
    ):
        try:
            inspect(padding, changes, strict=strict)
        except InvalidImage:
            continue
        raise AssertionError("Invalid UDF recording tail accepted")
    print("PASS bounded recording padding, strict image checks, tag locations, CRCs and matching anchor copies")


def nero_layout(drive):
    """Rearrange a synthetic second session like E99, without personal files."""
    (first, first_end), (start, end) = drive.ranges
    end -= drive.track_padding
    with reader(drive.disc, drive.ranges) as (read, _):
        older = read_udf(read, first, first_end - first, drive.ranges[:1])
        current = read_udf(read, start, end - start, drive.ranges)
        data = bytearray(b"".join(read(lba) for lba in range(start, end)))
    base = current.partition

    def sector(lba):
        offset = (lba - start) * BLOCK
        return memoryview(data)[offset:offset + BLOCK]

    # Vary the main sequence too so readers cannot assume SameDisc's +32 slot.
    new_main, new_reserve = start + 80, end - 32
    for address in range(start + ANCHOR, end):
        anchor = sector(address)
        if u16(anchor, 0) == 2 and u32(anchor, 12) == address:
            pack_into("<I", anchor, 20, new_main)
            pack_into("<I", anchor, 28, new_reserve)
            write_tag(anchor, 2, address, 512)
    for address in range(new_reserve, new_reserve + 16):
        sector(address)[:] = bytes(BLOCK)
    for index, kind in enumerate(VOLUME_TAGS):
        main_lba = current.volume_sequence + index
        main = sector(main_lba)
        size = check_tag(main, kind, main_lba)
        if kind == 5:
            main[24] = 0  # Nero's partition contents entity ID is unprotected.
        if kind == 6:
            pack_into("<I", main, 248, BLOCK)
            pack_into("<I", main, 436, start + 128)
        for destination in (new_main + index, new_reserve + index):
            sector(destination)[:] = main
            write_tag(sector(destination), kind, destination, size)
        main[:] = bytes(BLOCK)
        sector(start + 48 + index)[:] = bytes(BLOCK)
    for index, kind in enumerate((9, 8)):
        prior = current.integrity_lba + index
        relocated = start + 128 + index
        size = check_tag(sector(prior), kind, prior)
        sector(relocated)[:] = sector(prior)
        write_tag(sector(relocated), kind, relocated, size)
        sector(prior)[:] = bytes(BLOCK)

    fileset = sector(current.fileset_lba)
    root = u32(fileset, 404)
    pack_into("<I", fileset, 404, root - 1)
    write_tag(fileset, 256, current.fileset_lba - base, 512)
    root_entry = sector(base + root - 1)
    root_entry[:] = sector(base + root)
    if u32(root_entry, 168):
        write_tag(root_entry[FILE_ENTRY_HEADER:], 262, root - 1, 24)
    write_tag(root_entry, 261, root - 1, u16(root_entry, 10) + 16)
    sector(base + root)[:] = bytes(BLOCK)

    # Nero rewrites the directory FIDs, but can reuse an earlier regular file's ICB.
    old_file_icb = u32(older.file_entries["plain.txt"], 12)
    new_file_icb = u32(current.file_entries["plain.txt"], 12)
    for entry in current.file_entries.values():
        if entry[27] != 4:
            continue
        original = current.metadata[base + u32(entry, 12)]
        lba = base + u32(original, len(entry) + 4)
        offset = (lba - start) * BLOCK
        directory = memoryview(data)[offset:offset + u32(entry, 56)]
        i = 0
        while i < len(directory):
            record = directory[i:]
            size = (FILE_ID_HEADER + record[19] + 3) & ~3
            location = u32(record, 24)
            if location == root or location == new_file_icb:
                pack_into("<I", record, 24, root - 1 if location == root else old_file_icb)
                write_tag(record, 257, lba - base + i // BLOCK, size)
            i += size
    sector(base + new_file_icb)[:] = bytes(BLOCK)

    # Use a long allocation descriptor for a newly written file in the same partition.
    name = next(iter(ADDITIONS))
    header = current.file_entries[name]
    location = u32(header, 12)
    block = sector(base + location)
    assert u32(block, 172) == 8
    pack_into("<H", block, 34, u16(block, 34) | 1)
    pack_into("<I", block, 172, 16)
    write_tag(block, 261, location, len(header) + 16)
    with drive.disc.open("r+b") as handle:
        handle.seek(start * BLOCK)
        handle.write(data)
    with reader(drive.disc, drive.ranges) as (read, _):
        tree = read_udf(read, start, end - start, drive.ranges)
        assert tree.entries == current.entries and u32(tree.file_entries["plain.txt"], 12) == old_file_icb


def check_native_mount(work, drive, expected):
    mount = work / "mount"
    mount.mkdir()

    def mounted_files():
        with mount_image(drive.disc, mount) as info:
            assert info.get("FilesystemType") == "udf"
            return {path.relative_to(mount).as_posix(): path.read_bytes() for path in mount.rglob("*") if path.is_file()}

    visible = mounted_files()
    if visible == expected:
        print("PASS macOS automatically selected the last UDF session of the synthetic disk")
        return
    assert visible == ORIGINALS or visible == ORIGINALS | ADDITIONS
    print("macOS auto-selected an earlier UDF session on the synthetic disk")
    with drive.disc.open("r+b") as handle:
        for start, end in drive.ranges[:-1]:
            for address in (start + 16, start + 17, start + 18, start + ANCHOR, end - 1 - ANCHOR):
                handle.seek(address * BLOCK)
                handle.write(bytes(BLOCK))
    assert mounted_files() == expected
    print("PASS with earlier recognition descriptors suppressed in the virtual test only, macOS read the full latest tree")


def run(work, *, nero=False, native_mount=False, long_names=False, track_padding=0):
    originals = ORIGINALS | LONG_ORIGINALS if long_names else ORIGINALS
    additions = ADDITIONS | LONG_ADDITIONS if long_names else ADDITIONS
    first = independent_source(work, originals)
    drive = FileDVD(work)
    drive.track_padding = track_padding
    drive.addresses = [0, first.stat().st_size // BLOCK + 2048, 6144, 9216]
    drive.medium = "DVD+R"
    drive.status_label = "DVD+RW"
    drive.profile = 27
    drive.ranges = append_image(drive.disc, first, 0, [])
    selected = work / "selected"
    make_source(selected, additions)
    (selected / "保留的空目录").mkdir()
    repeated_folder = work / "source" / "原有"
    final_file = repeated_folder / "最后文件.txt"
    final_file.write_bytes(b"Third UDF session.\n")
    paths = sorted(selected.iterdir())
    approve = mock.Mock(return_value=True)

    with (mock.patch("write_worker.run_confirmed", side_effect=run_inline),
          mock.patch("physical.Path.home", return_value=work / "home"),
          mock.patch("os.open", side_effect=drive.open),
          mock.patch("stat.S_ISCHR", return_value=True),
          mock.patch("subprocess.run", side_effect=drive.run),
          mock.patch("subprocess.Popen", side_effect=drive.popen),
          mock.patch("subprocess.check_output", return_value=b"1 vendor Test Optical RR02 USB Unsupported\n"),
          mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True)),
          mock.patch("cli.confirm_write", approve)):
        report = run_cli("inspect")
        assert report["appendable"] and report["filesystems"] == ["UDF"] and report["files"] == len(originals)
        with changed_bytes(drive.disc, 17 * BLOCK + 1, b"NSR03"):
            assert not run_cli("inspect", reason="UNSUPPORTED_FORMAT")["appendable"]
            run_cli("plan", *paths, status_code=1, reason="UNSUPPORTED_FORMAT")
        run_cli("plan", "--test-disc", *paths, status_code=1, reason="UNVERIFIED_TEST_DISC")
        if long_names:
            for name, limit in ((ASCII_254 + "a", 254), (WIDE_127 + "w", 127)):
                too_long = work / name
                too_long.touch()
                rejected = run_cli("plan", too_long, status_code=1, reason="UNSUPPORTED_NAME")
                assert name in rejected["message"] and f"{limit} characters" in rejected["message"]
                assert "255" in rejected["message"] and "Rename" in rejected["hint"]
            for name in ("NUL.txt", "non-BMP😀.txt"):
                rejected = work / name
                rejected.touch()
                run_cli("plan", rejected, status_code=1, reason="UNSUPPORTED_NAME")
            joliet_limit = run_cli("plan", "--fixture", "nero", selected / ASCII_254,
                                   status_code=1, reason="UNSUPPORTED_NAME")
            assert "64 characters" in joliet_limit["message"]
        plan = run_cli("plan", *paths)
        assert plan["filesystem"] == "UDF" and plan["retained_files"] == len(originals)
        assert plan["budget_blocks"] == plan["image_blocks"] + 4608
        drive.free_override = plan["budget_blocks"] - 1
        short = run_cli("plan", *paths, status_code=1, reason="INSUFFICIENT_SPACE")
        assert short["required_blocks"] == plan["budget_blocks"]
        drive.free_override = None
        approve.assert_not_called()
        assert not drive.write_hashes
        ready = Path(plan["plan_path"])
        result = run_cli("append", "--plan", ready)
        assert result["status"] == "verified" and result["session"] == 2
        assert result["image_sha256"] == plan["image_sha256"]
        if nero:
            nero_layout(drive)
            assert run_cli("inspect")["appendable"]
            run_cli("plan", "--test-disc", final_file, status_code=1, reason="UNVERIFIED_TEST_DISC")
        selection = (repeated_folder, work / "source" / "plain.txt")
        skipped = len(originals)
        if long_names:
            selection += (selected / ASCII_254, selected / LONG_DIRECTORY)
            skipped += len(LONG_ADDITIONS)
            conflict = work / ASCII_254.upper()
            conflict.touch()
            run_cli("plan", conflict, status_code=1, reason="NAME_CONFLICT")
        result = run_cli(*selection)
        assert result["status"] == "verified" and result["session"] == 3 and result["skipped_files"] == skipped
        assert run_cli("verify", "--plan", result["plan_path"])["session"] == 3
        repeated = run_cli(*selection)
        assert repeated["status"] == "no_changes" and repeated["skipped_files"] == skipped + 1
        if not nero:
            assert run_cli("verify", "--plan", ready)["session"] == 2
        assert approve.call_count == len(drive.write_hashes) == 2
        assert [row["filesystems"] for row in run_cli("inspect", "--history")["history"]] == [["UDF"]] * 3

        _, end = drive.ranges[-1]
        with changed_bytes(drive.disc, (end - 1 - ANCHOR) * BLOCK, b"\x82"):
            assert not run_cli("inspect", reason="DIRECTORY_UNVERIFIED")["appendable"]
            run_cli("plan", final_file, status_code=1, reason="DIRECTORY_UNVERIFIED")
            run_cli(final_file, status_code=1, reason="DIRECTORY_UNVERIFIED")
        assert approve.call_count == 2
        assert len(drive.write_hashes) == 2

    first_files = {}
    expected_data = (originals, originals | additions,
                     originals | additions | {final_file.relative_to(work / "source").as_posix(): final_file.read_bytes()})
    for index, (start, end) in enumerate(drive.ranges):
        with reader(drive.disc, drive.ranges) as (read, _):
            files = assert_tree(read, start, end-start, drive.ranges[:index+1], expected_data[index])
            assert {path: files[path] for path in first_files} == first_files
            first_files = files
    with reader(drive.disc, drive.ranges) as (read, _):
        tree = read_udf(read, start, end-start, drive.ranges)
        assert tree.entries["保留的空目录"].directory
    print("PASS two UDF appends, original file addresses, exact hashes, long Chinese names, empty data and damaged anchor gate")
    if nero:
        print("PASS append from Nero layout with relocated descriptors, a prior file entry and a long allocation descriptor")
    if native_mount:
        check_native_mount(work, drive, expected_data[-1])
    if track_padding:
        print(f"PASS immediate and historical readback and next append with {track_padding} drive padding blocks")


if __name__ == "__main__":
    check_filename_records()
    with TemporaryDirectory(prefix="samedisc-udf-append-test-") as directory:
        work = Path(directory) / "recording-tail"
        work.mkdir()
        check_recording_tail(work)
        for label in ("samedisc", "nero"):
            work = Path(directory) / label
            work.mkdir()
            long_names_work = Path(directory) / f"{label}-long-names"
            long_names_work.mkdir()
            run(long_names_work, nero=label == "nero", long_names=True)
            run(work, nero=label == "nero", native_mount=True)
        for padding in (256, 257, 272, 276):
            work = Path(directory) / f"padding-{padding}"
            work.mkdir()
            run(work, track_padding=padding, nero=padding == 276, long_names=padding == 276)

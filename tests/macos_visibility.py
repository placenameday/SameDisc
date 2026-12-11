#!/usr/bin/env python3
"""Verify how macOS mounts a selected session's descriptors with synthetic data."""

from hashlib import sha256
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile

from offline_sessions import (
    BLOCK, NWA, ROOT, SESSIONS, InvalidImage, append_image, image_blocks,
    make_source, read_image, reader, reject, run, verify, write_addon, write_initial,
)
from check_cd01 import verify_fixture


# Disk Arbitration can queue image attach/detach requests for over 30 seconds.
IMAGE_TIMEOUT = 120


def expose_descriptors_at_zero(image, session_start):
    """Present the latest descriptor set to a file-backed device without an optical TOC."""
    with image.open("r+b") as handle:
        handle.seek((session_start + 16) * BLOCK)
        selected = []
        for _ in range(32):
            block = handle.read(BLOCK)
            if len(block) != BLOCK or block[1:7] != b"CD001\x01":
                raise InvalidImage("invalid session descriptor")
            selected.append(block)
            if block[0] == 255:
                handle.seek(16 * BLOCK)
                handle.write(b"".join(selected))
                return
    raise InvalidImage("missing volume descriptor terminator")


def native_mount(image, mount):
    mount.mkdir()
    args = ["/usr/sbin/diskutil", "image", "attach", "--plist", "--readOnly", "--nobrowse",
            "--mountPoint", str(mount), str(image)]
    result = subprocess.run(args, capture_output=True, timeout=IMAGE_TIMEOUT)
    if result.returncode:
        print(f"{image.stem}: macOS mount refused (exit {result.returncode})", flush=True)
        return None
    entities = plistlib.loads(result.stdout)["system-entities"]
    device = entities[0]["dev-entry"]
    try:
        volume, = [entity for entity in entities if entity.get("mount-point") == str(mount)]
        if volume.get("filesystem-type") != "cd9660":
            raise InvalidImage("native mount did not use cd9660")
        mounts = subprocess.check_output(["/sbin/mount"], text=True, timeout=15)
        prefix = f"/dev/{volume['dev-entry']} on {mount} "
        if not any(line.startswith(prefix) and "read-only" in line for line in mounts.splitlines()):
            raise InvalidImage("native mount was not confirmed read-only")
        hashes = {str(path.relative_to(mount)): sha256(path.read_bytes()).hexdigest()
                  for path in mount.rglob("*") if path.is_file()}
        print(f"{image.stem}: macOS native cd9660 mounted {len(hashes)} files", flush=True)
        return hashes
    finally:
        subprocess.run(["/usr/bin/hdiutil", "detach", "/dev/" + device], capture_output=True,
                       check=True, timeout=IMAGE_TIMEOUT)


def make_case(work, name, initial, addon, placed):
    image = work / f"{name}.iso"
    image.touch(exist_ok=False)
    ranges = append_image(image, initial, 0, [])
    return image, append_image(image, addon, placed, ranges)


def check_mounted(image, start, mount, expected):
    expose_descriptors_at_zero(image, start)
    actual = native_mount(image, mount)
    if actual != {name: sha256(data).hexdigest() for name, data in expected.items()}:
        raise InvalidImage("native macOS mount did not show the expected paths and SHA-256")


def check_session_mount(image, start, mount, expected, *, check=None):
    """Select the later session on a read-only, file-backed device as the current user."""
    mount.mkdir()
    reply = subprocess.check_output(["/usr/sbin/diskutil", "image", "attach", "--readOnly", "--noMount",
                                     "--plist", str(image)], timeout=IMAGE_TIMEOUT)
    entity, = plistlib.loads(reply)["system-entities"]
    device = "/dev/" + entity["dev-entry"].removeprefix("/dev/")
    info = plistlib.loads(subprocess.check_output(["/usr/sbin/diskutil", "info", "-plist", device], timeout=15))
    if info.get("VirtualOrPhysical") != "Virtual" or not info.get("WholeDisk"):
        raise InvalidImage("expected a virtual whole disk for the session mount test")
    try:
        subprocess.run(["/sbin/mount_cd9660", "-r", "-o", "rdonly,nodev,noexec,nosuid,nobrowse", "-s", str(start),
                        device, str(mount)], check=True, timeout=30)
        if not os.path.ismount(mount) or not os.statvfs(mount).f_flag & os.ST_RDONLY:
            raise InvalidImage("selected session is not mounted read-only")
        actual = {p.relative_to(mount).as_posix(): sha256(p.read_bytes()).digest()
                  for p in mount.rglob("*") if p.is_file()}
        if actual != {name: sha256(data).digest() for name, data in expected.items()}:
            raise InvalidImage("selected session files differ from the combined fixture")
        if check is not None:
            check(mount)
        print(f"PASS explicit session mount at LBA {start}, uid {os.getuid()}, {len(actual)} file hashes", flush=True)
    finally:
        subprocess.run(["/usr/bin/hdiutil", "detach", device], check=True, capture_output=True, timeout=IMAGE_TIMEOUT)


def verify_recovery_session(work, first, previous_addon, previous_files, expected):
    good_start, wrong_address = NWA[1:]
    damaged_start = wrong_address - 6750
    recovery_start = wrong_address + 7200
    data = {"test.txt": b"Test\n"}
    make_source(work / "recovery-data", data)
    damaged = work / "bad-session.iso"
    write_addon("xorriso", work / "recovery-data", work / "empty.iso", damaged, 0, wrong_address)
    image, ranges = make_case(work, "after-recovery-append", first, previous_addon, good_start)
    ranges = append_image(image, damaged, damaged_start, ranges)
    reject("damaged latest session before recovery", lambda: read_image(image, damaged_start, ranges),
           "outside recorded image ranges")

    recovery = work / "recovery-session.iso"
    write_addon("xorriso", work / "recovery-data", image, recovery, good_start, recovery_start)
    ranges = append_image(image, recovery, recovery_start, ranges)
    reject("damaged historical session after recovery", lambda: read_image(image, damaged_start, ranges[:-1]),
           "outside recorded image ranges")
    with image.open("rb") as handle:
        handle.seek(damaged_start * BLOCK)
        original_bytes = damaged.read_bytes()
        if handle.read(len(original_bytes)) != original_bytes:
            raise InvalidImage("recovery append changed the damaged session")
    files, directories = read_image(image, recovery_start, ranges)
    expected = expected | data
    verify(files, directories, expected, previous_files, ranges[-1])
    check_mounted(image, recovery_start, work / "mount-recovered", expected)
    print(f"PASS recovery append: {len(previous_files)} old file records retained; "
          f"{len(expected)} files and SHA-256 verified after bypassing the damaged session", flush=True)


def test(work):
    old, new, _ = SESSIONS
    make_source(work / "A", old)
    make_source(work / "B", new)
    first, standalone, addon = (work / name for name in ("A.iso", "only-B.iso", "addon.iso"))
    write_initial(work / "A", first)
    first_range = [(0, image_blocks(first))]
    previous, _ = read_image(first, 0, first_range)
    with reader(first, first_range) as (read, validate):
        files = verify_fixture(read, validate, 0, old)
        reject("mismatched CD-01 fixture stops at metadata", lambda: verify_fixture(read, validate, 0, new),
               "directory or file paths differ")
    if files != len(old):
        raise InvalidImage("CD-01 intake did not check the entire known fixture")
    print(f"PASS CD-01 intake: {files} synthetic paths and SHA-256", flush=True)
    start = NWA[1]
    empty = work / "empty"
    empty.mkdir()
    write_initial(empty, work / "empty.iso")
    write_addon("xorriso", work / "B", work / "empty.iso", standalone, 0, start)
    write_addon("xorriso", work / "B", first, addon, 0, start)
    run(["/usr/bin/drutil", "size", "-nodrive", addon])
    print(f"addon ISO: {image_blocks(addon)} file blocks of {BLOCK} bytes", flush=True)

    shifted = start - 6750
    wrong, ranges = make_case(work, "wrong-address", first, standalone, shifted)
    reject("latest descriptors point outside the recorded data", lambda: read_image(wrong, shifted, ranges),
           "outside recorded image ranges")
    expose_descriptors_at_zero(wrong, shifted)
    if native_mount(wrong, work / "mount-wrong") not in (None, {}):
        raise InvalidImage("wrong-address image unexpectedly showed files")

    aligned, ranges = make_case(work, "right-address-without-old-tree", first, standalone, start)
    files, directories = read_image(aligned, start, ranges)
    verify(files, directories, new, {}, ranges[-1])
    check_mounted(aligned, start, work / "mount-new", new)

    fixed, ranges = make_case(work, "right-address-with-merged-tree", first, addon, start)
    files, directories = read_image(fixed, start, ranges)
    combined = old | new
    verify(files, directories, combined, previous, ranges[-1])
    check_session_mount(fixed, start, work / "mount-selected", combined)
    check_mounted(fixed, start, work / "mount-merged", combined)
    print("PASS macOS visibility: correct placement and merged tree are both necessary", flush=True)
    verify_recovery_session(work, first, addon, files, combined)


if __name__ == "__main__":
    try:
        work_root = ROOT / "work"
        work_root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work_root, prefix="native-visibility-") as tmp:
            test(Path(tmp))
    except (InvalidImage, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"FAIL macOS visibility: {error}")

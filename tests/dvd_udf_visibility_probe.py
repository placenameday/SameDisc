"""Compare macOS automatic mounting of synthetic multisession ISO/UDF images."""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import os
import plistlib
import subprocess
from tempfile import TemporaryDirectory

BLOCK = 2048
# Disk Arbitration can queue image attach/detach requests for over 30 seconds.
IMAGE_TIMEOUT = 120
LBA = (0, 7680, 12008)
GROUPS = ({"first.txt": b"first", "原有.txt": b"original"}, {"新增.txt": b"second"}, {"third.txt": b"third"})


def command(args, *, timeout=45):
    return subprocess.run(args, capture_output=True, check=True, timeout=timeout).stdout


@contextmanager
def mount_image(image, mount):
    result = command(["diskutil", "image", "attach", "--readOnly", "--nobrowse", "--mountPoint",
                      str(mount), "--plist", str(image)], timeout=IMAGE_TIMEOUT)
    entity, = plistlib.loads(result)["system-entities"]
    device = "/dev/" + entity["dev-entry"].removeprefix("/dev/")
    info = plistlib.loads(command(["diskutil", "info", "-plist", device]))
    if info.get("VirtualOrPhysical") != "Virtual" or not info.get("WholeDisk"):
        raise ValueError("expected virtual whole disk")
    try:
        if not os.path.ismount(mount) or not os.statvfs(mount).f_flag & os.ST_RDONLY:
            raise ValueError("expected read-only mount")
        yield info
    finally:
        command(["hdiutil", "detach", device], timeout=IMAGE_TIMEOUT)


def run_case(work, name, sessions):
    target = work / name
    target.mkdir()
    full = target / "whole.iso"
    mount = target / "mount"
    mount.mkdir()
    expected = {}
    for i, (udf, carry) in enumerate(sessions):
        payload = GROUPS[i]
        expected.update(payload)
        src = target / f"source-{i}"
        src.mkdir()
        for path, data in (expected if carry == "recopy" else payload).items():
            (src / path).write_bytes(data)
        args = ["mkisofs", "-quiet", "-J", "-input-charset", "UTF-8", "-file-mode", "0444",
                "-dir-mode", "0555", "-V", f"SD_STAGE_{i+1}"]
        if udf:
            args += ["-udf"]
        if i:
            args += ["-C", f"{LBA[i-1]},{LBA[i]}"]
        if carry == "import":
            args += ["-M", str(full)]
        addon = target / f"session-{i}.iso"
        command([*args, "-o", str(addon), str(src)])
        if full.exists():
            original = full.read_bytes()
            assert len(original) <= LBA[i] * BLOCK
        else:
            original = b""
            full.touch()
        with full.open("r+b") as stream:
            stream.seek(LBA[i] * BLOCK)
            stream.write(addon.read_bytes())
        assert full.read_bytes()[:len(original)] == original
    before = sha256(full.read_bytes()).digest()
    with mount_image(full, mount) as info:
        visible = {p.relative_to(mount).as_posix(): p for p in mount.rglob("*") if p.is_file()}
        matches = unreadable = 0
        for path in visible.keys() & expected.keys():
            try:
                matches += sha256(visible[path].read_bytes()).digest() == sha256(expected[path]).digest()
            except OSError:
                unreadable += 1
        print(f"{name}: {info.get('FilesystemType')} {info.get('VolumeName')}, expected {len(expected)}, "
              f"visible {len(visible)}, exact names {len(visible.keys() & expected.keys())}, "
              f"SHA-256 matches {matches}, unreadable matched paths {unreadable}", flush=True)
    assert sha256(full.read_bytes()).digest() == before


if __name__ == "__main__":
    with TemporaryDirectory(prefix="samedisc-udf-visibility-") as temp:
        work = Path(temp)
        for name, sessions in (
            ("iso-only", [(False, "first"), (False, "recopy")]),
            ("iso-hybrid-import", [(False, "first"), (True, "import")]),
            ("iso-hybrid-recopy", [(False, "first"), (True, "recopy")]),
            ("iso-hybrid-hybrid", [(False, "first"), (True, "recopy"), (True, "recopy")]),
            ("iso-hybrid-iso", [(False, "first"), (True, "recopy"), (False, "recopy")]),
            ("hybrid-hybrid", [(True, "first"), (True, "recopy")]),
        ):
            run_case(work, name, sessions)

#!/usr/bin/env python3
"""Build and independently verify synthetic, file-backed multisession images."""

import argparse
from collections import Counter
from contextlib import contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "fixtures")]
from iso9660 import BLOCK, InvalidImage, descriptors, hash_entry, tree, verify_path_tables
from sessions import SESSIONS, make_source


NWA = (0, 12008, 21203)
BASE = ["mkisofs", "-quiet", "-iso-level", "2", "-input-charset", "UTF-8"]


def run(args):
    command = [str(arg) for arg in args]
    print("$", shlex.join(command), flush=True)
    completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
    print(f"exit={completed.returncode}", flush=True)
    for output in (completed.stdout, completed.stderr):
        if output:
            print(output, end="" if output.endswith("\n") else "\n", flush=True)
    completed.check_returncode()
    return completed.stdout


def verify_names(groups):
    """Conservative preflight for this Joliet fixture; directory merges are allowed."""
    nodes = {}
    for files in groups:
        for path in files:
            parts = path.split("/")
            current = ()
            for index, part in enumerate(parts):
                if (not part or part in (".", "..") or part.endswith((".", " ")) or len(part) > 64
                        or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
                        or re.search(r";[0-9]+$", part) or any(ord(char) > 0xFFFF for char in part)
                        or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", part.split(".")[0])):
                    raise InvalidImage(f"unsupported Joliet/Windows name: {part!r}")
                current += (unicodedata.normalize("NFC", part).casefold(),)
                is_dir = index < len(parts) - 1
                original = "/".join(parts[:index + 1])
                if current in nodes and (not is_dir or nodes[current] != (original, True)):
                    raise InvalidImage(f"path conflict: {original!r} vs {nodes[current][0]!r}")
                nodes[current] = (original, is_dir)


def image_blocks(image):
    length = image.stat().st_size
    if not length or length % BLOCK:
        raise InvalidImage("session image length is not a positive multiple of 2048")
    return length // BLOCK


def capacity(session_blocks, free_blocks, overhead_blocks):
    if session_blocks + overhead_blocks > free_blocks:
        raise InvalidImage("insufficient capacity for session and synthetic overhead")


def append_image(full, session_image, start, ranges):
    count = image_blocks(session_image)
    if ranges and start < ranges[-1][1]:
        raise InvalidImage("new session overlaps a previous session")
    with session_image.open("rb") as source, full.open("r+b") as dest:
        dest.seek(start * BLOCK)
        shutil.copyfileobj(source, dest)
    return [*ranges, (start, start + count)]


@contextmanager
def reader(image, ranges):
    with image.open("rb") as handle:
        length = os.fstat(handle.fileno()).st_size

        def validate(lba, count):
            if (lba < 0 or (lba + count) * BLOCK > length
                    or not any(first <= lba and lba + count <= end for first, end in ranges)):
                raise InvalidImage(f"extent outside recorded image ranges: LBA {lba}, blocks {count}")

        def read(lba):
            validate(lba, 1)
            handle.seek(lba * BLOCK)
            block = handle.read(BLOCK)
            if len(block) != BLOCK:
                raise InvalidImage(f"short read at LBA {lba}")
            return block

        yield read, validate


def read_image(image, session, ranges):
    with reader(image, ranges) as (read, validate):
        primary, joliet = descriptors(read, session)
        if not joliet:
            raise InvalidImage("missing Joliet source tree")
        iso_root, iso_entries = tree(read, validate, primary, joliet=False)
        supplementary = joliet[max(joliet)]
        joliet_root, joliet_entries = tree(read, validate, supplementary, joliet=True)
        if any(not ranges[-1][0] <= root.lba < ranges[-1][1] for root in (iso_root, joliet_root)):
            raise InvalidImage("a root directory does not belong to the current session")
        verify_path_tables(read, primary, iso_root, iso_entries, joliet=False)
        verify_path_tables(read, supplementary, joliet_root, joliet_entries, joliet=True)
        files = {path: (entry, hash_entry(read, entry))
                 for path, entry in joliet_entries.items() if not entry.directory}
        primary_payloads = Counter((entry.size, entry.lba if entry.size else None, hash_entry(read, entry))
                                   for entry in iso_entries.values() if not entry.directory)
        joliet_payloads = Counter((entry.size, entry.lba if entry.size else None, digest)
                                  for entry, digest in files.values())
        if primary_payloads != joliet_payloads:
            raise InvalidImage("ISO and Joliet reference different payloads")
        directories = {path for path, entry in joliet_entries.items() if entry.directory}
        return files, directories


def verify(files, directories, expected, old, new_range):
    if set(files) != set(expected):
        raise InvalidImage(f"Joliet path mismatch: missing={sorted(expected.keys() - files.keys())}; "
                           f"extra={sorted(files.keys() - expected.keys())}")
    expected_dirs = {str(parent) for name in expected for parent in PurePosixPath(name).parents
                     if str(parent) != "."}
    if directories != expected_dirs:
        raise InvalidImage("Joliet directory mismatch")
    for path, (entry, digest) in files.items():
        if digest != sha256(expected[path]).hexdigest() or entry.size != len(expected[path]):
            raise InvalidImage(f"file content mismatch: {path}")
        if not entry.size:
            continue
        if path in old:
            if (entry, digest) != old[path]:
                raise InvalidImage(f"old file extent changed: {path}")
        elif not new_range[0] <= entry.lba or entry.lba + entry.blocks > new_range[1]:
            raise InvalidImage(f"new file outside its session: {path}")


def reject(label, operation, expected):
    try:
        operation()
    except InvalidImage as error:
        if expected not in str(error):
            raise
        print(f"PASS {label}: {error}", flush=True)
    else:
        raise InvalidImage(f"{label}: invalid input was accepted")


def write_initial(source, output):
    # Deliberately no Rock Ridge or TRANS.TBL, as in the target compatibility case.
    run(["xorriso", "-no_rc", "-as", "mkisofs", "-J", "--norock", "-V", "MDA_SYNTH",
         "-o", output, source])


def write_addon(backend, source, previous, output, last, start):
    if backend == "mkisofs":
        run([*BASE, "-J", "-C", f"{last},{start}", "-M", previous, "-o", output, source])
    elif backend == "xorrisofs":
        run(["xorriso", "-no_rc", "-as", "mkisofs", "-J", "--norock", "-C", f"{last},{start}",
             "-M", previous, "-o", output, source])
    else:
        run(["xorriso", "-no_rc", "-abort_on", "FAILURE", "-local_charset", "UTF-8",
             "-read_fs", "norock", "-load", "sbsector", last, "-grow_blindly", start,
             "-indev", f"stdio:{previous}", "-outdev", f"stdio:{output}",
             "-rockridge", "off", "-joliet", "on", "-map", source, "/", "-commit", "-end"])


def report_session(image, index, start, files):
    with image.open("rb") as handle:
        digest = file_digest(handle, "sha256").hexdigest()
    manifest = {path: {"lba": entry.lba, "bytes": entry.size, "sha256": sha}
                for path, (entry, sha) in files.items()}
    summary = {"session": index + 1, "start_lba": start, "blocks": image_blocks(image),
               "session_image_sha256": digest, "joliet_files": manifest}
    print(json.dumps(summary, indent=2, ensure_ascii=False, sort_keys=True), flush=True)


def negative_cases(work, first, combined, ranges):
    reject("exact-name conflict", lambda: verify_names([SESSIONS[0], {"ascii.txt": b"x"}]), "path conflict")
    reject("case-only conflict", lambda: verify_names([SESSIONS[0], {"Ascii.TXT": b"x"}]), "path conflict")
    reject("file/directory conflict", lambda: verify_names([SESSIONS[0], {"ascii.txt/item": b"x"}]),
           "path conflict")
    reject("65-character Joliet name", lambda: verify_names([{"文" * 61 + ".txt": b"x"}]),
           "unsupported Joliet/Windows name")
    reject("insufficient synthetic capacity", lambda: capacity(350, 399, 50), "insufficient capacity")
    capacity(350, 400, 50)
    reject("wrong descriptor address", lambda: read_image(combined, NWA[0] + 1, ranges[:1]),
           "missing primary volume descriptor")
    reject("overlapping write range", lambda: append_image(combined, first, ranges[-1][0], ranges),
           "overlaps a previous session")
    truncated = work / "truncated.iso"
    shutil.copyfile(first, truncated)
    with truncated.open("r+b") as handle:
        handle.truncate(17 * BLOCK)
    reject("truncated image", lambda: read_image(truncated, 0, ranges[:1]), "outside recorded image ranges")
    with reader(combined, ranges) as (read, _):
        reject("sparse gap is not recorded", lambda: read(ranges[0][1]), "outside recorded image ranges")
    without = work / "no-joliet.iso"
    run([*BASE, "-o", without, work / "A"])
    reject("no Joliet", lambda: read_image(without, 0, [(0, image_blocks(without))]),
           "missing Joliet")


def test(work, backend):
    verify_names(SESSIONS)
    for key, files in zip("ABC", SESSIONS):
        make_source(work / key, files)
    combined = work / "combined.iso"
    combined.touch(exist_ok=False)
    ranges = []
    expected = {}
    previous_files = {}
    for index, (key, start, new_files) in enumerate(zip("ABC", NWA, SESSIONS)):
        image = work / f"{key}.iso"
        if index == 0:
            write_initial(work / key, image)
        else:
            write_addon(backend, work / key, combined, image, NWA[index - 1], start)
        ranges = append_image(combined, image, start, ranges)
        files, directories = read_image(combined, start, ranges)
        report_session(image, index, start, files)
        expected.update(new_files)
        listed = run(["isoinfo", "-i", combined, "-T", start, "-J", "-j", "utf-8", "-f"])
        if set(listed.splitlines()) != {"/" + path for path in set(files) | directories}:
            raise InvalidImage("isoinfo and the independent reader disagree on Joliet names")
        if index == 0:
            negative_cases(work, image, combined, ranges)
        verify(files, directories, expected, previous_files, ranges[-1])
        previous_files = files
        print(f"PASS session {key}: paths, all SHA-256, absolute extents and ISO/Joliet payloads", flush=True)
    reject("later session probed at wrong LBA", lambda: read_image(combined, NWA[-1] + 1, ranges),
           "missing primary volume descriptor")
    displaced = work / "wrong-placement.iso"
    displaced.touch(exist_ok=False)
    placed = append_image(displaced, work / "A.iso", 0, [])
    actual_start = NWA[1] - 6750
    placed = append_image(displaced, work / "B.iso", actual_start, placed)
    reject("descriptors found but programmed extents are displaced by 6750 blocks",
           lambda: read_image(displaced, actual_start, placed), "outside recorded image ranges")
    print("PASS three-session offline chain", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("xorriso", "xorrisofs", "mkisofs"), default="xorriso")
    args = parser.parse_args()
    work_root = ROOT / "work"
    work_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work_root, prefix="offline-") as temporary:
        try:
            test(Path(temporary), args.backend)
        except (InvalidImage, OSError, subprocess.SubprocessError) as error:
            sys.exit(f"FAIL {args.backend}: {error}")


if __name__ == "__main__":
    main()

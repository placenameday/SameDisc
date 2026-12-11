"""Build verified, file-backed SameDisc session images."""

from functools import lru_cache
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import stat
from tempfile import TemporaryDirectory

from iso9660 import BLOCK, InvalidImage, descriptors, hash_entry
from joliet_names import check_name, validate_names
from session_image import (
    APPEND_VOLUME_ID, _run_xorriso, _write_metadata_source, payload_extents, read_trees, validate_range,
    verified_digest, write_initial_iso,
)


def _mapped_directories(additions, directories):
    mapped = set(directories)
    for path in additions.keys() | directories:
        if any(part in ("", ".", "..") for part in path.split("/")):
            raise InvalidImage(f"invalid append path: {path!r}")
        mapped.update(str(parent) for parent in PurePosixPath(path).parents if parent.parts)
    return mapped


def _copy_staged(source, target, expected_hash):
    if not stat.S_ISREG(source.lstat().st_mode):
        raise InvalidImage(f"staged source is not a regular file for {target.name!r}")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    digest = sha256()
    with os.fdopen(fd, "rb") as original:
        if not stat.S_ISREG(os.fstat(original.fileno()).st_mode):
            raise InvalidImage(f"staged source is not a regular file for {target.name!r}")
        with target.open("xb") as copy:
            for chunk in iter(lambda: original.read(1024 * 1024), b""):
                digest.update(chunk)
                copy.write(chunk)
    if digest.hexdigest() != expected_hash:
        raise InvalidImage(f"staged file SHA-256 mismatch for {target.name!r}")


def _verify_append(image, start, previous, old_ranges, additions, expected, volume_id=APPEND_VOLUME_ID, *,
                   allow_joliet_self_parent=False):
    with os.fdopen(os.open(image, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or not before.st_size or before.st_size % BLOCK:
            raise InvalidImage("image length is not a positive multiple of 2048 bytes")
        blocks = before.st_size // BLOCK
        new_ranges = [(start, start + blocks)]
        all_ranges = [*old_ranges, *new_ranges]

        def validate(lba, count):
            validate_range(lba, count, all_ranges)

        @lru_cache(maxsize=512)
        def read(lba):
            validate_range(lba, 1, new_ranges)
            handle.seek((lba - start) * BLOCK)
            block = handle.read(BLOCK)
            if len(block) != BLOCK:
                raise InvalidImage(f"short session image read at LBA {lba}")
            return block

        _, iso, joliet = read_trees(read, validate, start, allow_joliet_self_parent=allow_joliet_self_parent)
        validate_names(joliet)
        primary, _ = descriptors(read, start, data_only=True)
        if primary[40:72].rstrip(b" ") != volume_id.encode("ascii"):
            raise InvalidImage("the generated volume label differs from the planned label")
        if {path: entry.directory for path, entry in joliet.items()} != expected:
            raise InvalidImage("the new Joliet tree differs from the expected paths or types")
        for path, old in previous.items():
            current = joliet[path]
            if not old.directory and (old.size != current.size or (old.size and old.lba != current.lba)):
                raise InvalidImage(f"original file extent changed: {path!r}")
        if payload_extents(iso) != payload_extents(joliet):
            raise InvalidImage("the produced ISO and Joliet reference different file data")
        for path, (_, expected_hash) in additions.items():
            entry = joliet[path]
            if entry.blocks:
                validate_range(entry.lba, entry.blocks, new_ranges)
            if hash_entry(read, entry) != expected_hash:
                raise InvalidImage(f"new file SHA-256 mismatch: {path!r}")
        return blocks, verified_digest(handle, before)


def verify_initial_image(image, files, volume_id):
    additions = {path: (None, sha256(data).hexdigest()) for path, data in files.items()}
    return verify_initial_files(image, additions, set(), volume_id)


def verify_initial_files(image, additions, directories, volume_id):
    _, expected = _initial_layout(additions, directories)
    # Re-checking a saved plan must accept the exact legacy image it approved.
    return _verify_append(image, 0, {}, [], additions, expected, volume_id, allow_joliet_self_parent=True)


def _initial_layout(additions, directories):
    mapped = _mapped_directories(additions, directories)
    if additions.keys() & mapped:
        raise InvalidImage("initial image paths conflict with mapped directories")
    expected = dict.fromkeys(mapped, True)
    expected.update(dict.fromkeys(additions, False))
    validate_names(expected)
    return mapped, expected


def _append_layout(next_lba, previous, old_ranges, additions, directories, *, check_component=check_name):
    if not old_ranges or next_lba < max(end for _, end in old_ranges):
        raise InvalidImage("new session layout overlaps an existing session or has no source range")

    mapped = _mapped_directories(additions, directories)
    if (additions.keys() & (previous.keys() | mapped)
            or any(path in previous and not previous[path].directory for path in mapped)):
        raise InvalidImage("append paths conflict with existing files or mapped directories")
    expected = {path: entry.directory for path, entry in previous.items()}
    expected.update(dict.fromkeys(mapped, True))
    expected.update(dict.fromkeys(additions, False))
    validate_names(expected, check_component=check_component)
    return mapped, expected


def verify_append_image(image, next_lba, previous, old_ranges, additions, directories):
    _, expected = _append_layout(next_lba, previous, old_ranges, additions, directories)
    return _verify_append(image, next_lba, previous, old_ranges, additions, expected, allow_joliet_self_parent=True)


def _unused_output(output):
    output = output.parent.resolve() / output.name
    if output.is_relative_to(Path("/dev")):
        raise InvalidImage("image output must be a local file outside /dev")
    if os.path.lexists(output):
        raise FileExistsError(f"image output already exists: {output}")
    return output


def _stage_additions(staging, additions, directories):
    staging.mkdir()
    for path in sorted(directories):
        (staging / path).mkdir()
    for path, (source, expected_hash) in additions.items():
        _copy_staged(source, staging / path, expected_hash)


def build_initial_image(output, additions, directories, *, volume_id):
    """Prepare the verified image used internally for a first write."""
    output = _unused_output(output)
    mapped, expected = _initial_layout(additions, directories)
    with TemporaryDirectory(dir=output.parent, prefix=".initial-image-") as temporary:
        work = Path(temporary)
        staging = work / "files"
        image = work / "initial.iso"
        _stage_additions(staging, additions, mapped)
        write_initial_iso(image, staging, volume_id)
        result = _verify_append(image, 0, {}, [], additions, expected, volume_id)
        # Publishing only the verified inode also rejects concurrent builds to the same path.
        os.link(image, output)
    return result


def build_append_image(output, metadata, source, next_lba, previous, old_ranges, additions, directories):
    """Publish a verified image at an unused path and return its block count and SHA-256."""
    output = _unused_output(output)
    mapped, expected = _append_layout(next_lba, previous, old_ranges, additions, directories)
    descriptors(metadata.__getitem__, source.start, data_only=True)

    with TemporaryDirectory(dir=output.parent, prefix=".append-image-") as temporary:
        work = Path(temporary)
        staging = work / "files"
        _stage_additions(staging, additions, mapped)

        metadata_source = work / "metadata.iso"
        image = work / "append.iso"
        _write_metadata_source(metadata_source, metadata, source)
        _run_xorriso(image, metadata_source, source, next_lba, staging, "/", APPEND_VOLUME_ID)
        result = _verify_append(image, next_lba, previous, old_ranges, additions, expected)
        # Linking publishes the verified file atomically and rejects a concurrent output.
        os.link(image, output)
    return result

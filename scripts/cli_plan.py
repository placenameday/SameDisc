"""Create and build private, file-backed preview plans."""

from contextlib import contextmanager
import errno
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory, mkdtemp

from fixture_disc import FIXTURES, FREE_BLOCKS, NEXT_LBA, FixtureChanged, make_disc, open_disc
from iso9660 import BLOCK, DirectoryLimitExceeded, InvalidImage, hash_entry
from joliet_names import DiscNameError, check_name, path_key, validate_names
from session_image import APPEND_VOLUME_ID, MAX_DIRECTORY_BLOCKS


SCHEMA_VERSION = 1
SESSION_OVERHEAD = 12008
DIRECTORY_ESTIMATE = 512
MODE_NAMES = {1: "Mode 1", 2: "Mode 2 XA Form 1"}
MAX_ISO_FILE_BYTES = (1 << 32) - 1


class CliError(ValueError):
    def __init__(self, reason, message, *, details=None):
        super().__init__(message)
        self.reason = reason
        self.details = details if details is not None else {}


def _check_input_size(path, size, limit):
    if size > limit:
        raise CliError("FILE_TOO_LARGE", f"{Path(path).name!r} is too large for a single file on this disc.")


def file_state(path, *, private=False, max_bytes=None):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise CliError("INVALID_INPUT", "Expected a regular local file.")
        if private and (before.st_uid != os.getuid() or before.st_mode & 0o077):
            raise CliError("INVALID_PLAN", "The plan and synthetic image must be private to their owner.")
        if max_bytes is not None:
            _check_input_size(path, before.st_size, max_bytes)
        digest = file_digest(handle, "sha256").hexdigest()
        after = os.fstat(handle.fileno())
        if (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
            after.st_mtime_ns, after.st_ctime_ns, after.st_size
        ):
            raise CliError("INPUT_CHANGED", "A file changed while it was being read.")
    return before.st_size, digest


def _hash_inputs(files, *, max_bytes):
    for file in files.values():
        source = Path(file["path"])
        size, digest = file_state(source, max_bytes=max_bytes)
        if size != file["bytes"]:
            raise CliError("INPUT_CHANGED", f"{source.name!r} changed size during preparation.")
        file["sha256"] = digest


def _content_conflict(target):
    return CliError("NAME_CONFLICT", f"{target!r} is already on the disc with different contents.")


def input_manifest(paths, original, *, check_component=check_name, hash_original=None,
                   check_capacity=None, check_workspace=None):
    validate_names(original, check_component=check_component)
    known = {path_key(path): (path, entry.directory) for path, entry in original.items()}
    files = {}
    directories = set()
    skipped = {}

    def visit(source, target):
        try:
            check_component(source.name)
        except DiscNameError as error:
            raise CliError(error.reason, f"SameDisc could not use {target!r}. {error}") from error
        info = source.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if not directory and not stat.S_ISREG(info.st_mode):
            raise CliError("INVALID_INPUT", f"{target!r} is not a regular file or folder.")
        key = path_key(target)
        if key in known:
            if known[key] != (target, directory):
                raise CliError("NAME_CONFLICT", f"{target!r} conflicts with another item in spelling or type.")
            if not directory:
                selected = files.get(target) or skipped.get(target)
                if selected is not None:
                    if selected["path"] == str(source):
                        return
                    raise CliError("NAME_CONFLICT", f"More than one selected file would use {target!r}.")
        known[key] = (target, directory)
        if directory:
            directories.add(target)
            for child in sorted(source.iterdir()):
                visit(child, f"{target}/{child.name}")
        else:
            state = {"path": str(source), "bytes": info.st_size}
            if target in original:
                if info.st_size != original[target].size:
                    raise _content_conflict(target)
                skipped[target] = state
            else:
                _check_input_size(source, info.st_size, MAX_ISO_FILE_BYTES)
                files[target] = state

    try:
        for value in paths:
            source = Path(os.path.abspath(value))
            visit(source, source.name)
        if not (files or directories or skipped):
            raise CliError("NO_ADDITIONS", "Nothing new to write. Select a new file or folder.")
        if 1 + len(directories | {path for path, entry in original.items() if entry.directory}) > MAX_DIRECTORY_BLOCKS:
            raise DirectoryLimitExceeded(f"The combined tree exceeds the {MAX_DIRECTORY_BLOCKS:,}-block directory limit.")
        if files or directories - original.keys():
            if check_capacity is not None:
                check_capacity(payload_blocks(files))
            if check_workspace is not None:
                check_workspace(files)
        if skipped:
            if hash_original is None:
                raise InvalidImage("No verified reader for the existing file contents.")
            _hash_inputs(skipped, max_bytes=None)
            hashes = hash_original({target: original[target] for target in skipped})
            for target, file in skipped.items():
                if hashes[target] != file["sha256"]:
                    raise _content_conflict(target)
        _hash_inputs(files, max_bytes=MAX_ISO_FILE_BYTES)
    except (FileNotFoundError, PermissionError) as error:
        name = Path(error.filename).name if error.filename else source.name
        raise CliError("INPUT_UNAVAILABLE", f"SameDisc could not open {name!r}.") from error
    # Keep the selected directories in the manifest so older plans still compare as before.
    return files, sorted(directories), skipped


def no_changes(skipped):
    return {"status": "no_changes", "message": "Nothing new to write. The selection is already on the disc.",
            "new_files": 0, "new_directories": 0, "skipped_files": len(skipped)}


def private_workspace(path):
    mode = path.lstat()
    if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
        raise CliError("INVALID_PLAN", "Use a plan in its original private job directory.")


def write_plan(path, plan, *, durable=False):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as handle:
        json.dump(plan, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        if durable:
            handle.flush()
            os.fsync(handle.fileno())
    if durable:
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


def plan_digest(plan):
    canonical = json.dumps({key: value for key, value in plan.items() if key != "plan_id"},
                           sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("ascii")).hexdigest()


def read_private_json(path):
    private_workspace(path.parent)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CliError("INVALID_PLAN", "Use the private plan created by SameDisc.")
        try:
            return json.load(handle)
        except (ValueError, UnicodeError) as error:
            raise CliError("INVALID_PLAN", "The plan is not valid JSON.") from error


def load_plan(path):
    plan = read_private_json(path)
    if (not isinstance(plan, dict) or type(plan.get("schema_version")) is not int or plan["schema_version"] != SCHEMA_VERSION
            or plan.get("workspace_id") != path.parent.name or not isinstance(plan.get("fixture"), str)
            or plan["fixture"] not in FIXTURES or not isinstance(plan.get("inputs"), list)
            or not isinstance(plan.get("source_sha256"), str)
            or not plan["inputs"] or any(not isinstance(value, str) or "\0" in value or not os.path.isabs(value)
                                         for value in plan["inputs"])):
        raise CliError("INVALID_PLAN", "The plan does not match the supported synthetic format.")
    if plan.get("plan_id") != plan_digest(plan):
        raise CliError("PLAN_CHANGED", "The plan contents changed. Create a new plan.")
    return plan


def payload_blocks(files):
    return sum((file["bytes"] + BLOCK - 1) // BLOCK for file in files.values())


def estimate_blocks(blocks):
    return blocks + DIRECTORY_ESTIMATE + SESSION_OVERHEAD


def ensure_space(required, available):
    if required > available:
        raise CliError("INSUFFICIENT_SPACE",
                       f"This session needs {required} blocks including reserved overhead. "
                       f"The disc has {available} blocks available.",
                       details={"required_blocks": required, "free_blocks": available})


def ensure_workspace_space(path, required):
    free = shutil.disk_usage(path).free
    if required > free:
        raise CliError("WORKSPACE_FULL", "This Mac does not have enough space to prepare the image.",
                       details={"required_bytes": required, "free_bytes": free})


@contextmanager
def workspace_space_errors():
    try:
        yield
    except OSError as error:
        if error.errno == errno.ENOSPC:
            raise CliError("WORKSPACE_FULL", "This Mac ran out of space for the plan or image.") from error
        raise


def create_plan(fixture, paths):
    paths = [os.path.abspath(path) for path in paths]
    workspace = Path(mkdtemp(prefix="samedisc-"))
    try:
        image = make_disc(workspace, fixture)
        image.chmod(0o600)
        with open_disc(image, fixture) as (source, _, original, _, read):
            files, directories, skipped = input_manifest(
                paths, original,
                hash_original=lambda entries: {name: hash_entry(read, entry) for name, entry in entries.items()},
                check_capacity=lambda blocks: ensure_space(estimate_blocks(blocks), FREE_BLOCKS))
        new_directories = set(directories) - original.keys()
        if not (files or new_directories):
            shutil.rmtree(workspace)
            return no_changes(skipped)
        estimate = estimate_blocks(payload_blocks(files))
        _, source_sha256 = file_state(image, private=True)
        plan_path = workspace / "plan.json"
        plan = {"schema_version": SCHEMA_VERSION, "workspace_id": workspace.name,
                "fixture": fixture, "source_sha256": source_sha256,
                "volume_label": APPEND_VOLUME_ID,
                "inputs": paths, "files": files, "directories": directories}
        if skipped:
            plan["skipped_files"] = skipped
        plan["plan_id"] = plan_digest(plan)
        write_plan(plan_path, plan)
        return {"status": "planned", "plan_id": plan["plan_id"], "plan_path": str(plan_path),
                "fixture": fixture, "source_format": MODE_NAMES[source.mode], "target_lba": NEXT_LBA,
                "old_files": sum(not entry.directory for entry in original.values()),
                "new_files": len(files), "new_directories": len(new_directories), "skipped_files": len(skipped),
                "estimated_blocks": estimate, "free_blocks": FREE_BLOCKS, "volume_label": APPEND_VOLUME_ID}
    except BaseException:
        shutil.rmtree(workspace)
        raise


def build_plan(plan_path):
    from append_image import build_append_image

    plan = load_plan(plan_path)
    if plan.get("volume_label") != APPEND_VOLUME_ID:
        raise CliError("INVALID_PLAN", "The planned synthetic volume label is unsupported.")
    workspace = plan_path.parent
    image = workspace / "fixture.iso"
    try:
        with open_disc(image, plan["fixture"], expected_sha256=plan["source_sha256"]) as (
            source, metadata, original, ranges, read
        ):
            try:
                files, directories, skipped = input_manifest(
                    plan["inputs"], original,
                    hash_original=lambda entries: {name: hash_entry(read, entry) for name, entry in entries.items()})
            except (CliError, DiscNameError, OSError) as error:
                raise CliError("INPUT_CHANGED", "The selected inputs no longer match the plan. Create a new plan.") from error
    except (FixtureChanged, OSError) as error:
        raise CliError("SOURCE_CHANGED", "The synthetic source image changed after planning.") from error
    if (files != plan.get("files") or directories != plan.get("directories")
            or skipped != plan.get("skipped_files", {})):
        raise CliError("INPUT_CHANGED", "The selected files or directories changed. Create a new plan.")
    new_directories = set(directories) - original.keys()
    if not (files or new_directories):
        raise CliError("INVALID_PLAN", "The append plan has no new files or directories.")
    output = workspace / "session.iso"
    if os.path.lexists(output):
        raise CliError("OUTPUT_EXISTS", "This plan already has an output image. Create a new plan to build again.")
    additions = {target: (Path(file["path"]), file["sha256"]) for target, file in files.items()}
    with TemporaryDirectory(dir=workspace, prefix=".build-") as temporary:
        staged = Path(temporary) / "session.iso"
        blocks, digest = build_append_image(staged, metadata, source, NEXT_LBA, original, ranges,
                                            additions, new_directories)
        budget = blocks + SESSION_OVERHEAD
        ensure_space(budget, FREE_BLOCKS)
        try:
            os.link(staged, output)
        except FileExistsError as error:
            raise CliError("OUTPUT_EXISTS", "This plan already has an output image.") from error
    return {"status": "verified", "plan_id": plan["plan_id"], "plan_path": str(plan_path),
            "fixture": plan["fixture"], "image_path": str(output), "target_lba": NEXT_LBA,
            "image_sha256": digest, "image_blocks": blocks, "budget_blocks": budget, "free_blocks": FREE_BLOCKS,
            "volume_label": APPEND_VOLUME_ID, "skipped_files": len(skipped)}

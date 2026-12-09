"""Create and build private, file-backed image plans."""

from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory, mkdtemp

from fixture_disc import FIXTURES, FREE_BLOCKS, NEXT_LBA, FixtureChanged, make_disc, read_disc
from iso9660 import BLOCK
from joliet_names import JolietNameError, check_name, path_key, validate_names
from session_image import APPEND_VOLUME_ID


SCHEMA_VERSION = 1
INITIAL_IMAGE = "initial-image"
SESSION_OVERHEAD = 12008
DIRECTORY_ESTIMATE = 512
MODE_NAMES = {1: "Mode 1", 2: "Mode 2 XA Form 1"}


class CliError(ValueError):
    def __init__(self, reason, message, *, details=None):
        super().__init__(message)
        self.reason = reason
        self.details = details if details is not None else {}


def file_state(path, *, private=False):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise CliError("INVALID_INPUT", "Expected a regular local file.")
        if private and (before.st_uid != os.getuid() or before.st_mode & 0o077):
            raise CliError("INVALID_PLAN", "The plan and synthetic image must be private to their owner.")
        digest = file_digest(handle, "sha256").hexdigest()
        after = os.fstat(handle.fileno())
        if (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
            after.st_mtime_ns, after.st_ctime_ns, after.st_size
        ):
            raise CliError("INPUT_CHANGED", "A file changed while it was being read.")
    return before.st_size, digest


def input_manifest(paths, original):
    validate_names(original)
    existing = {path_key(path): (path, entry.directory) for path, entry in original.items()}
    known = existing.copy()
    files = {}
    directories = set()

    def visit(source, target):
        check_name(source.name)
        mode = source.lstat().st_mode
        directory = stat.S_ISDIR(mode)
        if not directory and not stat.S_ISREG(mode):
            raise CliError("INVALID_INPUT", f"Select regular files or directories: {str(source)!r}")
        key = path_key(target)
        if key in known and (not directory or known[key] != (target, True)):
            raise CliError("NAME_CONFLICT", f"This name conflicts with another disc path: {target!r}")
        known[key] = (target, directory)
        if directory:
            directories.add(target)
            for child in sorted(source.iterdir()):
                visit(child, f"{target}/{child.name}")
        else:
            size, digest = file_state(source)
            files[target] = {"path": str(source), "bytes": size, "sha256": digest}

    for value in paths:
        source = Path(os.path.abspath(value))
        visit(source, source.name)
    if not files and not (directories - original.keys()):
        raise CliError("NO_ADDITIONS", "Select a new file or directory to append.")
    return files, sorted(directories)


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
            or plan.get("workspace_id") != path.parent.name or not isinstance(plan.get("inputs"), list)
            or not plan["inputs"] or any(not isinstance(value, str) or "\0" in value or not os.path.isabs(value)
                                         for value in plan["inputs"])):
        raise CliError("INVALID_PLAN", "The plan does not match a supported offline image format.")
    if plan.get("kind") == INITIAL_IMAGE:
        if "fixture" in plan or "source_sha256" in plan:
            raise CliError("INVALID_PLAN", "A first-session image plan must start from an empty directory tree.")
    elif (plan.get("kind") is not None or not isinstance(plan.get("fixture"), str)
          or plan["fixture"] not in FIXTURES or not isinstance(plan.get("source_sha256"), str)):
        raise CliError("INVALID_PLAN", "The append plan does not match a supported synthetic source.")
    if plan.get("plan_id") != plan_digest(plan):
        raise CliError("PLAN_CHANGED", "The plan contents changed. Create a new plan.")
    return plan


def payload_blocks(files):
    return sum((file["bytes"] + BLOCK - 1) // BLOCK for file in files.values())


def estimate_blocks(files):
    return payload_blocks(files) + DIRECTORY_ESTIMATE + SESSION_OVERHEAD


def ensure_space(required, available):
    if required > available:
        raise CliError("INSUFFICIENT_SPACE",
                       f"This session needs {required} blocks including reserved overhead. "
                       f"The disc has {available} blocks available.",
                       details={"required_blocks": required, "free_blocks": available})


def create_plan(fixture, paths):
    paths = [os.path.abspath(path) for path in paths]
    workspace = Path(mkdtemp(prefix="samedisc-"))
    try:
        image = make_disc(workspace, fixture)
        image.chmod(0o600)
        source, _, original, _ = read_disc(image, fixture)
        files, directories = input_manifest(paths, original)
        estimate = estimate_blocks(files)
        ensure_space(estimate, FREE_BLOCKS)
        _, source_sha256 = file_state(image, private=True)
        plan_path = workspace / "plan.json"
        plan = {"schema_version": SCHEMA_VERSION, "workspace_id": workspace.name,
                "fixture": fixture, "source_sha256": source_sha256,
                "volume_label": APPEND_VOLUME_ID,
                "inputs": paths, "files": files, "directories": directories}
        plan["plan_id"] = plan_digest(plan)
        write_plan(plan_path, plan)
        return {"status": "planned", "plan_id": plan["plan_id"], "plan_path": str(plan_path),
                "fixture": fixture, "source_format": MODE_NAMES[source.mode], "target_lba": NEXT_LBA,
                "old_files": sum(not entry.directory for entry in original.values()),
                "new_files": len(files), "new_directories": len(set(directories) - original.keys()),
                "estimated_blocks": estimate, "free_blocks": FREE_BLOCKS, "volume_label": APPEND_VOLUME_ID}
    except BaseException:
        shutil.rmtree(workspace)
        raise


def create_initial_plan(paths):
    paths = [os.path.abspath(path) for path in paths]
    files, directories = input_manifest(paths, {})
    workspace = Path(mkdtemp(prefix="samedisc-"))
    try:
        plan_path = workspace / "plan.json"
        plan = {"schema_version": SCHEMA_VERSION, "workspace_id": workspace.name, "kind": INITIAL_IMAGE,
                "volume_label": APPEND_VOLUME_ID, "inputs": paths, "files": files, "directories": directories}
        plan["plan_id"] = plan_digest(plan)
        write_plan(plan_path, plan)
        return {"status": "planned", "kind": INITIAL_IMAGE, "plan_id": plan["plan_id"],
                "plan_path": str(plan_path), "target_lba": 0, "new_files": len(files),
                "new_directories": len(directories), "volume_label": plan["volume_label"]}
    except BaseException:
        shutil.rmtree(workspace)
        raise


def _planned_additions(plan, original):
    try:
        files, directories = input_manifest(plan["inputs"], original)
    except (CliError, JolietNameError, OSError) as error:
        raise CliError("INPUT_CHANGED", "The selected inputs no longer match the plan. Create a new plan.") from error
    if files != plan.get("files") or directories != plan.get("directories"):
        raise CliError("INPUT_CHANGED", "The selected files or directories changed. Create a new plan.")
    return {target: (Path(file["path"]), file["sha256"]) for target, file in files.items()}, set(directories)


def _build_initial_plan(plan_path, plan):
    from append_image import build_initial_image

    additions, directories = _planned_additions(plan, {})
    output = plan_path.parent / "session.iso"
    try:
        blocks, digest = build_initial_image(output, additions, directories)
    except FileExistsError as error:
        raise CliError("OUTPUT_EXISTS", "This plan already has an output image. Create a new plan to build again.") from error
    return {"status": "verified", "kind": INITIAL_IMAGE, "plan_id": plan["plan_id"], "plan_path": str(plan_path),
            "image_path": str(output), "target_lba": 0, "image_sha256": digest, "image_blocks": blocks,
            "volume_label": plan["volume_label"]}


def build_plan(plan_path):
    from append_image import build_append_image

    plan = load_plan(plan_path)
    if plan.get("volume_label") != APPEND_VOLUME_ID:
        raise CliError("INVALID_PLAN", "The planned volume label is unsupported.")
    if plan.get("kind") == INITIAL_IMAGE:
        return _build_initial_plan(plan_path, plan)
    workspace = plan_path.parent
    image = workspace / "fixture.iso"
    try:
        source, metadata, original, ranges = read_disc(image, plan["fixture"], expected_sha256=plan["source_sha256"])
    except (FixtureChanged, OSError) as error:
        raise CliError("SOURCE_CHANGED", "The synthetic source image changed after planning.") from error
    additions, directories = _planned_additions(plan, original)
    output = workspace / "session.iso"
    if os.path.lexists(output):
        raise CliError("OUTPUT_EXISTS", "This plan already has an output image. Create a new plan to build again.")
    with TemporaryDirectory(dir=workspace, prefix=".build-") as temporary:
        staged = Path(temporary) / "session.iso"
        blocks, digest = build_append_image(staged, metadata, source, NEXT_LBA, original, ranges,
                                            additions, directories)
        budget = blocks + SESSION_OVERHEAD
        ensure_space(budget, FREE_BLOCKS)
        try:
            os.link(staged, output)
        except FileExistsError as error:
            raise CliError("OUTPUT_EXISTS", "This plan already has an output image.") from error
    return {"status": "verified", "plan_id": plan["plan_id"], "plan_path": str(plan_path),
            "fixture": plan["fixture"], "image_path": str(output), "target_lba": NEXT_LBA,
            "image_sha256": digest, "image_blocks": blocks, "budget_blocks": budget, "free_blocks": FREE_BLOCKS,
            "volume_label": APPEND_VOLUME_ID}

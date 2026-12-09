"""One authorized append to a verified, dedicated CD-R and independent readback."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import mkdtemp

from append_image import build_append_image, verify_append_image
from cd_device import DiscStatusError, current_cd
from cli_plan import (
    SCHEMA_VERSION, SESSION_OVERHEAD, CliError, estimate_blocks, file_state, input_manifest,
    plan_digest, private_workspace, read_private_json, write_plan,
)
from dedicated_cd import binding, prepare_source, verify_written
from iso9660 import BLOCK, InvalidImage
from joliet_names import JolietNameError
from session_image import APPEND_VOLUME_ID


IMAGE_NAME = "session.iso"
PLAN_KIND = "dedicated-cd-r"


def _verify_source(snapshot):
    try:
        return prepare_source(snapshot)
    except InvalidImage as error:
        raise CliError("UNVERIFIED_TEST_DISC", "Use a dedicated open CD-R with the known SameDisc session A fixture.") from error


def _require_same_disc(expected):
    try:
        snapshot = current_cd()
        if binding(snapshot) == expected:
            return snapshot
    except InvalidImage as error:
        raise CliError("DISC_CHANGED", "The approved disc and drive could not be reidentified.") from error
    raise CliError("DISC_CHANGED", "The disc, drive or writable address changed after planning.")


def _inputs(files):
    return {target: (Path(file["path"]), file["sha256"]) for target, file in files.items()}


def _budget(image, blocks, source, disc):
    try:
        result = subprocess.run(["/usr/bin/drutil", "size", "-nodrive", str(image)],
                                capture_output=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise CliError("SIZE_UNAVAILABLE", "macOS could not size the approved append image.") from error
    size = re.search(rb"Blocks needed:\s+(\d+)", result.stdout)
    if size is None or int(size[1]) < blocks:
        raise CliError("SIZE_UNAVAILABLE", "macOS returned no consistent image size.")
    overhead = max(SESSION_OVERHEAD, disc["next_lba"] - source.start - source.blocks)
    budget = max(source.blocks, int(size[1])) + overhead
    if budget > disc["free_blocks"]:
        raise CliError("INSUFFICIENT_SPACE", "The image plus session overhead exceeds the reported free space.")
    return budget


def _summary(plan_path, plan):
    disc = plan["disc"]
    return {"status": "ready", "plan_path": str(plan_path), "plan_id": plan["plan_id"],
            "drive": disc["drive"]["model"], "device": disc["device"], "medium": disc["medium"],
            "disc": "SameDisc session A test fixture", "source_session": disc["session"],
            "target_session": disc["session"] + 1, "target_lba": disc["next_lba"],
            "free_blocks": disc["free_blocks"], "budget_blocks": plan["budget_blocks"],
            "image_blocks": plan["image_blocks"], "image_sha256": plan["image_sha256"],
            "new_files": len(plan["files"]), "keep_open": True, "volume_label": APPEND_VOLUME_ID}


def _application_root():
    root = Path.home() / "Library" / "Application Support" / "SameDisc"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_workspace(root)
    return root


def prepare_plan(paths):
    snapshot = current_cd()
    source, metadata, previous, ranges = _verify_source(snapshot)
    disc = binding(snapshot)
    inputs = [os.path.abspath(path) for path in paths]
    files, directories = input_manifest(inputs, previous)
    if estimate_blocks(files) > disc["free_blocks"]:
        raise CliError("INSUFFICIENT_SPACE", "The estimated append exceeds the disc's reported free space.")
    workspace = Path(mkdtemp(dir=_application_root(), prefix="cd-r-"))
    try:
        image = workspace / IMAGE_NAME
        blocks, digest = build_append_image(image, metadata, source, disc["next_lba"], previous, ranges,
                                            _inputs(files), set(directories))
        budget = _budget(image, blocks, source, disc)
        _require_same_disc(disc)
        plan = {"schema_version": SCHEMA_VERSION, "workspace_id": workspace.name, "kind": PLAN_KIND,
                "disc": disc, "inputs": inputs, "files": files, "directories": directories,
                "budget_blocks": budget, "image_blocks": blocks, "image_sha256": digest}
        plan["plan_id"] = plan_digest(plan)
        plan_path = workspace / "ready.json"
        write_plan(plan_path, plan, durable=True)
        return _summary(plan_path, plan)
    except BaseException:
        shutil.rmtree(workspace)
        raise


def _load_ready(path):
    plan = read_private_json(path)
    if (not isinstance(plan, dict) or type(plan.get("schema_version")) is not int or plan["schema_version"] != SCHEMA_VERSION
            or plan.get("kind") != PLAN_KIND or plan.get("workspace_id") != path.parent.name
            or not isinstance(plan.get("disc"), dict) or not isinstance(plan.get("files"), dict)
            or not isinstance(plan.get("directories"), list) or not isinstance(plan.get("inputs"), list)
            or not plan["inputs"] or any(not isinstance(item, str) or "\0" in item or not os.path.isabs(item)
                                         for item in plan["inputs"])
            or not isinstance(plan.get("image_sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", plan["image_sha256"])
            or any(type(plan.get(key)) is not int or plan[key] <= 0 for key in ("image_blocks", "budget_blocks"))):
        raise CliError("INVALID_PLAN", "Use a verified plan from plan --test-disc.")
    if plan.get("plan_id") != plan_digest(plan):
        raise CliError("PLAN_CHANGED", "The approved plan contents changed.")
    disc = plan["disc"]
    if (disc.get("medium") != "CD-R" or disc.get("session") != 1
            or not isinstance(disc.get("device"), str) or not re.fullmatch(r"disk[0-9]+", disc["device"])
            or not isinstance(disc.get("drive"), dict) or not isinstance(disc["drive"].get("model"), str)
            or any(type(disc.get(key)) is not int or disc[key] <= 0 for key in ("next_lba", "free_blocks"))
            or not isinstance(disc.get("tracks"), list) or not isinstance(disc.get("identity_sha256"), str)):
        raise CliError("INVALID_PLAN", "The plan does not contain a valid dedicated CD-R snapshot.")
    return plan


def _check_ready(plan_path, plan):
    if _load_ready(plan_path) != plan:
        raise CliError("PLAN_CHANGED", "The approved plan changed during confirmation.")
    disc = plan["disc"]
    source, _, previous, ranges = _verify_source(_require_same_disc(disc))
    try:
        files, directories = input_manifest(plan["inputs"], previous)
    except (CliError, JolietNameError, OSError) as error:
        raise CliError("INPUT_CHANGED", "One of the selected inputs changed after verification.") from error
    if files != plan["files"] or directories != plan["directories"]:
        raise CliError("INPUT_CHANGED", "The selected inputs changed after verification.")
    image = plan_path.parent / IMAGE_NAME
    expected = (plan["image_blocks"], plan["image_sha256"])
    if file_state(image, private=True) != (expected[0] * BLOCK, expected[1]):
        raise CliError("IMAGE_MISMATCH", "The approved image changed after verification.")
    if verify_append_image(image, disc["next_lba"], previous, ranges, _inputs(files), set(directories)) != expected:
        raise CliError("IMAGE_MISMATCH", "The image does not match the approved directory and hash.")
    if _budget(image, expected[0], source, disc) != plan["budget_blocks"]:
        raise CliError("PLAN_CHANGED", "The calculated session budget changed after verification.")
    return image


@contextmanager
def _drive_lock():
    root = _application_root()
    fd = os.open(root / "optical-drive.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CliError("LOCK_UNAVAILABLE", "The optical drive lock is not a private regular file.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise CliError("DEVICE_BUSY", "Another SameDisc write is active.") from error
        yield
    finally:
        os.close(fd)


def _ensure_one_usb_drive(disc):
    if (disc["drive"].get("bus") or "").lower() != "usb" or not re.fullmatch(r"disk[0-9]+", disc["device"]):
        raise CliError("DEVICE_UNAVAILABLE", "This version writes to one explicitly matched USB optical drive.")
    try:
        output = subprocess.check_output(["/usr/bin/drutil", "list"], timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise CliError("DEVICE_UNAVAILABLE", "macOS could not resolve the USB writer index.") from error
    lines = [line.split() for line in output.splitlines() if re.match(rb"\s*\d+\s", line)]
    model = disc["drive"].get("model", "") or ""
    if (len(lines) != 1 or lines[0][0] != b"1" or b"USB" not in lines[0] or not model
            or model.encode().split() != lines[0][2:2 + len(model.split())]):
        raise CliError("DEVICE_UNAVAILABLE", "macOS did not resolve the approved drive as USB writer 1.")


def _burn_image(image):
    return subprocess.run(["/usr/bin/drutil", "-drive", "usb", "-drive", "1", "burn", "-appendable",
                           "-noerase", "-verify", str(image)], capture_output=True, timeout=900)


def _attempt_path(plan):
    directory = _application_root() / "attempts"
    directory.mkdir(mode=0o700, exist_ok=True)
    private_workspace(directory)
    return directory / f"{plan['plan_id']}.json"


def _ensure_unused(plan):
    if os.path.lexists(_attempt_path(plan)):
        raise CliError("ATTEMPT_EXISTS", "A write was already attempted for this plan. Use verify --plan to check the disc.")


def _record_outcome(plan, write_reported):
    try:
        write_plan(_attempt_path(plan).with_suffix(".outcome.json"),
                   {"plan_id": plan["plan_id"], "tool_completed": write_reported}, durable=True)
    except (OSError, CliError):
        # The durable attempt claim is enough to prevent a second write. Readback can still settle the outcome.
        return


def append_once(plan_path, confirm):
    plan = _load_ready(plan_path)
    _ensure_unused(plan)
    _check_ready(plan_path, plan)
    if not confirm(_summary(plan_path, plan)):
        return {"status": "cancelled", "plan_path": str(plan_path), "plan_id": plan["plan_id"]}

    with _drive_lock():
        _ensure_unused(plan)
        image = _check_ready(plan_path, plan)
        disc = plan["disc"]
        _ensure_one_usb_drive(disc)
        try:
            subprocess.run(["/usr/sbin/diskutil", "unmountDisk", "/dev/" + disc["device"]],
                           capture_output=True, check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as error:
            raise CliError("UNMOUNT_FAILED", "macOS could not unmount the approved disc for writing.") from error
        _require_same_disc(disc)
        try:
            write_plan(_attempt_path(plan), {"plan_id": plan["plan_id"],
                                             "attempted_at": datetime.now(timezone.utc).isoformat()}, durable=True)
        except FileExistsError:
            _ensure_unused(plan)
            raise
        _require_same_disc(disc)
        if file_state(image, private=True) != (plan["image_blocks"] * BLOCK, plan["image_sha256"]):
            raise CliError("IMAGE_MISMATCH", "The approved image changed immediately before writing.")
        try:
            write_reported = _burn_image(image).returncode == 0
        except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
            write_reported = False
        _record_outcome(plan, write_reported)
        return _readback_status(plan_path, plan, write_reported=write_reported)


def _readback_status(plan_path, plan, *, write_reported):
    context = {"plan_path": str(plan_path), "plan_id": plan["plan_id"]}
    try:
        snapshot = current_cd()
    except DiscStatusError as error:
        status = "awaiting_readback" if write_reported else "write_unknown"
        return {**context, "status": status, "reason": error.reason}
    try:
        if binding(snapshot) == plan["disc"]:
            status = "awaiting_readback" if write_reported else "write_unknown"
            return {**context, "status": status, "reason": "SESSION_NOT_VISIBLE"}
        checked = verify_written(snapshot, plan["disc"], plan["image_blocks"], plan["image_sha256"])
    except (CliError, InvalidImage, OSError) as error:
        status = "verify_failed" if write_reported else "write_unknown"
        return {**context, "status": status, "reason": "READBACK_MISMATCH", "message": str(error)}
    return {**context, "status": "verified", **checked}


def verify_plan(plan_path):
    plan = _load_ready(plan_path)
    if not os.path.lexists(_attempt_path(plan)):
        raise CliError("NO_WRITE_ATTEMPT", "The plan has no recorded write to verify.")
    attempt = read_private_json(_attempt_path(plan))
    if not isinstance(attempt, dict) or attempt.get("plan_id") != plan["plan_id"]:
        raise CliError("INVALID_PLAN", "The write record does not match this plan.")
    outcome_path = _attempt_path(plan).with_suffix(".outcome.json")
    write_reported = False
    if os.path.lexists(outcome_path):
        write_reported = read_private_json(outcome_path) == {"plan_id": plan["plan_id"], "tool_completed": True}
    return _readback_status(plan_path, plan, write_reported=write_reported)

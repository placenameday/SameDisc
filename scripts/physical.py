"""One authorized write to a verified optical disc and independent readback."""

from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
import errno
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import termios
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic, sleep

from append_image import (
    build_append_image, build_initial_image, verify_append_image, verify_initial_files, verify_initial_image,
)
from cd_device import DVD_CAPACITIES, DVD_PLUS_LABELS, DiscStatusError, blank_disc, current_disc
from cli_plan import (
    SCHEMA_VERSION, SESSION_OVERHEAD, CliError, ensure_space, ensure_workspace_space, file_state, input_manifest,
    no_changes, payload_blocks, plan_digest, private_workspace, read_private_json,
    workspace_space_errors, write_plan,
)
from dedicated_cd import (
    ReadbackError, binding, hash_source_files, metadata_digest, prepare_data_source, prepare_source,
    readback_tracks, verify_written,
)
from iso9660 import BLOCK, InvalidImage
from joliet_names import DiscNameError, check_name
from progress_eta import ReadbackProgress
from session_image import APPEND_VOLUME_ID
from sessions import SESSIONS, make_source
from terminal_ui import ProgressLine
from udf import captured_volume_label, encode_name as encode_udf_name, is_udf_metadata
from udf_append import MIN_UDF_HEADER_BYTES, build_udf_append, verify_udf_append


IMAGE_NAME = "session.iso"
PLAN_KIND = "dedicated-cd-r"
FIRST_PLAN_KIND = "blank-test-cd-r"
DATA_PLAN_KIND = "data-cd-r"
FIRST_DATA_PLAN_KIND = "blank-data-cd-r"
FIRST_KINDS = (FIRST_PLAN_KIND, FIRST_DATA_PLAN_KIND)
PLAN_KINDS = (*FIRST_KINDS, PLAN_KIND, DATA_PLAN_KIND)
FIRST_VOLUME_ID = "SAMEDISC_A"
MEDIA_SETTLING = {"BLANK_DISC", "DEVICE_BUSY", "DEVICE_UNAVAILABLE", "NO_DISC", "NO_DRIVE", "UNRECOGNIZED_DISC"}
READBACK_GRACE_SECONDS = 20
# Conservative reserve for DVD-R, blank media and unfamiliar DVD+R geometry.
DVD_R_SESSION_RESERVE = 65_536
DVD_R_FIRST_BORDER_MIN_LBA = 0xFF00
DVD_PLUS_SESSION_GAP = 2048  # ECMA-349 Table 12: Closure and next Intro.
DVD_PLUS_KEEP_OPEN = 2048    # ECMA-349 section 23.2: minimum free after closure.
DVD_PLUS_TRACK_MARGIN = 512  # Recorded test tracks had up to 276 extra sectors.
DVD_PLUS_BUDGET_MODEL = "dvd-plus-r-append-v1"


def _verify_source(snapshot, *, fixture):
    try:
        return prepare_source(snapshot) if fixture else prepare_data_source(snapshot)
    except DiscStatusError:
        raise
    except ReadbackError as error:
        raise DiscStatusError("DISC_READ_FAILED", "The drive could not read the source disc.") from error
    except InvalidImage as error:
        if not fixture:
            raise CliError("UNVERIFIED_DATA_DISC", "The existing disc data could not be safely imported.") from error
        raise CliError("UNVERIFIED_TEST_DISC", "Use a dedicated disc with the known SameDisc session A fixture.") from error


def _require_same_disc(expected):
    try:
        if expected["session"] == 0:
            observed = blank_disc(allow_dvd_plus=True) if expected["medium"] == "DVD+R" else blank_disc()
            if observed == expected:
                return None
            raise CliError("DISC_CHANGED", "The blank disc or drive changed after planning.")
        snapshot = current_disc(allow_dvd_plus=True) if expected["medium"] == "DVD+R" else current_disc()
        if binding(snapshot) == expected:
            return snapshot
    except DiscStatusError:
        raise
    except InvalidImage as error:
        raise CliError("DISC_CHANGED", "The approved disc and drive could not be reidentified.") from error
    raise CliError("DISC_CHANGED", "The disc, drive or writable address changed after planning.")


def _inputs(files):
    return {target: (Path(file["path"]), file["sha256"]) for target, file in files.items()}


def _with_session_overhead(blocks, source, next_lba, medium="CD-R", *, legacy=False):
    previous_blocks = source.blocks if source is not None else 0
    previous_end = source.start + source.blocks if source is not None else 0
    if medium in DVD_CAPACITIES:
        # Account for 16-sector ECC padding and at least the last measured session gap.
        padded = (blocks + 15) // 16 * 16
        gap = next_lba - previous_end
        if medium == "DVD+R" and source is not None and not legacy:
            session_gap = DVD_PLUS_SESSION_GAP if gap == DVD_PLUS_SESSION_GAP else max(DVD_R_SESSION_RESERVE, gap)
            return padded + session_gap + DVD_PLUS_KEEP_OPEN + DVD_PLUS_TRACK_MARGIN
        if source is None:
            padded = max(padded, DVD_R_FIRST_BORDER_MIN_LBA)
        return padded + max(DVD_R_SESSION_RESERVE, gap)
    overhead = max(SESSION_OVERHEAD, next_lba - previous_end)
    return max(previous_blocks, blocks) + overhead


def _budget(image, blocks, source, disc, *, legacy=False):
    try:
        result = subprocess.run(["/usr/bin/drutil", "size", "-nodrive", str(image)],
                                capture_output=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise CliError("SIZE_UNAVAILABLE", "macOS could not size the approved image.") from error
    size = re.search(rb"Blocks needed:\s+(\d+)", result.stdout)
    if size is None or int(size[1]) < blocks:
        raise CliError("SIZE_UNAVAILABLE", "macOS returned no consistent image size.")
    args = (int(size[1]), source, disc["next_lba"], disc.get("medium", "CD-R"))
    budget = _with_session_overhead(*args)
    ensure_space(budget, disc["free_blocks"])
    if legacy:
        budget = _with_session_overhead(*args, legacy=True)
        ensure_space(budget, disc["free_blocks"])
    return budget


def _summary(plan_path, plan):
    disc = plan["disc"]
    kind = plan["kind"]
    labels = {FIRST_PLAN_KIND: "Blank test disc for SameDisc session A", PLAN_KIND: "SameDisc session A test fixture",
              FIRST_DATA_PLAN_KIND: "Blank data disc", DATA_PLAN_KIND: "Open data disc"}
    label = labels[kind]
    if disc["medium"] in DVD_CAPACITIES:
        label += " (experimental)"
    result = {"status": "ready", "plan_path": str(plan_path), "plan_id": plan["plan_id"],
            "drive": disc["drive"]["model"], "device": disc["device"], "medium": disc["medium"],
            "disc": label,
            "source_session": disc["session"],
            "target_session": disc["session"] + 1, "target_lba": disc["next_lba"],
            "free_blocks": disc["free_blocks"], "budget_blocks": plan["budget_blocks"],
            "image_blocks": plan["image_blocks"], "image_sha256": plan["image_sha256"],
            "new_files": len(SESSIONS[0]) if kind == FIRST_PLAN_KIND else len(plan["files"]),
            "new_directories": plan.get("new_directories", 0), "skipped_files": len(plan.get("skipped_files", {})),
            "retained_files": plan.get("retained_files", 0 if kind in FIRST_KINDS else None),
            "keep_open": True, "volume_label": plan.get("volume_label", FIRST_VOLUME_ID if kind == FIRST_PLAN_KIND else APPEND_VOLUME_ID)}
    if "filesystem" in plan:
        result["filesystem"] = plan["filesystem"]
    return result


def _application_root():
    root = Path.home() / "Library" / "Application Support" / "SameDisc"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_workspace(root)
    return root


def _minimum_workspace_bytes(files, *, udf=False):
    payload_bytes = sum(file["bytes"] for file in files.values())
    if udf:
        # UDF copies payload directly into a sparse image.
        return payload_bytes + MIN_UDF_HEADER_BYTES
    # ISO keeps a staged copy and an image with sector-rounded data and at
    # least three volume descriptor sectors (primary, Joliet and terminator).
    return payload_bytes + (payload_blocks(files) + 3) * BLOCK


def _check_workspace(files, *, udf=False):
    with workspace_space_errors():
        ensure_workspace_space(_application_root(), _minimum_workspace_bytes(files, udf=udf))


@contextmanager
def _planning_workspace(medium, required):
    with workspace_space_errors():
        root = _application_root()
        ensure_workspace_space(root, required)
        workspace = Path(mkdtemp(dir=root, prefix=medium.lower() + "-"))
        try:
            yield workspace
        except BaseException:
            shutil.rmtree(workspace)
            raise


def _disc_inputs(paths, previous, disc, *, check_component=check_name, source=None, snapshot=None, udf=False):
    def check_capacity(blocks):
        required = _with_session_overhead(blocks, source, disc["next_lba"], disc["medium"])
        ensure_space(required, disc["free_blocks"])

    return input_manifest(paths, previous, check_component=check_component, check_capacity=check_capacity,
                          hash_original=lambda entries: hash_source_files(snapshot, source, entries),
                          check_workspace=lambda files: _check_workspace(files, udf=udf))


def _current_disc_with_dvd_plus():
    try:
        return current_disc()
    except DiscStatusError as error:
        if error.reason != "UNSUPPORTED_MEDIA" or error.medium not in DVD_PLUS_LABELS:
            raise
        snapshot = current_disc(allow_dvd_plus=True)
        if snapshot[0]["medium"] != "DVD+R":
            raise DiscStatusError("DISC_CHANGED", "The medium changed while checking the DVD+ profile.")
        return snapshot


def prepare_plan(paths, *, snapshot=None, fixture=True):
    if snapshot is None:
        snapshot = _current_disc_with_dvd_plus()
    medium = snapshot[0]["medium"]
    source, metadata, previous, ranges = _verify_source(snapshot, fixture=fixture)
    disc = binding(snapshot)
    inputs = [os.path.abspath(path) for path in paths]
    is_udf = is_udf_metadata(metadata, source.start)
    check_component = encode_udf_name if is_udf else check_name
    files, directories, skipped = _disc_inputs(inputs, previous, disc, check_component=check_component,
                                               source=source, snapshot=snapshot, udf=is_udf)
    new_directories = set(directories) - previous.keys()
    if not (files or new_directories):
        _require_same_disc(disc)
        return no_changes(skipped)
    with _planning_workspace(medium, _minimum_workspace_bytes(files, udf=is_udf)) as workspace:
        image = workspace / IMAGE_NAME
        if is_udf:
            def check_capacity(count):
                ensure_space(_with_session_overhead(count, source, disc["next_lba"], medium), disc["free_blocks"])

            blocks, digest = build_udf_append(image, metadata, source, disc["next_lba"], previous, ranges,
                                              _inputs(files), new_directories, check_capacity=check_capacity)
        else:
            blocks, digest = build_append_image(image, metadata, source, disc["next_lba"], previous, ranges,
                                                _inputs(files), new_directories)
        budget = _budget(image, blocks, source, disc)
        _require_same_disc(disc)
        plan = {"schema_version": SCHEMA_VERSION, "workspace_id": workspace.name,
                "kind": PLAN_KIND if fixture else DATA_PLAN_KIND,
                "disc": disc, "inputs": inputs, "files": files, "directories": directories,
                "new_directories": len(new_directories),
                "retained_files": sum(not entry.directory for entry in previous.values()),
                "budget_blocks": budget, "image_blocks": blocks, "image_sha256": digest}
        if skipped:
            plan["skipped_files"] = skipped
        if medium in DVD_CAPACITIES:
            plan["source_metadata_sha256"] = metadata_digest(metadata)
        if medium == "DVD+R":
            plan["capacity_model"] = DVD_PLUS_BUDGET_MODEL
        if is_udf:
            plan.update(filesystem="UDF", volume_label=captured_volume_label(metadata, source.start))
        plan["plan_id"] = plan_digest(plan)
        plan_path = workspace / "ready.json"
        write_plan(plan_path, plan, durable=True)
        return _summary(plan_path, plan)


def prepare_first_plan(paths=None):
    try:
        disc = blank_disc()
    except DiscStatusError as error:
        if paths is not None or error.reason != "UNSUPPORTED_MEDIA" or error.medium not in DVD_PLUS_LABELS:
            raise
        disc = blank_disc(allow_dvd_plus=True)
        if disc["medium"] != "DVD+R":
            raise DiscStatusError("DISC_CHANGED", "The medium changed while checking the DVD+ profile.")
    medium = disc["medium"]
    inputs = [] if paths is None else [os.path.abspath(path) for path in paths]
    files, directories, _ = ({}, [], {}) if paths is None else _disc_inputs(inputs, {}, disc)
    required = _minimum_workspace_bytes(files)
    if paths is None:
        fixture_files = {path: {"bytes": len(data)} for path, data in SESSIONS[0].items()}
        required = _minimum_workspace_bytes(fixture_files) + sum(file["bytes"] for file in fixture_files.values())
    with _planning_workspace(medium, required) as workspace:
        image = workspace / IMAGE_NAME
        if paths is None:
            with TemporaryDirectory(dir=workspace) as staging:
                source = Path(staging) / "fixture-source"
                make_source(source, SESSIONS[0])
                additions = {path: (source / path, sha256(data).hexdigest()) for path, data in SESSIONS[0].items()}
                blocks, digest = build_initial_image(image, additions, set(), volume_id=FIRST_VOLUME_ID)
        else:
            blocks, digest = build_initial_image(image, _inputs(files), set(directories), volume_id=APPEND_VOLUME_ID)
        budget = _budget(image, blocks, None, disc)
        _require_same_disc(disc)
        plan = {"schema_version": SCHEMA_VERSION, "workspace_id": workspace.name,
                "kind": FIRST_PLAN_KIND if paths is None else FIRST_DATA_PLAN_KIND,
                "disc": disc, "inputs": inputs, "files": files, "directories": directories, "budget_blocks": budget,
                "new_directories": len(directories),
                "image_blocks": blocks, "image_sha256": digest}
        plan["plan_id"] = plan_digest(plan)
        path = workspace / "ready.json"
        write_plan(path, plan, durable=True)
        return _summary(path, plan)


def prepare_selected(paths):
    try:
        snapshot = _current_disc_with_dvd_plus()
    except DiscStatusError as error:
        if error.reason != "BLANK_DISC" or error.medium == "DVD+R":
            raise
        return prepare_first_plan(paths)
    return prepare_plan(paths, snapshot=snapshot, fixture=False)


def burn_selected(paths, confirm, *, preparing=None):
    with preparing if preparing is not None else nullcontext():
        prepared = prepare_selected(paths)
    if prepared.get("status") == "no_changes":
        return prepared
    path = Path(prepared["plan_path"])
    with ProgressLine(sys.stderr) as progress:
        try:
            result = append_once(path, confirm, progress=progress, wait_for_disc=True)
        except (KeyboardInterrupt, CliError, InvalidImage, OSError, subprocess.SubprocessError):
            _discard_unstarted(path, prepared)
            raise
        if result["status"] in ("cancelled", "rejected", "not_written") and _discard_unstarted(path, prepared):
            result.pop("plan_path")
        return result


def _is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _load_ready(path):
    plan = read_private_json(path)
    if (not isinstance(plan, dict) or type(plan.get("schema_version")) is not int or plan["schema_version"] != SCHEMA_VERSION
            or plan.get("kind") not in PLAN_KINDS or plan.get("workspace_id") != path.parent.name
            or not isinstance(plan.get("disc"), dict) or not isinstance(plan.get("files"), dict)
            or not isinstance(plan.get("directories"), list) or not isinstance(plan.get("inputs"), list)
            or any(not isinstance(item, str) or "\0" in item or not os.path.isabs(item)
                                         for item in plan["inputs"])
            or not _is_sha256(plan.get("image_sha256"))
            or any(type(plan.get(key)) is not int or plan[key] <= 0 for key in ("image_blocks", "budget_blocks"))):
        raise CliError("INVALID_PLAN", "Use a verified optical disc write plan.")
    if plan.get("plan_id") != plan_digest(plan):
        raise CliError("PLAN_CHANGED", "The approved plan contents changed.")
    if "retained_files" in plan and (type(plan["retained_files"]) is not int or plan["retained_files"] < 0):
        raise CliError("INVALID_PLAN", "The retained file count is invalid.")
    skipped = plan.get("skipped_files", {})
    if (not isinstance(skipped, dict)
            or any(not isinstance(file, dict) or not _is_sha256(file.get("sha256")) for file in skipped.values())
            or ("new_directories" in plan and (type(plan["new_directories"]) is not int
                                               or not 0 <= plan["new_directories"] <= len(plan["directories"])))):
        raise CliError("INVALID_PLAN", "The incremental selection counts are invalid.")
    disc = plan["disc"]
    medium = disc.get("medium")
    if "capacity_model" in plan and (plan["capacity_model"] != DVD_PLUS_BUDGET_MODEL
                                      or medium != "DVD+R" or plan["kind"] in FIRST_KINDS):
        raise CliError("INVALID_PLAN", "This plan uses an unknown capacity calculation.")
    if (medium not in ("CD-R", *DVD_CAPACITIES) or (medium == "DVD+R" and plan["kind"] == FIRST_DATA_PLAN_KIND)
            or type(disc.get("session")) is not int
            or not isinstance(disc.get("device"), str) or not re.fullmatch(r"disk[0-9]+", disc["device"])
            or not isinstance(disc.get("drive"), dict) or not isinstance(disc["drive"].get("model"), str)
            or type(disc.get("free_blocks")) is not int or disc["free_blocks"] <= 0
            or type(disc.get("next_lba")) is not int):
        raise CliError("INVALID_PLAN", "The plan does not contain a valid optical disc snapshot.")
    dvd = medium in DVD_CAPACITIES
    if dvd and not _is_sha256(disc.get("insertion_sha256")):
        raise CliError("INVALID_PLAN", "The DVD plan has no verified insertion binding.")
    if plan["kind"] in FIRST_KINDS:
        insertion = disc.get("insertion_sha256")
        if disc["session"] != 0 or disc["next_lba"] != 0 or not _is_sha256(insertion):
            raise CliError("INVALID_PLAN", "The plan does not match a blank test disc.")
        if plan["kind"] == FIRST_PLAN_KIND and (plan["inputs"] or plan["files"] or plan["directories"]):
            raise CliError("INVALID_PLAN", "The built-in session plan must use its original test files.")
    elif (disc["session"] < 1 or (plan["kind"] == PLAN_KIND and medium != "DVD+R" and disc["session"] != 1)
          or disc["next_lba"] <= 0
          or not isinstance(disc.get("tracks"), list)
          or (not _is_sha256(disc.get("identity_sha256")) and not (dvd and disc.get("identity_sha256") is None))):
        raise CliError("INVALID_PLAN", "The plan does not match a recorded disc.")
    source_digest = plan.get("source_metadata_sha256")
    if dvd and plan["kind"] not in FIRST_KINDS:
        if not _is_sha256(source_digest):
            raise CliError("INVALID_PLAN", "The DVD plan has no verified source directory digest.")
    elif source_digest is not None:
        raise CliError("INVALID_PLAN", "This plan cannot specify a DVD source directory digest.")
    if "filesystem" in plan or "volume_label" in plan:
        if (plan.get("filesystem") != "UDF" or medium != "DVD+R" or plan["kind"] in FIRST_KINDS
                or not isinstance(plan.get("volume_label"), str) or not plan["volume_label"].isprintable()):
            raise CliError("INVALID_PLAN", "Use a verified UDF DVD+R append plan.")
    if plan["kind"] != FIRST_PLAN_KIND and (not plan["inputs"] or not (plan["files"] or plan["directories"])):
        raise CliError("INVALID_PLAN", "The plan contains no selected files or directories.")
    return plan


def _check_ready(plan_path, plan):
    if _load_ready(plan_path) != plan:
        raise CliError("PLAN_CHANGED", "The approved plan changed during confirmation.")
    disc = plan["disc"]
    snapshot = _require_same_disc(disc)
    image = plan_path.parent / IMAGE_NAME
    expected = (plan["image_blocks"], plan["image_sha256"])
    if file_state(image, private=True) != (expected[0] * BLOCK, expected[1]):
        raise CliError("IMAGE_MISMATCH", "The approved image changed after verification.")
    source, previous, ranges = None, {}, []
    if plan["kind"] not in FIRST_KINDS:
        source, metadata, previous, ranges = _verify_source(snapshot, fixture=plan["kind"] == PLAN_KIND)
        if "retained_files" in plan and plan["retained_files"] != sum(not entry.directory for entry in previous.values()):
            raise CliError("DISC_CHANGED", "The original directory count changed after planning.")
        if disc["medium"] in DVD_CAPACITIES and metadata_digest(metadata) != plan["source_metadata_sha256"]:
            raise CliError("DISC_CHANGED", "The source DVD directory changed after planning.")
        if is_udf_metadata(metadata, source.start) != (plan.get("filesystem") == "UDF"):
            raise CliError("DISC_CHANGED", "The source filesystem does not match the append plan.")
    if plan["kind"] == FIRST_PLAN_KIND:
        verified = verify_initial_image(image, SESSIONS[0], FIRST_VOLUME_ID)
    else:
        approved_skipped = plan.get("skipped_files", {})

        def hash_original(entries):
            hashes = hash_source_files(snapshot, source, entries)
            if any(hashes[path] != approved_skipped[path]["sha256"] for path in hashes.keys() & approved_skipped.keys()):
                raise DiscStatusError("DISC_CHANGED", "An existing file on the disc changed after planning.")
            return hashes

        check_component = encode_udf_name if plan.get("filesystem") == "UDF" else check_name
        try:
            files, directories, skipped = input_manifest(plan["inputs"], previous, check_component=check_component,
                                                          hash_original=hash_original)
        except (CliError, DiscNameError, OSError) as error:
            raise CliError("INPUT_CHANGED", "One of the selected inputs changed after verification.") from error
        new_directories = set(directories) - previous.keys()
        if (files != plan["files"] or directories != plan["directories"] or skipped != approved_skipped
                or len(new_directories) != plan.get("new_directories", len(new_directories))):
            raise CliError("INPUT_CHANGED", "The selected inputs changed after verification.")
        if not (files or new_directories):
            raise CliError("INVALID_PLAN", "The append plan has no new files or directories.")
        if source is None:
            verified = verify_initial_files(image, _inputs(files), set(directories), APPEND_VOLUME_ID)
        elif plan.get("filesystem") == "UDF":
            if plan["volume_label"] != captured_volume_label(metadata, source.start):
                raise CliError("PLAN_CHANGED", "The approved UDF volume label differs from the source.")
            verified = verify_udf_append(image, disc["next_lba"], previous, ranges, _inputs(files), new_directories,
                                         expected_volume=plan["volume_label"])
        else:
            verified = verify_append_image(image, disc["next_lba"], previous, ranges, _inputs(files), new_directories)
    if verified != expected:
        raise CliError("IMAGE_MISMATCH", "The image does not match the approved directory and hash.")
    if disc["medium"] == "DVD+R" and source is not None and "capacity_model" not in plan:
        budget = _budget(image, expected[0], source, disc, legacy=True)
    else:
        budget = _budget(image, expected[0], source, disc)
    if budget != plan["budget_blocks"]:
        raise CliError("PLAN_CHANGED", "The calculated session budget changed after verification.")
    return image


@contextmanager
def _drive_lock(*, shared=False):
    root = _application_root()
    fd = os.open(root / "optical-drive.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CliError("LOCK_UNAVAILABLE", "The optical drive lock is not a private regular file.")
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise CliError("DEVICE_BUSY", "Another SameDisc write is active.") from error
        yield fd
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


@contextmanager
def _ignore_terminal_interrupts():
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


WRITING_DATA = "Writing data"
NATIVE_STAGES = (
    (rb"Preparing(?: track \d+)?\s*\.\.\.", "Preparing the drive"),
    (rb"Writing(?: track \d+)?\s*\.\.\.", WRITING_DATA),
    (rb"Closing\.\.\.(?: \(this might take a while\))?", "Finishing the current session"),
    (rb"Verifying\.\.\.", "Drive verification"),
    (rb"Finishing up\.\.\.", "Finishing the session"),
)
NATIVE_PERCENT = re.compile(rb"(?:\[[ #*=<>.:-]*\]\s*)?(\d{1,3})\s*%")


def _writer_frames(line, chunk):
    # drutil updates the visible line in place, including backspace-space-backspace erasures.
    for part in re.split(rb"([\r\n\x08])", chunk):
        if part == b"\x08":
            del line[-1:]
        elif part in (b"\r", b"\n"):
            yield line.strip()
            line.clear()
        else:
            line.extend(part)
            del line[256:]
    yield line.strip()


def _writer_update(frame):
    for pattern, label in NATIVE_STAGES:
        match = re.match(pattern, frame)
        if match:
            suffix = frame[match.end():].strip()
            if suffix in (b"", b"done."):
                return label, None
            if percent := NATIVE_PERCENT.fullmatch(suffix):
                return label, int(percent[1])
    percent = NATIVE_PERCENT.fullmatch(frame)
    return None, int(percent[1]) if percent else None


def _watch_writer(stream, progress):
    stage = "Writing"
    percent = None
    line = bytearray()
    while chunk := os.read(stream.fileno(), 4096):
        for frame in _writer_frames(line, chunk):
            previous = stage, percent
            label, value = _writer_update(frame)
            if label and label != stage:
                stage, percent = label, None
            if value is not None and value <= 100 and (percent is None or value > percent):
                percent = value
            if (stage, percent) != previous:
                progress.show(stage, percent)


# Popen creates the isolated session. The launcher gives it a private /dev/tty, then replaces itself.
# drutil queries that terminal for its display width and still writes progress to stdout.
ATTACH_WRITER_TERMINAL = """
import fcntl, os, signal, sys, termios

terminal = int(sys.argv[1])
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
try:
    fcntl.ioctl(terminal, termios.TIOCSCTTY, 0)
except OSError:
    pass
finally:
    os.close(terminal)
os.execv(sys.argv[2], sys.argv[2:])
"""


def _burn_image(image, lock_fd, progress):
    progress.show("Writing")
    command = ["/usr/bin/drutil", "-drive", "usb", "-drive", "1", "burn", "-appendable",
               "-noerase", "-verify", "-mount", str(image)]
    descriptors = (lock_fd,)
    # Keep the writer detached from the user's terminal. A missing private terminal only costs progress.
    with _ignore_terminal_interrupts(), ExitStack() as terminal:
        if progress.live:
            try:
                master, slave = os.openpty()
                terminal.callback(os.close, master)
                terminal.callback(os.close, slave)
                termios.tcsetwinsize(slave, (24, 80))
            except OSError:
                pass
            else:
                command = [sys.executable, "-I", "-S", "-c", ATTACH_WRITER_TERMINAL, str(slave), *command]
                descriptors += (slave,)
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, start_new_session=True, pass_fds=descriptors) as writer:
            try:
                _watch_writer(writer.stdout, progress)
            except OSError:
                writer.communicate()
        return writer


def _attempt_path(plan):
    directory = _application_root() / "attempts"
    directory.mkdir(mode=0o700, exist_ok=True)
    private_workspace(directory)
    return directory / f"{plan['plan_id']}.json"


def _ensure_unused(plan):
    if os.path.lexists(_attempt_path(plan)):
        raise CliError("ATTEMPT_EXISTS", "A write was already attempted for this plan. Use verify --plan to check the disc.")


def _discard_unstarted(plan_path, plan):
    """Remove a plan owned by this invocation only if no write has claimed it."""
    try:
        with _drive_lock():
            _ensure_unused(plan)
            shutil.rmtree(plan_path.parent)
    except (OSError, CliError):
        return False
    return True


def _record_outcome(plan, *, burn_started, native_exit=None, reason=None, mount_recovery=None):
    try:
        write_plan(_attempt_path(plan).with_suffix(".outcome.json"),
                   {"plan_id": plan["plan_id"], "burn_started": burn_started,
                    "native_exit": native_exit, "reason": reason, "mount_recovery": mount_recovery}, durable=True)
    except (OSError, CliError):
        # The durable attempt claim is enough to prevent a second write. Readback can still settle the outcome.
        return


def _progress_scope(existing):
    return ProgressLine(sys.stderr) if existing is None else nullcontext(existing)


def append_once(plan_path, confirm, *, progress=None, wait_for_disc=False):
    from write_worker import run_confirmed

    plan = _load_ready(plan_path)
    _ensure_unused(plan)
    _check_ready(plan_path, plan)
    summary = _summary(plan_path, plan)
    summary["selected_names"] = [Path(path).name for path in plan["inputs"]]
    if not confirm(summary):
        return {"status": "cancelled", "plan_path": str(plan_path), "plan_id": plan["plan_id"]}

    with _progress_scope(progress) as display:
        result = run_confirmed(plan_path, plan, display, wait_for_disc=wait_for_disc)
    if summary["skipped_files"]:
        result["skipped_files"] = summary["skipped_files"]
    return result


def _write_confirmed(plan_path, plan, lock_fd, display, *, wait_for_disc):
    _ensure_unused(plan)
    display.show("Checking the disc and image")
    image = _check_ready(plan_path, plan)
    disc = plan["disc"]
    display.show("Preparing the drive")
    _ensure_one_usb_drive(disc)
    unmounted = plan["kind"] not in FIRST_KINDS
    if unmounted:
        try:
            subprocess.run(["/usr/sbin/diskutil", "unmountDisk", "/dev/" + disc["device"]],
                           capture_output=True, check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as error:
            raise CliError("UNMOUNT_FAILED", "macOS could not unmount the approved disc for writing.") from error
    try:
        _require_same_disc(disc)
    except (CliError, InvalidImage, OSError) as error:
        if not unmounted:
            raise
        return _prewrite_failure(plan_path, plan, error, unmounted=True)
    result = _attempt_write(image, plan_path, plan, lock_fd, display, unmounted=unmounted)
    if wait_for_disc and result["status"] == "awaiting_readback":
        display.show("Waiting for disc")
        deadline = monotonic() + READBACK_GRACE_SECONDS
        while result["status"] == "awaiting_readback" and monotonic() < deadline:
            sleep(2)
            result = _readback_status(plan_path, plan, native_exit=result["native_exit"],
                                      write_reason=result["write_reason"], progress=display)
    return result


def _prewrite_failure(plan_path, plan, error, *, unmounted, claimed=False):
    reason = getattr(error, "reason", None)
    if reason is None:
        reason = "WORKSPACE_FULL" if isinstance(error, OSError) and error.errno == errno.ENOSPC else "IMAGE_UNAVAILABLE"
    result = {"status": "not_written", "reason": reason, "plan_path": str(plan_path), "plan_id": plan["plan_id"]}
    if unmounted:
        disc = plan["disc"]
        try:
            _require_same_disc(disc)
        except (CliError, InvalidImage, OSError):
            result["mount_recovery"] = "disc_unconfirmed"
        else:
            try:
                subprocess.run(["/usr/sbin/diskutil", "mountDisk", "/dev/" + disc["device"]],
                               capture_output=True, check=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                result["mount_recovery"] = "failed"
            else:
                result["mount_recovery"] = "restored"
    if claimed:
        _record_outcome(plan, burn_started=False, reason=reason, mount_recovery=result.get("mount_recovery"))
    return result


def _attempt_write(image, plan_path, plan, lock_fd, progress, *, unmounted=False):
    try:
        write_plan(_attempt_path(plan), {"plan_id": plan["plan_id"],
                                         "attempted_at": datetime.now(timezone.utc).isoformat()}, durable=True)
    except FileExistsError:
        error = CliError("ATTEMPT_EXISTS", "A write was already attempted for this plan. Use verify --plan to check the disc.")
        return _prewrite_failure(plan_path, plan, error, unmounted=unmounted)
    except (CliError, OSError) as error:
        return _prewrite_failure(plan_path, plan, error, unmounted=unmounted)
    try:
        _require_same_disc(plan["disc"])
        if file_state(image, private=True) != (plan["image_blocks"] * BLOCK, plan["image_sha256"]):
            raise CliError("IMAGE_MISMATCH", "The approved image changed immediately before writing.")
    except (CliError, InvalidImage, OSError) as error:
        return _prewrite_failure(plan_path, plan, error, unmounted=unmounted, claimed=True)
    try:
        native_exit = _burn_image(image, lock_fd, progress).returncode
    except (OSError, subprocess.SubprocessError):
        native_exit = None
    reason = "WRITE_RESULT_UNAVAILABLE" if native_exit is None else "NATIVE_WRITE_FAILED" if native_exit else None
    _record_outcome(plan, burn_started=True, native_exit=native_exit, reason=reason)
    return _readback_status(plan_path, plan, native_exit=native_exit, write_reason=reason, progress=progress)


def _readback_status(plan_path, plan, *, native_exit, write_reason, progress, historical=False):
    write_reported = native_exit == 0
    expected = plan["disc"]
    context = {"plan_path": str(plan_path), "plan_id": plan["plan_id"], "native_exit": native_exit,
               "write_reason": write_reason}
    last_progress = None
    last_percent = 0

    def read_progress(done, total):
        nonlocal last_progress, last_percent
        percent = done * 100 // total
        now = monotonic()
        if percent > last_percent and (done == total or last_progress is None or now - last_progress >= 1):
            progress.show("Reading back", percent)
            last_progress = now
            last_percent = percent

    try:
        options = {"allow_dvd_plus": True} if expected["medium"] == "DVD+R" else {}
        if historical:
            options["allow_read_only"] = True
        snapshot = current_disc(**options)
    except DiscStatusError as error:
        status = ("write_unknown" if not write_reported else
                  "awaiting_readback" if error.reason in MEDIA_SETTLING else "verify_failed")
        return {**context, "status": status, "reason": error.reason}
    try:
        _, later = readback_tracks(snapshot, expected, historical=historical)
        if not later:
            status = "awaiting_readback" if write_reported else "write_unknown"
            return {**context, "status": status, "reason": "SESSION_NOT_VISIBLE"}
        progress.show("Reading back", 0)
        checked = verify_written(snapshot, expected, plan["image_blocks"], plan["image_sha256"],
                                 check_fixture=plan["kind"] in (PLAN_KIND, FIRST_PLAN_KIND),
                                 source_metadata_sha256=plan.get("source_metadata_sha256"),
                                 progress=read_progress, checking_directory=lambda: progress.show("Checking the directory"),
                                 historical=historical, filesystem=plan.get("filesystem"))
    except (CliError, InvalidImage, OSError) as error:
        status = "verify_failed" if write_reported else "write_unknown"
        reason = (error.reason if isinstance(error, (CliError, DiscStatusError, ReadbackError)) else
                  "READBACK_FAILED" if isinstance(error, OSError) else "READBACK_MISMATCH")
        return {**context, "status": status, "reason": reason}
    result = {**context, "status": "verified", "medium": expected["medium"], **checked}
    try:
        (plan_path.parent / IMAGE_NAME).unlink(missing_ok=True)
    except OSError:
        result["image_cleanup_pending"] = True
    return result


def verify_plan(plan_path, *, progress=None):
    from write_worker import record_verified_readback

    plan = _load_ready(plan_path)
    if not os.path.lexists(_attempt_path(plan)):
        raise CliError("NO_WRITE_ATTEMPT", "The plan has no recorded write to verify.")
    attempt = read_private_json(_attempt_path(plan))
    if not isinstance(attempt, dict) or attempt.get("plan_id") != plan["plan_id"]:
        raise CliError("INVALID_PLAN", "The write record does not match this plan.")
    context = {"plan_path": str(plan_path), "plan_id": plan["plan_id"]}
    try:
        with _drive_lock(shared=True), _progress_scope(progress) as display:
            outcome_path = _attempt_path(plan).with_suffix(".outcome.json")
            outcome = read_private_json(outcome_path) if os.path.lexists(outcome_path) else {}
            if not isinstance(outcome, dict) or (outcome and outcome.get("plan_id") != plan["plan_id"]):
                raise CliError("INVALID_PLAN", "The recorded outcome does not match this plan.")
            if outcome.get("burn_started") is False:
                result = {**context, "status": "not_written", "reason": outcome.get("reason")}
                if outcome.get("mount_recovery"):
                    result["mount_recovery"] = outcome["mount_recovery"]
                return result
            native_exit = 0 if outcome.get("tool_completed") is True else outcome.get("native_exit")
            if native_exit is not None and type(native_exit) is not int:
                raise CliError("INVALID_PLAN", "The recorded native write result is invalid.")
            result = _readback_status(plan_path, plan, native_exit=native_exit, write_reason=outcome.get("reason"),
                                      progress=ReadbackProgress(display), historical=True)
            if result["status"] == "verified":
                try:
                    record_verified_readback(result)
                except (OSError, CliError):
                    result["status_update_pending"] = True
                display.complete()
            return result
    except CliError as error:
        if error.reason != "DEVICE_BUSY":
            raise
        return {**context, "status": "write_in_progress", "reason": "DEVICE_BUSY"}

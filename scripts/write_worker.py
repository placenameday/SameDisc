"""Keep an approved disc write and its readback independent of the terminal."""

import errno
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import signal
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from xml.etree.ElementTree import ParseError

from cd_device import DiscStatusError
from cli_plan import CliError, read_private_json
from iso9660 import InvalidImage
from joliet_names import JolietNameError
import physical
from progress_eta import WriteEstimate, WriteTimingHistory, remaining_seconds


WORKER_ENTRY = """
import sys
sys.path[:0] = filter(None, sys.argv[1:3])
from write_worker import worker_main
raise SystemExit(worker_main(*sys.argv[3:]))
"""

# The ranges represent completed work. Reserve 100% for the verified result.
WRITE_STAGES = {
    "Preparing to write": ("Checking", 0, 0),
    "Checking the disc and image": ("Checking", 0, 0),
    "Preparing the drive": ("Preparing", 5, 10),
    "Writing": ("Writing", 10, 80),
    physical.WRITING_DATA: ("Writing", 10, 80),
    "Finishing the current session": ("Closing session", 80, 85),
    "Drive verification": ("Drive check", 85, 89),
    "Finishing the session": ("Finalizing", 89, 90),
    "Waiting for disc": ("Waiting for disc", 90, 90),
    "Reading back": ("Reading back", 90, 99),
    "Checking the directory": ("Checking disc", 99, 99),
}


def _write_position(phase, percent):
    label, start, end = WRITE_STAGES.get(phase, ("Working", 0, 0))
    fraction = max(0, min(100, percent or 0))
    return label, start + (end - start) * fraction // 100


def _save(path, state, *, durable=False):
    with NamedTemporaryFile(dir=path.parent, prefix=".write-", mode="w", encoding="utf-8", delete=False) as temp:
        staged = Path(temp.name)
        try:
            json.dump(state, temp, ensure_ascii=False)
            temp.flush()
            if durable:
                os.fsync(temp.fileno())
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def _state_path(context):
    return physical._attempt_path(context).with_suffix(".status.json")


def _running(context, phase, percent, started_at, estimate=None):
    return {**context, "status": "write_in_progress", "reason": "DEVICE_BUSY", "phase": phase, "percent": percent,
            "started_at": started_at, "estimate": estimate}


def _history(path, plan):
    disc = plan["disc"]
    drive = disc.get("drive", {})
    comparable = [disc.get("medium"), disc.get("session", 0) == 0,
                  drive.get("vendor"), drive.get("model"), drive.get("firmware"), drive.get("bus")]
    key = sha256(json.dumps(comparable).encode("ascii")).hexdigest()
    try:
        records = read_private_json(path)
    except (CliError, OSError):
        records = []
    return key, WriteTimingHistory(records)


def _elapsed(started_at):
    return max(0, int(monotonic() - started_at))


def _incomplete(context):
    started = physical._attempt_path(context).exists()
    return {**context, "status": "write_unknown" if started else "not_written",
            "reason": "WRITE_WORKER_STOPPED"}


def latest_write():
    try:
        context = read_private_json(physical._application_root() / "last-write.json")
    except FileNotFoundError:
        return {"status": "no_write"}
    if (not isinstance(context, dict) or not physical._is_sha256(context.get("plan_id"))
            or not isinstance(context.get("plan_path"), str)):
        raise CliError("INVALID_PLAN", "The last write record is invalid.")
    state_path = _state_path(context)
    state = read_private_json(state_path)
    if state["status"] == "write_in_progress":
        try:
            with physical._drive_lock(shared=True):
                state = read_private_json(state_path)
                if state["status"] == "write_in_progress":
                    return _incomplete(context)
        except CliError as error:
            if error.reason != "DEVICE_BUSY":
                raise
    if state["status"] == "write_in_progress":
        if "started_at" in state:
            state["elapsed_seconds"] = _elapsed(state.pop("started_at"))
            state["remaining_seconds"] = remaining_seconds(state.pop("estimate", None), monotonic())
        else:
            # A previous build may still be writing with a phase-local percentage.
            phase, percent = _write_position(state["phase"].partition(" · ")[0], state["percent"])
            state = {**context, "status": "write_in_progress", "reason": "DEVICE_BUSY",
                     "phase": phase, "percent": percent, "remaining_seconds": None}
    return state


def record_verified_readback(result):
    """Publish a manual readback result for this write without changing last-write.json."""
    path = _state_path(result)
    try:
        previous = read_private_json(path)
    except FileNotFoundError:
        previous = {}
    state = {**result, "percent": 100, "remaining_seconds": 0}
    if isinstance(previous, dict) and previous.get("plan_id") == result["plan_id"]:
        if previous.get("status") == "verified":
            return
        if isinstance(previous.get("plan_path"), str):
            state["plan_path"] = previous["plan_path"]
    _save(path, state, durable=True)


class WriteProgress:
    live = True

    def __init__(self, publish):
        self.publish = publish
        self.last_update = None
        self.percent = 0
        self.estimator = WriteEstimate()

    def show(self, message, percent=None):
        phase, position = _write_position(message, percent)
        self.percent = max(self.percent, position)
        estimate = self.estimator.observe(phase, percent, monotonic())
        update = phase, self.percent, estimate
        if update != self.last_update:
            try:
                self.publish(*update)
            except OSError:
                # Losing progress output must never interrupt a write.
                return
            self.last_update = update


def _start(plan_path, plan_id, lock_fd, wait_for_disc):
    runtime = Path(__file__).absolute().parent
    fixtures = str(runtime.parent / "fixtures") if runtime.is_dir() else ""
    read_end, write_end = os.pipe()
    try:
        with os.fdopen(write_end, "wb") as grant:
            grant.write(plan_id.encode("ascii"))
        return subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", WORKER_ENTRY, str(runtime), fixtures,
             str(plan_path), str(lock_fd), str(read_end), str(int(wait_for_disc))],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, pass_fds=(lock_fd, read_end),
        )
    finally:
        os.close(read_end)


def _observe(worker, context, state_path, progress):
    displayed = None
    while True:
        finished = worker.poll() is not None
        try:
            state = read_private_json(state_path)
        except (OSError, CliError):
            if finished:
                return _incomplete(context)
            sleep(0.15)
            continue
        if state["status"] == "write_in_progress":
            if finished:
                return _incomplete(context)
            remaining = remaining_seconds(state.get("estimate"), monotonic())
            update = state["phase"], state["percent"], remaining if progress.live else None
            if update != displayed:
                progress.show(state["phase"], state["percent"], remaining=remaining)
                displayed = update
        elif finished:
            if state["status"] == "verified":
                progress.complete()
            return state
        sleep(0.15)


def run_confirmed(plan_path, plan, progress, *, wait_for_disc):
    context = {"plan_path": str(plan_path), "plan_id": plan["plan_id"]}
    started_at = monotonic()
    with physical._ignore_terminal_interrupts():
        with physical._drive_lock() as lock_fd:
            physical._ensure_unused(plan)
            state_path = _state_path(context)
            _save(state_path, _running(context, "Checking", 0, started_at), durable=True)
            _save(physical._application_root() / "last-write.json", context, durable=True)
            try:
                worker = _start(plan_path, plan["plan_id"], lock_fd, wait_for_disc)
            except OSError:
                result = _incomplete(context)
                _save(state_path, result, durable=True)
                return result
        # The child owns the inherited lock now. Closing this observer cannot release it.
        return _observe(worker, context, state_path, progress)


def worker_main(path, lock_descriptor, approval_descriptor, wait):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    plan_path = Path(path)
    lock_fd, approval_fd = int(lock_descriptor), int(approval_descriptor)
    if not stat.S_ISFIFO(os.fstat(approval_fd).st_mode):
        return 1
    with os.fdopen(approval_fd, "rb") as grant:
        plan_id = grant.read(65).decode("ascii")
    if (not physical._is_sha256(plan_id)
            or not os.path.samestat(os.fstat(lock_fd), (physical._application_root() / "optical-drive.lock").lstat())):
        return 1
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    context = {"plan_path": path, "plan_id": plan_id}
    state_path = _state_path(context)
    started_at = read_private_json(state_path)["started_at"]
    progress = WriteProgress(lambda phase, percent, estimate: _save(
        state_path, _running(context, phase, percent, started_at, estimate)))
    try:
        plan = physical._load_ready(plan_path)
        if plan["plan_id"] != plan_id:
            raise CliError("PLAN_CHANGED", "The approved plan changed before writing.")
        history_path = physical._application_root() / "write-timings.json"
        history_key, history = _history(history_path, plan)
        progress.estimator = history.estimator(history_key, plan["image_blocks"])
        result = physical._write_confirmed(plan_path, plan, lock_fd, progress, wait_for_disc=wait == "1")
    except (CliError, InvalidImage, OSError, subprocess.SubprocessError, ParseError,
            plistlib.InvalidFileException, RecursionError) as error:
        details = error.details if isinstance(error, CliError) else {}
        if isinstance(error, DiscStatusError):
            details.update({key: value for key, value in (("medium", error.medium), ("drive", error.drive)) if value})
        if isinstance(error, (CliError, DiscStatusError, JolietNameError)):
            reason, message = error.reason, str(error)
        elif isinstance(error, OSError) and error.errno == errno.ENOSPC:
            reason, message = "WORKSPACE_FULL", "This Mac ran out of space for the write."
        else:
            reason, message = "COMMAND_FAILED", "SameDisc could not complete the approved write."
        status = "write_unknown" if physical._attempt_path(context).exists() else "rejected"
        result = {**context, **details, "status": status, "reason": reason, "message": message}
    result["percent"] = 100 if result["status"] == "verified" else progress.percent
    result["elapsed_seconds"] = _elapsed(started_at)
    if result["status"] == "verified":
        result["remaining_seconds"] = 0
    _save(state_path, result, durable=True)
    if result["status"] == "verified" and result.get("native_exit") == 0:
        if sample := progress.estimator.completed_sample(monotonic()):
            try:
                history.record(history_key, sample)
                _save(history_path, history.data(), durable=True)
            except OSError:
                pass
    return 0

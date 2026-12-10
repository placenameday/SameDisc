"""Keep an approved disc write and its readback independent of the terminal."""

import errno
import fcntl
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


WORKER_ENTRY = """
import sys
sys.path[:0] = filter(None, sys.argv[1:3])
from write_worker import worker_main
raise SystemExit(worker_main(*sys.argv[3:]))
"""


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


def _running(context, phase, percent=None, *, phase_started=None, last_write_percent=None):
    return {**context, "status": "write_in_progress", "reason": "DEVICE_BUSY", "phase": phase, "percent": percent,
            "phase_started": monotonic() if phase_started is None else phase_started,
            "last_write_percent": last_write_percent}


def progress_label(state, *, elapsed=True):
    phase = state["phase"]
    write_percent = state.get("last_write_percent")
    if state.get("percent") is None and write_percent is not None:
        phase += f" · Last write report {write_percent}%"
    if elapsed and (started := state.get("phase_started")) is not None:
        seconds = int(monotonic() - started)
        if seconds > 0:
            phase += f" · {seconds}s"
    return phase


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
    return state


class SavedProgress:
    live = True

    def __init__(self, context, path):
        self.context = context
        self.path = path
        self.last_update = None
        self.phase_started = None
        self.last_write_percent = None

    def show(self, message, percent=None):
        update = message, percent
        if update != self.last_update:
            if percent is not None and message in ("Writing", physical.WRITING_DATA):
                self.last_write_percent = percent
            if self.last_update is None or message != self.last_update[0]:
                self.phase_started = monotonic()
            try:
                _save(self.path, _running(self.context, *update, phase_started=self.phase_started,
                                           last_write_percent=self.last_write_percent))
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
            update = progress_label(state, elapsed=progress.live), state["percent"]
            if update != displayed:
                progress.show(*update)
                displayed = update
        elif finished:
            return state
        sleep(0.15)


def run_confirmed(plan_path, plan, progress, *, wait_for_disc):
    context = {"plan_path": str(plan_path), "plan_id": plan["plan_id"]}
    with physical._ignore_terminal_interrupts():
        with physical._drive_lock() as lock_fd:
            physical._ensure_unused(plan)
            state_path = _state_path(context)
            _save(state_path, _running(context, "Preparing to write"), durable=True)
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
    try:
        plan = physical._load_ready(plan_path)
        if plan["plan_id"] != plan_id:
            raise CliError("PLAN_CHANGED", "The approved plan changed before writing.")
        result = physical._write_confirmed(plan_path, plan, lock_fd, SavedProgress(context, state_path),
                                           wait_for_disc=wait == "1")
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
    _save(state_path, result, durable=True)
    return 0

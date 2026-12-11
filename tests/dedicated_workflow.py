#!/usr/bin/env python3
"""Exercise confirmation and real sector verification using a file-backed test drive."""

from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from math import isclose
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import termios
from time import monotonic, sleep
from unittest import mock

from offline_sessions import BLOCK, append_image, read_image
import cli
from cd_device import DiscStatusError, Track
from cli_plan import CliError
import dedicated_cd
from fixture_disc import FREE_BLOCKS, NEXT_LBA, make_disc, raw_sector, read_disc
import physical
from progress_eta import WriteEstimate, WriteTimingHistory, remaining_seconds
from sessions import SESSIONS
from terminal_ui import ProgressLine
import write_worker


def run_inline(plan_path, plan, progress, *, wait_for_disc):
    def publish(phase, percent, estimate):
        progress.show(phase, percent, remaining=remaining_seconds(estimate))

    with physical._drive_lock() as lock_fd:
        result = physical._write_confirmed(plan_path, plan, lock_fd, write_worker.WriteProgress(publish),
                                           wait_for_disc=wait_for_disc)
        if result["status"] == "verified":
            progress.complete()
        return result


class FileDrive:
    def __init__(self, root, fixture):
        base = root / "source"
        base.mkdir()
        self.source = make_disc(base, fixture).read_bytes()
        _, _, entries, _ = read_disc(base / "fixture.iso", fixture)
        self.first_file_offset = entries["ascii.txt"].lba * BLOCK
        self.base = Track(1, 1, 0, len(self.source) // BLOCK, 1 if fixture == "nero" else 2, False, False, None)
        self.appended = None
        self.identity = "synthetic CD-01 test identity"
        self.device = "disk4"
        self.read_only = False
        self.ejected = False
        self.fail_write = False
        self.exit_code = 0
        self.corrupt = False
        self.corrupt_original = False
        self.writes = 0

    def snapshot(self, *, allow_read_only=False):
        if self.ejected:
            raise DiscStatusError("NO_DISC", "Reinsert the test disc.")
        tracks = [self.base]
        if self.appended is not None:
            tracks.append(Track(2, 2, NEXT_LBA, len(self.appended) // BLOCK, 1, False, False, None))
        if self.read_only:
            if not allow_read_only:
                raise DiscStatusError("READ_ONLY_MEDIA", "The test disc is finalized.")
            return {"medium": "CD-ROM", "whole_disk": self.device, "reported_block_bytes": 2352,
                    "drive": {"model": "Test Optical Drive", "bus": "USB"}, "appendable": False,
                    "free_blocks": 0, "nwa": [], "recorded_sessions": len(tracks)}, tracks, self.identity
        nwa = NEXT_LBA if self.appended is None else NEXT_LBA + 8000
        free = FREE_BLOCKS if self.appended is None else FREE_BLOCKS - 8000
        tracks.append(Track(len(tracks) + 1, len(tracks) + 1, nwa, free, 15, True, False, nwa))
        return {"medium": "CD-R", "whole_disk": self.device, "reported_block_bytes": 2352,
                "drive": {"model": "Test Optical Drive", "bus": "USB"}, "appendable": True,
                "free_blocks": free, "nwa": [nwa], "recorded_sessions": len(tracks) - 1}, tracks, self.identity

    @contextmanager
    def read_track(self, snapshot, track, blocks):
        assert snapshot == self.snapshot(allow_read_only=True)
        image = self.source if track.session == 1 else self.appended
        assert image is not None and blocks * BLOCK <= len(image)

        def sector(lba):
            offset = (lba - track.start) * BLOCK
            assert 0 <= offset < blocks * BLOCK
            payload = image[offset:offset + BLOCK]
            if self.corrupt and track.session == 2 and offset == 0:
                payload = bytes([payload[0] ^ 1]) + payload[1:]
            if self.corrupt_original and track.session == 1 and offset == self.first_file_offset:
                payload = bytes([payload[0] ^ 1]) + payload[1:]
            return raw_sector(lba, payload, track.mode)

        yield sector

    def write(self, image, _lock_fd, _progress):
        self.writes += 1
        if self.fail_write:
            raise subprocess.TimeoutExpired("mock write", 1)
        if self.exit_code:
            return subprocess.CompletedProcess("mock write", self.exit_code, stderr=b"raw tool output")
        self.appended = image.read_bytes()
        self.ejected = True
        return subprocess.CompletedProcess("mock write", 0)


def expect_reason(reason, action):
    try:
        action()
    except CliError as error:
        assert error.reason == reason, (reason, error.reason)
    else:
        raise AssertionError(f"expected {reason}")


def workflow(work, fixture, *, uncertain=False, abort_before_write=False, native_exit=0):
    drive = FileDrive(work, fixture)
    real_run = subprocess.run

    def command(args, **kwargs):
        if args[0] == "xorriso":
            assert all(not str(argument).startswith(("/dev/", "stdio:/dev/")) for argument in args)
            return real_run(args, **kwargs)
        if args[:3] == ["/usr/bin/drutil", "size", "-nodrive"]:
            blocks = Path(args[3]).stat().st_size // BLOCK
            return subprocess.CompletedProcess(args, 0, f"Blocks needed: {blocks}\n".encode(), b"")
        assert args == ["/usr/sbin/diskutil", "unmountDisk", "/dev/disk4"], args
        return subprocess.CompletedProcess(args, 0, b"", b"")

    payload = work / "新增.txt"
    payload.write_bytes(b"synthetic extra\n")
    with (mock.patch("physical.Path.home", return_value=work / "home"),
          mock.patch("physical.current_disc", side_effect=drive.snapshot),
          mock.patch("dedicated_cd.current_disc", side_effect=drive.snapshot),
          mock.patch("dedicated_cd._read_track", side_effect=drive.read_track),
          mock.patch("physical._burn_image", side_effect=drive.write),
          mock.patch("physical.subprocess.run", side_effect=command),
          mock.patch("physical.subprocess.check_output", return_value=b"1  vendor Test Optical Drive  1 USB Unsupported\n")):
        drive.corrupt_original = True
        expect_reason("UNVERIFIED_TEST_DISC", lambda: physical.prepare_plan([str(payload)]))
        drive.corrupt_original = False
        plan = physical.prepare_plan([str(payload)])
        assert plan["target_session"] == 2 and plan["target_lba"] == NEXT_LBA
        assert "identity" not in json.dumps(plan)
        path = Path(plan["plan_path"])
        expect_reason("NO_WRITE_ATTEMPT", lambda: physical.verify_plan(path))
        assert physical.append_once(path, lambda _: False)["status"] == "cancelled"
        assert drive.writes == 0 and not physical._attempt_path(plan).exists()

        with mock.patch("sys.stdin", StringIO("yes\n")), redirect_stdout(StringIO()) as stdout:
            assert cli.main(["append", "--plan", str(path), "--json"]) == 1
            assert json.loads(stdout.getvalue())["reason"] == "CONFIRMATION_REQUIRED"
        assert drive.writes == 0

        original_identity = drive.identity

        def swap(_):
            drive.identity = "another synthetic disc"
            return True

        expect_reason("DISC_CHANGED", lambda: physical.append_once(path, swap))
        drive.identity = original_identity
        assert drive.writes == 0
        if abort_before_write:
            require_same_disc = physical._require_same_disc

            def fail_after_claim(expected):
                if physical._attempt_path(plan).exists():
                    raise CliError("DISC_CHANGED", "Test disc removed after claim.")
                return require_same_disc(expected)

            with mock.patch("physical._require_same_disc", side_effect=fail_after_claim):
                report = physical.append_once(path, lambda _: True)
            assert report["status"] == "not_written" and report["reason"] == "DISC_CHANGED"
            with mock.patch("physical.current_disc", side_effect=AssertionError("no device read expected")):
                assert physical.verify_plan(path)["status"] == "not_written"
            assert drive.writes == 0
            return
        drive.fail_write = uncertain
        drive.exit_code = native_exit

        def try_verify_during_write(image, lock_fd, progress):
            with mock.patch("physical.current_disc", side_effect=AssertionError("device is writing")):
                assert physical.verify_plan(path)["status"] == "write_in_progress"
            return drive.write(image, lock_fd, progress)

        with mock.patch("physical._burn_image", side_effect=try_verify_during_write):
            report = physical.append_once(path, lambda ready: ready["image_sha256"] == plan["image_sha256"])
        assert drive.writes == 1
        expect_reason("ATTEMPT_EXISTS", lambda: physical.append_once(path, lambda _: True))
        copied = work / "copied" / path.parent.name
        shutil.copytree(path.parent, copied)
        expect_reason("ATTEMPT_EXISTS", lambda: physical.append_once(copied / path.name, lambda _: True))
        if uncertain:
            assert report["status"] == "write_unknown"
            assert report["write_reason"] == "WRITE_RESULT_UNAVAILABLE"
            assert physical.verify_plan(path)["status"] == "write_unknown"
            assert (path.parent / physical.IMAGE_NAME).exists()
            return
        if native_exit:
            assert report["status"] == "write_unknown" and report["native_exit"] == native_exit
            assert report["write_reason"] == "NATIVE_WRITE_FAILED" and "raw tool output" not in json.dumps(report)
            assert physical.verify_plan(path)["native_exit"] == native_exit
            return
        assert report["status"] == "awaiting_readback"
        last_write = physical._application_root() / "last-write.json"
        physical.write_plan(last_write, {"plan_id": plan["plan_id"], "plan_path": str(path)})
        physical.write_plan(write_worker._state_path(report), report)
        with redirect_stdout(StringIO()) as stdout:
            assert cli.main(["verify", "--plan", str(path), "--json"]) == 1
        pending = json.loads(stdout.getvalue())
        assert pending["status"] == "awaiting_readback" and "verify --plan" in pending["hint"]
        assert write_worker.latest_write()["status"] == "awaiting_readback"
        drive.ejected = False
        drive.device = "disk5"
        report = physical.verify_plan(path)
        assert report["status"] == "verified" and report["image_sha256"] == plan["image_sha256"], report
        assert report["files"] == 5 and report["next_lba"] > NEXT_LBA
        with redirect_stdout(StringIO()) as stdout:
            assert cli.main(["status", "--json"]) == 0
        status = json.loads(stdout.getvalue())
        assert status["status"] == "verified" and status["percent"] == 100 and status["plan_path"] == str(path)
        assert not (path.parent / physical.IMAGE_NAME).exists()
        drive.identity = "different disc during readback"
        assert physical.verify_plan(path)["reason"] == "DISC_CHANGED"
        assert write_worker.latest_write()["status"] == "verified"
        drive.identity = original_identity
        assert physical.verify_plan(path)["status"] == "verified"
        drive.read_only = True
        checked = physical.verify_plan(path)
        assert checked["status"] == "verified" and not checked["appendable"] and checked["next_lba"] is None
        drive.identity = None
        assert physical.verify_plan(path)["reason"] == "DISC_CHANGED"
        drive.read_only = False
        drive.identity = original_identity
        drive.corrupt = True
        assert physical.verify_plan(path)["status"] == "verify_failed"
        drive.corrupt = False
        drive.corrupt_original = True
        assert physical.verify_plan(path)["status"] == "verify_failed"
    print(f"PASS {fixture}: only one confirmed write, ejection and reinsertion, exact SHA-256 and corrupt readback")


def test_interrupt(work, *, terminal):
    real_popen = subprocess.Popen
    original_handler = signal.getsignal(signal.SIGINT)

    def command(args, **kwargs):
        native = args.index("/usr/bin/drutil")
        assert kwargs["start_new_session"] is True
        assert args[native + 1:] == ["-drive", "usb", "-drive", "1", "burn", "-appendable",
                                      "-noerase", "-verify", "-mount", str(work / "fake.iso")]
        assert kwargs["stdin"] == subprocess.DEVNULL and "timeout" not in kwargs
        assert kwargs["stdout"] == subprocess.PIPE and kwargs["stderr"] == subprocess.STDOUT
        script = """
import os, signal, sys, termios
os.fstat(int(sys.argv[1]))
assert os.getsid(0) == os.getpid()
assert os.read(0, 1) == b''
os.kill(os.getppid(), signal.SIGINT)
os.kill(os.getpid(), signal.SIGINT)
"""
        if terminal:
            fd, slave = kwargs["pass_fds"]
            assert native > 0 and args[native - 1] == str(slave)
            script += r"""
tty = os.open('/dev/tty', os.O_RDONLY)
assert termios.tcgetwinsize(tty) == (24, 80)
os.close(tty)
os.kill(os.getpid(), signal.SIGHUP)
os.write(1, b'Preparing track 1 ... [**  ] 12%\r'
            b'Writing track 1 ... [***  ] 42%\b \b\b \b3%\n'
            b'raw-private-progress 99%\nVerifying... [****  ] 78%')
"""
        else:
            fd, = kwargs["pass_fds"]
            assert native == 0
            script += r"os.write(1, b'Writing track 1 ...\rraw-private-progress 99%\nVerifying...')"
        return real_popen([*args[:native], sys.executable, "-c", script, str(fd)], **kwargs)

    fd = os.open(work / "fake.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fallback = nullcontext() if terminal else mock.patch("physical.os.openpty", side_effect=OSError)
        display = mock.Mock(live=True)
        with fallback, mock.patch("physical.subprocess.Popen", side_effect=command) as launch:
            result = physical._burn_image(work / "fake.iso", fd, display)
    finally:
        os.close(fd)
    assert result.returncode == 0 and launch.call_count == 1
    assert display.show.call_args_list == ([mock.call("Writing"), mock.call("Preparing the drive", 12),
                                            mock.call("Writing data", 43), mock.call("Drive verification", 78)]
                                           if terminal else [mock.call("Writing"), mock.call("Writing data", None),
                                                             mock.call("Drive verification", None)])
    assert signal.getsignal(signal.SIGINT) == original_handler
    print(f"PASS {'private terminal and native progress' if terminal else 'terminal allocation failure fallback'}"
          " with one writer launch that survives Ctrl-C")


def test_terminal_close(work):
    # Use the production launcher, lock and saved status, with all media operations replaced in the child.
    simulated_worker = r"""
import sys
sys.path[:0] = sys.argv[1:3]
from pathlib import Path
import os, signal, subprocess, time
import physical, write_worker

root = Path(sys.argv[3]).parent
image = root / 'session.iso'
plan = {'plan_id': 'a' * 64, 'kind': physical.FIRST_DATA_PLAN_KIND, 'disc': {},
        'image_blocks': 1, 'image_sha256': 'b' * 64}
physical._load_ready = lambda _: plan
physical._check_ready = lambda *_: image
physical._require_same_disc = lambda _: None
physical._ensure_one_usb_drive = lambda _: None
physical.file_state = lambda *_, **__: (physical.BLOCK, plan['image_sha256'])

def burn(path, lock_fd, progress):
    assert os.getsid(0) == os.getpid()
    assert not any(os.isatty(fd) for fd in range(3))
    assert path == image
    os.fstat(lock_fd)
    with (root / 'burn-started').open('x'):
        pass
    progress.show('Writing data', 42)
    progress.show('Finishing the current session')
    deadline = time.monotonic() + 10
    while not (root / 'finish-write').exists():
        assert time.monotonic() < deadline
        time.sleep(0.03)
    return subprocess.CompletedProcess([], 0)

def readback(path, plan, *, native_exit, write_reason, progress):
    assert native_exit == 0
    progress.show('Reading back', 0)
    progress.show('Reading back', 100)
    deadline = time.monotonic() + 10
    while not (root / 'finish-readback').exists():
        assert time.monotonic() < deadline
        time.sleep(0.03)
    with (root / 'readback-done').open('x'):
        pass
    return {'status': 'verified', 'plan_id': plan['plan_id'], 'plan_path': str(path),
            'files': 1, 'session': 1, 'free_blocks': 100, 'native_exit': native_exit}

physical._burn_image = burn
physical._readback_status = readback
raise SystemExit(write_worker.worker_main(*sys.argv[3:]))
"""
    observer = r"""
import fcntl, sys, termios
from pathlib import Path
import physical, write_worker
from terminal_ui import ProgressLine

fcntl.ioctl(0, termios.TIOCSCTTY, 0)
write_worker.WORKER_ENTRY = sys.argv[2]
if input() == 'yes':
    write_worker.run_confirmed(Path(sys.argv[1]), {'plan_id': 'a' * 64}, ProgressLine(sys.stderr), wait_for_disc=True)
"""

    def wait_for(check):
        deadline = monotonic() + 5
        while not check():
            assert monotonic() < deadline, "detached write did not reach the expected state"
            sleep(0.03)

    def status():
        with redirect_stdout(StringIO()) as output:
            cli.main(["status", "--json"])
        return json.loads(output.getvalue())

    home = work / "home"
    modules = Path(physical.__file__).resolve().parent
    module_path = os.pathsep.join(map(str, (modules, modules.parent / "fixtures")))
    master, slave = os.openpty()
    controller = subprocess.Popen([sys.executable, "-c", observer, str(work / "ready.json"), simulated_worker],
                                  stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                                  env={**os.environ, "HOME": str(home), "PYTHONPATH": module_path})
    os.close(slave)
    try:
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            history_path = physical._application_root() / "write-timings.json"
            key, _ = write_worker._history(history_path, {"disc": {}})
            write_worker._save(history_path, [{"key": key, "blocks": 1, "closing": seconds, "readback": 20}
                                              for seconds in (20, 40, 60, 80)])
            os.write(master, b"yes\n")
            wait_for(lambda: status().get("phase") == "Closing session")
            os.close(master)
            master = None
            assert controller.wait(timeout=5) == -signal.SIGHUP
            state = status()
            assert state["status"] == "write_in_progress" and state["percent"] == 80
            assert 1 <= state["remaining_seconds"] <= 70
            started = write_worker.read_private_json(write_worker._state_path(state))["estimate"]["started"]
            with (mock.patch("write_worker.monotonic", return_value=started + 55),
                  redirect_stdout(StringIO()) as output):
                cli.main(["status"])
            assert "80%" in output.getvalue() and "Closing session" in output.getvalue() and "~00:00:35" in output.getvalue()
            with mock.patch("physical._load_ready", return_value={"plan_id": "a" * 64}):
                assert physical.verify_plan(work / "ready.json")["status"] == "write_in_progress"
            (work / "finish-write").touch()
            wait_for(lambda: status().get("percent") == 99)
            (work / "finish-readback").touch()
            wait_for(lambda: status()["status"] == "verified")
            assert status()["percent"] == 100 and status()["remaining_seconds"] == 0
            wait_for(lambda: len(write_worker._history(history_path, {"disc": {}})[1].recent) == 5)
            saved = write_worker.read_private_json(history_path)
            assert saved["version"] == 1 and saved["averages"][0]["count"] == 5
            assert (work / "burn-started").is_file() and (work / "readback-done").is_file()
    finally:
        if master is not None:
            os.close(master)
        (work / "finish-write").touch(exist_ok=True)
        (work / "finish-readback").touch(exist_ok=True)
        controller.wait(timeout=5)
    print("PASS closing a real PTY kills the observer; one simulated write and readback still finish")


def test_write_estimate():
    history = [{"blocks": 100, "closing": 12, "readback": 20},
               {"blocks": 200, "closing": 8, "readback": 20},
               {"blocks": 10_000, "closing": 200, "readback": 200},
               {"blocks": 200, "closing": "invalid", "readback": 20}]
    calibrated = WriteEstimate(200, history)
    uncalibrated = WriteEstimate(200)
    for now, percent in ((0, 10), (2, 20), (4, 30)):
        writing = calibrated.observe("Writing", percent, now)
        assert uncalibrated.observe("Writing", percent, now) is None
        if now < 4:
            assert writing is None
    assert remaining_seconds(writing, 4) == 54
    assert remaining_seconds(writing, 6) == 52
    assert remaining_seconds(writing, 13) is None
    closing = calibrated.observe("Closing session", None, 20)
    assert remaining_seconds(closing, 24) == 36
    assert remaining_seconds(closing, 31) is None
    for now, percent in ((30, 10), (32, 20), (34, 30)):
        reading = calibrated.observe("Reading back", percent, now)
        measured = uncalibrated.observe("Reading back", percent, now)
        if now < 34:
            assert measured is None and remaining_seconds(reading, now) == 60 - now
        else:
            assert reading == measured
    assert remaining_seconds(reading, 34) == 14
    assert calibrated.observe("Reading back", 100, 48) is None
    assert calibrated.completed_sample(50) == {"blocks": 200, "closing": 10, "readback": 20}
    print("PASS ETA learns from comparable writes and measured progress, then expires when stale")


def test_finishing_estimate():
    history = [{"blocks": 200, "closing": seconds, "readback": 20, "directory": 4}
               for seconds in (10, 20, 40, 50, 70)]
    estimate = WriteEstimate(200, history)
    closing = estimate.observe("Closing session", None, 0)
    assert remaining_seconds(closing, 20) == 40
    assert remaining_seconds(closing, 42) == 38
    assert remaining_seconds(closing, 50) is None
    for now, percent in ((65, 10), (67, 20), (69, 30)):
        reading = estimate.observe("Reading back", percent, now)
    assert remaining_seconds(reading, 69) == 18  # 14 seconds of reading and 4 seconds of directory checks.
    directory = estimate.observe("Checking disc", None, 83)
    assert remaining_seconds(directory, 85) == 2
    assert remaining_seconds(directory, 87) is None
    assert estimate.completed_sample(87) == {"blocks": 200, "closing": 65, "readback": 22, "directory": 4}
    history_store = WriteTimingHistory([])
    history_store.record("a" * 64, estimate.completed_sample(87))
    assert history_store.data()["averages"][0]["directory"] == 4
    print("PASS slow closing ETA uses unfinished historical samples and readback ETA includes the directory check")


def test_timing_history():
    rare, frequent, unknown = "a" * 64, "b" * 64, "c" * 64
    history = WriteTimingHistory([{"key": rare, "blocks": 100, "closing": 20, "readback": 20},
                                  {"key": rare, "blocks": 120, "closing": 40, "readback": 36}])
    for _ in range(20):
        history.record(frequent, {"blocks": 100, "closing": 8, "readback": 8})
    assert [record["key"] for record in history.recent] == [frequent] * 20
    history = WriteTimingHistory(history.data())
    assert history.estimator(rare, 100).baseline == (30, 25)
    assert history.estimator(rare, 128).baseline == (30, 32)
    assert history.estimator(rare, 512).baseline is None
    assert history.estimator(unknown, 100).baseline is None

    history.record(rare, {"blocks": 100, "closing": 60, "readback": 45})
    closing, readback = history.estimator(rare, 100).baseline
    assert closing == 40 and isclose(readback, (20 + 30 + 45) / 3)
    history.record(rare, {"blocks": 100, "closing": 900, "readback": 70})
    history.record(rare, {"blocks": 100, "closing": 90, "readback": 50})
    assert history.estimator(rare, 100).baseline == (90, 50)

    history.record(frequent, {"blocks": 100, "closing": 48, "readback": 8})
    assert history.averages[-1]["closing"] == 13
    assert history.estimator(frequent, 100).baseline == (8, 8)
    print("PASS rare ETA categories survive recent sample eviction; averages update and recent medians take priority")


def test_size_adjusted_eta():
    same_drive, other_drive = "a" * 64, "b" * 64
    samples = [{"key": same_drive, "blocks": blocks, "closing": 12 + blocks / 100,
                "readback": 20 + blocks / 20} for blocks in (100, 400, 800)]
    history = WriteTimingHistory(samples)
    assert history.estimator(same_drive, 300).baseline == (15, 35)
    # Outside the observed interval or with only two sizes, use the existing baseline.
    assert history.estimator(same_drive, 1000).baseline == (20, 75)
    assert WriteTimingHistory(samples[:2]).estimator(same_drive, 300).baseline == (16, 30)
    assert history.estimator(other_drive, 300).baseline is None

    # The old per-band averages can recover actual sizes from still-available recent samples.
    saved = history.data()
    saved["averages"] = [{key: value for key, value in row.items() if key != "measured"} for row in saved["averages"]]
    history = WriteTimingHistory(saved)
    for _ in range(20):
        history.record(other_drive, {"blocks": 300, "closing": 123, "readback": 456})
    history = WriteTimingHistory(history.data())
    assert history.estimator(same_drive, 300).baseline == (15, 35)
    assert history.estimator(other_drive, 300).baseline == (123, 456)

    noisy = WriteTimingHistory([*samples[:2], {**samples[2], "readback": 2000}])
    assert noisy.estimator(same_drive, 300).baseline == (15, 75)
    print("PASS ETA combines fixed and size-dependent time inside the same observed class, with noisy-fit fallback")


def test_first_session(work):
    drive = FileDrive(work, "nero")
    drive_info = drive.snapshot()[0]["drive"]
    blank = {"drive": drive_info, "device": drive.device, "medium": "CD-R", "session": 0, "next_lba": 0,
             "free_blocks": FREE_BLOCKS, "insertion_sha256": "a" * 64}
    real_run = subprocess.run

    def command(args, **kwargs):
        if args[0] == "xorriso":
            assert all(not str(argument).startswith(("/dev/", "stdio:/dev/")) for argument in args)
            return real_run(args, **kwargs)
        assert args[:3] == ["/usr/bin/drutil", "size", "-nodrive"], args
        blocks = Path(args[3]).stat().st_size // BLOCK
        return subprocess.CompletedProcess(args, 0, f"Blocks needed: {blocks}\n".encode(), b"")

    def identify_blank():
        if drive.writes:
            raise DiscStatusError("NOT_BLANK_CD", "The disc now contains a recorded session.")
        return blank.copy()

    def write_first(image, _lock_fd, _progress):
        assert not drive.writes
        drive.writes += 1
        drive.source = image.read_bytes()
        drive.base = replace(drive.base, blocks=len(drive.source) // BLOCK)
        return subprocess.CompletedProcess("mock first write", 0)

    def swap(_):
        blank["insertion_sha256"] = "b" * 64
        return True

    with (mock.patch("physical.Path.home", return_value=work / "home"),
          mock.patch("physical.blank_disc", side_effect=identify_blank),
          mock.patch("physical.current_disc", side_effect=drive.snapshot),
          mock.patch("dedicated_cd.current_disc", side_effect=drive.snapshot),
          mock.patch("dedicated_cd._read_track", side_effect=drive.read_track),
          mock.patch("physical._burn_image", side_effect=write_first),
          mock.patch("physical.subprocess.run", side_effect=command),
          mock.patch("physical.subprocess.check_output", return_value=b"1  vendor Test Optical Drive  1 USB Unsupported\n")):
        with redirect_stdout(StringIO()) as stdout:
            assert cli.main(["plan", "--blank-test-disc", "--json"]) == 0
        prepared = json.loads(stdout.getvalue())
        path = Path(prepared["plan_path"])
        assert [prepared[key] for key in ("source_session", "target_session", "target_lba", "new_files")] == [0, 1, 0, 4]
        assert prepared["keep_open"] and "insertion_sha256" not in prepared
        assert physical.append_once(path, lambda _: False)["status"] == "cancelled"
        expect_reason("DISC_CHANGED", lambda: physical.append_once(path, swap))
        blank["insertion_sha256"] = "a" * 64
        assert drive.writes == 0
        outcome = physical.append_once(path, lambda _: True)
        assert outcome["status"] == "verified" and outcome["files"] == 4 and outcome["session"] == 1, outcome
        assert outcome["image_sha256"] == prepared["image_sha256"] and outcome["next_lba"] == NEXT_LBA
        expect_reason("ATTEMPT_EXISTS", lambda: physical.append_once(path, lambda _: True))
        with redirect_stdout(StringIO()) as stdout:
            assert cli.main(["plan", "--blank-test-disc", "--json"]) == 1
        assert json.loads(stdout.getvalue())["reason"] == "NOT_BLANK_CD"
        drive.source = bytes([1 ^ drive.source[0]]) + drive.source[1:]
        assert physical.verify_plan(path)["reason"] == "READBACK_MISMATCH"
    print("PASS first session: recheck blank insertion, one authorized write, exact readback and corruption rejection")


def test_failed_media(work):
    drive = FileDrive(work, "nero")
    status, tracks, identity = drive.snapshot()
    with mock.patch("dedicated_cd._read_track", side_effect=AssertionError("unsafe disc opened")):
        for reason, media, observed_tracks in (
            ("DISC_FULL", dict(status, free_blocks=0), tracks),
            ("DISC_CLOSED", dict(status, appendable=False), tracks),
            ("NO_WRITABLE_SPACE", dict(status, nwa=[]), tracks),
            ("DAMAGED_TRACK", status, [replace(tracks[0], damaged=True), tracks[1]]),
        ):
            with mock.patch("physical.current_disc", return_value=(media, observed_tracks, identity)), redirect_stdout(StringIO()) as output:
                assert cli.main(["plan", "--test-disc", "sample.txt", "--json"]) == 1
            assert json.loads(output.getvalue())["reason"] == reason

    oversized = work / "oversized.iso"
    with oversized.open("wb") as handle:
        handle.truncate(FREE_BLOCKS * BLOCK)
    blank = {"medium": "CD-R", "next_lba": 0, "free_blocks": FREE_BLOCKS}
    with (mock.patch("physical.blank_disc", return_value=blank),
          mock.patch("physical.current_disc", side_effect=drive.snapshot),
          mock.patch("dedicated_cd.current_disc", side_effect=drive.snapshot),
          mock.patch("dedicated_cd._read_track", side_effect=drive.read_track),
          mock.patch("cli_plan.file_state", side_effect=AssertionError("selected file should not be read"))):
        expect_reason("INSUFFICIENT_SPACE", lambda: physical.prepare_first_plan([str(oversized)]))
        expect_reason("INSUFFICIENT_SPACE", lambda: physical.prepare_plan([str(oversized)]))

    plan = {"plan_id": "test", "disc": {"medium": "CD-R"}, "kind": physical.PLAN_KIND}
    path = work / "plan.json"
    for reason, expected in (("DEVICE_BUSY", "awaiting_readback"), ("READ_ONLY_MEDIA", "verify_failed")):
        with mock.patch("physical.current_disc", side_effect=DiscStatusError(reason, "fixture")):
            report = physical._readback_status(path, plan, native_exit=0, write_reason=None,
                                               progress=ProgressLine(StringIO()))
        assert report["status"] == expected and report["reason"] == reason
    size = subprocess.CompletedProcess("mock size", 0, b"Blocks needed: 200\n", b"")
    capacity = physical.SESSION_OVERHEAD + 200
    with mock.patch("physical.subprocess.run", return_value=size):
        assert physical._budget(path, 200, None, {"next_lba": 0, "free_blocks": capacity}) == capacity
        try:
            physical._budget(path, 200, None, {"next_lba": 0, "free_blocks": capacity - 1})
        except CliError as error:
            assert error.reason == "INSUFFICIENT_SPACE"
            assert error.details == {"required_blocks": capacity, "free_blocks": capacity - 1}
        else:
            raise AssertionError("An image over capacity passed native sizing")
    assert not drive.writes
    print("PASS known unsafe media rejected before sector reads and terminal readback status distinguished")


def test_default_burn(work):
    drive = FileDrive(work, "nero")
    drive_info = drive.snapshot()[0]["drive"]
    blank = {"drive": drive_info, "device": drive.device, "medium": "CD-R", "session": 0, "next_lba": 0,
             "free_blocks": FREE_BLOCKS, "insertion_sha256": "a" * 64}
    first = work / "首刻 文件.txt"
    extra = work / "续刻 文件.txt"
    first.write_bytes(b"user-selected first file\n")
    extra.write_bytes(b"user-selected later file\n")
    real_run = subprocess.run

    def command(args, **kwargs):
        if args[0] == "xorriso":
            assert all(not str(argument).startswith(("/dev/", "stdio:/dev/")) for argument in args)
            return real_run(args, **kwargs)
        if args[:3] == ["/usr/bin/drutil", "size", "-nodrive"]:
            blocks = Path(args[3]).stat().st_size // BLOCK
            return subprocess.CompletedProcess(args, 0, f"Blocks needed: {blocks}\n".encode(), b"")
        assert drive.writes == 1 and args == ["/usr/sbin/diskutil", "unmountDisk", "/dev/disk4"], args
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def snapshot(*, allow_read_only=False):
        if drive.writes == 0:
            raise DiscStatusError("BLANK_DISC", "The test disc is blank.")
        return drive.snapshot()

    def identify_blank():
        assert drive.writes == 0
        return blank.copy()

    def write(image, lock_fd, progress):
        if drive.writes:
            return drive.write(image, lock_fd, progress)
        drive.source = image.read_bytes()
        drive.base = replace(drive.base, blocks=len(drive.source) // BLOCK)
        drive.writes = 1
        drive.ejected = True
        return subprocess.CompletedProcess("mock first write", 0)

    confirm_write = cli.confirm_write

    def approve(summary):
        assert summary["keep_open"] and summary["new_files"] == 1
        assert summary["source_session"] == drive.writes
        assert summary["target_session"] == drive.writes + 1
        assert summary["retained_files"] == drive.writes
        assert summary["selected_names"] == [extra.name if drive.writes else first.name]
        answer = " Y \n" if drive.writes else "yes\n"
        with (mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True, readline=lambda: answer)),
              redirect_stderr(StringIO()) as prompt):
            accepted = confirm_write(summary)
        blank, selected, *space, gap, question = prompt.getvalue().splitlines()
        assert blank == gap == "" and selected.strip() == f"-  {summary['selected_names'][0]}"
        space = " ".join(space)
        assert "to write" in space and "needed incl. reserve" in space and space.endswith("writable")
        assert question.strip() == ">  Write to disc? [y/N]"
        return accepted

    def burn(path, expected):
        with redirect_stdout(StringIO()) as stdout:
            assert cli.main([str(path), "--json"]) == 0
        result = json.loads(stdout.getvalue())
        assert result["status"] == expected, result
        return result

    with (mock.patch("physical.Path.home", return_value=work / "home"),
          mock.patch("physical.blank_disc", side_effect=identify_blank),
          mock.patch("physical.current_disc", side_effect=snapshot),
          mock.patch("dedicated_cd.current_disc", side_effect=snapshot),
          mock.patch("dedicated_cd._read_track", side_effect=drive.read_track),
          mock.patch("physical._burn_image", side_effect=write),
          mock.patch("physical.subprocess.run", side_effect=command),
          mock.patch("physical.subprocess.check_output", return_value=b"1  vendor Test Optical Drive  1 USB Unsupported\n"),
          mock.patch("physical.sleep", side_effect=lambda _: setattr(drive, "ejected", False)) as settle,
          mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True))):
        for answer in ("\n", "n\n", "No\n", "maybe\n", ""):
            with mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True, readline=StringIO(answer).readline)):
                assert "plan_path" not in burn(first, "cancelled")
        assert not list(physical._application_root().glob("cd-r-*"))
        assert drive.writes == 0

        def change_input(_):
            first.write_bytes(b"changed after reviewing the plan\n")
            return True

        with mock.patch("cli.confirm_write", side_effect=change_input), redirect_stdout(StringIO()) as stdout:
            assert cli.main([str(first), "--json"]) == 1
        assert json.loads(stdout.getvalue())["reason"] == "INPUT_CHANGED" and drive.writes == 0
        assert not list(physical._application_root().glob("cd-r-*"))
        first.write_bytes(b"user-selected first file\n")
        with mock.patch("cli.confirm_write", side_effect=approve):
            written = burn(first, "verified")
            assert written["session"] == 1 and written["files"] == 1
            with redirect_stdout(StringIO()) as stdout:
                assert cli.main(["plan", str(extra), "--json"]) == 0
            preview = json.loads(stdout.getvalue())
            assert preview["retained_files"] == 1 and preview["target_session"] == 2 and drive.writes == 1
            assert Path(preview["plan_path"]).is_file()
            with redirect_stdout(StringIO()) as stdout:
                cli.emit(preview, False)
            labels = ("Start LBA", "Session image", "Volume", "SHA-256", "Plan")
            assert all(label in stdout.getvalue() for label in labels)
            written = burn(extra, "verified")
            assert written["session"] == 2 and written["files"] == 2
    assert drive.writes == 2 and settle.call_count == 2
    combined = work / "combined.iso"
    combined.write_bytes(drive.source)
    added = work / "second.iso"
    added.write_bytes(drive.appended)
    ranges = append_image(combined, added, NEXT_LBA, [(0, drive.base.blocks)])
    files, _ = read_image(combined, NEXT_LBA, ranges)
    assert files.keys() == {first.name, extra.name}
    print("PASS default path command: cancel, first write, append, keep-open and automatic readback")


def test_incremental_burn(work):
    class Console(StringIO):
        def isatty(self):
            return True

    drive = FileDrive(work, "windows")
    existing_a = work / "ascii.txt"
    existing_a.write_bytes(SESSIONS[0]["ascii.txt"])
    folder = work / "data"
    folder.mkdir()
    existing_b = folder / "existing.bin"
    original_b = b"recorded in session B" * 250
    existing_b.write_bytes(original_b)
    opens = []

    @contextmanager
    def read_track(snapshot, track, blocks):
        lbas = []
        opens.append((track.session, lbas))
        with drive.read_track(snapshot, track, blocks) as read:
            def record(lba):
                lbas.append(lba)
                return read(lba)

            yield record
        dedicated_cd._require_same_snapshot(snapshot)

    with (mock.patch("physical.Path.home", return_value=work / "home"),
          mock.patch("physical.current_disc", side_effect=drive.snapshot),
          mock.patch("dedicated_cd.current_disc", side_effect=drive.snapshot),
          mock.patch("dedicated_cd._read_track", side_effect=read_track),
          mock.patch("physical._budget", side_effect=lambda image, blocks, source, disc: blocks),
          mock.patch("physical._burn_image", side_effect=AssertionError("no writes expected"))):
        first = physical.prepare_selected([folder])
        drive.appended = (Path(first["plan_path"]).parent / physical.IMAGE_NAME).read_bytes()
        snapshot = drive.snapshot()
        _, _, previous, _ = dedicated_cd.prepare_data_source(snapshot)
        paths = [str(folder), str(existing_a)]
        opens.clear()
        with (mock.patch("physical._application_root", side_effect=AssertionError("no plan needed")),
              mock.patch("cli.confirm_write", side_effect=AssertionError("no confirmation needed")),
              mock.patch("cli.sys.stdin", StringIO()), redirect_stdout(StringIO()) as stdout):
            assert cli.main([*paths, "--json"]) == 0
        result = json.loads(stdout.getvalue())
        assert result["status"] == "no_changes" and result["skipped_files"] == 2
        assert "plan_path" not in result and "budget_blocks" not in result
        assert len(opens) == 3 and opens[0][0] == 2
        payload_reads = dict(opens[1:])
        assert payload_reads[1] == [previous[existing_a.name].lba]
        entry = previous[f"{folder.name}/{existing_b.name}"]
        assert payload_reads[2] == list(range(entry.lba, entry.lba + entry.blocks))

        existing_a.write_bytes(b"changed")
        with (mock.patch("physical._application_root", side_effect=AssertionError("conflict must precede planning")),
              mock.patch("cli.sys.stdin", Console("\n")), redirect_stdout(Console()), redirect_stderr(Console()) as terminal):
            assert cli.main(paths) == 0
        assert "different contents" in terminal.getvalue() and "Rename" in terminal.getvalue()
        assert "Drag files or folders" in terminal.getvalue() and "Write to disc?" not in terminal.getvalue()
        existing_a.write_bytes(SESSIONS[0]["ascii.txt"])

        with (mock.patch("physical._require_same_disc", side_effect=CliError("DISC_CHANGED", "Original disc gone.")),
              mock.patch("physical._application_root", side_effect=AssertionError("no plan needed"))):
            expect_reason("DISC_CHANGED", lambda: physical.prepare_selected(paths))

        (folder / "new-empty.bin").touch()
        (folder / "new-empty-dir").mkdir()
        with redirect_stdout(StringIO()) as stdout:
            assert cli.main(["plan", *paths, "--json"]) == 0
        result = json.loads(stdout.getvalue())
        assert (result["new_files"], result["new_directories"], result["skipped_files"]) == (1, 1, 2)
        plan_path = Path(result["plan_path"])
        plan = physical._load_ready(plan_path)
        assert plan["files"].keys() == {"data/new-empty.bin"}
        approve = mock.Mock(return_value=False)
        assert physical.append_once(plan_path, approve)["status"] == "cancelled"
        approve.assert_called_once()

        def change_after_review(_):
            existing_b.write_bytes(b"x" * len(original_b))
            return True

        expect_reason("INPUT_CHANGED", lambda: physical.append_once(plan_path, change_after_review))
        assert not physical._attempt_path(plan).exists()
        existing_b.write_bytes(original_b)
        drive.corrupt_original = True
        with redirect_stdout(StringIO()) as stdout, mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True)):
            assert cli.main(["append", "--plan", str(plan_path), "--json"]) == 1
        assert json.loads(stdout.getvalue())["reason"] == "DISC_CHANGED"
        assert drive.writes == 0
    print("PASS repeats on two CD tracks read only matching extents; no-op, mixed review and recheck prevent writes")


if __name__ == "__main__":
    test_write_estimate()
    test_finishing_estimate()
    test_timing_history()
    test_size_adjusted_eta()
    with TemporaryDirectory(prefix="samedisc-close-test-") as folder:
        test_terminal_close(Path(folder))
    with mock.patch.object(write_worker, "run_confirmed", side_effect=run_inline):
        for selected in ("nero", "windows"):
            with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
                workflow(Path(folder), selected)
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            workflow(Path(folder), "nero", uncertain=True)
            print("PASS indeterminate native write consumes the plan and cannot be retried")
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            workflow(Path(folder), "nero", abort_before_write=True)
            print("PASS post-claim rejection never starts the writer and verify never opens the drive")
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            workflow(Path(folder), "nero", native_exit=1)
            print("PASS native failure exit code survives readback without raw diagnostics")
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            test_interrupt(Path(folder), terminal=True)
            test_interrupt(Path(folder), terminal=False)
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            test_first_session(Path(folder))
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            test_failed_media(Path(folder))
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            test_default_burn(Path(folder))
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            test_incremental_burn(Path(folder))

#!/usr/bin/env python3
"""Exercise confirmation and real sector verification using a file-backed test drive."""

from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import mock

from offline_sessions import BLOCK
import cli
from cd_device import DiscStatusError, Track
from cli_plan import CliError
import dedicated_cd
from fixture_disc import FREE_BLOCKS, NEXT_LBA, make_disc, raw_sector, read_disc
import physical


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
        self.ejected = False
        self.fail_write = False
        self.corrupt = False
        self.corrupt_original = False
        self.writes = 0

    def snapshot(self):
        if self.ejected:
            raise DiscStatusError("NO_DISC", "Reinsert the test disc.")
        tracks = [self.base]
        if self.appended is not None:
            tracks.append(Track(2, 2, NEXT_LBA, len(self.appended) // BLOCK, 1, False, False, None))
        nwa = NEXT_LBA if self.appended is None else NEXT_LBA + 8000
        free = FREE_BLOCKS if self.appended is None else FREE_BLOCKS - 8000
        tracks.append(Track(len(tracks) + 1, len(tracks) + 1, nwa, free, 15, True, False, nwa))
        return {"medium": "CD-R", "whole_disk": self.device, "reported_block_bytes": 2352,
                "drive": {"model": "Test Optical Drive", "bus": "USB"}, "appendable": True,
                "free_blocks": free, "nwa": [nwa]}, tracks, self.identity

    @contextmanager
    def read_track(self, snapshot, track, blocks):
        assert snapshot == self.snapshot()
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

    def write(self, image):
        self.writes += 1
        if self.fail_write:
            raise subprocess.TimeoutExpired("mock write", 1)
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


def workflow(work, fixture, *, uncertain=False):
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
          mock.patch("physical.current_cd", side_effect=drive.snapshot),
          mock.patch("dedicated_cd.current_cd", side_effect=drive.snapshot),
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

        with mock.patch("sys.stdin", StringIO("APPEND forged\n")), redirect_stdout(StringIO()) as stdout:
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
        drive.fail_write = uncertain
        report = physical.append_once(path, lambda ready: ready["image_sha256"] == plan["image_sha256"])
        assert drive.writes == 1
        expect_reason("ATTEMPT_EXISTS", lambda: physical.append_once(path, lambda _: True))
        copied = work / "copied" / path.parent.name
        shutil.copytree(path.parent, copied)
        expect_reason("ATTEMPT_EXISTS", lambda: physical.append_once(copied / path.name, lambda _: True))
        if uncertain:
            assert report["status"] == "write_unknown"
            assert physical.verify_plan(path)["status"] == "write_unknown"
            return
        assert report["status"] == "awaiting_readback"
        drive.ejected = False
        drive.device = "disk5"
        report = physical.verify_plan(path)
        assert report["status"] == "verified" and report["image_sha256"] == plan["image_sha256"], report
        assert report["files"] == 5 and report["next_lba"] > NEXT_LBA
        drive.corrupt = True
        assert physical.verify_plan(path)["status"] == "verify_failed"
        drive.corrupt = False
        drive.corrupt_original = True
        assert physical.verify_plan(path)["status"] == "verify_failed"
    print(f"PASS {fixture}: only one confirmed write, ejection and reinsertion, exact SHA-256 and corrupt readback")


if __name__ == "__main__":
    for selected in ("nero", "windows"):
        with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
            workflow(Path(folder), selected)
    with TemporaryDirectory(prefix="samedisc-drive-test-") as folder:
        workflow(Path(folder), "nero", uncertain=True)
        print("PASS indeterminate native write consumes the plan and cannot be retried")

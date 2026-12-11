#!/usr/bin/env python3
"""Use sparse files and mocked macOS commands to exercise the DVD-R workflow."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import mock

from offline_sessions import BLOCK, append_image, read_image, verify
from append_image import build_append_image
from preview_boundaries import DRUTIL, INFO, LABEL, PRESENT, device_xml
import cd_device
import cli
from dedicated_cd import prepare_data_source
import physical
from sessions import SESSIONS, make_source


IOREG = ("/usr/sbin/ioreg", "-a", "-r", "-c", "IODVDMedia", "-d", "1")
BOOT = ("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid")
RAW_DEVICE = "/dev/rdisk4"
WRITER = ["/usr/bin/drutil", "-drive", "usb", "-drive", "1", "burn", "-appendable", "-noerase", "-verify", "-mount"]


class FileDVD:
    def __init__(self, work):
        self.disc = work / "disc.img"
        self.disc.touch()
        self.ranges = []
        # Deliberately place the appendix beyond a CD's address range.
        self.addresses = [0, 450_048, 516_096, 582_144]
        self.insertion = 703_251_047
        self.medium = "DVD-R"
        self.status_label = None
        self.diskutil_label = None
        self.profile = 27
        self.block_size = BLOCK
        self.closed = self.damaged = self.short_read = False
        self.free_override = None
        self.raw_reads = 0
        self.track_padding = 0
        self.write_hashes = []
        self.real_run = subprocess.run
        self.real_popen = subprocess.Popen
        self.real_open = os.open

    @property
    def free_blocks(self):
        if self.free_override is not None:
            return self.free_override
        capacity = cd_device.DVD_CAPACITIES.get(self.medium, cd_device.DVD_R_CAPACITY)
        return capacity - self.addresses[len(self.ranges)]

    def status(self):
        tracks = []
        for index, (start, end) in enumerate(self.ranges, 1):
            damage = "<damaged/>" if self.damaged and index == len(self.ranges) else ""
            tracks.append(f'<trackinfo><trackNumber value="{index}"/><sessionNumber value="{index}"/>'
                          f'<startAddress blockAddress="{start}"/><size blockCount="{end - start}"/>'
                          f'{damage}</trackinfo>')
        if not self.closed:
            index = len(self.ranges) + 1
            next_lba = self.addresses[index - 1]
            tracks.append(f'<trackinfo><trackNumber value="{index}"/><sessionNumber value="{index}"/>'
                          f'<startAddress blockAddress="{next_lba}"/><size blockCount="{self.free_blocks}"/>'
                          f'<blank/><nextWritableAddress blockAddress="{next_lba}"/>'
                          f'<freeSpace blockCount="{self.free_blocks}"/></trackinfo>')
        state = "" if self.closed else f'<appendable/><freeSpace blockCount="{self.free_blocks}"/>'
        if not self.ranges:
            state += "<blank/>"
        return device_xml(f'{PRESENT}<mediaInfo><mediaType value="{self.status_label or self.medium}"/>{state}'
                          f'<trackInfoList>{"".join(tracks)}</trackInfoList></mediaInfo>').replace(
                              b"</device>", b'<interconnect name="USB"/></device>')

    def open(self, path, flags, *args, **kwargs):
        if path == RAW_DEVICE:
            assert flags == os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            self.raw_reads += 1
            path = os.devnull if self.short_read else self.disc
        return self.real_open(path, flags, *args, **kwargs)

    def run(self, args, **kwargs):
        if args[0] == "xorriso":
            assert all(not str(arg).startswith(("/dev/", "stdio:/dev/")) for arg in args)
            return self.real_run(args, **kwargs)
        if args == DRUTIL:
            data = self.status()
        elif args == ("/usr/bin/drutil", "getconfig", "current"):
            data = f"\nCurrent Profile: {self.profile}\n".encode("ascii")
        elif args == IOREG:
            capacity = cd_device.DVD_CAPACITIES.get(self.medium, cd_device.DVD_R_CAPACITY)
            size = 0 if self.medium == "DVD+R" and not self.ranges else capacity * BLOCK
            data = plistlib.dumps([{"Whole": True, "BSD Name": "disk4", "Size": size,
                                    "Preferred Block Size": BLOCK, "IORegistryEntryID": self.insertion}])
        elif args == INFO:
            data = plistlib.dumps({"WholeDisk": True, "Internal": False, "OpticalMediaType": self.diskutil_label or self.medium,
                                   "DeviceBlockSize": self.block_size, "VolumeName": LABEL})
        elif args == BOOT:
            data = b"12345678-1234-1234-1234-123456789abc\n"
        elif args[:3] == ["/usr/bin/drutil", "size", "-nodrive"]:
            data = f"Blocks needed: {Path(args[3]).stat().st_size // BLOCK}\n".encode()
        elif args == ["/usr/sbin/diskutil", "unmountDisk", "/dev/disk4"]:
            assert self.ranges, "must not unmount a blank disc"
            data = b""
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, data, b"")

    def popen(self, args, **kwargs):
        if args[0] == "xorriso":
            return self.real_popen(args, **kwargs)
        native = args.index(WRITER[0])
        assert args[native:-1] == WRITER, args
        assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["start_new_session"]
        image = Path(args[-1])
        self.write_hashes.append(physical.file_state(image)[1])
        self.ranges = append_image(self.disc, image, self.addresses[len(self.ranges)], self.ranges)
        if self.track_padding:
            start, end = self.ranges[-1]
            self.ranges[-1] = (start, end + self.track_padding)
            with self.disc.open("r+b") as disk:
                disk.truncate((end + self.track_padding) * BLOCK)
        # Exercise readback after macOS replaces the IOMedia registration on remount.
        self.insertion += 1
        output = "print('Writing track 1 ... [***  ] 37%\\rVerifying...')"
        return self.real_popen([*args[:native], sys.executable, "-c", output], **kwargs)


class Terminal(StringIO):
    def isatty(self):
        return True


def browse(line, *, terminal=True):
    with (mock.patch.dict(os.environ, {"TERM": "xterm-256color", "NO_COLOR": "1", "COLUMNS": "80"}),
          mock.patch("cli.sys.stdin", Terminal(line)),
          redirect_stdout(Terminal() if terminal else StringIO()) as output,
          redirect_stderr(Terminal() if terminal else StringIO()) as progress):
        status = cli.main([])
    assert status == 0
    return output.getvalue(), progress.getvalue()


def run_cli(*args, status_code=0, reason=None):
    with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
        status = cli.main([*map(str, args), "--json"])
    report = json.loads(stdout.getvalue())
    assert status == status_code and report["reason"] == reason, report
    assert all(secret not in stdout.getvalue() + stderr.getvalue() for secret in (LABEL, "703251047", "新增 B.txt"))
    if report["status"] in ("verify_failed", "write_unknown"):
        assert "100%" not in stderr.getvalue()
    return report


@contextmanager
def changed_bytes(image, offset, replacement):
    with image.open("r+b") as handle:
        handle.seek(offset)
        original = handle.read(len(replacement))
        assert len(original) == len(replacement)
        handle.seek(offset)
        handle.write(replacement)
        handle.flush()
        try:
            yield
        finally:
            handle.seek(offset)
            handle.write(original)


def check_workflow(work):
    drive = FileDVD(work)
    second = work / "B"
    make_source(second, SESSIONS[1])
    third = work / "第三區段 新文件.txt"
    third.write_bytes(b"third session\n")
    large = work / "large.bin"
    with large.open("wb") as handle:
        handle.truncate(1 << 32)
    approve = mock.Mock(return_value=True)
    with (mock.patch("physical.Path.home", return_value=work / "home"),
          mock.patch("os.open", side_effect=drive.open),
          mock.patch("stat.S_ISCHR", return_value=True),
          mock.patch("subprocess.run", side_effect=drive.run),
          mock.patch("subprocess.Popen", side_effect=drive.popen),
          mock.patch("subprocess.check_output", return_value=b"1 vendor Test Optical RR02 USB Unsupported\n"),
          mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True)),
          mock.patch("cli.confirm_write", approve)):
        blank = run_cli("inspect", "--history")
        assert blank["medium"] == "DVD-R" and blank["blank"] and blank["history"] == []
        assert blank["free_blocks"] == drive.free_blocks and run_cli()["free_blocks"] == blank["free_blocks"]
        report, prompt = browse("\n")
        assert "Ready for first write · DVD-R · 0 sessions · 0 files" in report
        assert "Drag files" in prompt and run_cli()["recorded_sessions"] == 0
        drive.medium = "DVD+R DL"
        run_cli(third, status_code=1, reason="UNSUPPORTED_MEDIA")
        approve.assert_not_called()
        drive.medium = "DVD-R"
        drive.free_override = cd_device.DVD_R_CAPACITY * 2
        run_cli("plan", "--blank-test-disc", status_code=1, reason="UNSUPPORTED_MEDIA")
        drive.free_override = None
        run_cli(large, status_code=1, reason="FILE_TOO_LARGE")
        assert not drive.raw_reads and not drive.write_hashes

        approve.return_value = False
        assert run_cli(third)["status"] == "cancelled"
        approve.assert_called_once()
        summary = approve.call_args.args[0]
        assert summary["medium"] == "DVD-R" and summary["target_session"] == 1
        assert "experimental" in summary["disc"] and summary["keep_open"]
        assert not drive.write_hashes

        first_plan = run_cli("plan", "--blank-test-disc")
        first_path = Path(first_plan["plan_path"])
        assert first_plan["target_lba"] == 0 and first_plan["keep_open"] and first_plan["new_files"] == 4
        assert first_plan["budget_blocks"] == 0xFF00 + 65_536
        assert first_plan["medium"] == "DVD-R" and "experimental" in first_plan["disc"]
        approve.return_value = False
        assert run_cli("append", "--plan", first_path)["status"] == "cancelled"
        assert not drive.write_hashes
        approve.return_value = True
        result = run_cli("append", "--plan", first_path)
        assert result["status"] == "verified" and result["session"] == 1
        assert result["image_sha256"] == first_plan["image_sha256"] == drive.write_hashes[0]
        first_files, dirs = read_image(drive.disc, 0, drive.ranges)
        verify(first_files, dirs, SESSIONS[0], {}, drive.ranges[-1])

        drive.closed = True
        assert not run_cli("inspect", reason="DISC_CLOSED")["appendable"]
        readback = run_cli("verify", "--plan", first_path)
        assert readback["status"] == "verified" and readback["session"] == 1 and not readback["appendable"]
        report, prompt = browse("\n")
        assert "Closed disc" in report and "ascii.txt" in report and "Drag files" not in prompt
        drive.closed = False
        drive.damaged = True
        run_cli("plan", "--test-disc", *second.iterdir(), status_code=1, reason="DAMAGED_TRACK")
        drive.damaged = False
        drive.free_override = 0
        run_cli("plan", "--test-disc", *second.iterdir(), status_code=1, reason="DISC_FULL")
        assert run_cli("verify", "--plan", first_path)["free_blocks"] == 0
        drive.free_override = 1000
        run_cli("plan", "--test-disc", *second.iterdir(), status_code=1, reason="INSUFFICIENT_SPACE")
        drive.free_override = None
        drive.block_size = 2352
        run_cli("inspect", status_code=1, reason="UNRECOGNIZED_DISC")
        drive.block_size = BLOCK
        drive.short_read = True
        run_cli("inspect", reason="DISC_READ_FAILED")
        drive.short_read = False

        # Add a synthetic UDF bridge signature immediately after the ISO descriptor set.
        with drive.disc.open("r+b") as image:
            for lba in range(16, 48):
                image.seek(lba * BLOCK)
                if image.read(1) == b"\xff":
                    break
            else:
                raise AssertionError("missing ISO descriptor terminator")
            bridge = (lba + 1) * BLOCK
            image.seek(bridge)
            original = image.read(7)
            image.seek(bridge)
            image.write(b"\x00BEA01\x01")
        run_cli("plan", "--test-disc", *second.iterdir(), status_code=1, reason="UNSUPPORTED_FORMAT")
        with drive.disc.open("r+b") as image:
            image.seek(bridge)
            image.write(original)
        assert len(drive.write_hashes) == 1

        plan = run_cli("plan", "--test-disc", *second.iterdir())
        path = Path(plan["plan_path"])
        assert plan["target_lba"] == drive.addresses[1] and plan["target_session"] == 2
        media, tracks, identity = cd_device.current_disc()
        mismatched = (media, [replace(tracks[0], blocks=tracks[0].blocks + 1), *tracks[1:]], identity)
        with (mock.patch("physical.current_disc", return_value=mismatched),
              mock.patch("dedicated_cd._read_track", side_effect=AssertionError("mismatched disc was read"))):
            report = physical._readback_status(path, physical._load_ready(path), native_exit=0,
                                              write_reason=None, progress=mock.Mock())
        assert report["status"] == "verify_failed" and report["reason"] == "SESSION_GEOMETRY_MISMATCH"

        def replace_disc(_):
            drive.insertion += 1
            return True

        approve.side_effect = replace_disc
        run_cli("append", "--plan", path, status_code=1, reason="DISC_CHANGED")
        drive.insertion -= 1
        approve.side_effect = None
        assert len(drive.write_hashes) == 1
        pending_ranges = []

        def delay_track_registration(*args, **kwargs):
            original = drive.ranges
            process = drive.popen(*args, **kwargs)
            pending_ranges.extend(drive.ranges)
            drive.ranges = original
            return process

        def publish_tracks(_):
            assert pending_ranges
            drive.ranges = pending_ranges

        with (mock.patch("subprocess.Popen", side_effect=delay_track_registration),
              mock.patch("physical.sleep", side_effect=publish_tracks) as wait):
            result = run_cli("append", "--plan", path)
        wait.assert_called_once()
        assert result["status"] == "verified" and result["files"] == 6
        assert result["image_sha256"] == plan["image_sha256"] == drive.write_hashes[1]
        run_cli("append", "--plan", path, status_code=1, reason="ATTEMPT_EXISTS")
        assert run_cli("verify", "--plan", path)["status"] == "verified"

        # Both an altered previous directory and altered new image bytes are readback failures.
        for offset in (16 * BLOCK + 40, drive.addresses[1] * BLOCK):
            with drive.disc.open("r+b") as image:
                image.seek(offset)
                old_byte = image.read(1)
                image.seek(offset)
                image.write(bytes([old_byte[0] ^ 1]))
            run_cli("verify", "--plan", path, status_code=1, reason="READBACK_MISMATCH")
            with drive.disc.open("r+b") as image:
                image.seek(offset)
                image.write(old_byte)
        second_files, dirs = read_image(drive.disc, drive.addresses[1], drive.ranges)
        expected = {**SESSIONS[0], **SESSIONS[1]}
        verify(second_files, dirs, expected, first_files, drive.ranges[-1])

        quiet, prompt = browse(shlex.quote(str(third)) + "\n", terminal=False)
        assert "新增 B.txt" not in quiet and "Drag files" not in prompt and len(drive.write_hashes) == 2
        report, progress = browse(str(third).replace(" ", "\\ ") + "\n")
        assert "Ready to append · DVD-R · 2 sessions · 6 files" in report and "新增 B.txt" in report
        assert "Verified · Session 3 · 7 files on disc" in report
        assert "Next write LBA" not in report and "SHA-256" not in report
        assert "35%  Writing" in progress and "99%  Reading back" in progress
        assert "99%  Checking disc" in progress and "100%  Complete" in progress
        assert progress.split("\r", 1)[1].count("\n") == 1
        files, dirs = read_image(drive.disc, drive.addresses[2], drive.ranges)
        verify(files, dirs, {**expected, third.name: third.read_bytes()}, second_files, drive.ranges[-1])
        report = run_cli("inspect", "--history")
        assert report["appendable"] and report["next_writable_lba"] == drive.addresses[3]
        assert [row["files"] for row in report["history"]] == [4, 6, 7]
        assert len(drive.write_hashes) == 3
        assert run_cli("verify", "--plan", first_path)["session"] == 1
        assert run_cli("verify", "--plan", path)["session"] == 2

        never_written = work / "never-written.txt"
        never_written.write_bytes(b"Unwritten synthetic test file")
        for case in ("restored", "failed", "disc_unconfirmed"):
            ready = Path(run_cli("plan", never_written)["plan_path"])
            drive_commands = []
            original_insertion = drive.insertion

            def interrupt_before_write(args, **kwargs):
                if args[:2] == ["/usr/sbin/diskutil", "unmountDisk"]:
                    drive_commands.append("unmount")
                    if case == "disc_unconfirmed":
                        drive.insertion += 1
                    else:
                        image = ready.parent / physical.IMAGE_NAME
                        with image.open("r+b") as stream:
                            stream.write(b"X")
                if args[:2] == ["/usr/sbin/diskutil", "mountDisk"]:
                    drive_commands.append("mount")
                    if case == "failed":
                        raise subprocess.CalledProcessError(1, args)
                    return subprocess.CompletedProcess(args, 0, b"", b"")
                return drive.run(args, **kwargs)

            reason = "DISC_CHANGED" if case == "disc_unconfirmed" else "IMAGE_MISMATCH"
            with mock.patch("subprocess.run", side_effect=interrupt_before_write):
                failed = run_cli("append", "--plan", ready, status_code=1, reason=reason)
            assert failed["status"] == "not_written" and failed["mount_recovery"] == case
            assert drive_commands == (["unmount"] if case == "disc_unconfirmed" else ["unmount", "mount"])
            assert len(drive.write_hashes) == 3
            drive.insertion = original_insertion
            if case != "disc_unconfirmed":
                assert run_cli("verify", "--plan", ready, status_code=1, reason=reason)["mount_recovery"] == case
                run_cli("append", "--plan", ready, status_code=1, reason="ATTEMPT_EXISTS")

        drive.medium = "DVD-R DL"
        run_cli("inspect", status_code=1, reason="UNSUPPORTED_MEDIA")
        drive.medium = "DVD-ROM"
        drive.closed = True
        report = run_cli("inspect", "--history", reason="READ_ONLY_MEDIA")
        assert [row["files"] for row in report["history"]] == [4, 6, 7] and not report["appendable"]
        assert run_cli("verify", "--plan", path)["session"] == 2
        report, prompt = browse(shlex.quote(str(third)) + "\n")
        assert "DVD-ROM" in report and "read-only media" in report and third.name in report
        assert "Drag files" not in prompt and len(drive.write_hashes) == 3
    print("PASS DVD-R first write and two appends, exact image hashes, Chinese paths, file hashes and old extents")
    print("PASS automatic DVD-R selection, per-plan confirmation, insertion changes, UDF bridge, capacity, short read and media gates")
    for index, ((start, end), digest) in enumerate(zip(drive.ranges, drive.write_hashes), 1):
        print(f"Simulated session {index}, start LBA {start}, {end - start} image blocks, SHA-256 {digest}")


def check_plus_workflow(work):
    drive = FileDVD(work)
    drive.medium = "DVD+R"
    drive.status_label = "DVD+RW"
    approve = mock.Mock(return_value=True)
    payload = work / "selected.txt"
    payload.write_text("synthetic data", encoding="utf-8")
    with (mock.patch("physical.Path.home", return_value=work / "home"),
          mock.patch("os.open", side_effect=drive.open),
          mock.patch("stat.S_ISCHR", return_value=True),
          mock.patch("subprocess.run", side_effect=drive.run),
          mock.patch("subprocess.Popen", side_effect=drive.popen),
          mock.patch("subprocess.check_output", return_value=b"1 vendor Test Optical RR02 USB Unsupported\n"),
          mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True)),
          mock.patch("cli.confirm_write", approve)):
        report = run_cli(reason="DVD_PLUS_R_TEST_ONLY")
        assert report["medium"] == "DVD+R" and report["blank"] and not report["appendable"]
        assert report["free_blocks"] == 2_295_104 and report["next_writable_lba"] == 0
        assert run_cli("inspect", "--history", reason="DVD_PLUS_R_TEST_ONLY")["history"] == []
        run_cli(payload, status_code=1, reason="BLANK_DISC")
        drive.profile = 26
        report = run_cli("plan", "--blank-test-disc", status_code=1, reason="UNSUPPORTED_MEDIA")
        assert report["medium"] == "DVD+RW"
        drive.profile = 43
        run_cli("plan", "--blank-test-disc", status_code=1, reason="UNRECOGNIZED_DISC")
        drive.profile = 27
        drive.diskutil_label = "DVD+RW"
        run_cli("plan", "--blank-test-disc", status_code=1, reason="UNRECOGNIZED_DISC")
        drive.diskutil_label = None
        plan = run_cli("plan", "--blank-test-disc")
        assert plan["medium"] == "DVD+R" and plan["target_lba"] == 0 and plan["keep_open"]
        assert not drive.raw_reads and not drive.write_hashes
        approve.assert_not_called()

        path = Path(plan["plan_path"])
        result = run_cli("append", "--plan", path)
        approve.assert_called_once()
        assert result["status"] == "verified" and result["files"] == 4 and result["session"] == 1
        assert result["image_sha256"] == plan["image_sha256"] == drive.write_hashes[0]
        files, dirs = read_image(drive.disc, 0, drive.ranges)
        verify(files, dirs, SESSIONS[0], {}, drive.ranges[-1])
        inspected = run_cli("inspect")
        assert inspected["appendable"] and inspected["next_writable_lba"] == drive.addresses[1]
        approve.return_value = False
        report, prompt = browse(shlex.quote(str(payload)) + "\n")
        assert "Ready to append · DVD+R" in report and "Drag files" in prompt
        assert approve.call_args.args[0]["target_session"] == 2
        assert "plan_path" not in run_cli(payload)
        assert approve.call_args.args[0]["target_session"] == 2
        assert len(drive.write_hashes) == 1

        # Simulate the external writer inserting a second session before SameDisc continues.
        second = work / "B"
        make_source(second, SESSIONS[1])
        source, metadata, previous, ranges = prepare_data_source(cd_device.current_disc(allow_dvd_plus=True))
        additions = {name: (second / name, physical.file_state(second / name)[1]) for name in SESSIONS[1]}
        image = work / "external.iso"
        build_append_image(image, metadata, source, drive.addresses[1], previous, ranges, additions, set())
        drive.ranges = append_image(drive.disc, image, drive.addresses[1], drive.ranges)
        earlier, _ = read_image(drive.disc, drive.addresses[1], drive.ranges)
        third = work / "C"
        make_source(third, SESSIONS[2])
        paths = [third / "New Files", third / "final.txt"]

        first_file_lba = earlier["ascii.txt"][0].lba
        with drive.disc.open("r+b") as disc_file:
            disc_file.seek(first_file_lba * BLOCK)
            original = disc_file.read(1)
            disc_file.seek(first_file_lba * BLOCK)
            disc_file.write(bytes([original[0] ^ 1]))
        run_cli("plan", "--test-disc", *paths, status_code=1, reason="UNVERIFIED_TEST_DISC")
        with drive.disc.open("r+b") as disc_file:
            disc_file.seek(first_file_lba * BLOCK)
            disc_file.write(original)

        append_plan = run_cli("plan", "--test-disc", *paths)
        assert append_plan["source_session"] == 2 and append_plan["target_lba"] == drive.addresses[2]
        assert (append_plan["retained_files"], append_plan["new_files"]) == (6, 2)
        assert len(drive.write_hashes) == 1
        approve.return_value = True
        result = run_cli("append", "--plan", append_plan["plan_path"])
        assert result["status"] == "verified" and result["session"] == 3 and result["files"] == 8
        actual, dirs = read_image(drive.disc, drive.addresses[2], drive.ranges)
        verify(actual, dirs, SESSIONS[0] | SESSIONS[1] | SESSIONS[2], earlier, drive.ranges[-1])
        assert len(drive.write_hashes) == 2
    print("PASS DVD+R profile and fixture gating, initial verification, external session import, and third write")


if __name__ == "__main__":
    from dedicated_workflow import run_inline

    with (TemporaryDirectory(prefix="samedisc-dvd-r-") as directory,
          mock.patch("write_worker.run_confirmed", side_effect=run_inline)):
        check_workflow(Path(directory))
    with (TemporaryDirectory(prefix="samedisc-dvd-plus-r-") as directory,
          mock.patch("write_worker.run_confirmed", side_effect=run_inline)):
        check_plus_workflow(Path(directory))

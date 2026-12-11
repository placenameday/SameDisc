#!/usr/bin/env python3
"""Regression checks for device privacy and input rejection."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
import errno
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from offline_sessions import BLOCK, InvalidImage
import cd_device
import cli
import cli_plan
import finder_view
from append_image import build_append_image
from disc_diagnostics import _probe_session
from fixture_disc import NEXT_LBA, make_disc, read_disc
from iso9660 import DirectoryLimitExceeded, Entry
from joliet_names import DiscNameError


DRUTIL = ("/usr/bin/drutil", "status", "-xml")
LIST = ("/usr/sbin/diskutil", "list", "-plist", "external", "physical")
INFO = ("/usr/sbin/diskutil", "info", "-plist", "disk4")
SERIAL = "synthetic-serial-must-not-escape"
LABEL = "synthetic-label-must-not-escape"
NAME = "synthetic-filename-must-not-escape"
PRESENT = "<mediaIsPresent/>"
IDENTITY = f'<discInfo><discInfoBlock><discIdentification value="{SERIAL}"/></discInfoBlock></discInfo>'
TRACK = ('<trackInfoList><trackinfo><trackNumber value="1"/><sessionNumber value="1"/>'
         '<startAddress blockAddress="0"/><size blockCount="400"/><dataMode value="2"/></trackinfo></trackInfoList>')
MEDIUM = '<mediaType value="CD-R"/>'


def device_xml(state):
    return ('Optical status\n<?xml version="1.0"?><root><statusfordevice>'
            f'<device><product name="Test Optical"/></device><deviceStatus>{state}</deviceStatus>'
            '</statusfordevice></root>').encode()


def read_status(reply, *args, **kwargs):
    values = {DRUTIL: reply, LIST: plistlib.dumps({"AllDisksAndPartitions": [
        {"Content": "CD_partition_scheme", "DeviceIdentifier": "disk4", "VolumeName": LABEL}]}),
        INFO: plistlib.dumps({"WholeDisk": True, "DeviceBlockSize": 2352, "OpticalMediaType": "CD-R",
                              "VolumeName": LABEL})}
    assert args[0] in values, args
    return subprocess.CompletedProcess(args[0], 0, values[args[0]], b"")


def inspect_json(reply, reason, *, files_read=False, history=False, probe=None):
    stdout, stderr = StringIO(), StringIO()
    real_open = os.open
    with (mock.patch("cd_device.subprocess.run", side_effect=lambda *args, **kwargs: read_status(reply, *args, **kwargs)),
          mock.patch("disc_diagnostics.os.open", side_effect=lambda path, flags: real_open(os.devnull, flags)),
          mock.patch("disc_diagnostics.capture_session_metadata", side_effect=probe,
                     return_value=({}, {NAME: Entry(20, 3, False)}, [])) as capture,
          redirect_stdout(stdout), redirect_stderr(stderr)):
        result = cli.main(["inspect", "--json", *(["--history"] if history else [])])
    text = stdout.getvalue() + stderr.getvalue()
    assert all(sentinel not in text for sentinel in (SERIAL, LABEL, NAME)), text
    report = json.loads(stdout.getvalue())
    assert report["reason"] == reason, report
    assert capture.called == files_read
    assert result == (0 if files_read else 1)
    return report


def check_devices():
    assert inspect_json(b'<?xml version="1.0"?><root/>', "NO_DRIVE")
    inspect_json(b'<?xml version="1.0"?><root><statusfordevice/><statusfordevice/></root>', "MULTIPLE_DRIVES")
    inspect_json(device_xml(""), "NO_DISC")
    with (mock.patch("cd_device.subprocess.run", side_effect=lambda *args, **kwargs: read_status(device_xml(""), *args, **kwargs)),
          redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr):
        assert cli.main([]) == 1
    assert "Test Optical" in stderr.getvalue() and "Insert a disc" in stderr.getvalue() and not stdout.getvalue()
    inspect_json(device_xml("<mediaIsBusy/>"), "DEVICE_BUSY")
    inspect_json(device_xml(PRESENT), "UNRECOGNIZED_DISC")
    inspect_json(device_xml(PRESENT + '<mediaInfo><mediaType value="DVD-RW"/></mediaInfo>'), "UNSUPPORTED_MEDIA")
    inspect_json(device_xml(PRESENT + '<mediaInfo><mediaType value="CD-R"/><blank/></mediaInfo>'), "NOT_BLANK_CD")
    inspect_json(device_xml(PRESENT + '<mediaInfo/>'), "BAD_DEVICE_RESPONSE")
    inspect_json(b'<?xml version="1.0"?><root>', "BAD_DEVICE_RESPONSE")
    report = inspect_json(device_xml(PRESENT + f"<mediaInfo>{MEDIUM}{TRACK}{IDENTITY}</mediaInfo>"),
                          "DISC_CLOSED", files_read=True)
    assert report["files"] == 1 and not report["appendable"] and report["free_blocks"] == 0
    with mock.patch("cd_device.subprocess.run", side_effect=subprocess.TimeoutExpired("drutil", 1)):
        try:
            cd_device.current_cd()
        except cd_device.DiscStatusError as error:
            assert error.reason == "DEVICE_UNAVAILABLE"
        else:
            raise AssertionError("timeout did not fail closed")
    with mock.patch("cd_device.subprocess.run") as run:
        try:
            cd_device.commands("/usr/bin/drutil", "burn")
        except cd_device.DiscStatusError as error:
            assert error.reason == "UNSUPPORTED_DEVICE_QUERY"
        else:
            raise AssertionError("write command escaped the device allowlist")
        run.assert_not_called()
    print("PASS read-only device allowlist, reason codes, and private markers absent from CLI output")


def check_disc_failures():
    readonly = device_xml(PRESENT + f'<mediaInfo><mediaType value="CD-ROM"/>{TRACK}</mediaInfo>')
    with mock.patch.object(cd_device, "_whole_media_node", return_value=("disk4", "synthetic-readonly")):
        report = inspect_json(readonly, "READ_ONLY_MEDIA", files_read=True, history=True)
    assert "writable CD-R" in report["hint"] and report["history"][0]["files"] == 1
    ongoing = PRESENT + f"<mediaInfo>{MEDIUM}{TRACK}{IDENTITY}<appendable/>"
    full = device_xml(ongoing + '<freeSpace blockCount="0"/></mediaInfo>')
    report = inspect_json(full, "DISC_FULL", files_read=True)
    assert report["files"] == 1 and report["free_blocks"] == 0 and not report["appendable"]
    unknown = inspect_json(device_xml(ongoing + "</mediaInfo>"), "NO_WRITABLE_SPACE", files_read=True)
    assert unknown["free_blocks"] is None and not unknown["appendable"]

    track1 = TRACK.removeprefix("<trackInfoList>").removesuffix("</trackInfoList>")
    track2 = ('<trackinfo><trackNumber value="2"/><sessionNumber value="2"/><dataMode value="1"/>'
              '<startAddress blockAddress="12000"/><size blockCount="400"/>{}</trackinfo>')
    for marked, expected in (("<damaged/>", "DAMAGED_TRACK"), ("", "DIRECTORY_UNVERIFIED")):
        track_list = f"<trackInfoList>{track1}{track2.format(marked)}</trackInfoList>"
        disc = device_xml(PRESENT + f"<mediaInfo>{MEDIUM}{track_list}{IDENTITY}</mediaInfo>")

        def read_directory(tracks, read, *, source_session, **kwargs):
            if source_session == 2:
                raise InvalidImage(NAME)
            return {}, {NAME: Entry(20, 3, False)}, []

        history = inspect_json(disc, expected, files_read=True, history=True, probe=read_directory)
        assert not history["appendable"] and history["history"][0]["files"] == 1
        assert history["history"][1]["reason"] == expected and "inspect --history" in history["hint"]

    def short_read(tracks, read, **kwargs):
        read(16)

    report = inspect_json(full, "DISC_READ_FAILED", files_read=True, probe=short_read)
    assert "inspect --history" in report["hint"]
    stdout = StringIO()
    with mock.patch("cli.create_plan", side_effect=OSError(errno.ENOSPC, NAME)), redirect_stdout(stdout):
        assert cli.main(["plan", "--fixture", "nero", "sample.txt", "--json"]) == 1
    assert json.loads(stdout.getvalue())["reason"] == "WORKSPACE_FULL" and NAME not in stdout.getvalue()
    short = cli_plan.CliError("WORKSPACE_FULL", "Insufficient local space.",
                              details={"required_bytes": 10 * 1024**2, "free_bytes": 10 * 1024**2 - 1})
    with (mock.patch("cli.create_plan", side_effect=short), redirect_stderr(StringIO()) as diagnostic,
          redirect_stdout(StringIO()) as report):
        assert cli.main(["plan", "--fixture", "nero", NAME]) == 1
        assert cli.main(["plan", "--fixture", "nero", NAME, "--json"]) == 1
    assert "Not enough space on this Mac" in diagnostic.getvalue() and "1 B short" in diagnostic.getvalue()
    assert "disc space" not in diagnostic.getvalue() and NAME not in diagnostic.getvalue() + report.getvalue()
    result = json.loads(report.getvalue())
    assert result["required_bytes"] - result["free_bytes"] == 1 and "free_blocks" not in result
    print("PASS full, closed, unknown capacity, short read, damaged history and local storage diagnostics")


def check_image_boundaries(work):
    with mock.patch("cd_device.commands", side_effect=AssertionError("fixture touched the device")):
        fixture = make_disc(work, "nero")
        source, metadata, previous, ranges = read_disc(fixture, "nero")
        path = work / "payload.txt"
        path.write_bytes(b"payload")
        addition = (path, sha256(path.read_bytes()).hexdigest())
        for invalid in ("ASCII.TXT", "ascii.txt.", "ascii.txt ", "ascii\u200b.txt", "CONIN$.txt", "COM¹.txt", "🥾.txt"):
            with mock.patch("append_image._run_xorriso") as run:
                try:
                    build_append_image(work / "result.iso", metadata, source, NEXT_LBA,
                                       previous, ranges, {invalid: addition}, set())
                except DiscNameError:
                    pass
                else:
                    raise AssertionError(invalid)
                run.assert_not_called()
        boot_record = bytes([0]) + b"CD001\x01" + bytes(BLOCK - 7)
        boot = work / "boot-record.iso"
        image = bytearray(fixture.read_bytes())
        image[17 * BLOCK:18 * BLOCK] = boot_record
        boot.write_bytes(image)
        try:
            read_disc(boot, "nero")
        except InvalidImage as error:
            assert "unsupported volume descriptor type 0" in str(error)
        else:
            raise AssertionError("boot metadata passed capture")
        with (mock.patch("cli_plan.FREE_BLOCKS", 1),
              mock.patch("cli_plan.file_state", side_effect=AssertionError("selected file should not be read"))):
            try:
                cli_plan.create_plan("nero", [str(path)])
            except cli_plan.CliError as error:
                assert error.reason == "INSUFFICIENT_SPACE"
                assert error.details["required_blocks"] > error.details["free_blocks"] == 1
            else:
                raise AssertionError("capacity limit bypassed")

        def grow_input(_):
            path.write_bytes(b"changed size")

        try:
            cli_plan.input_manifest([str(path)], previous, check_capacity=grow_input)
        except cli_plan.CliError as error:
            assert error.reason == "INPUT_CHANGED"
        else:
            raise AssertionError("input size changed after the capacity check")
    print("PASS core rejects conflicting names and boot records; fixture remains isolated from devices")


def check_rock_ridge(work):
    source = work / "data"
    source.mkdir()
    (source / "note.txt").write_bytes(b"fixture")
    for option in ("-R", "--norock"):
        image = work / f"{option}.iso"
        subprocess.run(["xorriso", "-no_rc", "-as", "mkisofs", option, "-J", "-o", str(image), str(source)],
                       check=True, capture_output=True)
        with image.open("rb") as stream:
            track = cd_device.Track(1, 1, 0, image.stat().st_size // BLOCK, 1, False, False, None)
            report = _probe_session([track], track, stream.fileno(), BLOCK)
            if option == "-R":
                assert report["reason"] == "UNSUPPORTED_FORMAT" and "Rock Ridge/SUSP" in report["message"]
            else:
                assert report["reason"] is None and report["files"] == 1
                with mock.patch("session_image.MAX_DIRECTORY_BLOCKS", 0):
                    limited = _probe_session([track], track, stream.fileno(), BLOCK)
                    assert limited["reason"] == DirectoryLimitExceeded.reason
    print("PASS inspection distinguishes unsupported Rock Ridge and directory budget from readable ISO/Joliet")


def check_hybrid_dvd(work):
    source = work / "hybrid-source"
    source.mkdir()
    (source / "shared.txt").write_bytes(b"Both trees")
    (source / "mac-only.txt").write_bytes(b"Only in the Mac tree")
    for partition_map in (False, True):
        image = work / f"hfs-{partition_map}.iso"
        options = ["-part"] if partition_map else []
        subprocess.run(["mkisofs", "-quiet", "-hfs", *options, "-J", "-hide", "mac-only.txt",
                        "-hide-joliet", "mac-only.txt", "-o", str(image), str(source)], check=True, capture_output=True)
        with image.open("rb") as stream:
            track = cd_device.Track(1, 1, 0, image.stat().st_size // BLOCK, 1, False, False, None)
            report = _probe_session([track], track, stream.fileno(), BLOCK, medium="DVD+R")
            assert report["reason"] == "UNSUPPORTED_FORMAT" and "cannot preserve" in report["message"]
    print("PASS hybrid DVDs with Mac-only data are rejected before planning")


def check_finder_view(work):
    track = cd_device.Track(4, 4, 7680, 464, 1, False, False, None)
    disc = ({"whole_disk": "disk4", "medium": "DVD+R"}, [track], None)
    entries = {"记录.txt": Entry(7780, 3, False)}
    old = str(work / "First")
    calls = []
    current = old
    mount_error = b""
    busy = False
    tty = False

    def run(command, **kwargs):
        nonlocal current
        argv = tuple(command)
        calls.append(argv)
        status = 0
        if argv == ("/usr/bin/sudo", "-v"):
            pass
        elif argv == ("/usr/sbin/diskutil", "unmount", "/dev/disk4"):
            if busy:
                return subprocess.CompletedProcess(argv, 1)
            current = None
        elif "/sbin/mount_cd9660" in argv:
            privileged = argv[:2] == ("/usr/bin/sudo", "-n")
            assert argv[2 if privileged else 0:-1] == (
                "/sbin/mount_cd9660", "-r", "-o", "rdonly,nodev,noexec,nosuid", "-s", "7680", "/dev/disk4")
            assert Path(argv[-1]).parent == work
            if mount_error and not privileged:
                return subprocess.CompletedProcess(argv, 1, b"", mount_error)
            current = argv[-1]
            (Path(current) / "记录.txt").write_bytes(b"ABC")
        elif argv == ("/usr/bin/open", "-a", "Finder", current):
            pass
        elif argv == ("/usr/sbin/diskutil", "mount", "readOnly", "/dev/disk4"):
            current = old
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(argv, status)

    def execute():
        with redirect_stdout(StringIO()) as output:
            status = cli.main(["open", "--json"])
        return status, json.loads(output.getvalue())

    with (mock.patch.object(finder_view, "_drive_lock", return_value=nullcontext()),
          mock.patch.object(finder_view, "_application_root", return_value=work),
          mock.patch.object(finder_view, "current_disc", return_value=disc),
          mock.patch.object(finder_view, "disk_info", side_effect=lambda _: {"MountPoint": current}),
          mock.patch.object(finder_view, "_read_track", return_value=nullcontext()),
          mock.patch.object(finder_view, "_capture", return_value=({}, entries, [])),
          mock.patch("os.path.ismount", side_effect=lambda path: str(path) == current),
          mock.patch("os.statvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)),
          mock.patch("subprocess.run", side_effect=run),
          mock.patch("sys.stdin", mock.Mock(isatty=lambda: tty)), redirect_stderr(StringIO())):
        status, report = execute()
        assert status == 0 and (report["status"], report["session"], report["files"], report["read_only"]) == ("opened", 4, 1, True)
        assert execute() == (status, report)
        assert all(call[0] != "/usr/bin/sudo" for call in calls)

        current = old
        mount_error = b"Resource busy"
        status, report = execute()
        assert status == 1 and report["reason"] == "MOUNT_FAILED" and current == old
        assert calls[-1] == ("/usr/sbin/diskutil", "mount", "readOnly", "/dev/disk4")
        mount_error = b"Operation not permitted"
        status, report = execute()
        assert status == 1 and report["reason"] == "TERMINAL_REQUIRED" and current == old
        assert all(call[0] != "/usr/bin/sudo" for call in calls)
        tty = True
        status, report = execute()
        assert status == 0 and report["session"] == 4 and calls.count(("/usr/bin/sudo", "-v")) == 1
        assert execute() == (status, report)
        assert calls.count(("/usr/bin/sudo", "-v")) == 1
        current = old
        busy = True
        calls.clear()
        status, report = execute()
        assert status == 1 and report["reason"] == "FINDER_VOLUME_BUSY" and current == old
        assert calls == [("/usr/sbin/diskutil", "unmount", "/dev/disk4")]
    print("PASS Finder verifies and reuses the latest read-only mount, requesting approval only on a permission denial")


if __name__ == "__main__":
    check_devices()
    check_disc_failures()
    with TemporaryDirectory(prefix="samedisc-boundaries-") as directory:
        check_image_boundaries(Path(directory))
        check_rock_ridge(Path(directory))
        check_hybrid_dvd(Path(directory))
    with TemporaryDirectory(prefix="samedisc-finder-view-") as directory:
        check_finder_view(Path(directory))

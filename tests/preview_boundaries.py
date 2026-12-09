#!/usr/bin/env python3
"""Regression checks for device privacy and input rejection."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import subprocess
from tempfile import TemporaryDirectory
from unittest import mock

from offline_sessions import BLOCK, InvalidImage
import cd_device
import cli
import cli_plan
from append_image import build_append_image
from fixture_disc import NEXT_LBA, make_disc, read_disc
from iso9660 import Entry
from joliet_names import JolietNameError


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


def inspect_json(reply, reason, *, files_read=False):
    stdout, stderr = StringIO(), StringIO()
    real_open = os.open
    with (mock.patch("cd_device.subprocess.run", side_effect=lambda *args, **kwargs: read_status(reply, *args, **kwargs)),
          mock.patch("cli.os.open", side_effect=lambda path, flags: real_open(os.devnull, flags)),
          mock.patch("cli.capture_session_metadata", return_value=({}, {NAME: Entry(20, 3, False)}, [])) as capture,
          redirect_stdout(stdout), redirect_stderr(stderr)):
        result = cli.main(["inspect", "--json"])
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
    inspect_json(device_xml("<mediaIsBusy/>"), "DEVICE_BUSY")
    inspect_json(device_xml(PRESENT), "UNRECOGNIZED_DISC")
    inspect_json(device_xml(PRESENT + '<mediaInfo><mediaType value="DVD-R"/></mediaInfo>'), "UNSUPPORTED_MEDIA")
    inspect_json(device_xml(PRESENT + '<mediaInfo><mediaType value="CD-R"/><blank/></mediaInfo>'), "BLANK_DISC")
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
                except JolietNameError:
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
        with mock.patch("cli_plan.FREE_BLOCKS", 1):
            try:
                cli_plan.create_plan("nero", [str(path)])
            except cli_plan.CliError as error:
                assert error.reason == "INSUFFICIENT_SPACE"
            else:
                raise AssertionError("capacity limit bypassed")
    print("PASS core rejects conflicting names and boot records; fixture remains isolated from devices")


if __name__ == "__main__":
    check_devices()
    with TemporaryDirectory(prefix="samedisc-boundaries-") as directory:
        check_image_boundaries(Path(directory))

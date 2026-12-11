#!/usr/bin/env python3
"""Exercise ordinary DVD+R continuation with synthetic ISO/Joliet sessions."""

import errno
import os
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
from unittest import mock

from dedicated_workflow import run_inline
from dvd_r_workflow import FileDVD, browse, changed_bytes, run_cli
from offline_sessions import BLOCK, append_image, read_image, verify
from session_image import write_initial_iso
from sessions import make_source


def run(work):
    drive = FileDVD(work)
    drive.medium = "DVD+R"
    drive.status_label = "DVD+RW"  # drutil's XML label is ambiguous; the MMC profile is 27.
    originals = {"记录/前一次.txt": b"D" * (70 * BLOCK + 7), "empty.txt": b""}
    source = work / "source"
    make_source(source, originals)
    first = work / "first.iso"
    write_initial_iso(first, source, "EXTERNAL_DATA")
    second = work / "补充.txt"
    second.write_bytes(b"ordinary second session\n")
    third = work / "后续.txt"
    third.write_bytes(b"ordinary third session\n")
    approve = mock.Mock(return_value=True)

    with (mock.patch("write_worker.run_confirmed", side_effect=run_inline),
          mock.patch("physical.Path.home", return_value=work / "home"),
          mock.patch("os.open", side_effect=drive.open),
          mock.patch("stat.S_ISCHR", return_value=True),
          mock.patch("subprocess.run", side_effect=drive.run),
          mock.patch("subprocess.Popen", side_effect=drive.popen),
          mock.patch("subprocess.check_output", return_value=b"1 vendor Test Optical RR02 USB Unsupported\n"),
          mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True)),
          mock.patch("cli.confirm_write", approve)):
        assert run_cli("inspect", reason="DVD_PLUS_R_TEST_ONLY")["blank"]
        run_cli("plan", second, status_code=1, reason="BLANK_DISC")
        run_cli(second, status_code=1, reason="BLANK_DISC")
        assert drive.raw_reads == 0
        drive.ranges = append_image(drive.disc, first, 0, [])

        for profile, reason in ((26, "UNSUPPORTED_MEDIA"), (43, "UNRECOGNIZED_DISC"), (None, "UNRECOGNIZED_DISC")):
            drive.profile = profile
            run_cli("inspect", status_code=1, reason=reason)
            run_cli("plan", second, status_code=1, reason=reason)
        drive.profile = 27
        assert drive.raw_reads == 0
        drive.diskutil_label = "DVD+RW"
        run_cli("plan", second, status_code=1, reason="UNRECOGNIZED_DISC")
        drive.diskutil_label = None

        report = run_cli("inspect", "--history")
        assert report["appendable"] and report["medium"] == "DVD+R"
        assert report["history"][0]["filesystems"] == ["ISO9660", "Joliet"]
        assert report["files"] == len(originals) and report["next_writable_lba"] == drive.addresses[1]
        # Hash an unchanged DVD file in bounded reads, including a partial last sector.
        pread = os.pread
        with mock.patch("os.pread", wraps=pread) as reads, mock.patch("cli_plan.MAX_ISO_FILE_BYTES", BLOCK):
            assert run_cli("plan", source / "记录")["status"] == "no_changes"
        assert [c.args[1] // BLOCK for c in reads.call_args_list if c.args[1] > BLOCK] == [32, 32, 7]

        def one_sector(fd, size, offset):
            if size > BLOCK:
                raise OSError(errno.EINVAL, "simulated single-sector drive")
            return pread(fd, size, offset)

        with mock.patch("os.pread", side_effect=one_sector):
            assert run_cli("plan", source / "记录")["status"] == "no_changes"
        with mock.patch("os.pread", side_effect=lambda fd, size, pos: pread(fd, size, pos) if size == BLOCK else b""):
            run_cli("plan", source / "记录", status_code=1, reason="DISC_READ_FAILED")
        run_cli("plan", "--test-disc", second, status_code=1, reason="UNVERIFIED_TEST_DISC")
        with changed_bytes(drive.disc, 17 * BLOCK + 88, b"BAD"):
            assert not run_cli("inspect", reason="UNSUPPORTED_FORMAT")["appendable"]
            run_cli("plan", second, status_code=1, reason="UNSUPPORTED_FORMAT")
        outside = drive.addresses[1]
        root_extent = outside.to_bytes(4, "little") + outside.to_bytes(4, "big")
        with changed_bytes(drive.disc, 16 * BLOCK + 158, root_extent):
            assert not run_cli("inspect", reason="DIRECTORY_UNVERIFIED")["appendable"]
            run_cli(second, status_code=1, reason="DIRECTORY_UNVERIFIED")
        drive.free_override = 1024
        with mock.patch("physical.hash_source_files", side_effect=AssertionError("insufficient space before old reads")):
            run_cli("plan", source / "记录", second, status_code=1, reason="INSUFFICIENT_SPACE")
        drive.free_override = None
        approve.assert_not_called()
        assert not drive.write_hashes

        plan = run_cli("plan", second)
        ready = Path(plan["plan_path"])
        assert plan["disc"] == "Open data disc (experimental)" and plan["retained_files"] == len(originals)
        assert plan["target_lba"] == drive.addresses[1] and plan["keep_open"]
        with changed_bytes(drive.disc, 16 * BLOCK + 40, b"Y"):
            run_cli("append", "--plan", ready, status_code=1, reason="DISC_CHANGED")
        with changed_bytes(second, 0, b"X"):
            run_cli("append", "--plan", ready, status_code=1, reason="INPUT_CHANGED")
        approve.assert_not_called()
        approve.return_value = False
        assert run_cli("append", "--plan", ready)["status"] == "cancelled"
        assert approve.call_args.args[0]["selected_names"] == [second.name]

        def swap_disc(_):
            drive.insertion += 1
            return True

        approve.side_effect = swap_disc
        run_cli("append", "--plan", ready, status_code=1, reason="DISC_CHANGED")
        drive.insertion -= 1
        approve.side_effect = None
        assert not drive.write_hashes

        approve.return_value = True
        result = run_cli("append", "--plan", ready)
        assert result["status"] == "verified" and result["session"] == 2
        assert result["image_sha256"] == plan["image_sha256"] == drive.write_hashes[0]

        def select_fresh_disc(_):
            drive.free_override = None
            drive.insertion += 1
            return True

        drive.free_override = 0
        assert not run_cli("inspect", reason="DISC_FULL")["appendable"]
        run_cli(third, status_code=1, reason="DISC_FULL")
        assert not run_cli("verify", "--plan", ready)["appendable"]
        with mock.patch("cli.ask_yes_no", side_effect=select_fresh_disc) as recheck:
            report, _ = browse("\n")
        recheck.assert_called_once_with("Check the disc again?")
        assert "Disc full · DVD+R" in report and "Ready to append · DVD+R" in report
        assert len(drive.write_hashes) == 1

        report, progress = browse(shlex.quote(str(third)) + "\n")
        assert "前一次.txt" in report and "Verified · Session 3 · 4 files on disc" in report
        assert "100%  Complete" in progress
        assert run_cli("verify", "--plan", ready)["session"] == 2
        assert [entry["files"] for entry in run_cli("inspect", "--history")["history"]] == [2, 3, 4]
        with changed_bytes(drive.disc, drive.addresses[1] * BLOCK, b"X"):
            run_cli("verify", "--plan", ready, status_code=1, reason="READBACK_MISMATCH")
        drive.status_label = None
        drive.medium = "DVD-ROM"
        drive.closed = True
        assert not run_cli("inspect", reason="READ_ONLY_MEDIA")["appendable"]
        assert run_cli("verify", "--plan", ready)["session"] == 2

    old = {}
    expected = originals.copy()
    for index, (start, end) in enumerate(drive.ranges):
        if index:
            selected = (second, third)[index - 1]
            expected[selected.name] = selected.read_bytes()
        files, directories = read_image(drive.disc, start, drive.ranges[:index + 1])
        verify(files, directories, expected, old, (start, end))
        old = files
    assert len(drive.write_hashes) == 2
    print("PASS ordinary DVD+R ISO/Joliet inspection, planning, two writes, and historical readback")
    print("PASS fixture, MMC profile, unsupported directory, invalid extent, full-disc, and disc-swap gates")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="samedisc-dvd-plus-data-") as directory:
        run(Path(directory))

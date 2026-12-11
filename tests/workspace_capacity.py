#!/usr/bin/env python3
"""Verify local capacity checks with synthetic inputs and no optical drive."""

from contextlib import ExitStack
import errno
from hashlib import sha256
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from offline_sessions import BLOCK
from cli_plan import CliError
from iso9660 import Entry, InvalidImage
import physical


def expect_error(reason, operation, *, details=None):
    try:
        operation()
    except CliError as error:
        assert error.reason == reason, error.reason
        assert error.details == ({} if details is None else details)
    else:
        raise AssertionError(f"Expected {reason}")


def check_append(work, root):
    selected = work / "selected.txt"
    selected.write_bytes(b"n" * (BLOCK + 1))
    duplicate = work / "duplicate.txt"
    duplicate.write_bytes(b"d" * (BLOCK * 8))
    previous = {duplicate.name: Entry(22, duplicate.stat().st_size, False)}
    source = SimpleNamespace(start=32768, blocks=17000)
    disc = {"medium": "DVD+R", "next_lba": 53248, "free_blocks": 100_000}
    snapshot = (disc,)

    with ExitStack() as stack:
        stack.enter_context(mock.patch("physical.binding", return_value=disc))
        ranges = [(0, source.start + source.blocks)]
        stack.enter_context(mock.patch("physical._verify_source", return_value=(source, {}, previous, ranges)))
        stack.enter_context(mock.patch("physical._require_same_disc"))
        stack.enter_context(mock.patch("physical._application_root", return_value=root))
        stack.enter_context(mock.patch("physical.hash_source_files", return_value={
            duplicate.name: sha256(duplicate.read_bytes()).hexdigest(),
        }))
        filesystem = stack.enter_context(mock.patch("physical.is_udf_metadata", return_value=False))
        space = stack.enter_context(mock.patch("cli_plan.shutil.disk_usage"))

        def prepare(paths):
            return physical.prepare_plan(paths, snapshot=snapshot, fixture=False)

        iso_minimum = (BLOCK + 1) + (2 + 3) * BLOCK
        udf_minimum = (BLOCK + 1) + 277 * BLOCK
        for path_is_udf, required in ((False, iso_minimum), (True, udf_minimum)):
            filesystem.return_value = path_is_udf
            space.return_value = SimpleNamespace(free=required - 1)
            with mock.patch("cli_plan.file_state", side_effect=AssertionError("must check space before hashing")):
                expect_error("WORKSPACE_FULL", lambda: prepare([selected, duplicate]),
                             details={"required_bytes": required, "free_bytes": required - 1})
            space.assert_called_with(root)

        space.return_value = SimpleNamespace(free=0)
        space.reset_mock()
        assert prepare([duplicate])["status"] == "no_changes"
        space.assert_not_called()

        # The direct UDF path can start with its minimum. It does not need local
        # space for the large retained file or the earlier ISO's logical size.
        space.return_value = SimpleNamespace(free=udf_minimum)
        old = SimpleNamespace(entries=previous, partition=300,
                              file_entries={"": bytes(BLOCK), duplicate.name: bytes(BLOCK)})
        with mock.patch("udf_append.read_udf", return_value=old):
            try:
                prepare([selected, duplicate])
            except CliError as error:
                assert error.reason == "WORKSPACE_FULL"
                assert error.details["free_bytes"] == udf_minimum
                assert error.details["required_bytes"] > udf_minimum
            else:
                raise AssertionError("The UDF layout check should account for additional written metadata")
        assert not list(root.iterdir())

        def fail_during_udf_build(output, *args, **kwargs):
            output.write_bytes(b"partial image")
            raise OSError(errno.ENOSPC, str(output))

        with mock.patch("physical.build_udf_append", side_effect=fail_during_udf_build) as build:
            expect_error("WORKSPACE_FULL", lambda: prepare([selected, duplicate]))
            build.assert_called_once()
        assert not list(root.iterdir())
    print("PASS early ISO/UDF workspace checks, equality, no-op, and cleanup during UDF build")


def check_first_session(work, root):
    source = work / "first.txt"
    source.write_bytes(b"new data")
    disc = {"medium": "CD-R", "next_lba": 0, "free_blocks": 100_000}
    minimum = len(b"new data") + 4 * BLOCK

    with (mock.patch("physical.blank_disc", return_value=disc),
          mock.patch("physical._application_root", return_value=root),
          mock.patch("cli_plan.shutil.disk_usage") as space):
        space.side_effect = [SimpleNamespace(free=minimum), SimpleNamespace(free=minimum - 1)]
        expect_error("WORKSPACE_FULL", lambda: physical.prepare_first_plan([source]),
                     details={"required_bytes": minimum, "free_bytes": minimum - 1})
        assert not list(root.iterdir())

        space.side_effect = None
        space.return_value = SimpleNamespace(free=minimum)
        for message in (b"Cannot write desired amount of 32768 bytes. write(2) returned -1.",
                        b"Failed to open device (a pseudo-drive)"):
            error = CompletedProcess([], 32, b"", b"libburn : SORRY : " + message
                                     + b" : No space left on device\n")
            with mock.patch("session_image.subprocess.run", return_value=error):
                expect_error("WORKSPACE_FULL", lambda: physical.prepare_first_plan([source]))
            assert not list(root.iterdir())

        error.stderr = b"xorriso : FAILURE : Cannot read 'No space left on device'\n"
        with mock.patch("session_image.subprocess.run", return_value=error):
            try:
                physical.prepare_first_plan([source])
            except InvalidImage:
                pass
            else:
                raise AssertionError("An unrelated xorriso error should stay an image error")
        assert not list(root.iterdir())
    print("PASS pre-staging space recheck and xorriso error cleanup")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="samedisc-workspace-test-") as directory:
        work = Path(directory)
        root = work / "workspace"
        root.mkdir()
        check_append(work, root)
        check_first_session(work, root)

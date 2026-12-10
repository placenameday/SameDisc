"""SameDisc's terminal entry point and versioned JSON adapter."""

import argparse
import errno
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

from cd_device import DiscStatusError
from cli_plan import CliError, MODE_NAMES, SCHEMA_VERSION, build_plan, create_plan
from disc_diagnostics import inspect_disc
from fixture_disc import FIXTURES, FREE_BLOCKS, NEXT_LBA, make_disc, read_disc
from iso9660 import BLOCK, InvalidImage
from joliet_names import JolietNameError


VERSION = "0.1.0-alpha.2.dev0"
COMMANDS = {"burn", "inspect", "plan", "build", "append", "verify"}

HINTS = {
    "NO_DRIVE": "Connect one USB optical drive to this Mac and run inspect again.",
    "NO_DISC": "Insert the disc and wait for macOS to recognize it.",
    "DEVICE_BUSY": "Wait for the drive to become idle before checking the disc again.",
    "DEVICE_UNAVAILABLE": "Check the optical drive's USB connection and run inspect again.",
    "UNRECOGNIZED_DISC": "Check whether Finder can open this disc. Use another drive if this one cannot recognize it.",
    "BLANK_DISC": "Run samedisc with your files to prepare the first session.",
    "DISC_FULL": "Use a fresh disc for the new files. Copy the existing files in Finder if the disc mounts.",
    "INSUFFICIENT_SPACE": "Select fewer new files and create a new plan, or use a fresh disc.",
    "FILE_TOO_LARGE": "Select a smaller file or split it into parts under 4 GiB before adding it to a disc.",
    "NO_WRITABLE_SPACE": "Run inspect to check the disc state. Use a fresh disc if there is no writable address.",
    "DISC_CLOSED": "Use a fresh disc for new files. Existing files can be copied in Finder if the disc mounts.",
    "READ_ONLY_MEDIA": "Use a writable CD-R or DVD-R for new files. Open the current disc in Finder if it mounts.",
    "DAMAGED_TRACK": "Run inspect --history to check earlier directories. Copy readable files in Finder if the disc mounts.",
    "DISC_ID_UNAVAILABLE": "Check the optical drive connection and run inspect again.",
    "DIRECTORY_UNVERIFIED": "Run inspect --history to check whether an earlier directory can be read.",
    "DISC_READ_FAILED": "Check the drive connection. Run inspect --history to check for readable earlier directories.",
    "UNSUPPORTED_FORMAT": "Use an open ISO9660/Joliet data disc within the supported format.",
    "DISC_CHANGED": "Return the original disc for readback, or inspect the current disc and create a new plan before writing.",
    "INPUT_CHANGED": "Create a new plan with the current files.",
    "IMAGE_MISMATCH": "Create a new plan and verify its image before writing.",
    "WORKSPACE_FULL": "Free space on this Mac, then create a new plan.",
    "UNVERIFIED_TEST_DISC": "Use the dedicated test disc containing the built-in session A files.",
    "UNVERIFIED_DATA_DISC": "Use inspect --history to check the disc before creating another write plan.",
    "MISSING_XORRISO": "Install xorriso and make it available on your PATH. With Homebrew, run brew install xorriso.",
    "INPUT_UNAVAILABLE": "Check the selected path and its permissions. For cloud files, download them first.",
    "UNMOUNT_FAILED": "Close apps using the disc and prepare a new plan.",
}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CliError("USAGE", message)


def arguments():
    parser = Parser(prog="samedisc", usage="%(prog)s [PATH ... | COMMAND ...]",
                    description="Run samedisc to see the disc and then drag files, or pass file paths directly.")
    parser.add_argument("--version", action="version", version=f"SameDisc {VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    burn = subparsers.add_parser("burn", help="Write the selected files (the default when given paths)")
    burn.add_argument("paths", nargs="+", metavar="PATH")
    inspect = subparsers.add_parser("inspect", help="Check an inserted CD-R, DVD-R, or synthetic source")
    inspect_modes = inspect.add_mutually_exclusive_group()
    inspect_modes.add_argument("--fixture", choices=FIXTURES, help="Use a synthetic source instead of the optical drive")
    inspect_modes.add_argument("--history", action="store_true", help="Check directories in earlier recorded sessions")
    plan = subparsers.add_parser("plan", help="Prepare and check a session without writing to the disc")
    sources = plan.add_mutually_exclusive_group()
    sources.add_argument("--fixture", choices=FIXTURES, help="Select a synthetic disc layout")
    sources.add_argument("--test-disc", action="store_true", help="Prepare a verified image for a dedicated session A disc")
    sources.add_argument("--blank-test-disc", action="store_true", help="Prepare session A for a blank test disc")
    plan.add_argument("paths", nargs="*", metavar="PATH")
    build = subparsers.add_parser("build", help="Generate and verify the planned offline append image")
    build.add_argument("--plan", type=Path, required=True)
    append = subparsers.add_parser("append", help="Confirm and write one prepared session")
    append.add_argument("--plan", type=Path, required=True)
    verify = subparsers.add_parser("verify", help="Read back a previously attempted session")
    verify.add_argument("--plan", type=Path, required=True)
    for command in (burn, inspect, plan, build, append, verify):
        command.add_argument("--json", action="store_true", help="Print one versioned JSON result")
    return parser


def inspect_fixture(fixture):
    with TemporaryDirectory(prefix="samedisc-inspect-") as directory:
        image = make_disc(Path(directory), fixture)
        source, _, entries, _ = read_disc(image, fixture)
    return {"status": "inspected", "fixture": fixture, "medium": "CD-R", "session": source.session,
            "source_format": MODE_NAMES[source.mode], "files": sum(not entry.directory for entry in entries.values()),
            "filesystems": ["ISO9660", "Joliet"], "next_writable_lba": NEXT_LBA,
            "free_blocks": FREE_BLOCKS, "appendable": True}


def emit(result, json_output):
    hint = HINTS.get(result.get("reason"))
    if result["status"] in ("awaiting_readback", "verify_failed", "write_unknown"):
        verify = f"samedisc verify --plan {shlex.quote(str(result['plan_path']))}"
        if result["status"] == "awaiting_readback":
            hint = f"Wait until the original disc is available, then run {verify}."
        elif result["status"] == "write_unknown":
            hint = f"Check the original disc with {verify} before attempting any further writes."
        else:
            next_step = f"To check this write again, run {verify} with the original disc."
            hint = f"{hint} {next_step}" if hint else next_step
    if json_output:
        report = {"schema_version": SCHEMA_VERSION, "reason": None,
                  **{key: value for key, value in result.items() if key != "directory_listing"}}
        if hint:
            report["hint"] = hint
        print(json.dumps(report, ensure_ascii=False))
    elif result["status"] == "rejected":
        if result.get("drive"):
            medium = f" · {result['medium']!r}" if result.get("medium") else ""
            print(f"Optical drive {result['drive']!r}{medium}", file=sys.stderr)
        print(f"samedisc: {result['message']}", file=sys.stderr)
        if hint:
            print(hint, file=sys.stderr)
    elif result["status"] == "inspected":
        title = f"Synthetic {result['fixture']} source" if "fixture" in result else result.get("drive") or "Optical drive"
        available = result["free_blocks"]
        capacity = "free space unknown" if available is None else f"{available * BLOCK / (1024 * 1024):.1f} MiB available"
        state = ("blank, ready for first write" if result.get("blank") else
                 "open for append" if result["appendable"] else "writing unavailable")
        print(f"{title} · {result['medium']} · {state} · {capacity}")
        if "recorded_sessions" in result:
            count = result["recorded_sessions"]
            files = f" · {result['files']} files" if "files" in result else " · file list unavailable"
            used = result["recorded_blocks"] * BLOCK / (1024 * 1024)
            print(f"{count} recorded {'session' if count == 1 else 'sessions'}{files} · {used:.1f} MiB recorded")
        if "source_format" in result:
            files = f" · {result['files']} files" if "recorded_sessions" not in result else ""
            print(f"Session {result['session']} · {result['source_format']}{files}")
        if listing := result.get("directory_listing"):
            print("Files on disc")
            for path, directory, size in listing:
                print(f"  {path + '/'!r}" if directory else f"  {path!r} · {size:,} B")
        if result.get("message"):
            print(result["message"])
        if hint:
            print(hint)
        if "history" in result:
            for session in result["history"]:
                detail = session.get("message") or f"directory verified · {session['files']} files listed"
                print(f"Session {session['session']} · {detail}")
    elif result["status"] == "planned":
        print(f"Synthetic {result['fixture']} source · keep {result['old_files']} files · add {result['new_files']} files")
        print(f"Estimate {result['estimated_blocks']} of {result['free_blocks']} blocks including session overhead")
        print(f"New volume label {result['volume_label']}")
        print(f"Plan {result['plan_path']}")
    elif result["status"] == "ready":
        emit_dedicated_summary(result, sys.stdout)
    elif result["status"] == "cancelled":
        print("Operation cancelled.")
    elif result["status"] == "not_written":
        print(f"Writing did not start · {result['reason']}")
        if hint:
            print(hint)
    elif result["status"] == "write_in_progress":
        print("The drive is in use by a SameDisc write. Wait before reading back or ejecting the disc.")
    elif result["status"] == "verified" and "image_path" not in result:
        medium = f"{result['medium']} · " if "medium" in result else ""
        print(f"Write complete and readback verified · {medium}session {result['session']} · {result['files']} files")
        print(f"Disc remains open · {result['free_blocks'] * BLOCK / (1024 * 1024):.1f} MiB free "
              f"· next writable LBA {result['next_lba']}")
        print(f"SHA-256 {result['image_sha256']}")
    elif result["status"] in ("awaiting_readback", "verify_failed", "write_unknown"):
        messages = {"awaiting_readback": "Write completed. Waiting to read back the disc.",
                    "verify_failed": "Could not verify the written session.", "write_unknown": "Write outcome is uncertain."}
        print(result.get("message") or messages[result["status"]])
        if result.get("reason"):
            print(f"Reason {result['reason']}")
        if hint:
            print(hint)
    else:
        print(f"Verified synthetic append image at LBA {result['target_lba']} · {result['image_blocks']} blocks")
        print(f"Image {result['image_path']}")
        print(f"SHA-256 {result['image_sha256']}")


def emit_dedicated_summary(summary, stream):
    print(f"{summary['drive']} ({summary['device']}) · {summary['medium']} · {summary['disc']}", file=stream)
    session = (f"Session {summary['source_session']} → {summary['target_session']}" if summary['source_session']
               else "First session")
    print(f"{session} · LBA {summary['target_lba']} · keep open", file=stream)
    retained = summary.get("retained_files")
    files = f"Add {summary['new_files']} files"
    if retained is not None and summary["source_session"]:
        files = f"Keep {retained} files · {files}"
    print(files, file=stream)
    selected = summary.get("selected_names", [])
    if selected:
        names = ", ".join(repr(name) for name in selected[:6])
        suffix = f" and {len(selected) - 6} more" if len(selected) > 6 else ""
        print(f"Selected {names}{suffix}", file=stream)
    mib = BLOCK / (1024 * 1024)
    print(f"Budget {summary['budget_blocks'] * mib:.1f} MiB of {summary['free_blocks'] * mib:.1f} MiB free "
          f"· prepared {summary['image_blocks']} blocks · volume {summary['volume_label']}", file=stream)
    print(f"SHA-256 {summary['image_sha256']}", file=stream)
    print(f"Plan {summary['plan_path']}", file=stream)


def require_confirmation_terminal():
    if not sys.stdin.isatty():
        raise CliError("CONFIRMATION_REQUIRED", "Run SameDisc in a terminal to approve the exact write plan.")


def confirm_write(summary):
    require_confirmation_terminal()
    emit_dedicated_summary(summary, sys.stderr)
    action = "APPEND" if summary["source_session"] else "WRITE"
    token = f"{action} {summary['plan_id'][:12]}"
    print(f"Type {token} to write this session once, or press Enter to cancel: ", file=sys.stderr, end="", flush=True)
    return sys.stdin.readline().rstrip("\r\n") == token


def run_burn(paths):
    from physical import burn_selected

    require_confirmation_terminal()
    print("Checking the disc and preparing your files…", file=sys.stderr, flush=True)
    return burn_selected(paths, confirm_write)


def browse_disc(json_output):
    interactive = not json_output and sys.stdin.isatty() and sys.stdout.isatty()
    report = inspect_disc(accept_blank=True, include_paths=interactive, allow_read_only=True)
    emit(report, json_output)
    if not interactive or not report["appendable"]:
        return None
    print("Drag files or folders here and press Return. Press Return on an empty line to exit.",
          file=sys.stderr, flush=True)
    try:
        paths = shlex.split(sys.stdin.readline())
    except ValueError as error:
        raise CliError("USAGE", "The paths have an unmatched quote or escape. Drag the files again to select them.") from error
    if not paths:
        return None
    return run_burn([os.path.expanduser(path) for path in paths])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    dashboard = not argv or argv == ["--json"]
    json_output = "--json" in argv[:argv.index("--")] if "--" in argv else "--json" in argv
    if not dashboard and argv[0] not in COMMANDS and argv[0] not in ("--help", "-h", "--version"):
        argv = ["burn", *argv]
    try:
        if dashboard:
            result = browse_disc(json_output)
            if result is None:
                return 0
        else:
            args = arguments().parse_args(argv)
            result = execute_command(args)
    except KeyboardInterrupt:
        emit({"status": "cancelled", "reason": "CANCELLED"}, json_output)
        return 130
    except (CliError, InvalidImage, OSError, subprocess.SubprocessError, ParseError,
            plistlib.InvalidFileException, RecursionError) as error:
        if isinstance(error, (CliError, DiscStatusError, JolietNameError)):
            reason, message = error.reason, str(error)
        elif isinstance(error, InvalidImage):
            reason, message = "IMAGE_VALIDATION_FAILED", str(error)
        elif isinstance(error, FileNotFoundError) and error.filename == "xorriso":
            reason, message = "MISSING_XORRISO", "SameDisc needs xorriso to prepare the files for writing."
        elif isinstance(error, OSError) and error.errno == errno.ENOSPC:
            reason, message = "WORKSPACE_FULL", "This Mac ran out of space for the plan or image."
        else:
            reason, message = "COMMAND_FAILED", "SameDisc could not complete the operation. Check the inputs and drive."
        details = error.details if isinstance(error, CliError) else {}
        if isinstance(error, DiscStatusError):
            if error.medium:
                details["medium"] = error.medium
            if error.drive:
                details["drive"] = error.drive
        emit({"status": "rejected", "reason": reason, "message": message, **details}, json_output)
        return 2 if reason == "USAGE" else 1
    emit(result, json_output)
    return 1 if result["status"] in ("awaiting_readback", "verify_failed", "write_unknown", "not_written", "write_in_progress") else 0


def execute_command(args):
    if args.command == "burn":
        return run_burn(args.paths)
    if args.command == "inspect":
        return inspect_fixture(args.fixture) if args.fixture else inspect_disc(history=args.history)
    if args.command == "plan":
        if args.blank_test_disc:
            if args.paths:
                raise CliError("USAGE", "The blank test-disc plan uses the built-in session A files.")
            from physical import prepare_first_plan
            return prepare_first_plan()
        if not args.paths:
            raise CliError("USAGE", "Select at least one file or directory.")
        if args.test_disc:
            from physical import prepare_plan
            return prepare_plan(args.paths)
        if args.fixture:
            return create_plan(args.fixture, args.paths)
        from physical import prepare_selected
        return prepare_selected(args.paths)
    if args.command == "build":
        return build_plan(args.plan.absolute())
    if args.command == "append":
        from physical import append_once
        require_confirmation_terminal()
        return append_once(args.plan.absolute(), confirm_write)
    from physical import verify_plan
    return verify_plan(args.plan.absolute())

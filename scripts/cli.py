"""SameDisc's terminal entry point and versioned JSON adapter."""

import argparse
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

from cd_device import DiscStatusError, current_cd
from cli_plan import CliError, MODE_NAMES, SCHEMA_VERSION, build_plan, create_plan
from fixture_disc import FIXTURES, FREE_BLOCKS, NEXT_LBA, make_disc, read_disc
from iso9660 import BLOCK, RAW_BLOCK, InvalidImage
from joliet_names import JolietNameError
from session_image import capture_session_metadata


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CliError("USAGE", message)


def arguments():
    parser = Parser(prog="samedisc", description="Inspect CD-R sessions, build append images and verify dedicated test discs.")
    parser.add_argument("--version", action="version", version="SameDisc 0.1.0-dev")
    subparsers = parser.add_subparsers(dest="command", required=True)
    inspect = subparsers.add_parser("inspect", help="Check an inserted CD-R or a synthetic source")
    inspect.add_argument("--fixture", choices=FIXTURES, help="Use a synthetic source instead of the optical drive")
    plan = subparsers.add_parser("plan", help="Prepare an append from a synthetic source or a dedicated CD-R")
    sources = plan.add_mutually_exclusive_group(required=True)
    sources.add_argument("--fixture", choices=FIXTURES, help="Select a synthetic disc layout")
    sources.add_argument("--test-disc", action="store_true", help="Prepare a verified image for a dedicated session A CD-R")
    plan.add_argument("paths", nargs="+", metavar="PATH")
    build = subparsers.add_parser("build", help="Generate and verify the planned offline append image")
    build.add_argument("--plan", type=Path, required=True)
    append = subparsers.add_parser("append", help="Confirm and attempt one physical append to a dedicated test disc")
    append.add_argument("--plan", type=Path, required=True)
    verify = subparsers.add_parser("verify", help="Read back a dedicated disc after an append attempt")
    verify.add_argument("--plan", type=Path, required=True)
    for command in (inspect, plan, build, append, verify):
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


def inspect_disc():
    try:
        snapshot = current_cd()
    except DiscStatusError:
        raise
    except (AttributeError, KeyError, ValueError, ParseError, OSError, subprocess.SubprocessError) as error:
        raise CliError("DEVICE_UNAVAILABLE", "Could not read optical drive status.") from error
    media, tracks, _ = snapshot
    recorded = [track for track in tracks if not track.blank]
    report = {"status": "inspected", "drive": media["drive"]["model"], "medium": media["medium"],
              "appendable": media["appendable"], "free_blocks": media["free_blocks"],
              "next_writable_lba": media["nwa"][0] if len(media["nwa"]) == 1 else None}
    if not recorded:
        return {**report, "reason": "BLANK_DISC", "message": "No recorded data session found."}
    source = max(recorded, key=lambda track: track.session)
    report["session"] = source.session
    if source.damaged or source.mode not in MODE_NAMES:
        return {**report, "appendable": False, "reason": "UNSUPPORTED_FORMAT",
                "message": "The latest track is not a supported data track."}

    device = "/dev/r" + media["whole_disk"]
    with os.fdopen(os.open(device, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        fd = handle.fileno()
        if not stat.S_ISCHR(os.fstat(fd).st_mode):
            raise CliError("DEVICE_UNAVAILABLE", "Expected a raw CD-R device.")
        try:
            _, entries, _ = capture_session_metadata(
                tracks, lambda lba: os.pread(fd, RAW_BLOCK, lba * RAW_BLOCK),
                source_session=source.session, expected_files=None, added_name=None,
            )
        except InvalidImage as error:
            if current_cd() != snapshot:
                raise CliError("DISC_CHANGED", "The disc changed during inspection.") from error
            return {**report, "appendable": False, "reason": "UNSUPPORTED_FORMAT",
                    "message": "Could not verify the ISO9660/Joliet directory for the latest session."}
    if current_cd() != snapshot:
        raise CliError("DISC_CHANGED", "The disc changed during inspection.")
    report.update(source_format=MODE_NAMES[source.mode], filesystems=["ISO9660", "Joliet"],
                  files=sum(not entry.directory for entry in entries.values()))
    if not report["appendable"]:
        report.update(reason="DISC_CLOSED", message="This disc is not open for another session.")
    elif report["next_writable_lba"] is None or report["free_blocks"] <= 0:
        report.update(reason="NO_WRITABLE_SPACE", message="The drive did not report a usable next writable address.")
    return report


def emit(result, json_output):
    if json_output:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "reason": None, **result}, ensure_ascii=False))
    elif result["status"] == "inspected":
        title = f"Synthetic {result['fixture']} source" if "fixture" in result else result.get("drive") or "Optical drive"
        available = result["free_blocks"] * BLOCK / (1024 * 1024)
        state = "open for append" if result["appendable"] else "closed"
        print(f"{title} · {result['medium']} · {state} · {available:.1f} MiB available")
        if "source_format" in result:
            print(f"Session {result['session']} · {result['source_format']} · {result['files']} files")
        if result.get("message"):
            print(result["message"])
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
    elif result["status"] == "write_in_progress":
        print("The drive is in use by a SameDisc write. Wait before reading back or ejecting the disc.")
    elif result["status"] == "verified" and "image_path" not in result:
        print(f"Readback verified · session {result['session']} · {result['files']} files")
        print(f"Disc remains open · next writable LBA {result['next_lba']} · {result['free_blocks']} blocks free")
        print(f"SHA-256 {result['image_sha256']}")
    elif result["status"] in ("awaiting_readback", "verify_failed", "write_unknown"):
        messages = {"awaiting_readback": "Write completed. Waiting to read back the disc.",
                    "verify_failed": "Could not verify the written session.", "write_unknown": "Write outcome is uncertain."}
        print(result.get("message") or messages[result["status"]])
        if result.get("reason"):
            print(f"Reason {result['reason']}")
        print(f"Read back with samedisc verify --plan {str(result['plan_path'])!r}")
    else:
        print(f"Verified synthetic append image at LBA {result['target_lba']} · {result['image_blocks']} blocks")
        print(f"Image {result['image_path']}")
        print(f"SHA-256 {result['image_sha256']}")


def emit_dedicated_summary(summary, stream):
    print(f"{summary['drive']} ({summary['device']}) · {summary['medium']} · {summary['disc']}", file=stream)
    print(f"Session {summary['source_session']} → {summary['target_session']} · LBA {summary['target_lba']} · keep open",
          file=stream)
    print(f"Prepared {summary['image_blocks']} blocks, budget {summary['budget_blocks']} of "
          f"{summary['free_blocks']} free blocks · volume {summary['volume_label']}", file=stream)
    print(f"SHA-256 {summary['image_sha256']}", file=stream)
    print(f"Plan {summary['plan_path']}", file=stream)


def confirm_write(summary):
    if not sys.stdin.isatty():
        raise CliError("CONFIRMATION_REQUIRED", "Run append in a terminal to approve the exact write plan.")
    emit_dedicated_summary(summary, sys.stderr)
    token = f"APPEND {summary['plan_id'][:12]}"
    print(f"Type {token} to write this session once, or press Enter to cancel: ", file=sys.stderr, end="", flush=True)
    return sys.stdin.readline().rstrip("\r\n") == token


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    json_output = "--json" in argv[:argv.index("--")] if "--" in argv else "--json" in argv
    try:
        args = arguments().parse_args(argv)
        if args.command == "inspect":
            result = inspect_fixture(args.fixture) if args.fixture else inspect_disc()
        elif args.command == "plan":
            if args.test_disc:
                from physical import prepare_plan
                result = prepare_plan(args.paths)
            else:
                result = create_plan(args.fixture, args.paths)
        elif args.command == "build":
            result = build_plan(args.plan.absolute())
        elif args.command == "append":
            from physical import append_once
            result = append_once(args.plan.absolute(), confirm_write)
        else:
            from physical import verify_plan
            result = verify_plan(args.plan.absolute())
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
            reason, message = "MISSING_XORRISO", "xorriso is required for synthetic image generation."
        else:
            reason, message = "COMMAND_FAILED", "The requested preview could not be completed. Check the input or device."
        if json_output:
            emit({"status": "rejected", "reason": reason, "message": message}, True)
        else:
            print(f"samedisc: {message}", file=sys.stderr)
        return 2 if reason == "USAGE" else 1
    emit(result, args.json)
    return 1 if result["status"] in ("verify_failed", "write_unknown", "not_written", "write_in_progress") else 0

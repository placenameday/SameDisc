"""SameDisc's terminal entry point and versioned JSON adapter."""

import argparse
from collections import defaultdict
import errno
import json
import os
from pathlib import Path
import plistlib
import shlex
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

from cd_device import DiscStatusError
from cli_plan import CliError, MODE_NAMES, SCHEMA_VERSION, build_plan, create_plan
from disc_diagnostics import inspect_disc
from fixture_disc import FIXTURES, FREE_BLOCKS, NEXT_LBA, make_disc, read_disc
from iso9660 import BLOCK, DirectoryLimitExceeded, InvalidImage
from joliet_names import DiscNameError
from terminal_ui import Terminal, _shorten_disc_name, byte_size, elapsed_time, text_value


VERSION = "0.1.0-alpha.5"
COMMANDS = {"burn", "inspect", "plan", "build", "append", "verify", "status", "open"}

SELECTION_HINTS = {
    "INVALID_SELECTION": "Drag the files again to select them.",
    "INVALID_INPUT": "Choose local files or folders.",
    "INPUT_UNAVAILABLE": "Check access in Finder or download the file first.",
    "INPUT_CHANGED": "Select the current files and try again.",
    "NAME_CONFLICT": "Rename the selected item or leave it out.",
    "UNSUPPORTED_NAME": "Rename the selected item or leave it out.",
    "DIRECTORY_LIMIT": "Choose fewer files or folders, or use a new disc.",
    "FILE_TOO_LARGE": "Choose a smaller file or split it into parts under 4 GiB.",
    "NO_ADDITIONS": None,
    "INSUFFICIENT_SPACE": "Use less data or a new disc.",
}
MEDIA_RECHECK = {
    "NO_DRIVE", "NO_DISC", "DEVICE_BUSY", "UNRECOGNIZED_DISC", "DISC_CHANGED",
    "DISC_CLOSED", "DISC_FULL", "READ_ONLY_MEDIA", "UNSUPPORTED_MEDIA", "SESSION_LIMIT",
}

HINTS = {
    **SELECTION_HINTS,
    "NO_DRIVE": "Connect a USB optical drive.",
    "NO_DISC": "Insert a disc and let the drive recognize it.",
    "DEVICE_BUSY": "Wait for the drive to become idle.",
    "DEVICE_UNAVAILABLE": "Check the optical drive's USB connection and run inspect again.",
    "UNRECOGNIZED_DISC": "Check whether Finder can open this disc. Use another drive if this one cannot recognize it.",
    "BLANK_DISC": "Run samedisc with your files to prepare the first session.",
    "DISC_FULL": "Use a fresh disc for the new files. Copy the existing files in Finder if the disc mounts.",
    "SESSION_LIMIT": "Use a fresh disc for the new files.",
    "NO_WRITABLE_SPACE": "Run inspect to check the disc state. Use a fresh disc if there is no writable address.",
    "DISC_CLOSED": "Use a fresh disc for new files. Existing files can be copied in Finder if the disc mounts.",
    "READ_ONLY_MEDIA": "Use a writable CD-R or DVD-R for new files. Open the current disc in Finder if it mounts.",
    "DAMAGED_TRACK": "Run inspect --history to check earlier directories. Copy readable files in Finder if the disc mounts.",
    "DISC_ID_UNAVAILABLE": "Check the optical drive connection and run inspect again.",
    "DIRECTORY_UNVERIFIED": "Run inspect --history to check whether an earlier directory can be read.",
    "DISC_READ_FAILED": "Check the drive connection. Run inspect --history to check for readable earlier directories.",
    "UNSUPPORTED_FORMAT": "Use an open ISO9660/Joliet data disc or a compatible UDF 1.02 DVD+R.",
    "DISC_CHANGED": "Return the original disc for readback, or inspect the current disc and create a new plan before writing.",
    "IMAGE_MISMATCH": "Create a new plan and verify its image before writing.",
    "WORKSPACE_FULL": "Free up space on this Mac for the temporary files.",
    "UNVERIFIED_TEST_DISC": "Use the dedicated test disc containing the built-in session A files.",
    "UNVERIFIED_DATA_DISC": "Use inspect --history to check the disc before creating another write plan.",
    "MISSING_XORRISO": "Install xorriso and make it available on your PATH. With Homebrew, run brew install xorriso.",
    "UNMOUNT_FAILED": "Close apps using the disc and prepare a new plan.",
    "WRITE_WORKER_STOPPED": "The background task stopped before recording a result.",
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
    inspect = subparsers.add_parser("inspect", help="Check an inserted CD, DVD, or synthetic source")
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
    status = subparsers.add_parser("status", help="Show the progress or result of the last write")
    finder = subparsers.add_parser("open", help="Open the latest data DVD session in Finder")
    for command in (burn, inspect, plan, build, append, verify, status, finder):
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


def emit_disc(result, ui, *, compact=False):
    reason = result.get("reason")
    if result.get("blank"):
        state = "Ready for first write" if result["appendable"] else "Blank disc"
    elif result["appendable"]:
        state = "Ready to append"
    else:
        state = {"DISC_CLOSED": "Closed disc", "DISC_FULL": "Disc full", "READ_ONLY_MEDIA": "Read-only disc"}.get(
            reason, "Writing unavailable")
    ui.heading()
    context = [result["medium"]]
    if (sessions := result.get("recorded_sessions")) is not None:
        context.append(f"{sessions} {'session' if sessions == 1 else 'sessions'}")
    elif "session" in result:
        context.append(f"Session {result['session']}")
    if "files" in result:
        context.append(f"{result['files']} {'file' if result['files'] == 1 else 'files'}")
    ui.status(state, "good" if result["appendable"] else "warning", details=context)

    drive = f"Synthetic {result['fixture']} source" if "fixture" in result else result.get("drive") or "Optical drive"
    rows = [("Drive", drive)]
    if sessions is not None and "session" in result and result["session"] != sessions:
        rows.append(("Latest", f"Session {result['session']}"))
    if "source_format" in result:
        rows.append(("Format", " / ".join([*result["filesystems"], result["source_format"]])))
    writable = 0 if reason in ("DISC_CLOSED", "READ_ONLY_MEDIA") else result["free_blocks"]
    recorded = result.get("recorded_blocks")
    next_address = result.get("next_writable_lba")
    used = None
    if next_address is not None and (result["appendable"] or reason == "DISC_FULL"):
        # The space before the next writable address includes gaps between sessions.
        used = max(next_address, recorded or 0)
    label_width = None if compact else max(len(label) for label, _ in rows)
    ui.disc_space(used=None if used is None else used * BLOCK,
                  recorded=None if recorded is None else recorded * BLOCK,
                  free=None if writable is None else writable * BLOCK,
                  label_width=label_width)
    if not compact:
        ui.line()
        ui.rows(*rows)

    if listing := result.get("directory_listing"):
        ui.section("Files on disc")
        ui.directory(listing)
    if result.get("history"):
        ui.section("Session history")
        ui.rows(*[(f"Session {session['session']}", session.get("message") or f"{session['files']} files checked")
                  for session in result["history"]])
    if result.get("message"):
        ui.line()
        ui.line("   " + text_value(result["message"]))


def emit(result, json_output, *, compact=False):
    reason = result.get("reason")
    hint = HINTS.get(reason)
    if result.get("medium") == "DVD+R" and (reason == "BLANK_DISC" or (reason == "DVD_PLUS_R_TEST_ONLY" and result.get("blank"))):
        hint = "Use samedisc plan --blank-test-disc for a blank test disc."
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
    elif result["status"] == "rejected" and reason == "WORKSPACE_FULL":
        ui = Terminal(sys.stderr)
        ui.line()
        ui.status("Not enough space on this Mac", "bad")
        if "required_bytes" in result and "free_bytes" in result:
            short = result["required_bytes"] - result["free_bytes"]
            ui.details(f"At least {byte_size(short)} short", f"{byte_size(result['free_bytes'])} available",
                       emphasize_first=True)
        ui.details(hint)
    elif result["status"] == "rejected" and reason == "INSUFFICIENT_SPACE":
        ui = Terminal(sys.stderr)
        required = result["required_blocks"] * BLOCK
        available = result["free_blocks"] * BLOCK
        needed = byte_size(required)
        writable = byte_size(available)
        amounts = [f"{needed} needed", f"{writable} writable"]
        if needed == writable:
            amounts.append(f"{byte_size(required - available)} short")
        ui.line()
        ui.status("Not enough disc space", "bad")
        ui.details(*amounts, emphasize_first=True)
        ui.details("Includes session allowance.")
        ui.details(hint)
    elif result["status"] == "rejected" and (reason in SELECTION_HINTS or (compact and reason in MEDIA_RECHECK)):
        ui = Terminal(sys.stderr)
        ui.line()
        ui.status(result["message"], "bad")
        if hint:
            ui.details(hint)
    elif result["status"] == "rejected":
        ui = Terminal(sys.stderr)
        ui.heading("Could not continue")
        ui.status(result["message"], "bad")
        if result.get("drive"):
            ui.rows(("Drive", result["drive"]), ("Media", result.get("medium", "No disc")))
        if hint:
            ui.line("   " + hint)
    elif result["status"] == "inspected":
        ui = Terminal(sys.stdout)
        emit_disc(result, ui, compact=compact)
        if hint:
            ui.line("   " + hint)
    elif result["status"] == "planned":
        print(f"Synthetic {result['fixture']} source · keep {result['old_files']} files · add {result['new_files']} files")
        emit_selection_counts(result, Terminal(sys.stdout))
        print(f"Estimate {result['estimated_blocks']} of {result['free_blocks']} blocks including session overhead")
        print(f"New volume label {result['volume_label']}")
        print(f"Plan {result['plan_path']}")
    elif result["status"] == "ready":
        emit_dedicated_summary(result, sys.stdout, details=True)
    elif result["status"] == "no_changes":
        Terminal(sys.stdout).status(result["message"], "good")
    elif result["status"] == "cancelled":
        Terminal(sys.stdout).status("Operation cancelled.", "warning")
    elif result["status"] == "opened":
        Terminal(sys.stdout).status("Opened in Finder", details=(f"Session {result['session']}", "Read-only"))
    elif result["status"] == "not_written":
        ui = Terminal(sys.stdout)
        ui.heading("Write stopped")
        ui.status("Writing did not start", "warning")
        ui.rows(("Reason", result["reason"]))
        if hint:
            ui.line("   " + hint)
        mount = {"restored": "The disc was mounted again.",
                 "failed": "macOS could not remount the disc. Mount it again in Disk Utility.",
                 "disc_unconfirmed": "SameDisc could not reidentify the original disc to remount it."}
        if recovery := mount.get(result.get("mount_recovery")):
            ui.line("   " + recovery)
    elif result["status"] == "write_in_progress":
        ui = Terminal(sys.stdout)
        ui.heading("Drive busy")
        ui.status("A disc write or readback is in progress. Keep the drive connected.", "warning")
        if result.get("phase"):
            rows = [("Progress", f"{result['percent']}%"), ("Stage", result["phase"])]
            remaining = result.get("remaining_seconds")
            rows.append(("ETA", "Estimating" if remaining is None else f"~{elapsed_time(remaining)}"))
            ui.rows(*rows)
    elif result["status"] == "no_write":
        Terminal(sys.stdout).status("No background write recorded.", "warning")
    elif result["status"] == "verified" and "image_path" not in result:
        ui = Terminal(sys.stdout)
        details = [f"Session {result['session']}"]
        if "elapsed_seconds" in result:
            details.append(elapsed_time(result["elapsed_seconds"]))
        details.append(f"{result['files']} {'file' if result['files'] == 1 else 'files'} on disc")
        if result.get("appendable", True) and result.get("free_blocks") is not None:
            details.append(f"{byte_size(result['free_blocks'] * BLOCK)} writable")
        elif result.get("appendable") is False:
            details.append("Disc not writable")
        ui.status("Verified", details=details)
        emit_selection_counts(result, ui)
        if result.get("status_update_pending"):
            ui.details("Could not save the verified result for samedisc status.")
    elif result["status"] in ("awaiting_readback", "verify_failed", "write_unknown"):
        messages = {"awaiting_readback": "Write completed. Waiting to read back the disc.",
                    "verify_failed": "Could not verify the written session.", "write_unknown": "Write outcome is uncertain."}
        ui = Terminal(sys.stdout)
        ui.heading("Readback")
        tone = "bad" if result["status"] == "verify_failed" else "warning"
        ui.status(result.get("message") or messages[result["status"]], tone)
        if result.get("reason"):
            ui.rows(("Reason", result["reason"]))
        if hint:
            ui.line("   " + hint)
    else:
        print(f"Verified synthetic append image at LBA {result['target_lba']} · {result['image_blocks']} blocks")
        emit_selection_counts(result, Terminal(sys.stdout))
        print(f"Image {result['image_path']}")
        print(f"SHA-256 {result['image_sha256']}")


def emit_selection_counts(summary, ui):
    counts = []
    if directories := summary.get("new_directories"):
        counts.append(f"{directories} new {'folder' if directories == 1 else 'folders'}")
    if skipped := summary.get("skipped_files"):
        counts.append(f"{skipped} {'file' if skipped == 1 else 'files'} already on disc")
    if counts:
        ui.details(*counts)


def emit_dedicated_summary(summary, stream, *, details=False):
    ui = Terminal(stream)
    image = byte_size(summary["image_blocks"] * BLOCK)
    needed = byte_size(summary["budget_blocks"] * BLOCK)
    free = f"{byte_size(summary['free_blocks'] * BLOCK)} writable"
    if details:
        source = summary["source_session"]
        target = str(summary["target_session"])
        arrow = ui.symbol("→", "->")
        title = "Review append" if source else "Review first write"
        session = f"{source} {arrow} {target}" if source else target
        retained = summary.get("retained_files")
        files = f"{summary['new_files']} added"
        if retained is not None and source:
            files = f"{retained} kept, {files}"
        ui.heading(title)
        ui.rows(("Drive", f"{summary['drive']} ({summary['device']})"),
                ("Target", f"{summary['medium']} · {summary['disc']}"),
                ("Session", session), ("Files", files),
                ("Session image", f"{image} ({summary['image_blocks']:,} blocks)"),
                ("Space", f"{needed} needed with session allowance / {free}"))
    else:
        ui.line()
    selected = summary.get("selected_names", [])
    if selected:
        if details:
            ui.section("Selected")
        for name in selected[:6]:
            ui.selected_name(name)
        if len(selected) > 6:
            ui.line("      " + ui.style(f"+ {len(selected) - 6} more selected items", "muted"))
    emit_selection_counts(summary, ui)
    if details:
        ui.section("Write details")
        ui.rows(("Start LBA", summary["target_lba"]),
                ("Volume", summary["volume_label"]),
                ("SHA-256", summary["image_sha256"]), ("Plan", summary["plan_path"]))
        ui.details("Disc stays open")
    else:
        ui.details(f"{image} to write", f"{needed} needed incl. reserve", free, emphasize_first=True)
        if "(experimental)" in summary["disc"]:
            ui.status(f"Experimental {summary['medium']} support", "warning")


def require_confirmation_terminal():
    if not sys.stdin.isatty():
        raise CliError("CONFIRMATION_REQUIRED", "Run SameDisc in a terminal to approve the exact write plan.")


def ask_yes_no(question):
    ui = Terminal(sys.stderr)
    ui.line()
    prompt = f"   {ui.style(ui.symbol('›', '>'), 'title')}  {ui.style(question + ' [y/N]', 'strong')} "
    while True:
        print(prompt, file=sys.stderr, end="", flush=True)
        answer = sys.stdin.readline().strip().casefold()
        if answer in ("y", "yes"):
            return True
        if answer in ("", "n", "no"):
            return False
        ui.details("Enter y or n.")


def confirm_write(summary):
    require_confirmation_terminal()
    emit_dedicated_summary(summary, sys.stderr)
    return ask_yes_no("Write to disc?")


def run_burn(paths, *, confirm=None):
    from physical import burn_selected

    return burn_selected(paths, confirm if confirm is not None else confirm_write,
                         preparing=Terminal(sys.stderr).temporary_notice("Preparing files"))


def emit_rejection(error, json_output=False, *, compact=False):
    details = error.details if isinstance(error, CliError) else {}
    if isinstance(error, DiscStatusError):
        if error.medium:
            details["medium"] = error.medium
        if error.drive:
            details["drive"] = error.drive
    emit({"status": "rejected", "reason": error.reason, "message": str(error), **details}, json_output, compact=compact)


def read_selection(ui):
    print(f"   {ui.style(ui.symbol('›', '>'), 'title')} ", file=ui.stream, end="", flush=True)
    return sys.stdin.readline()


def selection_paths(line):
    return [os.path.expanduser(path) for path in shlex.split(line)]


def show_selection(ui, paths, free_blocks):
    ui.section("Selected items")
    names = defaultdict(set)
    for path in paths:
        full = Path(os.path.abspath(path))
        names[full.name].add(str(full.parent))
    total = 0
    regular_files = 0
    has_folder = False
    for number, path in enumerate(paths, 1):
        full = Path(os.path.abspath(path))
        prefix = f"   {number}. "
        ellipsis = ui.symbol("…", ".")
        limit = max(1, ui.width - len(prefix) - 1)
        size = ""
        try:
            info = os.lstat(path)
        except (OSError, ValueError):
            pass
        else:
            if stat.S_ISREG(info.st_mode):
                regular_files += 1
                total += info.st_size
                size = f"  {byte_size(info.st_size)}"
            elif stat.S_ISDIR(info.st_mode):
                has_folder = True
        indent = " " * len(prefix)
        separate_size = size and limit - len(size) < 12
        name_limit = limit if separate_size else max(1, limit - len(size))
        label = _shorten_disc_name(full.name or str(full), name_limit, ellipsis)
        ui.line(prefix + label + ("" if separate_size else size))
        if separate_size:
            ui.line(indent + size.strip())
        parents = names[full.name]
        if len(parents) > 1:
            parent = os.path.relpath(full.parent, os.path.commonpath(parents))
            ui.line(indent + _shorten_disc_name(parent, limit, ellipsis))
    if not paths:
        ui.details("No items selected")
    elif regular_files:
        label = "selected file data" if regular_files == len(paths) else "in top-level files"
        ui.details(f"{byte_size(total)} {label}")
    if has_folder:
        ui.details("Folder sizes checked on review")
    if free_blocks is not None:
        ui.details(f"{byte_size(free_blocks * BLOCK)} writable", "last check")


def edit_selection(paths, ui, free_blocks):
    paths = paths.copy()
    while True:
        show_selection(ui, paths, free_blocks)
        ui.details("remove 1 3", "add", "replace", "cancel")
        ui.details("Drag to add", "Return to review")
        line = read_selection(ui)
        if not line:
            return None
        words = line.rstrip("\r\n").split(maxsplit=1)
        command = words[0].casefold() if words else "retry"
        arguments = words[1] if len(words) == 2 else ""
        if command == "cancel" and not arguments:
            return None
        if command == "retry" and not arguments:
            if paths:
                return paths
            ui.details("Add files or folders first.")
        elif command == "remove":
            try:
                numbers = {int(value) for value in arguments.split()}
                if not numbers or min(numbers) < 1 or max(numbers) > len(paths):
                    raise ValueError
            except ValueError:
                ui.details("Enter the numbers to remove, e.g. remove 1 3.")
                continue
            paths = [path for number, path in enumerate(paths, 1) if number not in numbers]
        else:
            explicit = command in ("add", "replace")
            if explicit:
                line = arguments
                if not line:
                    ui.details("Drag files or folders", "Press Return")
                    line = read_selection(ui)
                    if not line:
                        return None
            try:
                chosen = selection_paths(line)
            except ValueError:
                ui.details("The file paths have an unmatched quote or escape.")
                continue
            if not explicit and not all("/" in path or os.path.lexists(path) for path in chosen):
                ui.details("Choose remove, add, replace, retry or cancel.")
                continue
            if chosen:
                paths = chosen if command == "replace" else paths + chosen
                paths = list({os.path.abspath(path): path for path in paths}.values())


def burn_interactively(paths=None):
    ui = Terminal(sys.stderr)
    editing = False
    free_blocks = None

    def review(summary):
        nonlocal review_started
        review_started = True
        return confirm_write(summary)

    while True:
        if paths is None:
            ui.line()
            ui.details("Drag files or folders", "Press Return to review")
            try:
                paths = selection_paths(read_selection(ui))
            except ValueError:
                emit_rejection(CliError("INVALID_SELECTION", "The file paths have an unmatched quote or escape."))
                continue
            if not paths:
                return None
        review_started = False
        try:
            return run_burn(paths, confirm=review)
        except (CliError, DiscStatusError, DirectoryLimitExceeded) as error:
            can_recheck = error.reason in MEDIA_RECHECK
            capacity_error = error.reason in ("INSUFFICIENT_SPACE", "WORKSPACE_FULL")
            if review_started or (not capacity_error and error.reason not in SELECTION_HINTS and not can_recheck):
                raise
            emit_rejection(error, compact=True)
            if can_recheck:
                if not ask_yes_no("Check the disc again?") or not inspect_for_selection(False):
                    return None
                free_blocks = None
            if error.reason == "INSUFFICIENT_SPACE":
                free_blocks = error.details.get("free_blocks")
            editing = editing or capacity_error
            if not editing:
                paths = None
                continue
            paths = edit_selection(paths, ui, free_blocks)
            if paths is None:
                return None


def inspect_for_selection(json_output):
    interactive = not json_output and sys.stdin.isatty() and sys.stdout.isatty()
    while True:
        try:
            report = inspect_disc(accept_blank=True, include_paths=interactive, allow_read_only=True)
        except DiscStatusError as error:
            if not interactive or error.reason not in MEDIA_RECHECK:
                raise
            emit_rejection(error, compact=True)
            reason = error.reason
        else:
            emit(report, json_output, compact=interactive)
            if interactive and report["appendable"]:
                return True
            reason = report.get("reason")
        if not interactive or reason not in MEDIA_RECHECK or not ask_yes_no("Check the disc again?"):
            return False


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    dashboard = not argv or argv == ["--json"]
    json_output = "--json" in argv[:argv.index("--")] if "--" in argv else "--json" in argv
    if not dashboard and argv[0] not in COMMANDS and argv[0] not in ("--help", "-h", "--version"):
        argv = ["burn", *argv]
    try:
        if dashboard:
            result = burn_interactively() if inspect_for_selection(json_output) else None
        else:
            args = arguments().parse_args(argv)
            result = execute_command(args)
    except KeyboardInterrupt:
        emit({"status": "cancelled", "reason": "CANCELLED"}, json_output)
        return 130
    except (CliError, DiscStatusError, DiscNameError, DirectoryLimitExceeded) as error:
        emit_rejection(error, json_output)
        return 2 if error.reason == "USAGE" else 1
    except (InvalidImage, OSError, subprocess.SubprocessError, ParseError,
            plistlib.InvalidFileException, RecursionError) as error:
        if isinstance(error, InvalidImage):
            reason, message = "IMAGE_VALIDATION_FAILED", str(error)
        elif isinstance(error, FileNotFoundError) and error.filename == "xorriso":
            reason, message = "MISSING_XORRISO", "SameDisc needs xorriso to prepare the files for writing."
        elif isinstance(error, OSError) and error.errno == errno.ENOSPC:
            reason, message = "WORKSPACE_FULL", "This Mac ran out of space for the plan or image."
        else:
            reason, message = "COMMAND_FAILED", "SameDisc could not complete the operation. Check the inputs and drive."
        emit({"status": "rejected", "reason": reason, "message": message}, json_output)
        return 1
    if result is None:
        return 0
    emit(result, json_output)
    return 1 if result["status"] in ("rejected", "awaiting_readback", "verify_failed", "write_unknown",
                                     "not_written", "write_in_progress") else 0


def execute_command(args):
    if args.command == "burn":
        if not args.json and sys.stdin.isatty() and sys.stdout.isatty():
            return burn_interactively(args.paths)
        return run_burn(args.paths)
    if args.command == "inspect":
        return inspect_fixture(args.fixture) if args.fixture else inspect_disc(
            history=args.history, accept_blank=True, allow_read_only=True)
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
            return prepare_plan(args.paths, fixture=True)
        if args.fixture:
            return create_plan(args.fixture, args.paths)
        from physical import prepare_selected
        return prepare_selected(args.paths)
    if args.command == "build":
        return build_plan(args.plan.absolute())
    if args.command == "append":
        from physical import append_once
        require_confirmation_terminal()
        return append_once(args.plan.absolute(), confirm_write, wait_for_disc=True)
    if args.command == "status":
        from write_worker import latest_write
        return latest_write()
    if args.command == "open":
        from finder_view import open_latest_dvd
        return open_latest_dvd()
    from physical import verify_plan
    return verify_plan(args.plan.absolute())

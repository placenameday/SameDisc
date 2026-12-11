#!/usr/bin/env python3
"""Exercise the CLI against synthetic Nero and Windows sources."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unicodedata import east_asian_width
from unittest import mock

from offline_sessions import BLOCK, ROOT, SESSIONS, append_image, read_image
from cd_device import DiscStatusError
from cli import confirm_write, emit, emit_disc
from cli import main as cli_main
from cli_plan import CliError, ensure_space, estimate_blocks, input_manifest
from fixture_disc import read_disc
from iso9660 import DirectoryLimitExceeded, Entry
from terminal_ui import ProgressLine, Terminal


def cli(work, *arguments, reason=None):
    result = subprocess.run([ROOT / "samedisc", *arguments, "--json"], capture_output=True, text=True,
                            env={**os.environ, "TMPDIR": str(work)}, timeout=75)
    if not result.stdout:
        raise AssertionError(result.stderr)
    reply = json.loads(result.stdout)
    assert reply["schema_version"] == 1, reply
    assert reply["reason"] == reason, reply
    assert result.returncode == (2 if reason == "USAGE" else 1 if reason else 0), reply
    return reply


def check_build(work, fixture, source_format):
    assert cli(work, "inspect", "--fixture", fixture)["source_format"] == source_format
    inputs = work / "inputs"
    inputs.mkdir()
    folder = inputs / "简体 繁體"
    (folder / "子目录").mkdir(parents=True)
    repeat = {name: data for name, data in SESSIONS[0].items() if name == "ascii.txt" or name.startswith(f"{folder.name}/")}
    for name, data in repeat.items():
        (inputs / name).write_bytes(data)
    before = set(work.iterdir())
    for selection, count in (((inputs / "ascii.txt",) * 2, 1), ((folder,), 2)):
        result = cli(work, "plan", "--fixture", fixture, *map(str, selection))
        assert result["status"] == "no_changes" and result["skipped_files"] == count
        assert result["new_files"] == result["new_directories"] == 0 and "plan_path" not in result
    assert set(work.iterdir()) == before
    (folder / "子目录" / "续刻.txt").write_bytes(b"new text\n")
    (folder / "空目录").mkdir()
    (inputs / "空文件.txt").touch()
    result = cli(work, "plan", "--fixture", fixture, str(folder), str(inputs / "空文件.txt"), str(inputs / "ascii.txt"))
    assert (result["old_files"], result["new_files"], result["new_directories"]) == (4, 2, 1), result
    assert result["skipped_files"] == 3 and result["estimated_blocks"] == estimate_blocks(1)
    plan = Path(result["plan_path"])
    assert plan.parent.stat().st_mode & 0o077 == plan.stat().st_mode & 0o077 == 0
    (inputs / "ascii.txt").write_bytes(b"X" * len(repeat["ascii.txt"]))
    cli(work, "build", "--plan", str(plan), reason="INPUT_CHANGED")
    (inputs / "ascii.txt").write_bytes(repeat["ascii.txt"])
    (folder / "空白.txt").unlink()
    cli(work, "build", "--plan", str(plan), reason="INPUT_CHANGED")
    (folder / "空白.txt").touch()
    built = cli(work, "build", "--plan", str(plan))
    image = Path(built["image_path"])
    assert built["status"] == "verified" and built["skipped_files"] == 3 and image.stat().st_mode & 0o077 == 0
    assert result["volume_label"] == built["volume_label"] == "SAMEDISC"
    assert built["image_sha256"] == sha256(image.read_bytes()).hexdigest()

    source_image = plan.parent / "fixture.iso"
    source, _, original, ranges = read_disc(source_image, fixture)
    combined = work / "combined.iso"
    shutil.copyfile(source_image, combined)
    ranges = append_image(combined, image, built["target_lba"], ranges)
    files, directories = read_image(combined, built["target_lba"], ranges)
    expected = SESSIONS[0] | {"简体 繁體/子目录/续刻.txt": b"new text\n", "空文件.txt": b""}
    assert files.keys() == expected.keys()
    assert "简体 繁體/空目录" in directories
    for name, data in expected.items():
        entry, digest = files[name]
        assert entry.size == len(data) and digest == sha256(data).hexdigest(), name
        if name in original and data:
            assert entry.lba == original[name].lba < source.blocks, name
        elif data:
            assert built["target_lba"] <= entry.lba < built["target_lba"] + built["image_blocks"], name
    cli(work, "build", "--plan", str(plan), reason="OUTPUT_EXISTS")
    print(f"PASS {fixture}: CLI no-op, incremental plan/build, original extents, new SHA-256 and empty directory")


def check_rejections(work):
    note = work / "AScii.txt"
    note.write_bytes(b"conflicts with the synthetic disc")
    conflict = cli(work, "plan", "--fixture", "nero", str(note), reason="NAME_CONFLICT")
    assert note.name in conflict["message"] and str(note) not in conflict["message"]
    assert "ascii.txt" not in conflict["message"]
    exact = work / "ascii.txt"
    exact.write_bytes(b"short")
    with (mock.patch("cli_plan.file_state", side_effect=AssertionError("different sizes require no local read")),
          mock.patch("cli_plan.hash_entry", side_effect=AssertionError("different sizes require no disc read")),
          redirect_stdout(StringIO()) as output):
        assert cli_main(["plan", "--fixture", "nero", str(exact), "--json"]) == 1
    assert json.loads(output.getvalue())["reason"] == "NAME_CONFLICT"
    exact.write_bytes(b"X" * len(SESSIONS[0]["ascii.txt"]))
    changed = cli(work, "plan", "--fixture", "nero", str(exact), reason="NAME_CONFLICT")
    assert "different contents" in changed["message"] and "Rename" in changed["hint"]
    exact.unlink()
    exact.mkdir()
    cli(work, "plan", "--fixture", "nero", str(exact), reason="NAME_CONFLICT")
    renamed = work / "cafe\u0301.txt"
    renamed.touch()
    with mock.patch("cli_plan.file_state", side_effect=AssertionError("name collisions require no payload read")):
        try:
            input_manifest([renamed], {"café.txt": Entry(0, 0, False)})
        except CliError as error:
            assert error.reason == "NAME_CONFLICT"
        else:
            raise AssertionError("Unicode-equivalent names were merged")
    empty_root = work / "new empty folder"
    empty_root.mkdir()
    folder_only = cli(work, "plan", "--fixture", "windows", str(empty_root))
    assert folder_only["new_files"] == 0 and folder_only["new_directories"] == 1
    built_folder = cli(work, "build", "--plan", folder_only["plan_path"])
    combined = work / "folder-only.iso"
    source_image = Path(folder_only["plan_path"]).parent / "fixture.iso"
    _, _, _, ranges = read_disc(source_image, "windows")
    shutil.copyfile(source_image, combined)
    ranges = append_image(combined, Path(built_folder["image_path"]), built_folder["target_lba"], ranges)
    assert empty_root.name in read_image(combined, built_folder["target_lba"], ranges)[1]
    file = work / "report;draft.txt"
    file.touch()
    folder = work / "folder;draft"
    folder.mkdir()
    for selected in (file, folder):
        report = cli(work, "plan", "--fixture", "nero", str(selected), reason="UNSUPPORTED_NAME")
        assert selected.name in report["message"] and str(selected) not in report["message"]
    unsupported = work / "名称😀.txt"
    unsupported.touch()
    bad_name = cli(work, "plan", "--fixture", "windows", str(unsupported), reason="UNSUPPORTED_NAME")
    assert unsupported.name in bad_name["message"] and str(unsupported) not in bad_name["message"]
    link = work / "link.txt"
    link.symlink_to(note)
    cli(work, "plan", "--fixture", "nero", str(link), reason="INVALID_INPUT")
    cli(work, "plan", reason="USAGE")
    cli(work, "plan", "--fixture", "nero", str(work / "missing.txt"), reason="INPUT_UNAVAILABLE")
    cli(work, "plan", "--initial-image", str(note), reason="USAGE")
    cli(work, "append", str(note), reason="USAGE")

    new = work / "新增.txt"
    new.write_bytes(b"original")
    result = cli(work, "plan", "--fixture", "windows", str(new))
    plan = Path(result["plan_path"])
    new.write_bytes(b"modified")
    cli(work, "build", "--plan", str(plan), reason="INPUT_CHANGED")
    assert not (plan.parent / "session.iso").exists()
    new.write_bytes(b"original")
    original_plan = plan.read_text(encoding="utf-8")
    changed_plan = json.loads(original_plan)
    changed_plan["fixture"] = "nero"
    plan.write_text(json.dumps(changed_plan), encoding="utf-8")
    cli(work, "build", "--plan", str(plan), reason="PLAN_CHANGED")
    plan.write_text(original_plan, encoding="utf-8")
    with (plan.parent / "fixture.iso").open("ab") as handle:
        handle.write(bytes(BLOCK))
    cli(work, "build", "--plan", str(plan), reason="SOURCE_CHANGED")
    assert not (plan.parent / "session.iso").exists()
    plan.write_text("{", encoding="utf-8")
    cli(work, "build", "--plan", str(plan), reason="INVALID_PLAN")
    print("PASS collisions, unsupported paths, physical commands unavailable, changed inputs/source, malformed plans")


def check_directory_budget(work):
    source = work / "directory-tree"
    source.mkdir()
    for number in range(150):
        folder = source / str(number)
        folder.mkdir()
        (folder / "small.txt").write_bytes(b"fixture")
    plan = cli(work, "plan", "--fixture", "nero", str(source))
    assert cli(work, "build", "--plan", plan["plan_path"])["status"] == "verified"
    with (mock.patch("cli_plan.MAX_DIRECTORY_BLOCKS", 128),
          mock.patch("cli_plan.file_state", side_effect=AssertionError("preflight must precede payload reads"))):
        try:
            input_manifest([source], {})
        except DirectoryLimitExceeded as error:
            assert error.reason == "DIRECTORY_LIMIT"
        else:
            raise AssertionError("directory resource preflight failed to reject the oversized tree")
    print("PASS 150 subfolders build and an over-budget selection is rejected before hashing files")


def check_bundle(work):
    from zipfile import ZipFile

    bin_dir = work / "local bin"
    executable = bin_dir / "samedisc"
    subprocess.run([sys.executable, ROOT / "scripts" / "bundle.py", executable],
                   cwd=work, capture_output=True, check=True)
    with ZipFile(executable) as archive:
        assert set(archive.namelist()) == {
            "__main__.py", "LICENSE", "append_image.py", "cd_device.py", "check_cd01.py",
            "cli.py", "cli_plan.py", "dedicated_cd.py", "disc_diagnostics.py", "iso9660.py",
            "joliet_names.py", "physical.py", "session_image.py", "fixture_disc.py", "sessions.py",
            "progress_eta.py", "terminal_ui.py", "write_worker.py", "finder_view.py", "udf.py", "udf_append.py",
        }
    env = {**os.environ, "HOME": str(work / "home"), "TMPDIR": str(work),
           "PATH": os.pathsep.join((str(bin_dir), os.environ["PATH"]))}
    env.pop("PYTHONPATH", None)

    def command(*args):
        return subprocess.run(["samedisc", *args], cwd=work, env=env, text=True,
                              capture_output=True, check=True, timeout=75).stdout

    assert "see the disc and then drag files" in command("--help")
    assert command("--version").startswith("SameDisc ")
    assert json.loads(command("status", "--json"))["status"] == "no_write"
    selected = work / "拖入 文件.txt"
    selected.write_bytes(b"standalone command\n")
    plan = json.loads(command("plan", "--fixture", "nero", selected.name, "--json"))
    result = json.loads(command("build", "--plan", plan["plan_path"], "--json"))
    assert result["status"] == "verified" and Path(result["image_path"]).is_file()
    worker_probe = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import write_worker
from terminal_ui import ProgressLine
# An absent ready plan lets the archived worker exercise its launch and reporting without a device.
path = Path.cwd() / 'missing' / 'ready.json'
result = write_worker.run_confirmed(path, {'plan_id': 'a' * 64}, ProgressLine(sys.stderr), wait_for_disc=True)
assert result['status'] == 'rejected' and result['reason'] == 'COMMAND_FAILED', result
"""
    subprocess.run([sys.executable, "-I", "-S", "-c", worker_probe, executable],
                   cwd=work, env=env, check=True, timeout=10)
    assert "Could not continue" in subprocess.run(["samedisc", "status"], cwd=work, env=env,
                                                  capture_output=True, text=True, timeout=10).stderr
    print("PASS standalone samedisc on PATH, outside the checkout, with Chinese and spaces in a selected path")


def check_terminal_output():
    class Console(StringIO):
        def isatty(self):
            return True

    with mock.patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": "80", "NO_COLOR": "1"}):
        stream = Console()
        ui = Terminal(stream)
        ui.heading("Disc overview")
        ui.directory([("资料", True, 0), ("资料/说明.txt", False, 24)])
        progress = ProgressLine(stream)
        progress.show("Checking", 0)
        progress.show("Writing", 37, remaining=48)
        progress.show("Waiting for disc", 90, remaining=24)
        progress.show("Reading back", 100)
        assert "100%" not in stream.getvalue()
        progress.complete()
        progress.finish()
        report = stream.getvalue()
        assert "◉  SameDisc" in report and "└─ 资料/" in report and "└─ 说明.txt" in report and "24 B" in report
        frames = report.strip("\n").split("\r")[1:]
        assert all(frame.endswith("\033[K") and "\n" not in frame for frame in frames)
        assert len({len(frame) for frame in frames}) == 1
        assert frames[0].endswith("--:--:--\033[K")
        assert "37%  Writing" in frames[1] and frames[1].endswith("~00:00:48\033[K")
        assert "90%  Waiting for disc" in frames[2] and frames[2].endswith("~00:00:24\033[K")
        assert "99%  Reading back" in frames[3] and "100%  Complete" in frames[4]
        assert "\033[" not in report.replace("\033[K", "")

    with mock.patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": "32", "NO_COLOR": "1"}):
        stream = Console()
        progress = ProgressLine(stream)
        progress.show("Writing", 37, remaining=48)
        progress.show("Waiting for disc", 90, remaining=24)
        frames = [frame.removesuffix("\033[K") for frame in stream.getvalue().split("\r")[1:]]
        assert len(frames[0]) == len(frames[1]) < 32
        assert frames[0].endswith("~00:00:48") and frames[1].endswith("~00:00:24")

    for stream in (Console(), StringIO()):
        with mock.patch.dict(os.environ, {"TERM": "dumb", "COLUMNS": "32"}):
            Terminal(stream).heading("Disc overview")
            ProgressLine(stream).show("Writing", 37)
        plain = stream.getvalue()
        assert "*  SameDisc" in plain and "37%  Writing" in plain and "\033[" not in plain
    print("PASS terminal hierarchy, CJK tree, in-place progress, NO_COLOR and plain-text rendering")


def check_disc_display():
    class Console(StringIO):
        def isatty(self):
            return True

    folder = "历史会议文件" * 12
    english_name = "Meeting minutes and supporting materials " * 4 + "v12.docx"
    chinese_name = "中文会议资料汇总" * 12 + "版本07.pdf"
    report = {"status": "inspected", "medium": "CD-R", "appendable": True, "recorded_sessions": 2,
              "recorded_blocks": 25 * 512, "next_writable_lba": 40 * 512, "free_blocks": 120 * 512,
              "directory_listing": [(folder, True, 0), (f"{folder}/{chinese_name}", False, 24),
                                    (english_name, False, 42), ("short.txt", False, 1)]}

    def render(columns=80, *, compact=False, **changes):
        with mock.patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": str(columns), "NO_COLOR": "1"}):
            stream = Console()
            emit_disc({**report, **changes}, Terminal(stream), compact=compact)
            return stream.getvalue()

    dashboard = render()
    assert "Space  ━━━━━─────────────  40.0 MiB used · 120.0 MiB writable" in dashboard
    assert dashboard.count("…") == 3
    assert all(name not in dashboard for name in (folder, english_name, chinese_name))
    lines = dashboard.splitlines()
    english_row = next(line for line in lines if "v12.docx" in line)
    chinese_row = next(line for line in lines if "版本07.pdf" in line)
    short_row = next(line for line in lines if "short.txt" in line)
    assert english_row.endswith("42 B") and chinese_row.endswith("24 B") and short_row.endswith("1 B")
    assert len(english_row.removeprefix("   ├─ ").removesuffix("42 B").rstrip()) == 48
    assert len(english_row) == len(short_row) == sum(2 if east_asian_width(char) in ("W", "F") else 1
                                                    for char in chinese_row)
    compact = render(compact=True)
    assert "Ready to append · CD-R · 2 sessions" in compact
    assert "40.0 MiB used · 120.0 MiB writable" in compact and "Space" not in compact and "Optical drive" not in compact

    narrow = render(36)
    rows = [line for line in narrow.splitlines() if any(marker in line for marker in ("─", ".pdf", ".docx"))]
    assert all(sum(2 if east_asian_width(char) in ("W", "F") else 1 for char in row) < 36 for row in rows)
    assert "40.0 MiB used" in narrow and "120.0 MiB writable" in narrow and "━━━━━" in narrow

    blank = render(blank=True, recorded_sessions=0, recorded_blocks=0, next_writable_lba=0, directory_listing=[])
    assert "──────────────────  0 B used · 120.0 MiB writable" in blank
    full = render(appendable=False, reason="DISC_FULL", free_blocks=0)
    assert "━━━━━━━━━━━━━━━━━━  40.0 MiB used · 0 B writable" in full
    closed = render(appendable=False, reason="DISC_CLOSED", next_writable_lba=None)
    assert "25.0 MiB recorded · 0 B writable" in closed and "━" not in closed
    unknown = render(appendable=False, reason="NO_WRITABLE_SPACE", next_writable_lba=None, free_blocks=None)
    assert "25.0 MiB recorded · Writable unknown" in unknown and "━" not in unknown
    print("PASS disc overview limits long names by display width and combines recorded and writable space")


def check_review_and_results():
    class Console(StringIO):
        def isatty(self):
            return True

    summary = {"status": "ready", "source_session": 3, "target_session": 4, "target_lba": 22016,
               "selected_names": ["会议记录.pdf"], "new_files": 1, "retained_files": 8, "image_blocks": 512,
               "budget_blocks": 1024, "free_blocks": 32768, "medium": "DVD-R",
               "disc": "Open data disc (experimental)", "drive": "Test drive", "device": "disk4",
               "volume_label": "SAME_DISC", "image_sha256": "a" * 64, "plan_path": "/mock/ready.json"}
    with mock.patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": "80"}):
        os.environ.pop("NO_COLOR", None)
        with mock.patch("sys.stdin", Console("yes\n")), redirect_stderr(Console()) as review:
            assert confirm_write(summary)
        preview = review.getvalue()
        assert "\033[1;33m!\033[0m" in preview and "\033[1;36m•\033[0m" in preview
        blank, selected, space, warning, gap, prompt = preview.splitlines()
        assert blank == gap == "" and "会议记录.pdf" in selected
        assert "1.0 MiB to write" in space and "2.0 MiB needed incl. reserve" in space
        assert "64.0 MiB writable" in space
        assert "Experimental DVD-R support" in warning and "Write to disc? [y/N]" in prompt
        with redirect_stdout(Console()) as detailed:
            emit(summary, False)
        assert "1.0 MiB (512 blocks)" in detailed.getvalue()
        assert "2.0 MiB needed with session allowance / 64.0 MiB writable" in detailed.getvalue()
        with redirect_stdout(StringIO()) as ready_report:
            emit(summary, True)
        ready = json.loads(ready_report.getvalue())
        assert (ready["image_blocks"], ready["budget_blocks"], ready["free_blocks"]) == (512, 1024, 32768)
        notice = Console()
        with Terminal(notice).temporary_notice("Preparing files"):
            assert "Preparing files" in notice.getvalue()
        assert notice.getvalue().endswith("\r\033[K") and "\n" not in notice.getvalue()
        with redirect_stdout(Console()) as success:
            emit({"status": "verified", "session": 4, "files": 9, "free_blocks": 31744, "elapsed_seconds": 102}, False)
        with redirect_stdout(Console()) as error:
            emit({"status": "verify_failed", "plan_path": "/tmp/samedisc plan.json"}, False)
        assert "\033[1;32m✓\033[0m" in success.getvalue() and "00:01:42" in success.getvalue()
        assert len(success.getvalue().splitlines()) == 1
        assert "\033[1;31m×\033[0m" in error.getvalue() and "Could not verify" in error.getvalue()

        required, free = 332800, 309248
        with mock.patch("cli.run_burn", side_effect=lambda _: ensure_space(required, free)):
            with redirect_stdout(StringIO()), redirect_stderr(Console()) as rejected:
                assert cli_main(["会议记录.pdf"]) == 1
            blank, status, amounts, allowance, hint = rejected.getvalue().splitlines()
            assert blank == "" and "\033[1;31m×\033[0m" in status and "Not enough disc space" in status
            assert "650.0 MiB needed" in amounts and "604.0 MiB writable" in amounts
            assert "Includes session allowance." in allowance
            assert "Use less data or a new disc." in hint
            with redirect_stdout(StringIO()) as report:
                assert cli_main(["会议记录.pdf", "--json"]) == 1
            result = json.loads(report.getvalue())
            assert result["reason"] == "INSUFFICIENT_SPACE"
            assert (result["required_blocks"], result["free_blocks"]) == (required, free)

    with mock.patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": "32", "NO_COLOR": "1"}):
        stream = Console()
        Terminal(stream).status("Verified", details=("Session 4", "00:01:42", "62.0 MiB writable"))
        plain = stream.getvalue()
        assert "✓ Verified" in plain and "62.0 MiB writable" in plain and "\033[" not in plain
        assert all(len(line) < 32 for line in plain.splitlines())
        with (mock.patch("cli.run_burn", side_effect=lambda _: ensure_space(309249, 309248)),
              redirect_stdout(StringIO()),
              redirect_stderr(Console()) as rejected):
            assert cli_main(["会议记录.pdf"]) == 1
        assert rejected.getvalue().splitlines() == [
            "", "   × Not enough disc space", "   604.0 MiB needed", "   604.0 MiB writable", "   2.0 KiB short",
            "   Includes session allowance.", "   Use less data or a new disc.",
        ]
    print("PASS review, success and failure use semantic symbols, color and narrow-terminal wrapping")


def check_background_exit_status():
    for status, reason, code in (("rejected", "UNMOUNT_FAILED", 1),
                                 ("not_written", "DISC_CHANGED", 1),
                                 ("cancelled", None, 0)):
        result = {"status": status, "reason": reason, "message": "Synthetic worker result"}
        for name, args in (("cli.run_burn", ["burn", "fixture.txt"]),
                           ("physical.append_once", ["append", "--plan", "ready.json"]),
                           ("write_worker.latest_write", ["status"])):
            with (mock.patch(name, return_value=result),
                  mock.patch("cli.sys.stdin", mock.Mock(isatty=lambda: True)),
                  redirect_stdout(StringIO()) as output):
                assert cli_main([*args, "--json"]) == code
            assert json.loads(output.getvalue())["status"] == status
    print("PASS CLI reports nonzero exit status for rejected or unstarted background writes")


def check_capacity_retry(work):
    class Console(StringIO):
        def isatty(self):
            return True

    same_left = work / "left" / "会议 记录.pdf"
    same_right = work / "right" / "会议 记录.pdf"
    extra = work / "a file with spaces.txt"
    over = work / "large.iso"
    for source, size in ((same_left, 1024), (same_right, 2048), (extra, 3072), (over, 8192)):
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(bytes(size))

    disc = {"status": "inspected", "medium": "CD-R", "appendable": True, "free_blocks": 309248}
    summary = {"plan_path": "/mock/ready.json", "disc": "Open data disc", "budget_blocks": 1024, "image_blocks": 512,
               "free_blocks": disc["free_blocks"], "selected_names": [same_left.name, extra.name]}

    def prepare(paths):
        if str(over) in paths:
            ensure_space(332800, disc["free_blocks"])
        input_manifest(paths, {})
        return summary

    def decline(_path, confirm, **_options):
        assert not confirm(summary)
        return {"status": "cancelled"}

    def terminal(args, responses, preparations=prepare, complete=decline, columns="80"):
        with (mock.patch("cli.inspect_disc", return_value=disc) as inspect,
              mock.patch("physical.prepare_selected", side_effect=preparations) as selected,
              mock.patch("physical.append_once", side_effect=complete) as append,
              mock.patch("physical._discard_unstarted", return_value=False),
              mock.patch("cli.sys.stdin", Console(responses)),
              mock.patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": columns, "NO_COLOR": "1"}),
              redirect_stdout(Console()), redirect_stderr(Console()) as ui):
            code = cli_main(args)
        assert inspect.call_count == int(not args)
        return code, ui.getvalue(), selected.call_args_list, append.call_count

    original = [str(path) for path in (same_left, same_right, over)]
    drag = shlex.join(original) + "\n"
    add = shlex.quote(str(extra))
    edited = [str(same_left), str(extra)]
    for args, initial_input in (([], drag), (original, "")):
        edits = f"remove 2 99\nunknown\nremove 2 3\n{add}\n\nn\n"
        code, output, calls, confirms = terminal(args, initial_input + edits)
        assert code == 0 and confirms == 1
        assert calls == [mock.call(original), mock.call(edited)]
        assert output.count("Write to disc? [y/N]") == 1
        assert f"1. {same_left.name}  1.0 KiB\n      left" in output
        assert f"2. {same_right.name}  2.0 KiB\n      right" in output
        assert "11.0 KiB selected file data" in output and "4.0 KiB selected file data" in output
        assert "Enter the numbers to remove" in output and "Choose remove, add, replace" in output

        for cancel in ("cancel\n", "", "add\n", "replace\n"):
            code, output, calls, confirms = terminal(args, initial_input + cancel)
            assert code == 0 and confirms == 0
            assert calls == [mock.call(original)] and "Write to disc?" not in output

        code, output, calls, confirms = terminal(args, initial_input + f"replace {add}\nretry\nn\n", columns="32")
        assert code == 0 and confirms == 1
        assert calls == [mock.call(original), mock.call([str(extra)])]
        selection_section = output.split("Selected items")[1].split("remove 1 3")[0]
        assert all(sum(2 if east_asian_width(char) in "FW" else 1 for char in line) < 32
                   for line in selection_section.splitlines())

    for details in ({}, {"free_bytes": 1, "required_bytes": 2}):
        workspace_full = CliError("WORKSPACE_FULL", "This Mac ran out of space.", details=details)
        code, output, calls, confirms = terminal(edited, "retry\nn\n", [workspace_full, summary])
        assert (code, confirms, calls) == (0, 1, [mock.call(edited), mock.call(edited)])
        assert "Selected items" in output and output.count("Write to disc?") == 1

    workspace_full = CliError("WORKSPACE_FULL", "This Mac ran out of space.")
    code, output, calls, confirms = terminal([str(same_left.parent)], "cancel\n", [workspace_full])
    assert (code, confirms, calls) == (0, 0, [mock.call([str(same_left.parent)])])
    assert "Folder sizes checked on review" in output and "0 B" not in output

    missing = str(work / "missing.pdf")
    code, output, calls, confirms = terminal(
        original, f"remove 1 2 3\n\nadd {shlex.quote(missing)}\n\nreplace\n{add}\n\nn\n")
    assert (code, confirms, calls) == (0, 1, [mock.call(original), mock.call([missing]), mock.call([str(extra)])])
    assert "Add files or folders first" in output and "could not open 'missing.pdf'" in output

    for error in (CliError("WORKSPACE_FULL", "Mac filled up after confirmation."),
                  CliError("INSUFFICIENT_SPACE", "Disc changed after confirmation.",
                           details={"required_blocks": 2, "free_blocks": 1})):
        def fail_after_review(_path, confirm, **_options):
            assert confirm(summary)
            raise error

        code, output, calls, confirms = terminal(edited, "y\nretry\n", complete=fail_after_review)
        assert (code, confirms, calls) == (1, 1, [mock.call(edited)])
        assert "Selected items" not in output and output.count("Write to disc?") == 1

    with (mock.patch("physical.prepare_selected", side_effect=prepare) as selected,
          mock.patch("physical.append_once") as append,
          mock.patch("cli.sys.stdin", StringIO("retry\n")),
          redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as terminal_output):
        assert cli_main(["burn", *original, "--json"]) == 1
    selected.assert_called_once_with(original)
    append.assert_not_called()
    assert json.loads(output.getvalue())["reason"] == "INSUFFICIENT_SPACE"
    assert not terminal_output.getvalue().strip().replace("Preparing files", "")
    print("PASS capacity errors retain editable selections only before write confirmation")


def check_interactive_recovery(work):
    class Console(StringIO):
        def isatty(self):
            return True

    good = work / "会议 记录.pdf"
    good.touch()
    invalid = work / "会议😀.pdf"
    invalid.touch()
    missing = work / "已移动.pdf"
    disc = {"status": "inspected", "medium": "CD-R", "appendable": True, "free_blocks": 309248}
    summary = {"plan_path": "/mock/ready.json", "disc": "Open data disc", "budget_blocks": 1024, "image_blocks": 512,
               "free_blocks": disc["free_blocks"], "selected_names": [good.name]}

    def prepare(paths):
        if paths == ["old.iso"]:
            raise DiscStatusError("DISC_CHANGED", "The disc changed before writing.")
        input_manifest(paths, {})
        return summary

    def decline(_path, confirm, **_options):
        assert not confirm(summary)
        return {"status": "cancelled"}

    def changed_after_confirmation(_path, confirm, **_options):
        assert confirm(summary)
        raise CliError("INPUT_CHANGED", "The selected files changed after confirmation.")

    def run_terminal(args, responses, inspections, complete=decline):
        with (mock.patch("cli.inspect_disc", side_effect=inspections) as inspect,
              mock.patch("physical.prepare_selected", side_effect=prepare) as selected,
              mock.patch("physical.append_once", side_effect=complete) as append,
              mock.patch("physical._discard_unstarted", return_value=False),
              mock.patch("cli.sys.stdin", Console(responses)),
              mock.patch.dict(os.environ, {"TERM": "xterm-256color", "COLUMNS": "80", "NO_COLOR": "1"}),
              redirect_stdout(Console()), redirect_stderr(Console()) as terminal):
            exit_code = cli_main(args)
        return exit_code, terminal.getvalue(), inspect.call_count, selected.call_args_list, append.call_count

    good_input = shlex.quote(str(good)) + "\n"
    bad_inputs = "\n".join(("'unclosed", shlex.quote(str(invalid)), shlex.quote(str(missing)))) + "\n"
    exit_code, output, checks, selections, reviews = run_terminal([], bad_inputs + good_input + "maybe\nn\n", [disc])
    assert (exit_code, checks, reviews) == (0, 1, 1)
    assert selections == [mock.call([str(path)]) for path in (invalid, missing, good)]
    assert output.count("Drag files or folders") == 4 and output.count("Write to disc? [y/N]") == 2
    for phrase in ("unmatched quote", invalid.name, missing.name, "Enter y or n."):
        assert phrase in output

    empty = DiscStatusError("NO_DISC", "No disc inserted.")
    full = {**disc, "appendable": False, "reason": "DISC_FULL", "free_blocks": 0}
    exit_code, output, checks, selections, reviews = run_terminal([], "y\ny\n" + good_input + "n\n", [empty, full, disc])
    assert (exit_code, checks, reviews, selections) == (0, 3, 1, [mock.call([str(good)])])
    assert "× No disc inserted." in output and output.count("Check the disc again? [y/N]") == 2
    assert output.count("Drag files or folders") == output.count("Write to disc? [y/N]") == 1

    exit_code, output, checks, selections, reviews = run_terminal(["old.iso"], "y\n" + good_input + "n\n", [disc])
    assert (exit_code, checks, reviews) == (0, 1, 1)
    assert selections == [mock.call(["old.iso"]), mock.call([str(good)])]
    assert "Check the disc again? [y/N]" in output

    exit_code, output, checks, selections, reviews = run_terminal(
        [str(good)], "y\n" + good_input, [], complete=changed_after_confirmation)
    assert (exit_code, checks, reviews, selections) == (1, 0, 1, [mock.call([str(good)])])
    assert "changed after confirmation" in output and "Drag files or folders" not in output
    print("PASS interactive selection, disc recheck, confirmation typo and post-confirmation stop")


if __name__ == "__main__":
    for fixture_name, mode in (("nero", "Mode 1"), ("windows", "Mode 2 XA Form 1")):
        with TemporaryDirectory(prefix="samedisc-cli-test-") as folder:
            check_build(Path(folder), fixture_name, mode)
    with TemporaryDirectory(prefix="samedisc-cli-test-") as folder:
        check_rejections(Path(folder))
    with TemporaryDirectory(prefix="samedisc-cli-test-") as folder:
        check_directory_budget(Path(folder))
    with TemporaryDirectory(prefix="samedisc-bundle-test-") as folder:
        check_bundle(Path(folder))
    check_terminal_output()
    check_disc_display()
    check_review_and_results()
    check_background_exit_status()
    with TemporaryDirectory(prefix="samedisc-cli-test-") as folder:
        check_capacity_retry(Path(folder))
    with TemporaryDirectory(prefix="samedisc-cli-test-") as folder:
        check_interactive_recovery(Path(folder))

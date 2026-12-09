#!/usr/bin/env python3
"""Exercise the CLI against synthetic Nero and Windows sources."""

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from offline_sessions import BLOCK, ROOT, SESSIONS, append_image, read_image
from fixture_disc import read_disc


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
    (folder / "子目录" / "续刻.txt").write_bytes(b"new text\n")
    (folder / "空目录").mkdir()
    (inputs / "空文件.txt").touch()
    result = cli(work, "plan", "--fixture", fixture, str(folder), str(inputs / "空文件.txt"))
    assert (result["old_files"], result["new_files"], result["new_directories"]) == (4, 2, 1), result
    plan = Path(result["plan_path"])
    assert plan.parent.stat().st_mode & 0o077 == plan.stat().st_mode & 0o077 == 0
    built = cli(work, "build", "--plan", str(plan))
    image = Path(built["image_path"])
    assert built["status"] == "verified" and image.stat().st_mode & 0o077 == 0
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
    print(f"PASS {fixture}: CLI plan/build, original paths and extents, new SHA-256 and empty directory")


def check_rejections(work):
    note = work / "AScii.txt"
    note.write_bytes(b"conflicts with the synthetic disc")
    cli(work, "plan", "--fixture", "nero", str(note), reason="NAME_CONFLICT")
    unsupported = work / "名称😀.txt"
    unsupported.touch()
    cli(work, "plan", "--fixture", "windows", str(unsupported), reason="UNSUPPORTED_NAME")
    link = work / "link.txt"
    link.symlink_to(note)
    cli(work, "plan", "--fixture", "nero", str(link), reason="INVALID_INPUT")
    cli(work, "plan", str(note), reason="USAGE")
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


def check_initial_image(work):
    folder = work / "首刻资料"
    (folder / "空目录").mkdir(parents=True)
    note = folder / "说明.txt"
    data = b"first-session payload\n" * 200
    note.write_bytes(data)
    empty = work / "空文件.txt"
    empty.touch()

    planned = cli(work, "plan", "--initial-image", str(folder), str(empty))
    assert planned["kind"] == "initial-image" and planned["target_lba"] == 0
    assert (planned["new_files"], planned["new_directories"]) == (2, 2)
    plan = Path(planned["plan_path"])
    assert plan.parent.stat().st_mode & 0o077 == plan.stat().st_mode & 0o077 == 0
    assert not (plan.parent / "fixture.iso").exists()
    cli(work, "append", "--plan", str(plan), reason="INVALID_PLAN")

    note.write_bytes(b"changed after planning")
    cli(work, "build", "--plan", str(plan), reason="INPUT_CHANGED")
    assert not (plan.parent / "session.iso").exists()
    note.write_bytes(data)

    built = cli(work, "build", "--plan", str(plan))
    assert built["kind"] == "initial-image" and built["status"] == "verified" and built["target_lba"] == 0
    image = Path(built["image_path"])
    assert image.stat().st_mode & 0o077 == 0 and built["image_sha256"] == sha256(image.read_bytes()).hexdigest()
    files, directories = read_image(image, 0, [(0, built["image_blocks"])])
    assert directories == {"首刻资料", "首刻资料/空目录"}
    assert {path: (entry.size, digest) for path, (entry, digest) in files.items()} == {
        "首刻资料/说明.txt": (len(data), sha256(data).hexdigest()),
        "空文件.txt": (0, sha256(b"").hexdigest()),
    }
    cli(work, "build", "--plan", str(plan), reason="OUTPUT_EXISTS")
    print("PASS standalone first-session image: private plan, exact hashes, Chinese paths and empty directory")


if __name__ == "__main__":
    for fixture_name, mode in (("nero", "Mode 1"), ("windows", "Mode 2 XA Form 1")):
        with TemporaryDirectory(prefix="samedisc-cli-test-") as folder:
            check_build(Path(folder), fixture_name, mode)
    with TemporaryDirectory(prefix="samedisc-cli-test-") as folder:
        check_rejections(Path(folder))
    with TemporaryDirectory(prefix="samedisc-cli-test-") as folder:
        check_initial_image(Path(folder))

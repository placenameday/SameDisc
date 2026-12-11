#!/usr/bin/env python3
"""Build a standalone SameDisc command with Python's zip application format."""

import argparse
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import zipapp


ROOT = Path(__file__).resolve().parents[1]
# Include only runtime modules, even in a checkout with local scripts or disc data.
MODULES = (
    "scripts/append_image.py",
    "scripts/cd_device.py",
    "scripts/check_cd01.py",
    "scripts/cli.py",
    "scripts/cli_plan.py",
    "scripts/dedicated_cd.py",
    "scripts/disc_diagnostics.py",
    "scripts/finder_view.py",
    "scripts/iso9660.py",
    "scripts/joliet_names.py",
    "scripts/physical.py",
    "scripts/progress_eta.py",
    "scripts/session_image.py",
    "scripts/terminal_ui.py",
    "scripts/udf.py",
    "scripts/udf_append.py",
    "scripts/write_worker.py",
    "fixtures/fixture_disc.py",
    "fixtures/sessions.py",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path, default=ROOT / "work" / "dist" / "samedisc")
    output = parser.parse_args().output.absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as directory:
        temporary = Path(directory)
        source = temporary / "archive"
        source.mkdir()
        shutil.copyfile(ROOT / "samedisc", source / "__main__.py")
        shutil.copyfile(ROOT / "LICENSE", source / "LICENSE")
        for filename in MODULES:
            module = ROOT / filename
            shutil.copyfile(module, source / module.name)
        executable = temporary / "samedisc"
        zipapp.create_archive(source, executable, interpreter="/usr/bin/env python3", compressed=True)
        executable.chmod(0o755)
        executable.replace(output)
    print(output)


if __name__ == "__main__":
    main()

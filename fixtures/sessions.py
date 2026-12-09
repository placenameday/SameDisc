"""Deterministic, synthetic payloads for the A → B → C offline test."""

from hashlib import sha256
import json
from pathlib import Path


SESSIONS = (
    {
        "ascii.txt": b"First session\n",
        "简体 繁體/子目录/记录 #1 (草稿)+A.txt": bytes(range(256)) * 23,
        "简体 繁體/空白.txt": b"",
        "文" * 60 + ".txt": b"64 Joliet characters\n",
    },
    {
        "简体 繁體/子目录/新增 B.txt": b"Second session, shared directory\n",
        "New Files/another.bin": bytes(reversed(range(256))) * 17,
    },
    {
        "New Files/第三區段.txt": b"Third session, shared directory\n",
        "final.txt": b"Final empty-independent file\n",
    },
)


def make_source(directory, files):
    directory.mkdir()
    for path, data in files.items():
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


if __name__ == "__main__":
    out = Path(__file__).resolve().parents[1] / "work" / "cd-01-source"
    out.mkdir(parents=True, exist_ok=False)
    manifest = {}
    for name, files in zip("ABC", SESSIONS):
        make_source(out / name, files)
        manifest[name] = {path: {"bytes": len(data), "sha256": sha256(data).hexdigest()}
                          for path, data in files.items()}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                     encoding="utf-8")
    print(out)

"""Joliet name limits and Windows compatibility checks shared with UDF."""

import re
import unicodedata

from iso9660 import InvalidImage


class DiscNameError(InvalidImage):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def path_key(path):
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def check_windows_name(name, *, filesystem):
    reserved = r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³]"
    if (not name or name.endswith((".", " "))
            or re.search(r'[<>:"/\\|?*;]', name)
            or any(ord(char) > 0xFFFF or unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in name)
            or re.fullmatch(reserved, name.split(".")[0].rstrip(" "), re.IGNORECASE)):
        raise DiscNameError("UNSUPPORTED_NAME", f"{filesystem}/Windows cannot safely preserve one of the names.")


def check_name(name):
    if len(name) > 64:
        raise DiscNameError("UNSUPPORTED_NAME", "Joliet allows at most 64 characters per file or folder name.")
    check_windows_name(name, filesystem="Joliet")


def validate_names(paths, *, check_component=check_name):
    seen = set()
    for path in paths:
        for name in path.split("/"):
            check_component(name)
        key = path_key(path)
        if key in seen:
            raise DiscNameError("NAME_CONFLICT", "Two disc paths collide after Unicode and case comparison.")
        seen.add(key)

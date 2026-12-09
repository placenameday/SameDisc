"""Names we can preserve on a Joliet disc shared with Windows."""

import re
import unicodedata

from iso9660 import InvalidImage


class JolietNameError(InvalidImage):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def path_key(path):
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def check_name(name):
    reserved = r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³]"
    if (not name or len(name) > 64 or name.endswith((".", " "))
            or re.search(r'[<>:"/\\|?*]', name) or re.search(r";[0-9]+$", name)
            or any(ord(char) > 0xFFFF or unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in name)
            or re.fullmatch(reserved, name.split(".")[0].rstrip(" "), re.IGNORECASE)):
        raise JolietNameError("UNSUPPORTED_NAME", "Joliet/Windows cannot safely preserve one of the names.")


def validate_names(paths):
    seen = set()
    for path in paths:
        for name in path.split("/"):
            check_name(name)
        key = path_key(path)
        if key in seen:
            raise JolietNameError("NAME_CONFLICT", "Two disc paths collide after Unicode and case comparison.")
        seen.add(key)

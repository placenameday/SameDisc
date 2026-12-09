"""Read CD-R drive state and track geometry through macOS tools."""

from dataclasses import dataclass
import plistlib
import re
import subprocess
import xml.etree.ElementTree as ET
from xml.parsers.expat import ExpatError

from iso9660 import RAW_BLOCK, InvalidImage


class DiscStatusError(InvalidImage):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Track:
    number: int
    session: int
    start: int
    blocks: int
    mode: int
    blank: bool
    damaged: bool
    next_lba: int | None


def commands(*args):
    allowed = args in (("/usr/bin/drutil", "status", "-xml"),
                       ("/usr/sbin/diskutil", "list", "-plist", "external", "physical"))
    if len(args) == 4 and args[:3] == ("/usr/sbin/diskutil", "info", "-plist"):
        allowed = bool(re.fullmatch(r"(?:/dev/)?disk[0-9]+(?:s[0-9]+)*", args[3]))
    if not allowed:
        raise DiscStatusError("UNSUPPORTED_DEVICE_QUERY", "Only read-only optical device queries are allowed.")
    try:
        return subprocess.run(args, capture_output=True, timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise DiscStatusError("DEVICE_UNAVAILABLE", "Could not query the optical device.") from error


def disk_info(device):
    return plistlib.loads(commands("/usr/sbin/diskutil", "info", "-plist", device))


def xml_status():
    xml = commands("/usr/bin/drutil", "status", "-xml")
    # drutil prints a decorative heading before the document on some builds.
    return ET.fromstring(xml[xml.index(b"<?xml"):].strip())


def current_cd():
    try:
        return _current_cd()
    except DiscStatusError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, ET.ParseError, ExpatError,
            plistlib.InvalidFileException) as error:
        raise DiscStatusError("BAD_DEVICE_RESPONSE", "The optical device returned incomplete or invalid status.") from error


def _current_cd():
    status = xml_status().findall("statusfordevice")
    if not status:
        raise DiscStatusError("NO_DRIVE", "No optical drive found.")
    if len(status) != 1:
        raise DiscStatusError("MULTIPLE_DRIVES", "Connect only one optical drive for this preview.")
    drive = status[0].find("device")
    state = status[0].find("deviceStatus")
    media = state.find("mediaInfo")
    if state.find("mediaIsInTransition") is not None or state.find("mediaIsBusy") is not None:
        raise DiscStatusError("DEVICE_BUSY", "The optical drive is busy. Try again when it is idle.")
    if state.find("mediaIsPresent") is None:
        raise DiscStatusError("NO_DISC", "Insert a CD-R and try again.")
    if media is None:
        raise DiscStatusError("UNRECOGNIZED_DISC", "The drive did not identify the inserted disc.")
    if media.find("mediaType").get("value") != "CD-R":
        raise DiscStatusError("UNSUPPORTED_MEDIA", "This preview inspects CD-R media.")

    disks = plistlib.loads(commands("/usr/sbin/diskutil", "list", "-plist", "external", "physical"))
    cd_disks = [
        item["DeviceIdentifier"] for item in disks["AllDisksAndPartitions"]
        if item.get("Content") == "CD_partition_scheme"
    ]
    if len(cd_disks) != 1:
        if media.find("blank") is not None or state.find("mediaIsBlank") is not None:
            raise DiscStatusError("BLANK_DISC", "The inserted CD-R has no recorded session.")
        raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not report a unique CD-R device.")
    device = cd_disks[0]
    if not re.fullmatch(r"disk[0-9]+", device):
        raise InvalidImage("unexpected macOS disk identifier")
    info = disk_info(device)
    if not info.get("WholeDisk") or info.get("DeviceBlockSize") != RAW_BLOCK:
        raise InvalidImage("whole CD disk does not report 2352-byte blocks")

    if info.get("OpticalMediaType") != "CD-R":
        raise InvalidImage("disc type differs between macOS device queries")

    tracks = []
    for track in media.findall("trackInfoList/trackinfo"):
        nwa = track.find("nextWritableAddress")
        tracks.append(Track(
            int(track.find("trackNumber").get("value")), int(track.find("sessionNumber").get("value")),
            int(track.find("startAddress").get("blockAddress")), int(track.find("size").get("blockCount")),
            int(track.find("dataMode").get("value")), track.find("blank") is not None,
            track.find("damaged") is not None, None if nwa is None else int(nwa.get("blockAddress")),
        ))
    if not tracks:
        if media.find("blank") is not None or state.find("mediaIsBlank") is not None:
            raise DiscStatusError("BLANK_DISC", "The inserted CD-R has no recorded session.")
        raise InvalidImage("no track geometry reported")
    identity = media.find("discInfo/discInfoBlock/discIdentification")
    if identity is None:
        raise InvalidImage("disc identity unavailable for the before/after check")
    appendable = media.find("appendable") is not None
    free = media.find("freeSpace")
    optional_drive_fields = {}
    for key, tag, attr in (("vendor", "vendor", "name"), ("model", "product", "name"),
                           ("firmware", "firmware", "revision"), ("bus", "interconnect", "name"),
                           ("support", "support", "level")):
        element = drive.find(tag)
        optional_drive_fields[key] = element.get(attr) if element is not None else None
    summary = {
        "whole_disk": device,
        "reported_block_bytes": info["DeviceBlockSize"],
        "drive": optional_drive_fields,
        "medium": "CD-R", "appendable": appendable,
        "recorded_tracks": sum(not track.blank for track in tracks),
        "recorded_sessions": len({track.session for track in tracks if not track.blank}),
        "free_blocks": 0 if free is None and not appendable else int(free.get("blockCount")),
        "nwa": [track.next_lba for track in tracks if track.blank and track.next_lba is not None],
    }
    return summary, tracks, identity.get("value")

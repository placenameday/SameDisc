"""Read CD-R drive state and track geometry through macOS tools."""

from dataclasses import dataclass
import errno
from hashlib import sha256
import os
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
                       ("/usr/sbin/diskutil", "list", "-plist", "external", "physical"),
                       ("/usr/sbin/ioreg", "-a", "-r", "-c", "IOCDMedia", "-d", "1"),
                       ("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"))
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


def read_raw_sector(fd, lba):
    sector = os.pread(fd, RAW_BLOCK, lba * RAW_BLOCK)
    if len(sector) != RAW_BLOCK:
        raise OSError(errno.EIO, "Short optical sector read")
    return sector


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


def _selected_media():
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
    media_type = media.find("mediaType").get("value")
    if media_type == "CD-ROM":
        raise DiscStatusError("READ_ONLY_MEDIA", "macOS reports a read-only CD-ROM.")
    if media_type != "CD-R":
        raise DiscStatusError("UNSUPPORTED_MEDIA", "This preview inspects CD-R media.")
    return drive, state, media


def write_blocker(status, tracks):
    """Report the first media condition that prevents a safe append."""
    if any(track.damaged for track in tracks):
        return DiscStatusError("DAMAGED_TRACK", "The drive reports a damaged track.")
    if not status["appendable"]:
        return DiscStatusError("DISC_CLOSED", "The disc does not permit another session.")
    free = status["free_blocks"]
    if free == 0:
        return DiscStatusError("DISC_FULL", "The disc reports zero free blocks.")
    addresses = status["nwa"]
    if (free is None or len(addresses) != 1 or type(addresses[0]) is not int
            or addresses[0] < max((t.start + t.blocks for t in tracks if not t.blank), default=0)):
        return DiscStatusError("NO_WRITABLE_SPACE", "The drive did not report a usable capacity and write address.")
    return None


def _drive_fields(drive):
    fields = (("vendor", "vendor", "name"), ("model", "product", "name"),
              ("firmware", "firmware", "revision"), ("bus", "interconnect", "name"),
              ("support", "support", "level"))
    return {key: element.get(attr) if (element := drive.find(tag)) is not None else None
            for key, tag, attr in fields}


def blank_cd():
    """Bind a blank USB CD-R to its macOS insertion, even before it has a disc ID."""
    try:
        drive, _, media = _selected_media()
        fields = _drive_fields(drive)
        tracks = media.findall("trackInfoList/trackinfo")
        if (media.find("blank") is None or media.find("appendable") is None or len(tracks) != 1
                or fields["bus"] != "USB" or not fields["model"]):
            raise DiscStatusError("NOT_BLANK_CD", "Insert one blank, writable test CD-R in the USB optical drive.")
        track, = tracks
        capacity = int(media.find("freeSpace").get("blockCount"))
        if track.find("damaged") is not None:
            raise DiscStatusError("DAMAGED_TRACK", "The drive reports a damaged blank track.")
        if capacity == 0:
            raise DiscStatusError("DISC_FULL", "The disc reports zero free blocks.")
        if (track.find("blank") is None or capacity < 0
                or track.find("trackNumber").get("value") != "1" or track.find("sessionNumber").get("value") != "1"
                or track.find("startAddress").get("blockAddress") != "0"
                or track.find("nextWritableAddress").get("blockAddress") != "0"
                or int(track.find("freeSpace").get("blockCount")) != capacity):
            raise DiscStatusError("NOT_BLANK_CD", "The blank CD-R has no verified first-session address or capacity.")
        nodes = plistlib.loads(commands("/usr/sbin/ioreg", "-a", "-r", "-c", "IOCDMedia", "-d", "1"))
        if len(nodes) != 1:
            raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not identify one blank optical device.")
        node, = nodes
        device, entry_id = node.get("BSD Name"), node.get("IORegistryEntryID")
        if (not isinstance(device, str) or not re.fullmatch(r"disk[0-9]+", device)
                or type(entry_id) is not int or entry_id <= 0 or node.get("Whole") is not True
                or node.get("Size") != 0 or node.get("Preferred Block Size") != RAW_BLOCK):
            raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not report a blank whole optical device.")
        info = disk_info(device)
        if (info.get("OpticalMediaType") != "CD-R" or info.get("WholeDisk") is not True
                or info.get("Internal") is not False or info.get("MountPoint")):
            raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not confirm the blank external CD-R.")
        boot = commands("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid").strip()
        if not re.fullmatch(rb"[0-9A-Fa-f-]{36}", boot):
            raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not report the current boot session.")
        insertion = sha256(boot + b":" + str(entry_id).encode("ascii")).hexdigest()
        return {"drive": fields, "device": device, "medium": "CD-R", "session": 0, "next_lba": 0,
                "free_blocks": capacity, "insertion_sha256": insertion}
    except DiscStatusError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, ET.ParseError, ExpatError,
            plistlib.InvalidFileException) as error:
        raise DiscStatusError("BAD_DEVICE_RESPONSE", "The optical device returned invalid blank media status.") from error


def _current_cd():
    drive, state, media = _selected_media()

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
        raise DiscStatusError("DISC_ID_UNAVAILABLE", "The drive did not report a disc identity for verification.")
    appendable = media.find("appendable") is not None
    free = media.find("freeSpace")
    free_blocks = int(free.get("blockCount")) if free is not None else (None if appendable else 0)
    if free_blocks is not None and free_blocks < 0:
        raise DiscStatusError("BAD_DEVICE_RESPONSE", "The optical drive reported a negative free capacity.")
    summary = {
        "whole_disk": device,
        "reported_block_bytes": info["DeviceBlockSize"],
        "drive": _drive_fields(drive),
        "medium": "CD-R", "appendable": appendable,
        "recorded_tracks": sum(not track.blank for track in tracks),
        "recorded_sessions": len({track.session for track in tracks if not track.blank}),
        "free_blocks": free_blocks,
        "nwa": [track.next_lba for track in tracks if track.blank and track.next_lba is not None],
    }
    return summary, tracks, identity.get("value")

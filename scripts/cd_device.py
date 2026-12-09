"""Read CD-R drive state and track geometry through macOS tools."""

from dataclasses import dataclass
import plistlib
import re
import subprocess
import xml.etree.ElementTree as ET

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
    return subprocess.run(args, capture_output=True, timeout=30, check=True).stdout


def disk_info(device):
    return plistlib.loads(commands("/usr/sbin/diskutil", "info", "-plist", device))


def xml_status():
    xml = commands("/usr/bin/drutil", "status", "-xml")
    # drutil prints a decorative heading before the document on some builds.
    return ET.fromstring(xml[xml.index(b"<?xml"):].strip())


def current_cd():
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
    if state.find("mediaIsPresent") is None or media is None:
        raise DiscStatusError("NO_DISC", "Insert a CD-R and try again.")
    if media.find("mediaType").get("value") != "CD-R":
        raise DiscStatusError("UNSUPPORTED_MEDIA", "This preview inspects CD-R media.")

    disks = plistlib.loads(commands("/usr/sbin/diskutil", "list", "-plist", "external", "physical"))
    cd_disks = [
        item["DeviceIdentifier"] for item in disks["AllDisksAndPartitions"]
        if item.get("Content") == "CD_partition_scheme"
    ]
    if len(cd_disks) != 1:
        raise InvalidImage("expected one external CD whole disk")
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
        raise InvalidImage("no track geometry reported")
    identity = media.find("discInfo/discInfoBlock/discIdentification")
    if identity is None:
        raise InvalidImage("disc identity unavailable for the before/after check")
    summary = {
        "whole_disk": device,
        "reported_block_bytes": info["DeviceBlockSize"],
        "drive": {key: drive.find(tag).get(attr) for key, tag, attr in (
            ("vendor", "vendor", "name"), ("model", "product", "name"),
            ("firmware", "firmware", "revision"), ("bus", "interconnect", "name"),
            ("support", "support", "level"),
        )},
        "medium": "CD-R", "appendable": media.find("appendable") is not None,
        "recorded_tracks": sum(not track.blank for track in tracks),
        "recorded_sessions": len({track.session for track in tracks if not track.blank}),
        "free_blocks": int(media.find("freeSpace").get("blockCount")),
        "nwa": [track.next_lba for track in tracks if track.blank and track.next_lba is not None],
    }
    return summary, tracks, identity.get("value")

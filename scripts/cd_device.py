"""Read optical drive state and track geometry through macOS tools."""

from dataclasses import dataclass
import errno
from hashlib import sha256
import os
import plistlib
import re
import subprocess
import xml.etree.ElementTree as ET
from xml.parsers.expat import ExpatError

from iso9660 import BLOCK, RAW_BLOCK, InvalidImage


MEDIA_BLOCKS = {"CD-R": RAW_BLOCK, "DVD-R": BLOCK, "DVD+R": BLOCK}
READ_ONLY_BLOCKS = {"CD-ROM": RAW_BLOCK, "DVD-ROM": BLOCK}
DVD_R_CAPACITY = 2_298_496
DVD_CAPACITIES = {"DVD-R": DVD_R_CAPACITY, "DVD+R": 2_295_104}
DVD_PLUS_LABELS = {"DVD+R", "DVD+RW"}


class DiscStatusError(InvalidImage):
    def __init__(self, reason, message, *, medium=None, drive=None):
        super().__init__(message)
        self.reason = reason
        self.medium = medium
        self.drive = drive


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
                       ("/usr/bin/drutil", "getconfig", "current"),
                       ("/usr/sbin/diskutil", "list", "-plist", "external", "physical"),
                       ("/usr/sbin/ioreg", "-a", "-r", "-c", "IOCDMedia", "-d", "1"),
                       ("/usr/sbin/ioreg", "-a", "-r", "-c", "IODVDMedia", "-d", "1"),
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


def read_sector(fd, lba, block_bytes, count=1):
    length = block_bytes * count
    sector = os.pread(fd, length, lba * block_bytes)
    if len(sector) != length:
        raise OSError(errno.EIO, "Short optical sector read")
    return sector


def read_raw_sector(fd, lba):
    return read_sector(fd, lba, RAW_BLOCK)


def xml_status():
    xml = commands("/usr/bin/drutil", "status", "-xml")
    # drutil prints a decorative heading before the document on some builds.
    return ET.fromstring(xml[xml.index(b"<?xml"):].strip())


def current_disc(*, cd_only=False, allow_read_only=False, allow_dvd_plus=False):
    try:
        return _current_disc(cd_only=cd_only, allow_read_only=allow_read_only, allow_dvd_plus=allow_dvd_plus)
    except DiscStatusError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, ET.ParseError, ExpatError,
            plistlib.InvalidFileException) as error:
        raise DiscStatusError("BAD_DEVICE_RESPONSE", "The optical device returned incomplete or invalid status.") from error


def current_cd():
    """CD-only entry point for the original raw-sector diagnostic scripts."""
    return current_disc(cd_only=True)


def _selected_media(*, cd_only=False, allow_read_only=False, allow_dvd_plus=False):
    status = xml_status().findall("statusfordevice")
    if not status:
        raise DiscStatusError("NO_DRIVE", "No optical drive found.")
    if len(status) != 1:
        raise DiscStatusError("MULTIPLE_DRIVES", "Connect only one optical drive for this preview.")
    drive = status[0].find("device")
    model = _drive_fields(drive)["model"] if drive is not None else None
    state = status[0].find("deviceStatus")
    media = state.find("mediaInfo")
    if state.find("mediaIsInTransition") is not None or state.find("mediaIsBusy") is not None:
        raise DiscStatusError("DEVICE_BUSY", "The optical drive is busy.")
    if state.find("mediaIsPresent") is None:
        raise DiscStatusError("NO_DISC", "No disc inserted.", drive=model)
    if media is None:
        raise DiscStatusError("UNRECOGNIZED_DISC", "The drive did not identify the inserted disc.")
    media_type = media.find("mediaType").get("value")
    if media_type in READ_ONLY_BLOCKS and not allow_read_only:
        raise DiscStatusError("READ_ONLY_MEDIA", f"macOS reports a read-only {media_type}.",
                              medium=media_type, drive=model)
    if not media_type:
        raise DiscStatusError("BAD_DEVICE_RESPONSE", "The optical drive did not report the media type.")
    if cd_only and media_type != "CD-R":
        raise DiscStatusError("UNSUPPORTED_MEDIA", "This diagnostic requires a CD-R.")
    if media_type in DVD_PLUS_LABELS:
        if not allow_dvd_plus:
            raise DiscStatusError("UNSUPPORTED_MEDIA", "DVD+ media requires a separate compatibility check.",
                                  medium=media_type, drive=model)
        # The XML status label can say DVD+RW even when the current MMC profile is DVD+R.
        config = commands("/usr/bin/drutil", "getconfig", "current")
        profile = re.search(rb"(?m)^[ \t]*Current Profile:[ \t]+(26|27)[ \t]*$", config)
        if profile is None:
            raise DiscStatusError("UNRECOGNIZED_DISC", "The drive did not confirm the current DVD+ profile.",
                                  medium=media_type, drive=model)
        if profile[1] == b"26":
            raise DiscStatusError("UNSUPPORTED_MEDIA", "DVD+RW is rewritable. Insert a single-layer DVD-R for normal use.",
                                  medium="DVD+RW", drive=model)
        media_type = "DVD+R"
    if media_type not in MEDIA_BLOCKS and media_type not in READ_ONLY_BLOCKS:
        raise DiscStatusError("UNSUPPORTED_MEDIA", "Use CD-R or single-layer DVD-R media.",
                              medium=media_type, drive=model)
    return drive, state, media, media_type


def _check_dvd_capacity(medium, next_lba, free_blocks):
    if (next_lba or 0) + (free_blocks or 0) > DVD_CAPACITIES[medium]:
        raise DiscStatusError("UNSUPPORTED_MEDIA", f"The reported capacity exceeds single-layer {medium}.")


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


def _whole_media_node(medium, *, blank):
    block_bytes = (MEDIA_BLOCKS | READ_ONLY_BLOCKS)[medium]
    media_class = "IOCDMedia" if block_bytes == RAW_BLOCK else "IODVDMedia"
    nodes = plistlib.loads(commands("/usr/sbin/ioreg", "-a", "-r", "-c", media_class, "-d", "1"))
    whole = [node for node in nodes if node.get("Whole") is True]
    if len(whole) != 1:
        raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not identify one whole optical device.")
    node, = whole
    device, entry_id, size = node.get("BSD Name"), node.get("IORegistryEntryID"), node.get("Size")
    if (not isinstance(device, str) or not re.fullmatch(r"disk[0-9]+", device)
            or type(entry_id) is not int or entry_id <= 0 or type(size) is not int or size < 0
            or (medium in ("CD-R", "DVD+R") and blank and size != 0) or (not blank and size == 0)
            or (medium in DVD_CAPACITIES and (size % BLOCK or size > DVD_CAPACITIES[medium] * BLOCK))
            or node.get("Preferred Block Size") != block_bytes):
        raise DiscStatusError("UNRECOGNIZED_DISC", "macOS reported an unexpected whole optical device.")
    info = disk_info(device)
    if (info.get("OpticalMediaType") != medium or info.get("WholeDisk") is not True
            or info.get("Internal") is not False or (blank and info.get("MountPoint"))
            or (medium != "CD-R" and info.get("DeviceBlockSize", block_bytes if blank else None) != block_bytes)):
        raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not confirm the matching external optical medium.")
    boot = commands("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid").strip()
    if not re.fullmatch(rb"[0-9A-Fa-f-]{36}", boot):
        raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not report the current boot session.")
    insertion = sha256(boot + b":" + str(entry_id).encode("ascii")).hexdigest()
    return device, insertion


def blank_disc(*, allow_dvd_plus=False):
    """Bind a blank USB disc to its macOS insertion, even before it has a disc ID."""
    try:
        drive, state, media, medium = _selected_media(allow_dvd_plus=allow_dvd_plus)
        fields = _drive_fields(drive)
        tracks = media.findall("trackInfoList/trackinfo")
        blank = media.find("blank") is not None or (medium in DVD_CAPACITIES and state.find("mediaIsBlank") is not None)
        if (not blank or media.find("appendable") is None or len(tracks) != 1
                or fields["bus"] != "USB" or not fields["model"]):
            raise DiscStatusError("NOT_BLANK_CD", "Insert a blank, writable test disc in the USB optical drive.")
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
            raise DiscStatusError("NOT_BLANK_CD", "The blank disc has no verified first-session address or capacity.")
        if medium in DVD_CAPACITIES:
            _check_dvd_capacity(medium, 0, capacity)
        device, insertion = _whole_media_node(medium, blank=True)
        return {"drive": fields, "device": device, "medium": medium, "session": 0, "next_lba": 0,
                "free_blocks": capacity, "insertion_sha256": insertion}
    except DiscStatusError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, ET.ParseError, ExpatError,
            plistlib.InvalidFileException) as error:
        raise DiscStatusError("BAD_DEVICE_RESPONSE", "The optical device returned invalid blank media status.") from error


def _current_disc(*, cd_only, allow_read_only, allow_dvd_plus):
    drive, state, media, medium = _selected_media(cd_only=cd_only, allow_read_only=allow_read_only,
                                                allow_dvd_plus=allow_dvd_plus)
    block_bytes = (MEDIA_BLOCKS | READ_ONLY_BLOCKS)[medium]
    if media.find("blank") is not None or state.find("mediaIsBlank") is not None:
        raise DiscStatusError("BLANK_DISC", f"The inserted {medium} has no recorded session.", medium=medium)

    if medium == "CD-R":
        device = _recorded_cd_node()
        insertion = None
    else:
        device, insertion = _whole_media_node(medium, blank=False)

    tracks = []
    for track in media.findall("trackInfoList/trackinfo"):
        nwa = track.find("nextWritableAddress")
        # DVD data tracks expose 2048-byte sectors directly.
        mode = 1 if block_bytes == BLOCK else int(track.find("dataMode").get("value"))
        tracks.append(Track(
            int(track.find("trackNumber").get("value")), int(track.find("sessionNumber").get("value")),
            int(track.find("startAddress").get("blockAddress")), int(track.find("size").get("blockCount")),
            mode, track.find("blank") is not None,
            track.find("damaged") is not None, None if nwa is None else int(nwa.get("blockAddress")),
        ))
    if not tracks:
        raise DiscStatusError("BAD_DEVICE_RESPONSE", "The optical drive did not report track geometry.")
    disc_id = None
    if medium in ("CD-R", "CD-ROM"):
        identity = media.find("discInfo/discInfoBlock/discIdentification")
        disc_id = identity.get("value") if identity is not None else None
        if not disc_id and medium == "CD-R":
            raise DiscStatusError("DISC_ID_UNAVAILABLE", "The drive did not report a disc identity for verification.")
    appendable = medium in MEDIA_BLOCKS and media.find("appendable") is not None
    free = media.find("freeSpace")
    free_blocks = 0 if medium in READ_ONLY_BLOCKS else (
        int(free.get("blockCount")) if free is not None else (None if appendable else 0)
    )
    if free_blocks is not None and free_blocks < 0:
        raise DiscStatusError("BAD_DEVICE_RESPONSE", "The optical drive reported a negative free capacity.")
    addresses = [] if medium in READ_ONLY_BLOCKS else [
        track.next_lba for track in tracks if track.blank and track.next_lba is not None
    ]
    if medium in DVD_CAPACITIES:
        _check_dvd_capacity(medium, max(addresses, default=None), free_blocks)
        if any(track.start < 0 or track.blocks < 0 or track.start + track.blocks > DVD_CAPACITIES[medium]
               for track in tracks):
            raise DiscStatusError("BAD_DEVICE_RESPONSE", f"The reported {medium} track geometry is out of range.")
    summary = {
        "whole_disk": device,
        "reported_block_bytes": block_bytes,
        "drive": _drive_fields(drive),
        "medium": medium, "appendable": appendable,
        "recorded_tracks": sum(not track.blank for track in tracks),
        "recorded_sessions": len({track.session for track in tracks if not track.blank}),
        "free_blocks": free_blocks, "nwa": addresses,
    }
    if insertion is not None:
        summary["insertion_sha256"] = insertion
    return summary, tracks, disc_id


def _recorded_cd_node():
    disks = plistlib.loads(commands("/usr/sbin/diskutil", "list", "-plist", "external", "physical"))
    cd_disks = [
        item["DeviceIdentifier"] for item in disks["AllDisksAndPartitions"]
        if item.get("Content") == "CD_partition_scheme"
    ]
    if len(cd_disks) != 1:
        raise DiscStatusError("UNRECOGNIZED_DISC", "macOS did not report a unique CD-R device.")
    device = cd_disks[0]
    if not re.fullmatch(r"disk[0-9]+", device):
        raise DiscStatusError("UNRECOGNIZED_DISC", "macOS reported an unexpected optical device identifier.")
    info = disk_info(device)
    if not info.get("WholeDisk") or info.get("DeviceBlockSize") != RAW_BLOCK:
        raise DiscStatusError("UNRECOGNIZED_DISC", "The whole CD-R device does not report 2352-byte sectors.")

    if info.get("OpticalMediaType") != "CD-R":
        raise DiscStatusError("UNRECOGNIZED_DISC", "The disc type differs between macOS device queries.")
    return device

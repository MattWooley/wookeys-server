"""Reading GIF bytes directly: size, frame count and loop count, and making a GIF loop forever without re-encoding it.
Also sniffs what kind of media a downloaded file really is, whatever its name or Content-Type said."""

from dataclasses import dataclass

NETSCAPE = b"NETSCAPE2.0"
ANIMEXTS = b"ANIMEXTS1.0"


class NotGif(ValueError):
    pass


@dataclass
class GifInfo:
    version: str  # "87a" or "89a"
    width: int
    height: int
    frames: int
    loop: object  # None when there is no NETSCAPE2.0 block (plays once), else the loop count (0 = forever)
    loop_offset: int  # where the two loop-count bytes are, or -1
    insert_at: int  # where a loop block goes when there isn't one: just after the global colour table


def _skip_sub_blocks(data: bytes, pos: int) -> int:
    while True:
        if pos >= len(data):
            raise NotGif("truncated GIF")
        size = data[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size


def parse(data: bytes) -> GifInfo:
    if len(data) < 13 or data[:3] != b"GIF" or data[3:6] not in (b"87a", b"89a"):
        raise NotGif("not a GIF")
    width = int.from_bytes(data[6:8], "little")
    height = int.from_bytes(data[8:10], "little")
    flags = data[10]
    pos = 13
    if flags & 0x80:
        pos += 3 * (2 ** ((flags & 0x07) + 1))
    insert_at = pos
    frames = 0
    loop = None
    loop_offset = -1
    while pos < len(data):
        block = data[pos]
        if block == 0x3B:  # trailer
            break
        if block == 0x21:  # extension
            if pos + 2 > len(data):
                raise NotGif("truncated GIF")
            label = data[pos + 1]
            pos += 2
            if label == 0xFF and pos < len(data) and data[pos] == 11:
                ident = data[pos + 1:pos + 12]
                sub = pos + 12
                if ident in (NETSCAPE, ANIMEXTS) and sub + 4 <= len(data) and data[sub] >= 3 and data[sub + 1] == 1:
                    loop_offset = sub + 2
                    loop = int.from_bytes(data[sub + 2:sub + 4], "little")
            pos = _skip_sub_blocks(data, pos)
        elif block == 0x2C:  # image descriptor
            if pos + 10 > len(data):
                raise NotGif("truncated GIF")
            frames += 1
            local = data[pos + 9]
            pos += 10
            if local & 0x80:
                pos += 3 * (2 ** ((local & 0x07) + 1))
            pos += 1  # LZW minimum code size
            pos = _skip_sub_blocks(data, pos)
        else:
            raise NotGif("bad GIF block")
    return GifInfo(data[3:6].decode(), width, height, frames, loop, loop_offset, insert_at)


def loop_forever(data: bytes) -> bytes:
    """The same GIF, marked GIF89a with a NETSCAPE2.0 loop count of 0. No pixels change."""
    info = parse(data)
    out = bytearray(data)
    out[3:6] = b"89a"
    if info.loop_offset >= 0:
        out[info.loop_offset:info.loop_offset + 2] = b"\x00\x00"
        return bytes(out)
    block = b"\x21\xFF\x0B" + NETSCAPE + b"\x03\x01\x00\x00\x00"
    return bytes(out[:info.insert_at]) + block + bytes(out[info.insert_at:])


def is_message_ready(data: bytes, max_side: int, max_bytes: int) -> bool:
    """What the contract promises for /v1/gif: GIF89a, loops forever, within both limits."""
    try:
        info = parse(data)
    except NotGif:
        return False
    return (info.version == "89a" and info.loop == 0 and max(info.width, info.height) <= max_side
            and len(data) <= max_bytes and info.frames >= 1)


def sniff(data: bytes) -> str:
    """'gif', 'png', 'webp', 'mp4', 'webm', 'html' or '' from a file's first bytes."""
    head = data[:64]
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip"):
        return "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    lowered = head.lstrip().lower()
    if lowered.startswith((b"<!doctype html", b"<html", b"<head", b"<meta", b"<!--")):
        return "html"
    return ""


MEDIA_TYPES = {"gif": "image/gif", "png": "image/png", "webp": "image/webp", "mp4": "video/mp4", "webm": "video/webm"}

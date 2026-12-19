"""Everything ffmpeg does here: probing, the frames the judges look at, the perceptual hash, message-ready GIFs and
previews.

Inputs are files this server downloaded, so ffmpeg only ever runs on a local file, with the demuxer chosen from the
file's own first bytes (never guessed by ffmpeg: no playlists or concat lists that could point elsewhere), with
`-protocol_whitelist file,pipe`, and with a timeout.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from . import gifbytes

MAX_SECONDS = 15  # longest stretch of a source turned into a GIF
STRIP_HEIGHT = 144  # each judge frame
PREVIEW_FPS = 10
PREVIEW_SECONDS = 3
PREVIEW_QUALITY = 40


MAX_INPUT_SIDE = 4096  # no real GIF or clip is bigger; past this a file is broken or hostile


class MediaError(Exception):
    pass


@dataclass
class Probe:
    kind: str
    width: int
    height: int
    duration: float  # seconds; 0 when unknown
    fps: float  # 0 when unknown
    frames: int  # 0 when unknown


@dataclass
class Preview:
    data: bytes
    type: str
    width: int
    height: int
    frames: int


def _png_size(path) -> tuple:
    with open(path, "rb") as handle:
        head = handle.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return 0, 0
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


def _rate(text) -> float:
    try:
        num, _, den = str(text).partition("/")
        value = float(num) / float(den or 1)
        return value if 0 < value < 240 else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


MIN_SIDE = 48
MIN_FPS = 10.0  # frame rate given up freely down to here
SMALL_SIDE = 160  # below this a GIF gets hard to read, so frames go first, down to
SMALL_FPS = 6.0


def _shrink(side: int, fps: float, colors: int, ratio: float) -> tuple:
    """The next try's (side, fps, colours) when the last GIF came out too big; ratio is bytes wanted over bytes made.
    Bytes go roughly with area times frame rate, and 128 colours save about a fifth. Every call changes something,
    or raises when nothing is left to give."""
    def slow_to(floor, most):
        nonlocal fps, ratio
        if fps > floor:
            slower = max(floor, float(int(fps * max(ratio, most))))
            ratio /= slower / fps
            fps = slower
        return ratio >= 1

    if colors > 128:
        colors, ratio = 128, ratio / 0.82
        if ratio >= 1:
            return side, fps, colors
    if slow_to(MIN_FPS, 0.7):
        return side, fps, colors
    if side > MIN_SIDE:
        smaller = max(MIN_SIDE, min(side - 8, int(side * max(0.5, ratio ** 0.5))))
        if smaller < SMALL_SIDE and fps > SMALL_FPS:
            if slow_to(SMALL_FPS, 0.6):
                return side, fps, colors
            smaller = max(MIN_SIDE, min(side - 8, int(side * max(0.5, ratio ** 0.5))))
        return smaller, fps, colors
    if colors > 32 or fps > 5:  # as small as it goes: fewer colours and frames
        return side, max(5.0, fps * 0.7), max(32, colors // 2)
    raise MediaError("couldn't make that GIF small enough")


def _even_scale(side: int) -> str:
    """Longest side to `side`, never upscaling, keeping the aspect."""
    return (f"scale=w='if(gte(iw,ih),min({side},iw),-1)':h='if(gte(iw,ih),-1,min({side},ih))'"
            ":flags=lanczos")


class Media:
    def __init__(self, ffmpeg="ffmpeg", ffprobe="ffprobe", gifsicle=None, img2webp=None, cwebp=None, timeout=60,
                 workers=None):
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.gifsicle = gifsicle
        self.img2webp = img2webp
        self.cwebp = cwebp
        self.timeout = timeout
        self.slots = threading.BoundedSemaphore(workers or max(2, (os.cpu_count() or 2)))
        self.background_slots = threading.BoundedSemaphore(1)
        self.encoders = self._list("-encoders")
        self.demuxers = self._list("-demuxers")

    @classmethod
    def detect(cls, **kwargs) -> "Media":
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            raise MediaError("ffmpeg and ffprobe are needed (apt install ffmpeg, or brew install ffmpeg)")
        return cls(ffmpeg, ffprobe, shutil.which("gifsicle"), shutil.which("img2webp"), shutil.which("cwebp"),
                   **kwargs)

    def _list(self, flag) -> set:
        try:
            out = subprocess.run([self.ffmpeg, "-hide_banner", flag], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            return set()
        names = set()
        for line in out.splitlines():
            match = re.match(r"^\s*[A-Z.]{1,6}\s+([\w,]+)\s", line)
            if match:
                names.update(match.group(1).split(","))
        return names

    # -- capabilities

    @property
    def webp_animated(self) -> str:
        if "libwebp_anim" in self.encoders:
            return "ffmpeg"
        if self.img2webp:
            return "img2webp"
        return ""

    @property
    def webp_still(self) -> str:
        if "libwebp" in self.encoders:
            return "ffmpeg"
        if self.cwebp:
            return "cwebp"
        return ""

    def describe(self) -> str:
        parts = [f"animated previews: {'webp via ' + self.webp_animated if self.webp_animated else 'gif'}"]
        parts.append("gifsicle: " + ("yes" if self.gifsicle else "no"))
        return ", ".join(parts)

    def demuxer(self, kind: str) -> str:
        if kind == "gif":
            return "gif"
        if kind == "png":
            return "apng"
        if kind == "mp4":
            return "mov"
        if kind == "webm":
            return "matroska"
        if kind == "webp":
            if "webp_anim" in self.demuxers:
                return "webp_anim"
            return "webp_pipe"
        raise MediaError("not a GIF, video or image this server can read")

    # -- running

    def _run(self, args, timeout=None, binary=False, background=False):
        """Runs a tool. Background work (GIFs built ahead of a tap) runs one at a time at low priority, so it never
        slows a search."""
        slots = self.background_slots if background else self.slots
        nice = (lambda: os.nice(10)) if background and hasattr(os, "nice") else None
        with slots:
            try:
                result = subprocess.run(args, capture_output=True, timeout=timeout or self.timeout,
                                        stdin=subprocess.DEVNULL, preexec_fn=nice)
            except subprocess.TimeoutExpired:
                raise MediaError(f"{Path(args[0]).name} took too long")
            except OSError as error:
                raise MediaError(f"couldn't run {Path(args[0]).name}: {error.strerror}")
        if result.returncode != 0:
            message = result.stderr.decode("utf-8", "replace").strip().splitlines()
            raise MediaError(f"{Path(args[0]).name} failed: {(message[-1] if message else 'no output')[:160]}")
        return result.stdout if binary else result.stdout.decode("utf-8", "replace")

    def _input(self, path, kind, seconds=None):
        args = [self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-protocol_whitelist", "file,pipe",
                "-f", self.demuxer(kind)]
        if seconds:
            args += ["-t", f"{seconds:.3f}"]
        return args + ["-i", str(path)]

    # -- probing

    def probe(self, path, kind=None) -> Probe:
        path = Path(path)
        with open(path, "rb") as handle:
            head = handle.read(64)
        kind = kind or gifbytes.sniff(head)
        demuxer = self.demuxer(kind)
        out = self._run([self.ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe", "-f", demuxer,
                         "-select_streams", "v:0",
                         "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate,nb_frames,duration"
                         ":format=duration", "-of", "json", str(path)], timeout=20)
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise MediaError("ffprobe gave no answer")
        streams = data.get("streams") or []
        if not streams:
            raise MediaError("no pictures in that file")
        stream = streams[0]
        width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
        if not width or not height:
            raise MediaError("no pictures in that file")
        if width > MAX_INPUT_SIDE or height > MAX_INPUT_SIDE:
            # A few bytes can declare a huge canvas, and decoding it takes hundreds of MB.
            raise MediaError(f"that picture is too big ({width}×{height})")

        def number(value):
            try:
                return float(value)
            except (TypeError, ValueError):
                return 0.0

        duration = number(stream.get("duration")) or number((data.get("format") or {}).get("duration"))
        frames = int(number(stream.get("nb_frames")))
        if kind == "gif":
            try:
                frames = gifbytes.parse(path.read_bytes()).frames
            except gifbytes.NotGif:
                pass
        fps = _rate(stream.get("avg_frame_rate")) or _rate(stream.get("r_frame_rate"))
        if frames and duration:
            fps = frames / duration
        return Probe(kind, width, height, duration, round(fps, 3), frames)

    # -- the judges' frames and the perceptual hash

    def analyze(self, path, info: Probe) -> tuple:
        """Three frames (a sixth, half and five sixths of the way through) side by side as one JPEG, and a 64-bit
        difference hash of the middle one."""
        span = min(info.duration or 3.0, MAX_SECONDS)
        first, step = span / 6, span / 3
        middle_cell = 1 if (info.frames == 0 or info.frames >= 3) else 0
        pad = 6
        graph = (f"[0:v]select='isnan(prev_selected_t)*gte(t\\,{first:.3f})+gte(t-prev_selected_t\\,{step:.3f})',"
                 f"scale=-2:{STRIP_HEIGHT}:flags=bilinear,format=yuv420p,"
                 f"tile=3x1:padding={pad}:color=white,split[strip][h];"
                 f"[h]crop=w=(iw-{2 * pad})/3:h=ih:x=((iw-{2 * pad})/3+{pad})*{middle_cell}:y=0,"
                 f"scale=9:8:flags=area,format=gray[hash]")
        with tempfile.TemporaryDirectory(prefix="wkgif-") as tmp:
            strip_path = Path(tmp) / "strip.jpg"
            args = self._input(path, info.kind, MAX_SECONDS) + [
                "-filter_complex", graph,
                "-map", "[strip]", "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "5", "-f", "image2", str(strip_path),
                "-map", "[hash]", "-frames:v", "1", "-f", "rawvideo", "pipe:1",
            ]
            raw = self._run(args, timeout=30, binary=True)
            if len(raw) < 72 or not strip_path.exists():
                raise MediaError("couldn't read frames from that file")
            strip = strip_path.read_bytes()
        pixels = raw[:72]
        bits = 0
        for row in range(8):
            for col in range(8):
                bits = (bits << 1) | (1 if pixels[row * 9 + col] > pixels[row * 9 + col + 1] else 0)
        if bits >= 2**63:
            bits -= 2**64  # SQLite integers are signed
        return strip, bits

    # -- message-ready GIFs

    def build_gif(self, path, info: Probe, out_path, max_side: int, max_bytes: int, background=False) -> dict:
        """Writes a GIF89a that loops forever, at most max_side on its longest side and max_bytes long. Returns what
        it did, for the log."""
        out_path = Path(out_path)
        longest = max(info.width, info.height)
        if info.kind == "gif" and longest <= max_side:
            data = Path(path).read_bytes()
            if len(data) <= max_bytes:
                out_path.write_bytes(gifbytes.loop_forever(data))
                return {"how": "as-is", "bytes": out_path.stat().st_size}

        side = min(max_side, longest)
        source_fps = info.fps or 15.0
        fps = min(source_fps, 20.0 if info.kind != "gif" else 25.0)
        colors = 256
        size = 0
        for attempt in range(8):
            self._encode_gif(path, info, out_path, side, fps if fps < source_fps - 0.5 else None, colors, background)
            size = out_path.stat().st_size
            if size <= max_bytes:
                break
            if self.gifsicle:
                lossy = out_path.with_suffix(".lossy.gif")
                try:
                    self._run([self.gifsicle, "-O3", "--lossy=60", "-o", str(lossy), str(out_path)], timeout=60,
                              background=background)
                    if lossy.stat().st_size <= max_bytes:
                        lossy.replace(out_path)
                        size = out_path.stat().st_size
                        break
                except (MediaError, OSError):
                    pass
                finally:
                    lossy.unlink(missing_ok=True)
            side, fps, colors = _shrink(side, fps, colors, max_bytes / size * 0.95)
        else:
            raise MediaError("couldn't make that GIF small enough")
        data = gifbytes.loop_forever(out_path.read_bytes())
        out_path.write_bytes(data)
        return {"how": "converted", "side": side, "fps": round(fps, 1), "colors": colors, "bytes": len(data),
                "tries": attempt + 1}

    def _encode_gif(self, path, info, out_path, side, fps, colors, background=False):
        chain = []
        if fps:
            chain.append(f"fps={fps:g}")
        chain.append(_even_scale(side))
        graph = (f"[0:v]{','.join(chain)},split[a][b];[a]palettegen=max_colors={colors}:stats_mode=full[p];"
                 f"[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle")
        args = self._input(path, info.kind, MAX_SECONDS) + [
            "-filter_complex", graph, "-an", "-loop", "0", "-f", "gif", "-y", str(out_path)]
        self._run(args, timeout=120, background=background)

    # -- previews

    def build_preview(self, path, info: Probe, width: int, animated: bool) -> Preview:
        with tempfile.TemporaryDirectory(prefix="wkgif-") as tmp:
            tmp = Path(tmp)
            if animated:
                span = min(info.duration or PREVIEW_SECONDS, PREVIEW_SECONDS)
                args = self._input(path, info.kind, span) + [
                    "-vf", f"fps={PREVIEW_FPS},{_even_scale(width)}", "-frames:v", str(PREVIEW_FPS * PREVIEW_SECONDS),
                    "-f", "image2", str(tmp / "f%03d.png")]
            else:
                middle = (info.duration or 0) / 2
                args = self._input(path, info.kind, MAX_SECONDS) + [
                    "-vf", f"select='gte(t\\,{middle:.3f})',{_even_scale(width)}", "-frames:v", "1",
                    "-f", "image2", str(tmp / "f%03d.png")]
            self._run(args, timeout=30)
            frames = sorted(tmp.glob("f*.png"))
            if not frames and not animated:
                # A still past the end (a bad duration): take the first frame instead.
                self._run(self._input(path, info.kind) + ["-vf", _even_scale(width), "-frames:v", "1", "-f", "image2",
                                                          str(tmp / "f%03d.png")], timeout=30)
                frames = sorted(tmp.glob("f*.png"))
            if not frames:
                raise MediaError("couldn't read frames from that file")
            w, h = _png_size(frames[0])
            out = tmp / "out"
            if len(frames) > 1 and self.webp_animated == "ffmpeg":
                self._run([self.ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                           "-framerate", str(PREVIEW_FPS), "-f", "image2", "-i", str(tmp / "f%03d.png"),
                           "-c:v", "libwebp_anim", "-lossless", "0", "-q:v", str(PREVIEW_QUALITY),
                           "-compression_level", "4", "-loop", "0", "-f", "webp", "-y", str(out)])
                data = out.read_bytes()
                return Preview(data, "image/webp", w, h, webp_frames(data))
            if len(frames) > 1 and self.webp_animated == "img2webp":
                args = [self.img2webp, "-loop", "0", "-lossy", "-q", str(PREVIEW_QUALITY), "-m", "4",
                        "-d", str(1000 // PREVIEW_FPS)] + [str(f) for f in frames] + ["-o", str(out)]
                self._run(args)
                data = out.read_bytes()
                return Preview(data, "image/webp", w, h, webp_frames(data))
            if len(frames) == 1 and self.webp_still == "ffmpeg":
                self._run([self.ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                           "-f", "image2", "-i", str(frames[0]), "-c:v", "libwebp", "-q:v", "60", "-f", "webp",
                           "-y", str(out)])
                return Preview(out.read_bytes(), "image/webp", w, h, 1)
            if len(frames) == 1 and self.webp_still == "cwebp":
                self._run([self.cwebp, "-quiet", "-q", "60", str(frames[0]), "-o", str(out)])
                return Preview(out.read_bytes(), "image/webp", w, h, 1)
            # No WebP encoder: a small GIF.
            colors = 64 if len(frames) > 1 else 128
            self._run([self.ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                       "-framerate", str(PREVIEW_FPS), "-f", "image2", "-i", str(tmp / "f%03d.png"),
                       "-filter_complex", f"split[a][b];[a]palettegen=max_colors={colors}[p];"
                                          f"[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle",
                       "-loop", "0", "-f", "gif", "-y", str(out)])
            return Preview(gifbytes.loop_forever(out.read_bytes()), "image/gif", w, h, len(frames))


def webp_frames(data: bytes) -> int:
    """Frames in a WebP file: its ANMF chunks, or 1 for a still (the encoder folds identical frames into one)."""
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return 0
    pos, count = 12, 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        if data[pos:pos + 4] == b"ANMF":
            count += 1
        pos += 8 + size + (size & 1)
    return count or 1


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & (2**64 - 1)).count("1")

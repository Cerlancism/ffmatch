"""Inspect local media and verify constant frame cadence."""

import json
import re
import subprocess
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from pathlib import Path


class MatchError(Exception):
    """An input, encoder, or verification failure."""


def run(args: list[str]) -> str:
    result = subprocess.run(args, capture_output=True, encoding="utf8", errors="replace")
    if result.returncode or (args[0] == "ffprobe" and result.stderr.strip()):
        detail = result.stderr.strip()[-2000:] or f"exit code {result.returncode}"
        raise MatchError(f"{args[0]} failed: {detail}")
    return result.stdout


PROBE = ["ffprobe", "-v", "error", "-protocol_whitelist", "file"]


def probe(path: Path, *args: str) -> dict:
    return json.loads(run([*PROBE, *args, "-of", "json", str(path)]))


def ratio(value) -> Fraction:
    try:
        result = Fraction(str(value).replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        raise MatchError(f"Invalid or unknown ratio {value!r}") from None
    if result <= 0:
        raise MatchError(f"Expected a positive ratio, got {value}")
    return result


def unpack(dump: str) -> bytes:
    # ffprobe prints 16 hex bytes followed by a two-space gap and ASCII.
    return b"".join(bytes.fromhex(row.split(": ", 1)[1].split("  ", 1)[0])
                    for row in dump.splitlines() if ": " in row)


def encoder_settings(path: Path, stream: dict) -> dict[str, str]:
    """Read x264/x265 settings from the first packet or global headers."""
    codec = stream["codec_name"]
    if codec not in ("h264", "hevc"):
        return {}
    data = probe(path, "-select_streams", str(stream["index"]), "-read_intervals",
                 "%+#1", "-show_entries", "packet=data:stream=extradata", "-show_data")
    prefix = b"x264" if codec == "h264" else b"x265"
    for group, key in [("streams", "extradata"), ("packets", "data")]:
        for item in data.get(group, []):
            raw = unpack(item.get(key, ""))
            match = re.search(prefix + rb" [ -~]{1,400}? - options: ([ -~]+)", raw)
            if match:
                options = {}
                for token in match[1].decode("ascii").split():
                    name, _, value = token.partition("=")
                    options[name] = value
                return options
    return {}


def duration_us(metadata: dict) -> int | None:
    """Use the container duration, falling back to the longest known stream."""
    def duration(item):
        try:
            seconds = ratio(item.get("duration"))
        except MatchError:
            try:
                seconds = ratio(item.get("duration_ts")) * ratio(item.get("time_base"))
            except MatchError:
                return 0
        return int(seconds * 1_000_000)

    return (duration(metadata.get("format", {}))
            or max((duration(s) for s in metadata.get("streams", [])), default=0)
            or None)


@dataclass
class Media:
    path: Path
    container: str
    streams: list[dict]
    duration_us: int | None = None

    @classmethod
    def read(cls, path: Path, *, template=False):
        if not path.is_file():
            raise MatchError(f"File does not exist: {path}")
        data = probe(path, "-show_streams", "-show_format", "-show_data_hash", "sha256")
        streams = []
        seen = set()
        for stream in data.get("streams", []):
            kind = stream["codec_type"]
            if kind not in ("audio", "video") or stream.get("disposition", {}).get("attached_pic"):
                if template:
                    raise MatchError(f"Unsupported reference stream #{stream['index']} ({kind} or attachment)")
                continue
            if kind in seen:
                raise MatchError(f"Ambiguous input: multiple {kind} tracks in {path}")
            seen.add(kind)
            streams.append(stream)
        if not streams:
            raise MatchError(f"No usable video or audio in {path}")
        return cls(path, data["format"]["format_name"], streams, duration_us(data))

    def get(self, kind: str) -> dict:
        for stream in self.streams:
            if stream["codec_type"] == kind:
                return stream
        raise MatchError(f"Missing required {kind} track in {self.path}")


@cache
def pixel_depths() -> dict[str, int]:
    """Use component depth, not total bits per pixel (which includes chroma)."""
    data = json.loads(run(["ffprobe", "-v", "error", "-show_pixel_formats", "-of", "json"]))
    return {fmt["name"]: fmt["components"][0]["bit_depth"]
            for fmt in data["pixel_formats"] if fmt.get("components")}


@dataclass
class FrameStats:
    fps: Fraction
    variable: bool
    count: int
    gaps: Counter[int]

    @property
    def interval(self) -> int | None:
        # Favor the longer gap on ties, since scene cuts can shorten a GOP.
        return max(self.gaps, key=lambda gap: (self.gaps[gap], gap), default=None)


def check_frames(media: Media, video: dict, *, allow_vfr=False,
                 limit_us: int | None = None) -> FrameStats:
    """Measure cadence and complete keyframe intervals in presentation order."""
    time_base = ratio(video.get("time_base"))
    try:
        fps = ratio(video.get("r_frame_rate"))
    except MatchError:
        if not allow_vfr:
            raise
        fps = ratio(video.get("avg_frame_rate"))
    if limit_us == 0:
        return FrameStats(fps, False, 0, Counter())
    step = 1 / (fps * time_base)
    fields = "best_effort_timestamp,width,height,pix_fmt,interlaced_frame,key_frame"
    gaps = Counter()
    last_key = None
    variable = False
    command = [*PROBE, "-threads", "0", "-select_streams", str(video["index"])]
    if limit_us is not None:
        command += ["-read_intervals", f"%+{limit_us}us"]
    command += ["-show_frames", "-show_entries", f"frame={fields}",
                "-of", "compact=p=0", str(media.path)]
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=errors, encoding="utf8", errors="replace"
    ) as proc:
        count = 0
        try:
            for line in proc.stdout:
                values = dict(part.split("=", 1) for part in line.strip().split("|") if "=" in part)
                if "width" not in values:
                    continue  # Side data on a separate line
                if any(values.get(k) != str(video[k]) for k in ("width", "height", "pix_fmt")):
                    raise MatchError(f"Changing video format in {media.path}")
                if values.get("interlaced_frame") == "1":
                    raise MatchError("Interlaced video is unsupported")
                try:
                    pts = int(values["best_effort_timestamp"])
                except (ValueError, KeyError):
                    raise MatchError("Cannot verify frame timestamps") from None
                if count == 0:
                    start = pts
                if values.get("key_frame") == "1":
                    if last_key is not None:
                        gaps[count - last_key] += 1
                    last_key = count
                # Allow rounding to the muxer's time base (e.g. milliseconds in MKV).
                delta = (pts - start) * step.denominator - count * step.numerator
                if abs(delta) * 2 > step.denominator:
                    if not allow_vfr:
                        raise MatchError(f"Variable or irregular frame rate at frame {count} in {media.path}")
                    variable = True
                count += 1
        except BaseException:
            proc.kill()
            raise
        proc.wait()
        errors.seek(0)
        detail = errors.read(2000).decode(errors="replace")
        if proc.returncode or detail or not count:
            raise MatchError(f"Video scan failed for {media.path}: {detail or 'no decodable frames'}")
    if variable:
        try:
            fps = ratio(video.get("avg_frame_rate"))
        except MatchError:
            fps = ratio(count - 1) / (ratio(pts - start) * time_base)
    return FrameStats(fps, variable, count, gaps)


def check_audio(media: Media, *, limit_us: int | None = None) -> None:
    """Require decodable, nonempty audio without keeping the samples in memory."""
    if limit_us == 0 or not any(s["codec_type"] == "audio" for s in media.streams):
        return
    limit = ["-t", f"{limit_us}us"] if limit_us is not None else []
    run(["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-abort_on", "empty_output",
         "-protocol_whitelist", "file", "-threads", "0", *limit, "-i", str(media.path), "-map", "0:a:0",
         "-f", "null", "-"])


def scan(media: Media, *, parallel=False, allow_vfr=False,
         limit_us: int | None = None) -> FrameStats | None:
    """Scan both tracks. None means full validation and zero means metadata only."""
    video = next((s for s in media.streams if s["codec_type"] == "video"), None)
    if parallel and video and len(media.streams) > 1 and limit_us != 0:
        # Keep the streaming frame reader on the main thread for Ctrl+C.
        with ThreadPoolExecutor(max_workers=1) as worker:
            audio = worker.submit(check_audio, media, limit_us=limit_us)
            frames = check_frames(media, video, allow_vfr=allow_vfr, limit_us=limit_us)
            audio.result()
            return frames
    check_audio(media, limit_us=limit_us)
    if video:
        return check_frames(media, video, allow_vfr=allow_vfr, limit_us=limit_us)
    return None

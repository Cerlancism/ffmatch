"""Translate verified media properties into explicit FFmpeg arguments."""

import re
from dataclasses import dataclass
from fractions import Fraction

from .probe import FrameStats, MatchError, Media, ratio

MUXERS = {
    ".mp4": "mp4", ".m4v": "mp4", ".m4a": "ipod", ".mov": "mov",
    ".mkv": "matroska", ".mka": "matroska", ".webm": "webm", ".avi": "avi",
    ".wav": "wav", ".flac": "flac", ".mp3": "mp3", ".ogg": "ogg",
    ".opus": "opus", ".aac": "adts", ".aif": "aiff", ".aiff": "aiff",
}
VIDEO = {"h264": "libx264", "hevc": "libx265", "vp9": "libvpx-vp9",
         "vp8": "libvpx", "av1": "libaom-av1", "mpeg4": "mpeg4",
         "ffv1": "ffv1", "rawvideo": "rawvideo"}
AUDIO = {"aac": "aac", "mp3": "libmp3lame", "opus": "libopus", "vorbis": "libvorbis",
         "flac": "flac", "alac": "alac", "ac3": "ac3", "eac3": "eac3"}
PROFILES = {"High": "high", "Main": "main", "Constrained Baseline": "baseline",
            "Baseline": "baseline", "High 10": "high10", "High 4:2:2": "high422",
            "High 4:4:4 Predictive": "high444", "Main 10": "main10"}
PRESETS = {"0": "ultrafast", "1": "superfast", "2": "veryfast", "4": "faster",
           "6": "fast", "7": "medium", "8": "slow", "9": "slower",
           "10": "veryslow", "11": "placebo"}
AV1_PROFILES = {"Main": "0", "High": "1", "Professional": "2"}


@dataclass(frozen=True)
class VideoPlan:
    fps: Fraction
    keyint: int | None
    fixed: bool
    origin: str

    @classmethod
    def from_reference(cls, frames: FrameStats, settings: dict):
        declared = settings.get("keyint", "")
        maximum = int(declared) if re.fullmatch(r"[1-9][0-9]{0,8}", declared) else None
        # Repeated equal gaps can reveal forced keyframes below the encoder limit.
        if len(frames.gaps) == 1 and sum(frames.gaps.values()) >= 2:
            return cls(frames.fps, frames.interval, True, "repeated spacing")
        if maximum:
            return cls(frames.fps, maximum, False, "encoder maximum")
        if frames.interval:
            return cls(frames.fps, frames.interval, False, "observed spacing")
        return cls(frames.fps, None, False, "unknown, using encoder default")


def unavailable(codec: str) -> MatchError:
    return MatchError(
        f"Cannot verify original {codec} encoder settings. "
        "Use --stream-only if matching the observable stream format is sufficient."
    )


def x26x_args(codec: str, options: dict, *, level=None) -> list[str]:
    """Only forward known numeric controls. Never pass raw SEI text to an encoder."""
    avc = codec == "h264"
    args = []
    if avc:
        # Seed the settings with a likely preset. Verification compares the full record.
        args += ["-preset:v", PRESETS.get(options.get("subme"), "medium")]
    params = {}
    for key in ("keyint", "min-keyint", "scenecut", "bframes", "ref", "rc-lookahead",
                "b-adapt", "vbv-maxrate", "vbv-bufsize", "qpmin", "qpmax", "qpstep"):
        source = key.replace("-", "_") if avc else key
        if key == "min-keyint" and avc:
            source = "keyint_min"
        value = options.get(source, "")
        if re.fullmatch(r"[0-9]{1,9}", value):
            params[key] = value
    if avc:
        for key in ("threads", "lookahead_threads"):
            value = options.get(key, "")
            if value.isdigit() and 1 <= int(value) <= 128:
                params[key.replace("_", "-")] = value
    else:
        if re.fullmatch(r"[1-6][0-2]", options.get("level-idc", "")):
            params["level-idc"] = options["level-idc"]
        elif level and level > 0 and level % 3 == 0 and options.get("rc") != "cqp":
            # HEVC general_level_idc is 30 times the level, x265 accepts tenths.
            params["level-idc"] = str(level // 3)
        if options.get("high-tier") in ("0", "1"):
            params["high-tier"] = options["high-tier"]
        pools = options.get("numa-pools", "")
        if pools == "none" or (pools.isdigit() and 1 <= int(pools) <= 128):
            params["pools"] = pools
        if options.get("log-level") in {"0", "1", "2", "3"}:
            params["log-level"] = options["log-level"]
    rc = options.get("rc")
    if rc == "crf":
        args += ["-crf:v", str(float(options["crf"]))]
    elif rc == "cqp":
        args += ["-qp:v", str(int(options["qp"]))]
    elif rc in ("abr", "cbr"):
        args += ["-b:v", f"{int(options['bitrate'])}k"]
    elif options:
        raise MatchError(f"Unsupported video rate control: {rc}")
    if options.get("nal_hrd") in ("cbr", "vbr"):
        params["nal-hrd"] = options["nal_hrd"]
    if params:
        args += ["-x264-params" if avc else "-x265-params",
                 ":".join(f"{k}={v}" for k, v in params.items())]
    return args


def video_filter(video: dict, fps: Fraction | None = None) -> str:
    width, height = int(video["width"]), int(video["height"])
    sar = ratio(video.get("sample_aspect_ratio", "1:1"))
    fps = fps or ratio(video.get("r_frame_rate"))
    if width <= 0 or height <= 0 or width % 2 or height % 2:
        raise MatchError("Reference dimensions must be positive and even")
    # dar is evaluated after FFmpeg autorotation. Divide by *output* pixel aspect.
    aspect = f"dar*{sar.denominator}/{sar.numerator}"
    scale = (f"scale=w='max(2,2*round(min({width},{height}*{aspect})/2))':"
             f"h='max(2,2*round(min({height},{width}/({aspect}))/2))':flags=lanczos")
    if video.get("color_range") in ("pc", "tv"):
        scale += f":out_range={video['color_range']}"
    if video.get("color_space") in ("bt709", "bt470bg", "smpte170m", "bt2020nc"):
        scale += f":out_color_matrix={video['color_space']}"
    return (f"fps={fps},{scale},pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,"
            f"setsar={sar.numerator}/{sar.denominator}:max=65535")


def video_args(video: dict, source: dict, settings: dict, stream_only: bool,
               plan: VideoPlan | None = None) -> list[str]:
    codec = video["codec_name"]
    if codec not in VIDEO:
        raise MatchError(f"Unsupported video codec: {codec}")
    if video.get("field_order") not in (None, "progressive", "unknown"):
        raise MatchError("Interlaced references are unsupported")
    if any(item.get("rotation") for item in video.get("side_data_list", [])):
        raise MatchError("Rotated references are unsupported")
    for track in (video, source):
        if track.get("color_transfer") in ("smpte2084", "arib-std-b67"):
            raise MatchError("HDR conversion is unsupported")
    for key in ("color_primaries", "color_transfer"):
        if source.get(key) and video.get(key) and source[key] != video[key]:
            raise MatchError(f"Unsupported color conversion: {key}")
    if not (stream_only or plan) and codec != "rawvideo" and not settings:
        raise unavailable(codec)
    filters = video_filter(video, plan.fps if plan else None)
    if settings.get("chromaloc") == "0" or (plan and not video.get("chroma_location")):
        # Do not inherit an explicit location when the reference leaves it implicit.
        filters += ",setparams=chroma_location=0"
    args = ["-c:v", VIDEO[codec], "-vf", filters, "-pix_fmt", video["pix_fmt"]]
    level = video.get("level", -1)
    if plan and plan.keyint and codec != "rawvideo":
        args += ["-g:v", str(plan.keyint)]
        if plan.fixed and codec in ("av1", "vp8", "vp9"):
            # Forced timestamps can create adjacent keyframes in libaom.
            args += ["-keyint_min:v", str(plan.keyint)]
        elif plan.fixed:
            args += ["-force_key_frames:v", f"expr:gte(n,n_forced*{plan.keyint})"]
            if settings:
                settings = dict(settings, keyint=str(plan.keyint), scenecut="0")
            elif codec == "h264":
                args += ["-sc_threshold:v", "0"]
    if codec in ("h264", "hevc"):
        if video.get("profile") in PROFILES:
            args += ["-profile:v", PROFILES[video["profile"]]]
        if codec == "h264" and level > 0:
            args += ["-level:v", "1b" if level == 9 else str(level / 10)]
        if video.get("codec_tag_string") in ("hvc1", "hev1", "avc1", "avc3"):
            args += ["-tag:v", video["codec_tag_string"]]
        if plan and not settings and video.get("has_b_frames") == 0:
            args += ["-bf:v", "0"]
        if settings or (plan and codec == "hevc"):
            args += x26x_args(codec, settings, level=level if plan else None)
    elif plan and codec == "av1":
        profile = AV1_PROFILES.get(video.get("profile"))
        if profile:
            args += ["-profile:v", profile]
        # AV1 uses a zero-based index (0 means level 2.0). 31 is unconstrained.
        if 0 <= level <= 23:
            args += ["-aom-params", f"target-seq-level-idx={level}"]
        args += ["-cpu-used:v", "6"]
    elif plan and codec == "vp9":
        if level > 0:
            args += ["-level:v", str(level / 10)]
        profile = re.fullmatch(r"Profile ([0-3])", video.get("profile", ""))
        if profile:
            args += ["-profile:v", profile[1]]
    if not settings and codec not in ("rawvideo", "ffv1") and video.get("bit_rate"):
        args += ["-b:v", str(int(video["bit_rate"]))]
    for key, flag in [("color_range", "color_range"), ("color_space", "colorspace"),
                      ("color_transfer", "color_trc"), ("color_primaries", "color_primaries"),
                      ("chroma_location", "chroma_sample_location")]:
        if key == "chroma_location" and settings.get("chromaloc") == "0":
            continue
        if video.get(key):
            args += [f"-{flag}:v", video[key]]
    return args


def audio_args(audio: dict, stream_only: bool) -> list[str]:
    codec = audio["codec_name"]
    pcm = codec.startswith("pcm_")
    if not pcm and codec not in AUDIO:
        raise MatchError(f"Unsupported audio codec: {codec}")
    if not pcm and not stream_only:
        raise unavailable(codec)
    args = ["-c:a", AUDIO.get(codec, codec), "-ar:a", str(int(audio["sample_rate"])),
            "-ac:a", str(int(audio["channels"]))]
    if audio.get("channel_layout"):
        args += ["-channel_layout:a", audio["channel_layout"]]
    if codec == "aac":
        if audio.get("profile") != "LC":
            raise MatchError("Only AAC-LC references are supported")
        args += ["-profile:a", "aac_low"]
    if codec in ("flac", "alac"):
        args += ["-sample_fmt:a", audio["sample_fmt"]]
        if audio.get("bits_per_raw_sample"):
            args += ["-bits_per_raw_sample:a", str(int(audio["bits_per_raw_sample"]))]
    elif not pcm and audio.get("bit_rate"):
        args += ["-b:a", str(int(audio["bit_rate"]))]
    return args


def command(ref: Media, target: Media, settings: dict, stream_only: bool,
            plan: VideoPlan | None = None) -> list[str]:
    suffix = ref.path.suffix.lower()
    if suffix not in MUXERS:
        raise MatchError(f"Unsupported reference extension: {suffix}")
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
            "-n", "-protocol_whitelist", "file", "-i", str(target.path),
            "-map_metadata", "-1", "-map_chapters", "-1"]
    for stream in ref.streams:
        kind = stream["codec_type"]
        source = target.get(kind)
        args += ["-map", f"0:{source['index']}"]
        if kind == "video":
            args += video_args(stream, source, settings, stream_only, plan)
            if MUXERS[suffix] in ("mov", "mp4"):
                base = ratio(stream["time_base"])
                if base.numerator == 1 and (not plan or base.denominator % plan.fps.numerator == 0):
                    args += ["-video_track_timescale", str(base.denominator)]
        else:
            args += audio_args(stream, stream_only)
    return args + ["-f", MUXERS[suffix]]

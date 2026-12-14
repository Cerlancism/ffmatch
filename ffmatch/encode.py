"""Translate verified media properties into explicit FFmpeg arguments."""

import re

from .probe import MatchError, Media, ratio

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


def unavailable(codec: str) -> MatchError:
    return MatchError(
        f"Cannot verify original {codec} encoder settings. "
        "Use --stream-only if matching the observable stream format is sufficient."
    )


def x26x_args(codec: str, options: dict) -> list[str]:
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
    else:
        raise MatchError(f"Unsupported video rate control: {rc}")
    if options.get("nal_hrd") in ("cbr", "vbr"):
        params["nal-hrd"] = options["nal_hrd"]
    if params:
        args += ["-x264-params" if avc else "-x265-params",
                 ":".join(f"{k}={v}" for k, v in params.items())]
    return args


def video_filter(video: dict) -> str:
    width, height = int(video["width"]), int(video["height"])
    sar = ratio(video.get("sample_aspect_ratio", "1:1"))
    fps = ratio(video.get("r_frame_rate"))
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


def video_args(video: dict, source: dict, settings: dict, stream_only: bool) -> list[str]:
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
    if not stream_only and codec != "rawvideo" and not settings:
        raise unavailable(codec)
    filters = video_filter(video)
    if settings.get("chromaloc") == "0":
        # HEVC distinguishes implicit left chroma from an explicit location in the VUI.
        filters += ",setparams=chroma_location=0"
    args = ["-c:v", VIDEO[codec], "-vf", filters, "-pix_fmt", video["pix_fmt"]]
    if codec in ("h264", "hevc"):
        if video.get("profile") in PROFILES:
            args += ["-profile:v", PROFILES[video["profile"]]]
        if codec == "h264" and video.get("level", 0) > 0:
            args += ["-level:v", str(video["level"] / 10)]
        if video.get("codec_tag_string") in ("hvc1", "hev1", "avc1", "avc3"):
            args += ["-tag:v", video["codec_tag_string"]]
    if settings:
        args += x26x_args(codec, settings)
    elif codec not in ("rawvideo", "ffv1") and video.get("bit_rate"):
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


def command(ref: Media, target: Media, settings: dict, stream_only: bool) -> list[str]:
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
            args += video_args(stream, source, settings, stream_only)
            if MUXERS[suffix] in ("mov", "mp4"):
                base = ratio(stream["time_base"])
                if base.numerator == 1:
                    args += ["-video_track_timescale", str(base.denominator)]
        else:
            args += audio_args(stream, stream_only)
    return args + ["-f", MUXERS[suffix]]

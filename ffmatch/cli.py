"""Command-line entry point and transactional output verification."""

import argparse
import os
import shlex
import sys
import tempfile
from pathlib import Path

from .encode import VideoPlan, command
from .probe import (FrameStats, MatchError, Media, encoder_settings, pixel_depths,
                    ratio, run, scan)

COMMON = ("codec_type", "codec_name", "codec_tag_string", "profile", "time_base",
          "bits_per_raw_sample")
VIDEO = ("width", "height", "coded_width", "coded_height", "pix_fmt", "level",
         "field_order", "color_range", "color_space", "color_transfer",
         "color_primaries", "chroma_location", "has_b_frames", "refs",
         "sample_aspect_ratio", "r_frame_rate")
AUDIO = ("sample_fmt", "sample_rate", "channels", "channel_layout", "bits_per_sample")
REQUIRED_VIDEO = ("codec_name", "width", "height", "sample_aspect_ratio")


def value(stream: dict, key: str):
    if key == "sample_aspect_ratio":
        return ratio(stream.get(key, "1:1"))
    if key in ("r_frame_rate", "time_base"):
        return ratio(stream.get(key))
    return stream.get(key)


def describe_video(video: dict, fps, interval: int | None) -> str:
    depth = pixel_depths().get(video["pix_fmt"], video.get("bits_per_raw_sample", "?"))
    codec = video["codec_name"]
    level = video.get("level", -1)
    label = "unknown"
    if codec == "av1" and 0 <= level <= 23:
        label = f"{2 + level // 4}.{level % 4}"
    elif codec in ("h264", "hevc", "vp9") and level > 0:
        label = f"{level / (30 if codec == 'hevc' else 10):.1f}"
        if codec == "h264" and level == 9:
            label = "1b"
    elif level >= 0:
        label = str(level)
    return (f"{codec} {video.get('profile', '')} level {label}, "
            f"{video['width']}x{video['height']} at {fps} fps, "
            f"{video['pix_fmt']} ({depth}-bit), keyframe interval {interval or 'unknown'}")


def report_spacing(plan: VideoPlan, measured: FrameStats) -> None:
    if not plan.keyint:
        return
    if not measured.gaps and measured.count <= plan.keyint:
        print("ffmatch: output too short to verify keyframe spacing", file=sys.stderr)
    elif not measured.gaps or (plan.fixed and set(measured.gaps) != {plan.keyint}):
        print(f"ffmatch: warning: output does not maintain the requested "
              f"{plan.keyint}-frame interval", file=sys.stderr)
    elif max(measured.gaps) > plan.keyint:
        print(f"ffmatch: warning: longest keyframe interval is {max(measured.gaps)} "
              f"frames, requested maximum {plan.keyint}", file=sys.stderr)


def verify(ref: Media, result: Media, settings: dict, stream_only: bool,
           plan: VideoPlan | None = None, *, best_effort=False) -> None:
    if ref.container != result.container or len(ref.streams) != len(result.streams):
        raise MatchError("Output container or stream count differs from reference")
    differences = []
    for expected, actual in zip(ref.streams, result.streams):
        kind = expected["codec_type"]
        if actual["codec_type"] != kind:
            raise MatchError("Output stream order differs from reference")
        fields = COMMON + (VIDEO if kind == "video" else AUDIO)
        if expected["codec_name"] in ("aac", "opus") or (
            not best_effort and expected["codec_name"] in ("h264", "hevc")
        ):
            fields += ("extradata_hash",)
        if expected["codec_name"].startswith("pcm_") or expected["codec_name"] == "mp3":
            fields += ("bit_rate",)
        for key in fields:
            a = plan.fps if plan and key == "r_frame_rate" else value(expected, key)
            b = value(actual, key)
            if a != b:
                message = f"{kind}.{key}: expected {a}, got {b}"
                if best_effort and (kind == "audio" or key not in REQUIRED_VIDEO):
                    print(f"ffmatch: warning: {message}", file=sys.stderr)
                else:
                    differences.append(message)
        if kind == "video":
            if settings and not (stream_only or plan):
                output_settings = encoder_settings(result.path, actual)
                for key in sorted(settings.keys() | output_settings.keys()):
                    if settings.get(key) != output_settings.get(key):
                        differences.append(f"encoder.{key}: expected {settings.get(key)}, "
                                           f"got {output_settings.get(key)}")
    if differences:
        raise MatchError("Verification failed:\n  " + "\n  ".join(differences))
    # Never apply the reference sampling limit to the newly encoded file.
    measured = scan(result, parallel=best_effort)
    if plan and measured:
        print("ffmatch: output:", describe_video(result.get("video"), measured.fps, measured.interval),
              file=sys.stderr)
        report_spacing(plan, measured)


def transcode(reference: Path, target: Path, output: Path, *,
              stream_only=False, verbose=False, best_effort=False) -> None:
    reference, target, output = (path.absolute() for path in (reference, target, output))
    if os.path.lexists(output):
        raise MatchError(f"Output already exists: {output}")
    if output.suffix.lower() != reference.suffix.lower():
        raise MatchError(f"Output extension must match the reference ({reference.suffix})")
    if not output.parent.is_dir():
        raise MatchError(f"Missing output directory: {output.parent}")
    ref = Media.read(reference, template=True)
    source = Media.read(target)
    video = next((s for s in ref.streams if s["codec_type"] == "video"), None)
    settings = encoder_settings(reference, video) if video else {}
    frames = None
    if best_effort:
        if source.duration_us is None:
            print("ffmatch: warning: target duration unknown, using reference metadata only",
                  file=sys.stderr)
        elif verbose:
            print(f"ffmatch: reference scan limit {source.duration_us / 1_000_000:g} s",
                  file=sys.stderr)
        frames = scan(ref, parallel=True, allow_vfr=True, limit_us=source.duration_us or 0)
    plan = None
    if frames is not None:
        plan = VideoPlan.from_reference(frames, settings)
        if frames.variable:
            print(f"ffmatch: variable frame rate, using constant {plan.fps} fps "
                  "from the reference average", file=sys.stderr)
        print("ffmatch: best-effort request:", describe_video(video, plan.fps, plan.keyint),
              f"({plan.origin})", file=sys.stderr)
        if settings and settings.get("rc") not in ("crf", "cqp", "abr", "cbr"):
            print("ffmatch: warning: unknown rate control, using stream bitrate "
                  "or encoder default", file=sys.stderr)
            settings = {}
    args = command(ref, source, settings, stream_only or best_effort, plan)
    if not best_effort:
        scan(ref)
    if stream_only:
        print("ffmatch: verifying stream format only. Original encoder settings and "
              "variable bitrates are not guaranteed.", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix=".ffmatch-", dir=output.parent) as staging:
        temp = Path(staging) / ("encoded" + output.suffix)
        if verbose:
            print(shlex.join([*args, str(temp)]), file=sys.stderr)
        run([*args, str(temp)])
        verify(ref, Media.read(temp, template=True), settings, stream_only, plan,
               best_effort=best_effort)
        # Atomic no-clobber publication, even if someone created output during encoding.
        os.link(temp, output)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="ffmatch", description="Encode target content to match a reference and verify the result."
    )
    parser.add_argument("reference", type=Path, help="file supplying the encoding configuration")
    parser.add_argument("target", type=Path, help="file supplying the video and/or audio")
    parser.add_argument("output", type=Path, help="new file with the same extension as the reference")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--stream-only", action="store_true",
                      help="allow unverifiable encoder options and verify stream format only")
    mode.add_argument("--best-effort", action="store_true",
                      help="sample the reference up to the target duration and warn on audio "
                           "and video setting differences")
    parser.add_argument("-v", "--verbose", action="store_true", help="print the FFmpeg command")
    args = parser.parse_args(argv)
    try:
        transcode(**vars(args))
    except (MatchError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"ffmatch: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(f"Saved {args.output}" if args.best_effort else f"Verified {args.output}")
    return 0

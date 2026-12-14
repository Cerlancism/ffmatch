"""Command-line entry point and transactional output verification."""

import argparse
import os
import shlex
import sys
import tempfile
from pathlib import Path

from .encode import command
from .probe import MatchError, Media, check_audio, check_frames, encoder_settings, ratio, run

COMMON = ("codec_type", "codec_name", "codec_tag_string", "profile", "time_base",
          "bits_per_raw_sample")
VIDEO = ("width", "height", "coded_width", "coded_height", "pix_fmt", "level",
         "field_order", "color_range", "color_space", "color_transfer",
         "color_primaries", "chroma_location", "has_b_frames", "refs",
         "sample_aspect_ratio", "r_frame_rate")
AUDIO = ("sample_fmt", "sample_rate", "channels", "channel_layout", "bits_per_sample")


def value(stream: dict, key: str):
    if key == "sample_aspect_ratio":
        return ratio(stream.get(key, "1:1"))
    if key in ("r_frame_rate", "time_base"):
        return ratio(stream.get(key))
    return stream.get(key)


def verify(ref: Media, result: Media, settings: dict, stream_only: bool) -> None:
    if ref.container != result.container or len(ref.streams) != len(result.streams):
        raise MatchError("Output container or stream count differs from reference")
    differences = []
    for expected, actual in zip(ref.streams, result.streams):
        kind = expected["codec_type"]
        if actual["codec_type"] != kind:
            raise MatchError("Output stream order differs from reference")
        fields = COMMON + (VIDEO if kind == "video" else AUDIO)
        if expected["codec_name"] in ("h264", "hevc", "aac", "opus"):
            fields += ("extradata_hash",)
        if expected["codec_name"].startswith("pcm_") or expected["codec_name"] == "mp3":
            fields += ("bit_rate",)
        for key in fields:
            a, b = value(expected, key), value(actual, key)
            if a != b:
                differences.append(f"{kind}.{key}: expected {a}, got {b}")
        if kind == "video":
            if settings and not stream_only:
                output_settings = encoder_settings(result.path, actual)
                for key in sorted(settings.keys() | output_settings.keys()):
                    if settings.get(key) != output_settings.get(key):
                        differences.append(f"encoder.{key}: expected {settings.get(key)}, "
                                           f"got {output_settings.get(key)}")
            check_frames(result, actual)
    check_audio(result)
    if differences:
        raise MatchError("Verification failed:\n  " + "\n  ".join(differences))


def transcode(reference: Path, target: Path, output: Path, *,
              stream_only=False, verbose=False) -> None:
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
    args = command(ref, source, settings, stream_only)
    check_audio(ref)
    if video:
        check_frames(ref, video)
    if stream_only:
        print("ffmatch: verifying stream format only. Original encoder settings and "
              "variable bitrates are not guaranteed.", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix=".ffmatch-", dir=output.parent) as staging:
        temp = Path(staging) / ("encoded" + output.suffix)
        if verbose:
            print(shlex.join([*args, str(temp)]), file=sys.stderr)
        run([*args, str(temp)])
        verify(ref, Media.read(temp, template=True), settings, stream_only)
        # Atomic no-clobber publication, even if someone created output during encoding.
        os.link(temp, output)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="ffmatch", description="Encode target content to match a reference and verify the result."
    )
    parser.add_argument("reference", type=Path, help="file supplying the encoding configuration")
    parser.add_argument("target", type=Path, help="file supplying the video and/or audio")
    parser.add_argument("output", type=Path, help="new file with the same extension as the reference")
    parser.add_argument("--stream-only", action="store_true",
                        help="allow unverifiable encoder options and verify stream format only")
    parser.add_argument("-v", "--verbose", action="store_true", help="print the FFmpeg command")
    args = parser.parse_args(argv)
    try:
        transcode(**vars(args))
    except (MatchError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"ffmatch: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(f"Verified {args.output}")
    return 0

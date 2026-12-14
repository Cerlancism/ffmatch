# ffmatch

Encode a target video or audio file using a reference file as the template. The
target supplies the pictures, sound and timeline. The reference supplies the
stream configuration. The CLI checks the result before making it available.

## Quick start

Install Python 3.10+ and put FFmpeg and ffprobe on your PATH. Tested with
FFmpeg 7.1.6, including libx264 and libx265. No Python runtime dependencies.

On Linux or macOS, run the launcher from the checkout. The first run creates
`.venv` beside the script using `python3 -m venv`. Later runs reuse it.
The launcher runs the current source directly, so updates take effect without
reinstalling. No activation or package downloads are needed.

```sh
./ffmatch.sh --help
./ffmatch.sh reference.wav recording.flac matched.wav
./ffmatch.sh --stream-only example.mp4 "phone footage.mov" result.mp4
```

You can call the script from another directory. Relative media paths resolve
from your working directory. All arguments and the CLI exit status pass through.

Alternatively, run `python3 -m ffmatch` from the repository root or install
the standalone `ffmatch` command with `python3 -m pip install .` in a virtual
environment. The examples below use the installed command. You can substitute
`./ffmatch.sh` for `ffmatch`.

Use the same extension for the reference and output. Choose a new output path.
The parent directory must exist and support hard links. Paths with spaces work
when quoted. Use `-v` to see the FFmpeg command.

## What can be matched exactly?

By default, ffmatch requires a reproducible stream format and, for x264/x265,
an embedded encoder settings record. It rejects inputs it cannot verify.
For example, a video-only libx264 MP4 with its settings intact can pass.
An MP4 with AAC audio fails by default because AAC does not reliably record
the encoder's original rate control and quality settings.

| Reference | Default behavior |
| --- | --- |
| PCM audio, including WAV | Match the PCM codec, sample format, bit depth, sample rate, channels, layout, time base and bitrate. |
| x264 H.264 or x265 HEVC | Read options from the first video packet or codec headers. Apply supported controls and compare every parsed option and the codec header hash. |
| Raw video | Verify the uncompressed video format and cadence. |
| Other encoders, missing settings or incompatible controls | Exit with an error. |

An encoder can omit settings or round values in its record. The guarantee
covers the properties ffmatch can verify, including the recorded settings.
There is no way to recover an arbitrary original command line from every
file. For CRF and average bitrate encoding, the same configured quality or
bitrate can produce different measured bitrates on different content.
ffmatch does not force the same file size, duration, frame count or byte sequence.

### Optional stream-only matching

If you only need the same media format, explicitly allow unknown encoder options.

```sh
ffmatch --stream-only example-with-aac.mp4 phone.mov result.mp4
ffmatch --stream-only example.m4a podcast.wav result.m4a
ffmatch --stream-only example.flac recording.wav result.flac
```

This mode still verifies the output stream properties. It relaxes the
requirement for an identical encoder settings record. It can attempt AAC-LC,
MP3, Opus, Vorbis, FLAC, ALAC, AC-3, E-AC-3, VP8, VP9, AV1, MPEG-4 Part 2
and FFV1. Availability depends on the FFmpeg build and container.
For lossy streams without usable encoder options, ffmatch requests the
reported stream bitrate when present. Otherwise the encoder chooses its
default. Variable bitrate averages can differ. MP3 bitrate is checked, so
variable-rate MP3 can fail.

## Conversion and verification

- Supply a local reference with one video track, one audio track or one of
  each. The target must contain each required track. A video reference
  without audio produces silent video. An audio reference extracts only
  audio, even from a video. Multiple tracks of one kind are ambiguous and
  rejected. Reference attachments, data and subtitles are unsupported.
- Video scales up or down with Lanczos filtering, preserves display aspect
  ratio to even-pixel rounding, and adds black padding as needed. The
  output uses the reference pixel aspect ratio. Frames are dropped or
  duplicated to match the reference rate.
- Video checks include codec, tag, profile, level, frame size, pixel format,
  aspect ratio, frame rate, time base, field order, color tags, chroma
  location and reported frame reordering. Audio checks include codec,
  tag, profile, sample format, sample rate, channel count, layout and bit
  depth. Both modes compare SHA-256 codec header hashes for H.264, HEVC,
  AAC and Opus. Chapters and descriptive metadata are outside the match.
- Use progressive SDR references with constant frame rate, even dimensions
  and no rotation. The full reference and output are decoded to check
  timestamps and audio readability. This adds processing time. Unusual
  encoder options, different encoder versions or a different muxer can
  cause a strict comparison to fail.
- Output is encoded in a temporary directory beside the destination and
  linked into place only after verification. Existing files are never
  overwritten. Errors go to stderr. Exit codes are 0 for success, 1 for
  media or filesystem errors, 2 for usage errors and 130 for interruption.

## Try a reproducible example

```sh
ffmpeg -f lavfi -i testsrc2=s=640x360:r=24:d=1 -c:v libx264 -crf 19 reference.mp4
ffmpeg -f lavfi -i testsrc=s=240x240:r=30:d=2 -pix_fmt yuv420p -c:v libx264 target.mp4
python3 -m ffmatch reference.mp4 target.mp4 output.mp4
ffprobe -v error -show_entries stream=codec_name,width,height,r_frame_rate,nb_frames output.mp4
```

The result should have 48 frames at 24 fps and a 640×360 canvas with the
two-second square target centered between black bars.

## Tests

```sh
python3 -m unittest discover -v
```

Tests generate short media fixtures locally. They require FFmpeg with
libx264 and AAC. The HEVC test runs when libx265 is available.

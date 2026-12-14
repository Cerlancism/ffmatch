"""End-to-end tests use short synthetic media and the real command-line tools."""

import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from fractions import Fraction
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from ffmatch.cli import transcode
from ffmatch.encode import VideoPlan, x26x_args
from ffmatch.probe import (FrameStats, MatchError, Media, check_audio, check_frames,
                           duration_us, encoder_settings, run, scan)


def make(path, *args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args, str(path)], check=True)
    return path


def lavfi(spec):
    return ["-f", "lavfi", "-i", spec]


class ArgumentTests(unittest.TestCase):
    def test_target_duration(self):
        metadata = {"streams": [{"duration": "0.2"},
                                {"duration_ts": 24024, "time_base": "1/48000"}]}
        self.assertEqual(duration_us(metadata), 500500)
        metadata["format"] = {"duration": "0.625001"}
        self.assertEqual(duration_us(metadata), 625001)
        self.assertIsNone(duration_us({"format": {"duration": "N/A"}}))

    def test_parallel_scans_overlap_and_propagate_audio_failure(self):
        media = Media(Path("av.mp4"), "mp4", [{"codec_type": "video"}, {"codec_type": "audio"}])
        # Both checks must be running before either can finish.
        barrier = Barrier(2, timeout=5)

        def audio(*args, **kwargs):
            barrier.wait()
            raise MatchError("audio decode failed")

        def video(*args, **kwargs):
            barrier.wait()

        with patch("ffmatch.probe.check_audio", side_effect=audio), \
                patch("ffmatch.probe.check_frames", side_effect=video):
            with self.assertRaisesRegex(MatchError, "audio decode failed"):
                scan(media, parallel=True, limit_us=125000)

    def test_unknown_duration_skips_extended_reference_scans(self):
        media = Media(Path("av.mp4"), "mp4", [
            {"codec_type": "video", "r_frame_rate": "24/1", "time_base": "1/24000"},
            {"codec_type": "audio"}
        ])
        with patch("ffmatch.probe.subprocess.Popen") as process:
            stats = scan(media, parallel=True, allow_vfr=True, limit_us=0)
            process.assert_not_called()
        self.assertEqual((stats.fps, stats.count, stats.interval), (24, 0, None))

    def test_interval_inference(self):
        frames = FrameStats(Fraction(24), False, 120, Counter([12, 48, 12, 48]))
        self.assertEqual(VideoPlan.from_reference(frames, {}).keyint, 48)
        maximum = VideoPlan.from_reference(frames, {"keyint": "60"})
        self.assertEqual(maximum.keyint, 60)
        self.assertFalse(maximum.fixed)
        frames.gaps.clear()
        self.assertIsNone(VideoPlan.from_reference(frames, {}).keyint)
        frames.gaps.update([24, 24])
        forced = VideoPlan.from_reference(frames, {"keyint": "250"})
        self.assertTrue(forced.fixed)
        self.assertEqual(forced.keyint, 24)

    def test_untrusted_encoder_record(self):
        args = x26x_args("h264", {"rc": "crf", "crf": "18", "keyint": "2:stats=file",
                                  "threads": "999999", "stats": "file"})
        self.assertNotIn("file", " ".join(args))
        self.assertNotIn("999999", " ".join(args))

    def test_unknown_rate_control(self):
        with self.assertRaisesRegex(MatchError, "rate control"):
            x26x_args("h264", {"rc": "2pass"})


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
class TranscodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.root = Path(directory.name)
        cls.square = make(cls.root / "red square.mkv",
                          *lavfi("color=red:s=96x96:r=30:d=1"),
                          *lavfi("sine=f=880:r=44100:d=1"),
                          "-c:v", "libx264", "-c:a", "pcm_s16le")
        cls.wide = make(cls.root / "wide.mp4", *lavfi("testsrc2=s=160x90:r=24:d=0.5"),
                        "-c:v", "libx264", "-preset", "veryfast", "-g", "12", "-crf", "19")
        cls.wav = make(cls.root / "stereo.wav", *lavfi("sine=r=48000:d=0.3"),
                       "-ac", "2", "-c:a", "pcm_s24le")
        cls.aac = make(cls.root / "audio.m4a", "-i", str(cls.wav), "-c:a", "aac")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)

    def cli(self, *args, success=True):
        result = subprocess.run([sys.executable, "-m", "ffmatch", *args],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def test_upscale_padding_and_target_duration(self):
        ref = make(self.out / "reference.mp4", *lavfi("testsrc2=s=256x144:r=24:d=0.5"),
                   "-c:v", "libx264", "-preset", "veryfast", "-g", "12", "-crf", "19")
        output = self.out / "with spaces.mp4"
        self.cli(ref, self.square, output)
        info = Media.read(output)
        self.assertEqual(len(info.streams), 1)
        video = info.get("video")
        self.assertEqual((video["width"], video["height"]), (256, 144))
        self.assertEqual(video["r_frame_rate"], "24/1")
        self.assertEqual(int(video["nb_frames"]), 24)
        self.assertEqual(encoder_settings(output, video), encoder_settings(ref, Media.read(ref).get("video")))
        pixels = subprocess.check_output(["ffmpeg", "-v", "error", "-i", output, "-frames:v", "1",
                                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
        for x in (0, 50, 205, 255):
            offset = (72 * 256 + x) * 3
            self.assertLess(max(pixels[offset:offset + 3]), 10)
        for x in (60, 128, 195):
            self.assertGreater(pixels[(72 * 256 + x) * 3], 220)

    def test_downscale_and_resample(self):
        ref = make(self.out / "small.mkv", *lavfi("testsrc2=s=80x60:r=24000/1001:d=1"),
                   "-i", self.wav, "-c:v", "libx264", "-c:a", "pcm_s16le")
        output = self.out / "result.mkv"
        transcode(ref, self.square, output)
        media = Media.read(output)
        video, audio = media.streams
        self.assertEqual((video["width"], video["height"]), (80, 60))
        self.assertEqual(video["r_frame_rate"], "24000/1001")
        self.assertEqual((audio["sample_rate"], audio["channels"]), ("48000", 2))

    def test_audio_only(self):
        output = self.out / "out.wav"
        transcode(self.wav, self.square, output)
        audio, = Media.read(output).streams
        self.assertEqual((audio["codec_name"], audio["channels"]), ("pcm_s24le", 2))
        self.assertAlmostEqual(float(audio["duration"]), 1, places=2)

    def test_abr(self):
        ref = make(self.out / "abr.mp4", *lavfi("testsrc2=s=128x96:r=24:d=1"),
                   "-c:v", "libx264", "-b:v", "200k")
        output = self.out / "result.mp4"
        transcode(ref, self.square, output)
        opts = encoder_settings(output, Media.read(output).get("video"))
        self.assertEqual((opts["rc"], opts["bitrate"]), ("abr", "200"))

    def test_hevc_implicit_chroma(self):
        if "libx265" not in subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True):
            self.skipTest("requires libx265")
        ref = make(self.out / "ref.mp4", *lavfi("color=s=256x144:r=30000/1001:d=1"),
                   "-c:v", "libx265", "-x265-params", "pools=none:log-level=error", "-crf", "26")
        output = self.out / "result.mp4"
        transcode(ref, self.square, output)
        self.assertEqual(Media.read(ref).get("video")["extradata_hash"],
                         Media.read(output).get("video")["extradata_hash"])

    def test_unverifiable_audio_requires_opt_in(self):
        output = self.out / "audio.m4a"
        error = self.cli(self.aac, self.square, output, success=False)
        self.assertIn("--stream-only", error)
        self.assertFalse(output.exists())
        self.cli("--stream-only", self.aac, self.square, output)
        self.assertEqual(Media.read(output).get("audio")["profile"], "LC")

    def test_aac_and_h264(self):
        ref = make(self.out / "av.mp4", "-i", self.wide, "-i", self.aac, "-c", "copy")
        output = self.out / "out.mp4"
        self.cli("--stream-only", ref, self.square, output)
        video, audio = Media.read(output).streams
        self.assertEqual((video["width"], audio["sample_rate"]), (160, "48000"))

    def test_best_effort_keeps_decodable_aac_with_different_headers(self):
        # Remux ADTS to produce a two-byte AAC-LC config. The native AAC encoder
        # emits a five-byte config for the same 48 kHz stereo stream.
        adts = make(self.out / "source.aac", *lavfi("sine=r=48000:d=1"),
                    "-ac", "2", "-c:a", "aac", "-f", "adts")
        for ext in ("mp4", "m4a"):
            with self.subTest(ext=ext):
                inputs = ["-i", self.wide] if ext == "mp4" else []
                ref = make(self.out / f"ref.{ext}", *inputs, "-i", adts,
                           "-c", "copy", "-bsf:a", "aac_adtstoasc")
                output = self.out / f"matched.{ext}"
                error = self.cli("--stream-only", ref, self.square, output, success=False)
                self.assertIn("audio.extradata_hash", error)
                self.assertFalse(output.exists())
                messages = self.cli("--best-effort", ref, self.square, output)
                self.assertIn("warning: audio.extradata_hash", messages)
                result = Media.read(output)
                check_audio(result)
                audio = result.get("audio")
                self.assertEqual((audio["sample_rate"], audio["channels"]), ("48000", 2))

    def test_best_effort_bounds_both_reference_scans_only(self):
        ref = make(self.out / "long.mp4", *lavfi("color=s=160x90:r=24:d=3"),
                   *lavfi("sine=d=3"), "-c:v", "libx264", "-g", "12", "-c:a", "aac")
        output = self.out / "target-length.mp4"
        with patch("ffmatch.probe.run", wraps=run) as calls, \
                patch("ffmatch.probe.check_frames", wraps=check_frames) as videos, \
                patch("sys.stderr", new_callable=io.StringIO) as messages:
            transcode(ref, self.square, output, best_effort=True, verbose=True)
        # The third keyframe starts exactly at the one-second cutoff.
        self.assertIn("encoder maximum", messages.getvalue())
        self.assertIn("reference scan limit 1 s", messages.getvalue())
        self.assertEqual([c.kwargs["limit_us"] for c in videos.call_args_list], [1000000, None])
        commands = [c.args[0] for c in calls.call_args_list if "-abort_on" in c.args[0]]
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0][commands[0].index("-t") + 1], "1000000us")
        self.assertNotIn("-t", commands[1])
        self.assertEqual(Media.read(output).duration_us, 1000000)
        media = Media.read(ref)
        sample = check_frames(media, media.get("video"), limit_us=500000)
        self.assertEqual((sample.count, sample.interval), (12, None))
        self.assertEqual(check_frames(media, media.get("video")).count, 72)

    def test_best_effort_still_rejects_undecodable_output(self):
        output = self.out / "invalid.wav"
        with patch("ffmatch.probe.check_audio", side_effect=[None, MatchError("decode failed")]):
            with self.assertRaisesRegex(MatchError, "decode failed"):
                transcode(self.wav, self.square, output, best_effort=True)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_missing_track(self):
        error = self.cli(self.wide, self.wav, self.out / "out.mp4", success=False)
        self.assertIn("Missing required video", error)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_no_clobber(self):
        output = self.out / "existing.wav"
        output.write_bytes(b"keep me")
        self.cli(self.wav, self.square, output, success=False)
        self.assertEqual(output.read_bytes(), b"keep me")

    def test_wrong_extension_and_invalid_input(self):
        self.cli(self.wav, self.square, self.out / "out.mp4", success=False)
        invalid = self.out / "bad.wav"
        invalid.write_bytes(b"invalid")
        self.cli(invalid, self.square, self.out / "out.wav", success=False)
        self.assertFalse((self.out / "out.wav").exists())

    def test_failed_verification_removes_temporary_output(self):
        with patch("ffmatch.cli.command", return_value=[
            "ffmpeg", "-v", "error", "-i", str(self.square), "-vn", "-c:a", "pcm_s16le"
        ]):
            with self.assertRaisesRegex(MatchError, "audio.codec_name"):
                transcode(self.wav, self.square, self.out / "bad.wav")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_variable_frame_rate(self):
        ref = make(self.out / "irregular.mp4", *lavfi("color=s=160x90:r=24:d=1"),
                   "-vf", "select='not(eq(n,7))'", "-fps_mode", "vfr", "-c:v", "libx264")
        error = self.cli(ref, self.square, self.out / "out.mp4", success=False)
        self.assertIn("irregular frame rate", error)
        output = self.out / "average.mp4"
        messages = self.cli("--best-effort", ref, self.square, output)
        self.assertIn("variable frame rate", messages)
        expected = Media.read(ref).get("video")["avg_frame_rate"]
        self.assertEqual(Media.read(output).get("video")["r_frame_rate"], expected)

    def check_match(self, ref, output, interval):
        expected = Media.read(ref).get("video")
        result = Media.read(output)
        actual = result.get("video")
        for key in ("codec_name", "profile", "level", "pix_fmt", "width", "height",
                    "r_frame_rate", "color_range", "color_space", "color_primaries",
                    "color_transfer"):
            self.assertEqual(expected.get(key), actual.get(key), key)
        stats = check_frames(result, actual)
        self.assertEqual(stats.gaps, Counter({interval: (stats.count - 1) // interval}))

    def test_h264_without_encoder_record(self):
        ref = make(self.out / "stripped.mp4", *lavfi("testsrc2=s=160x96:r=24000/1001:d=1.5"),
                   "-c:v", "libx264", "-g", "8", "-sc_threshold", "0", "-level:v", "4.1",
                   "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                   "-bsf:v", "filter_units=remove_types=6")
        self.assertFalse(encoder_settings(ref, Media.read(ref).get("video")))
        output = self.out / "matched.mp4"
        self.cli(ref, self.square, output, success=False)
        messages = self.cli("--best-effort", ref, self.square, output)
        self.assertIn("repeated spacing", messages)
        self.assertIn("level 4.1", messages)
        self.check_match(ref, output, 8)

    def test_hevc_explicit_level(self):
        if "libx265" not in subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True):
            self.skipTest("requires libx265")
        ref = make(self.out / "hevc.mp4", *lavfi("testsrc2=s=160x96:r=30000/1001:d=1.5"),
                   "-c:v", "libx265", "-g", "10", "-x265-params",
                   "pools=none:log-level=error:level-idc=4.1:scenecut=0")
        output = self.out / "out.mp4"
        messages = self.cli("--best-effort", "-v", ref, self.square, output)
        self.assertIn("level-idc=41", messages)
        self.check_match(ref, output, 10)

    def test_av1_ten_bit_fractional_rate(self):
        enc = subprocess.check_output(["ffmpeg", "-hide_banner", "-h", "encoder=libaom-av1"],
                                      text=True)
        if "yuv420p10le" not in enc:
            self.skipTest("requires 10-bit libaom")
        ref = make(self.out / "av1.mp4", *lavfi("testsrc2=s=160x96:r=24000/1001:d=1.5"),
                   "-c:v", "libaom-av1", "-cpu-used", "8", "-pix_fmt", "yuv420p10le",
                   "-g", "8", "-keyint_min", "8", "-crf", "32")
        output = self.out / "av1-out.mp4"
        messages = self.cli("--best-effort", "-v", ref, self.wide, output)
        self.assertIn("target-seq-level-idx=0", messages)
        self.assertIn("10-bit", messages)
        self.assertIn("level 2.0", messages)
        self.check_match(ref, output, 8)

    def test_av1_webm_with_opus(self):
        enc = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)
        if "libaom-av1" not in enc or "libopus" not in enc:
            self.skipTest("requires libaom and libopus")
        ref = make(self.out / "example.webm", *lavfi("color=s=192x108:r=25:d=1"),
                   *lavfi("sine=d=1"), "-c:v", "libaom-av1", "-cpu-used", "8",
                   "-g", "6", "-keyint_min", "6", "-c:a", "libopus")
        output = self.out / "result.webm"
        messages = self.cli("--best-effort", ref, self.square, output)
        self.assertIn("8-bit", messages)
        self.check_match(ref, output, 6)
        self.assertEqual(Media.read(output).get("audio")["codec_name"], "opus")

    def test_best_effort_warns_on_level_but_rejects_wrong_size(self):
        for size in ("160x90", "128x96"):
            output = self.out / f"{size}.mp4"
            with patch("ffmatch.cli.command", return_value=[
                "ffmpeg", "-v", "error", *lavfi(f"color=s={size}:r=24:d=1"),
                "-c:v", "libx264", "-level:v", "4.1"
            ]), patch("sys.stderr", new_callable=io.StringIO) as messages:
                if size == "160x90":
                    transcode(self.wide, self.square, output, best_effort=True)
                    self.assertIn("warning: video.level", messages.getvalue())
                    self.assertTrue(output.exists())
                else:
                    with self.assertRaisesRegex(MatchError, "video.width"):
                        transcode(self.wide, self.square, output, best_effort=True)
                    self.assertFalse(output.exists())

    def test_short_reference_and_aac(self):
        ref = make(self.out / "av.mp4", "-i", self.wide, "-i", self.aac, "-c", "copy")
        output = self.out / "out.mp4"
        messages = self.cli("--best-effort", ref, self.square, output)
        self.assertIn("encoder maximum", messages)
        self.assertEqual(Media.read(output).get("audio")["codec_name"], "aac")
        self.check_match(ref, output, 12)


if __name__ == "__main__":
    unittest.main()

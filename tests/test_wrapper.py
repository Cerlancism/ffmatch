"""Exercise the shell launcher in a separate checkout and working directory."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(os.name == "posix", "requires a POSIX shell")
class WrapperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name).resolve()
        source = Path(__file__).resolve().parents[1]
        self.repo = self.cwd / "checkout with spaces"
        self.repo.mkdir()
        self.script = self.repo / "ffmatch.sh"
        shutil.copy2(source / "ffmatch.sh", self.script)
        shutil.copytree(source / "ffmatch", self.repo / "ffmatch",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.venv = self.repo / ".venv"

    def invoke(self, *args):
        return subprocess.run([self.script, *args], cwd=self.cwd, capture_output=True, text=True)

    def test_first_run_reuse_and_argument_forwarding(self):
        first = self.invoke("--help")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("usage: ffmatch", first.stdout)
        config = self.venv / "pyvenv.cfg"
        created = config.stat().st_mtime_ns
        self.assertTrue((self.venv / "bin/python").is_file())
        self.assertFalse((self.cwd / ".venv").exists())

        # A same-named module in the media directory must not replace the CLI.
        (self.cwd / "ffmatch.py").write_text("raise SystemExit(99)")
        error = self.invoke("--stream-only", "missing reference.wav", "in.wav", "out.wav")
        self.assertEqual(error.returncode, 1, error.stderr)
        self.assertIn(str(self.cwd / "missing reference.wav"), error.stderr)
        self.assertEqual(self.invoke("--invalid-option").returncode, 2)
        self.assertEqual(config.stat().st_mtime_ns, created)

    def test_incomplete_environment_is_preserved(self):
        self.venv.mkdir()
        marker = self.venv / "keep"
        marker.touch()
        result = self.invoke("--help")
        self.assertEqual(result.returncode, 1)
        self.assertIn("incomplete virtual environment", result.stderr)
        self.assertTrue(marker.exists())

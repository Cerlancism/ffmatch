"""Exercise the shell launcher in a separate checkout and working directory."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class WrapperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name).resolve()
        source = Path(__file__).resolve().parents[1]
        self.repo = self.cwd / "checkout with spaces"
        self.repo.mkdir()
        self.script = self.repo / ("ffmatch.cmd" if os.name == "nt" else "ffmatch.sh")
        shutil.copy2(source / self.script.name, self.script)
        shutil.copytree(source / "ffmatch", self.repo / "ffmatch",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.venv = self.repo / ".venv"

    def invoke(self, *args, env=None):
        return subprocess.run([self.script, *args], cwd=self.cwd, capture_output=True,
                              text=True, env=env)

    def test_first_run_reuse_and_argument_forwarding(self):
        first = self.invoke("--help")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("usage: ffmatch", first.stdout)
        config = self.venv / "pyvenv.cfg"
        created = config.stat().st_mtime_ns
        interpreter = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        self.assertTrue((self.venv / interpreter).is_file())
        self.assertFalse((self.cwd / ".venv").exists())

        # A same-named module in the media directory must not replace the CLI.
        (self.cwd / "ffmatch.py").write_text("raise SystemExit(99)")
        error = self.invoke("--stream-only", "missing reference.wav", "in.wav", "out.wav")
        self.assertEqual(error.returncode, 1, error.stderr)
        self.assertIn(str(self.cwd / "missing reference.wav"), error.stderr)
        self.assertEqual(self.invoke("--invalid-option").returncode, 2)
        self.assertEqual(config.stat().st_mtime_ns, created)

    @unittest.skipUnless(os.name == "posix", "simulates Git Bash discovery on POSIX")
    def test_windows_launcher_and_python_fallback(self):
        tools = self.cwd / "tools"
        tools.mkdir()
        env = dict(os.environ, MSYSTEM="MINGW64", PATH=f"{tools}:{os.environ['PATH']}",
                   TEST_PYTHON=sys.executable)
        # Mimic a native Windows venv layout without installing Windows Python.
        stub = """#!/bin/sh
set -eu
if [ "${0##*/}" = py ]; then
    [ "$1" = -3 ] || exit 2
    shift
fi
if [ "$2" = -c ]; then exec "$TEST_PYTHON" "$@"; fi
[ "$1 $2 $3" = "-I -m venv" ] || exit 2
mkdir -p "$4/Scripts"
touch "$4/pyvenv.cfg"
ln -s "$TEST_PYTHON" "$4/Scripts/python.exe"
"""
        for name in ("py", "python"):
            with self.subTest(name=name):
                launcher = tools / name
                launcher.write_text(stub)
                launcher.chmod(0o755)
                first = self.invoke("--help", env=env)
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertTrue((self.venv / "Scripts/python.exe").exists())
                launcher.write_text("#!/bin/sh\nexit 1\n")
                again = self.invoke("--invalid-option", env=env)
                self.assertEqual(again.returncode, 2, again.stderr)
                shutil.rmtree(self.venv)

    def test_incomplete_environment_is_preserved(self):
        self.venv.mkdir()
        marker = self.venv / "keep"
        marker.touch()
        result = self.invoke("--help")
        self.assertEqual(result.returncode, 1)
        self.assertIn("incomplete virtual environment", result.stderr)
        self.assertTrue(marker.exists())

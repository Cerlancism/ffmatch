"""Run as a module or directly from the isolated wrapper interpreter."""

import sys
from pathlib import Path

if sys.version_info < (3, 10):
    sys.exit("ffmatch: Python 3.10 or newer is required")

if not __package__:
    # With -I the checkout is not on sys.path. Keep the caller's working
    # directory for media paths, without importing Python files from there.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ffmatch.cli import main

raise SystemExit(main())

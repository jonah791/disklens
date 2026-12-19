"""PyInstaller entry point for the DiskLens command line interface."""
from __future__ import annotations

import sys

from disklens.cli import main

if __name__ == "__main__":
    sys.exit(main())

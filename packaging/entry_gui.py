"""PyInstaller entry point for the DiskLens desktop GUI (windowed)."""
from __future__ import annotations

import sys

from disklens.ui.app import main

if __name__ == "__main__":
    sys.exit(main())

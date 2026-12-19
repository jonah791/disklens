"""Fetch the vendored Czkawka CLI binary (Windows x64, release 12.0.2, MIT).

Usage:  python scripts/fetch_engines.py [--force]

The binary is NOT committed to git (48 MB). It is downloaded into
vendor/czkawka/czkawka_cli.exe and its SHA-256 is verified.
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import urllib.request
from pathlib import Path

URL = "https://github.com/qarmin/czkawka/releases/download/12.0.2/windows_czkawka_cli.exe"
SHA256 = "eb7c2009d2dd49cf5202acbd65370caece0a3f819b9515e727cedb1ec088ed1a"
ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "vendor" / "czkawka" / "czkawka_cli.exe"


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    DEST.parent.mkdir(parents=True, exist_ok=True)
    if DEST.exists() and not args.force and sha256_of(DEST) == SHA256:
        print(f"ok: {DEST} already present (sha256 verified)")
        return 0
    print(f"downloading {URL}")
    tmp = DEST.with_suffix(".part")
    with urllib.request.urlopen(URL, timeout=180) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
    digest = sha256_of(tmp)
    if digest != SHA256:
        tmp.unlink(missing_ok=True)
        print(f"ERROR: sha256 mismatch: got {digest}, expected {SHA256}", file=sys.stderr)
        return 2
    tmp.replace(DEST)
    print(f"ok: {DEST} ({DEST.stat().st_size} bytes, sha256 verified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

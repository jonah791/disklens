"""python -m disklens → CLI；python -m disklens gui → GUI."""
from __future__ import annotations

import sys


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "gui":
        from disklens.ui.app import main as gui_main

        return gui_main(sys.argv[2:])
    from disklens.cli import main as cli_main

    return cli_main()


if __name__ == "__main__":
    raise SystemExit(main())

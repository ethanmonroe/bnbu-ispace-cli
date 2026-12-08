#!/usr/bin/env python3
"""Zero-pip thin executable shim for running ispace-cli directly from a cloned directory."""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ispace_cli.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())

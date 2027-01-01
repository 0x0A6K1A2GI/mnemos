#!/usr/bin/env python3
"""Executable entrypoint for the Mnemos PreInvocation hook."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mnemos.hooks import run_hook_cli  # noqa: E402

if __name__ == "__main__":
    run_hook_cli("PreInvocation")

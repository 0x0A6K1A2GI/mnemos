#!/usr/bin/env python3
"""Executable entrypoint for the Mnemos stdio MCP server."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mnemos.mcp_server import serve_stdio  # noqa: E402

if __name__ == "__main__":
    serve_stdio()

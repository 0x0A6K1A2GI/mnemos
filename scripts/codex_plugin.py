#!/usr/bin/env python3
"""Codex launches this script once per hook or as a long-lived stdio server."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

if __name__ == "__main__":
    # Codex passes PLUGIN_DATA to command hooks but not to stdio MCP servers.
    # Pick the same writable root for both, independent of the plugin cache.
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    os.environ.setdefault("MNEMOS_DATA_DIR", str(home / "mnemos"))

    if "--mcp" in sys.argv:
        from mnemos.mcp_server import serve_stdio

        serve_stdio()
    else:
        from mnemos.codex_hooks import run_codex_hook

        run_codex_hook()

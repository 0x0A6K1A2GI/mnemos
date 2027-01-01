#!/usr/bin/env python3
"""Detached background worker for Mnemos batch async memory distillation."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mnemos.distill import _append_audit_log, run_distill  # noqa: E402
from mnemos.markdown_store import iso_utc  # noqa: E402
from mnemos.service import MnemosService  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Mnemos background batch distiller")
    parser.add_argument("--data-dir", default=None, help="Explicit PLUGIN_DATA directory")
    parser.add_argument("--conversation-id", default=None, help="Optional single conversation ID")
    parser.add_argument("--force", action="store_true", help="Bypass message/cooldown gates")
    args = parser.parse_args()

    svc = MnemosService(data_dir=args.data_dir)
    try:
        run_distill(svc, conversation_id=args.conversation_id, dry_run=False, force=args.force)
    except Exception as exc:
        _append_audit_log(
            svc.data_dir,
            {
                "timestamp": iso_utc(),
                "error": str(exc),
                "conversation_id": args.conversation_id,
            },
        )


if __name__ == "__main__":
    main()

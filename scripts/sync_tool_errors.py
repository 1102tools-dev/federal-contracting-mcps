#!/usr/bin/env python3
"""Copy or verify the canonical plain-words tool error helper in the Python packages that use it."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "shared" / "tool_errors.py"
TARGETS = (
    ROOT / "servers" / "acquisition-gov-mcp" / "src" / "acquisition_gov_mcp" / "_tool_errors.py",
    ROOT / "servers" / "ecfr-mcp" / "src" / "ecfr_mcp" / "_tool_errors.py",
    ROOT / "servers" / "usaspending-gov-mcp" / "src" / "usaspending_gov_mcp" / "_tool_errors.py",
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    expected = SOURCE.read_bytes()
    drifted: list[Path] = []
    for target in TARGETS:
        if args.check:
            if not target.exists() or target.read_bytes() != expected:
                drifted.append(target)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(expected)
    if drifted:
        for target in drifted:
            print(f"tool error helper drift: {target.relative_to(ROOT)}", file=sys.stderr)
        return 1
    if not args.check:
        print(f"synchronized {len(TARGETS)} tool error helpers")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

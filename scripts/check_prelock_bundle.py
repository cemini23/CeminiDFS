#!/usr/bin/env python3
"""Validate recap_bundle_YYYY-MM-DD. Exit 0 only when every check passes.

    python scripts/check_prelock_bundle.py --date YYYY-MM-DD
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ceminidfs.export.prelock_bundle import (  # noqa: E402
    bundle_issues,
    bundle_ok,
    find_recap_bundle,
    format_check_report,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="check_prelock_bundle.py")
    parser.add_argument("--date", required=True, help="Slate date YYYY-MM-DD")
    parser.add_argument(
        "--bundle",
        type=Path,
        default=None,
        help="Bundle directory. When omitted, search the standard recap paths.",
    )
    parser.add_argument(
        "--expected-entries",
        type=int,
        default=None,
        help="Fail when _src_lineups.csv has fewer rows than this count.",
    )
    args = parser.parse_args(argv)
    bundle = find_recap_bundle(args.date, ROOT, explicit=args.bundle)
    issues = bundle_issues(bundle, args.date, expected_entries=args.expected_entries)
    if issues.get("f"):
        print(issues["f"], file=sys.stderr)
    print(format_check_report(issues))
    print(f"bundle: {bundle}")
    return 0 if bundle_ok(issues) else 1


if __name__ == "__main__":
    raise SystemExit(main())

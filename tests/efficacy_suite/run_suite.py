#!/usr/bin/env python3
"""CLI entrypoint for Based Clef Repeatable Efficacy Benchmark Suite (S0–S7)."""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.efficacy_suite.harness import execute_suite  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Based Clef S0–S7 efficacy benchmark suite.")
    parser.add_argument("--mode", choices=["mock", "live", "both"], default="mock", help="Execution brain mode")
    parser.add_argument("--repeat", type=int, default=5, help="Repetitions per scenario (default: 5)")
    parser.add_argument("--hud", choices=["on", "off", "both"], default="off", help="In-page Shadow-DOM HUD mode")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).parent / "results",
        help="Directory for timestamped scorecard outputs",
    )
    parser.add_argument(
        "--scenarios",
        type=str,
        default="",
        help="Optional comma-separated filter of scenario IDs (e.g. S1,S3,S6)",
    )
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    sc_filter = {s.strip().upper() for s in args.scenarios.split(",") if s.strip()} or None
    out_dir, scorecard = asyncio.run(
        execute_suite(
            mode=args.mode,
            repeat=max(1, args.repeat),
            hud_opt=args.hud,
            out_root=args.out,
            scenario_filter=sc_filter,
        )
    )

    print((out_dir / "scorecard.md").read_text(encoding="utf-8"))
    print(f"Scorecard written to: {out_dir / 'scorecard.json'}")
    return 0 if scorecard["gates"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

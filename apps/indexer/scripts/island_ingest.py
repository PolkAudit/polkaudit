#!/usr/bin/env python3
"""CLI for non-destructive historical island ingestion (P0–8A).

Explicit block list only — no range fill. Does not advance indexer_cursor.
Prefer disposable databases unless production use is separately authorized.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.island_ingest import (  # noqa: E402
    P07_EXPECTED_HASHES,
    P07_GOLDEN_ISLANDS,
    IslandValidationError,
    parse_block_list_arg,
    run_island_ingest_cli,
    validate_block_list,
)


def main() -> int:
    p = argparse.ArgumentParser(description="Non-destructive historical island ingest")
    p.add_argument(
        "--database-url",
        required=True,
        help="Async SQLAlchemy URL (prefer disposable local DB)",
    )
    p.add_argument(
        "--blocks",
        help="Comma-separated explicit heights (no ranges). Example: 26863938,28040602",
    )
    p.add_argument(
        "--preset",
        choices=("p0-7",),
        help="Use verified P0–7 golden island heights",
    )
    p.add_argument(
        "--max-blocks",
        type=int,
        required=True,
        help="Hard cap on number of heights (required)",
    )
    p.add_argument("--http-rpc", default="https://rpc.polkadot.io")
    p.add_argument("--ws-rpc", default="wss://rpc.polkadot.io")
    p.add_argument("--report", help="Write JSON reconciliation report to this path")
    p.add_argument(
        "--skip-optional-contiguous",
        action="store_true",
        help="With --preset p0-7, omit optional block 26863939",
    )
    args = p.parse_args()

    if bool(args.blocks) == bool(args.preset):
        p.error("Specify exactly one of --blocks or --preset")

    try:
        if args.preset == "p0-7":
            blocks = list(P07_GOLDEN_ISLANDS)
            if args.skip_optional_contiguous:
                blocks = [b for b in blocks if b != 26863939]
            expected = dict(P07_EXPECTED_HASHES)
        else:
            blocks = parse_block_list_arg(args.blocks)
            expected = {b: P07_EXPECTED_HASHES[b] for b in blocks if b in P07_EXPECTED_HASHES}
        validate_block_list(blocks, args.max_blocks)
    except IslandValidationError as exc:
        print(f"validation_error: {exc}", file=sys.stderr)
        return 2

    report = asyncio.run(
        run_island_ingest_cli(
            database_url=args.database_url,
            blocks=blocks,
            max_blocks=args.max_blocks,
            http_rpc_url=args.http_rpc,
            ws_rpc_url=args.ws_rpc,
            report_path=args.report,
            expected_hashes=expected,
        )
    )
    print(
        json.dumps(
            {
                "cursor_unchanged": report.cursor_unchanged,
                "failed_blocks": report.failed_blocks,
                "integrity_conflicts": report.integrity_conflicts,
                "totals": report.totals,
                "requested_blocks": report.requested_blocks,
            },
            indent=2,
            default=str,
        )
    )
    return 1 if report.failed_blocks or report.integrity_conflicts else 0


if __name__ == "__main__":
    raise SystemExit(main())

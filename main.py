#!/usr/bin/env python3
"""
Command-line entry point for the EDGAR N-CSR ingestion pipeline.

Examples:
    python main.py --date 2024-07-31 --max-filings 5   # discover and process one day
    python main.py --backfill 3                        # the last 3 days
    python main.py --file path/to/submission.txt       # one local submission, no network
    python main.py --retry-dlq                         # retry failed filings that are due
    python main.py --summary                           # today's metrics and DLQ status

Settings come from environment variables (see .env.example): DATABASE_URL and
SEC_USER_AGENT are required.
"""
import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta
from typing import List, Optional

FORM_TYPES = ["N-CSR", "N-CSRS"]


def setup_logging(log_dir: str = "logs") -> None:
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, f"run_{datetime.now():%Y-%m-%d_%H-%M-%S}.log")
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        # Logs go to stderr so stdout carries only the JSON results.
        handlers=[logging.FileHandler(log_file), logging.StreamHandler(sys.stderr)],
    )


def dates_to_process(args: argparse.Namespace) -> List[date]:
    if args.date:
        return [datetime.strptime(args.date, "%Y-%m-%d").date()]
    days = args.backfill or 1
    yesterday = date.today() - timedelta(days=1)
    return [yesterday - timedelta(days=i) for i in range(days)]


def process_date(processor, target_date: date, max_filings: Optional[int]) -> dict:
    """Discover the day's N-CSR filings and process those not stored yet."""
    from sec_extractor.discovery.daily_feed import DailyFeed

    log = logging.getLogger("main")
    discovered = DailyFeed().get_filings_for_date(target_date, form_types=FORM_TYPES)
    known = processor.db.existing_accessions([f["accession_number"] for f in discovered])
    new = [f for f in discovered if f["accession_number"] not in known]
    if max_filings:
        new = new[:max_filings]
    log.info(f"{target_date}: {len(discovered)} discovered, {len(known)} already stored, "
             f"{len(new)} to process")
    results = processor.process_batch(new)
    return {
        "date": target_date.isoformat(),
        "discovered": len(discovered),
        "processed": len(results),
        "successful": sum(1 for r in results if r["success"]),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SEC N-CSR filing ingestion")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--date", help="process filings of one day (YYYY-MM-DD)")
    mode.add_argument("--backfill", type=int, help="process the last N days")
    mode.add_argument("--file", help="process one local submission file (.txt or .htm)")
    mode.add_argument("--retry-dlq", action="store_true", help="retry due dead-letter entries")
    mode.add_argument("--summary", action="store_true", help="print metrics and DLQ status")
    parser.add_argument("--max-filings", type=int, help="limit filings processed per day")
    args = parser.parse_args(argv)

    setup_logging()
    # Imported after logging is configured: settings validates environment variables.
    from sec_extractor.core.tiered_processor import TieredProcessor

    processor = TieredProcessor()
    log = logging.getLogger("main")

    if args.summary:
        print(json.dumps(processor.get_processing_summary(), indent=2, default=str))
        return 0

    if args.retry_dlq:
        summary = processor.process_night_batch()
        print(json.dumps(summary, indent=2))
        return 0 if summary["failed"] == 0 else 1

    if args.file:
        with open(args.file, encoding="utf-8", errors="replace") as fh:
            content = fh.read()
        result = processor.process_filing({}, content=content)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result["success"] else 1

    failed = 0
    for target_date in dates_to_process(args):
        summary = process_date(processor, target_date, args.max_filings)
        log.info(f"Summary: {summary}")
        failed += summary["processed"] - summary["successful"]
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

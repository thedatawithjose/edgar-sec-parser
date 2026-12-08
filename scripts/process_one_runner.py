#!/usr/bin/env python3
"""
Process one filing from its EDGAR submission URL.

Usage:
    python scripts/process_one_runner.py <submission_url>
Example:
    python scripts/process_one_runner.py \
        https://www.sec.gov/Archives/edgar/data/1084380/0001193125-24-194739.txt

For a local file use:  python main.py --file path/to/submission.txt
"""
import argparse
import json
import logging
import os
import sys

sys.path.insert(0, os.getcwd())

from sec_extractor.core.tiered_processor import TieredProcessor  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("submission_url")
    args = parser.parse_args()
    result = TieredProcessor().process_filing({"filing_url": args.submission_url})
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["success"] else 1


if __name__ == "__main__":
    sys.exit(main())

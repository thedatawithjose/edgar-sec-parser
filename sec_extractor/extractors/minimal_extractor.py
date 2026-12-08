"""Minimal tier (large files): headline figures only, no HTML tree.

Building a full parse tree of a very large document is what runs out of time
or memory, so this tier strips tags with a regex and searches plain text.
"""
import re
from typing import Any, Dict

from . import html_extraction as hx

_TAG_RE = re.compile(r"<[^>]+>")
_IX_HEADER_RE = re.compile(r"<ix:header>.*?</ix:header>", re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
SCAN_CHARS = 2_000_000  # headline figures appear early in the report


class MinimalExtractor:
    tier = "minimal"

    def extract(self, html: str, filing_meta: Dict[str, Any]) -> Dict[str, Any]:
        head = html[:SCAN_CHARS]
        text = hx.clean_text(_TAG_RE.sub(" ", _IX_HEADER_RE.sub(" ", head)))
        fund: Dict[str, Any] = hx.extract_key_metrics(text)
        title = _TITLE_RE.search(head)
        if title and hx.clean_text(title.group(1)):
            fund["fund_name"] = hx.clean_text(title.group(1))[:512]
        return {
            "processing_tier": self.tier,
            "fund_metadata": fund,
            "tables": [],
            "sections": [],
        }

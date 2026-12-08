"""Limited tier (medium files): only the key financial statements, capped in size."""
from typing import Any, Dict

from ..config.table_patterns import LIMITED_TIER_MAX_PRIORITY
from . import html_extraction as hx

MAX_TABLES = 25
MAX_ROWS_PER_TABLE = 500
MAX_SECTIONS = 20


class LimitedExtractor:
    tier = "limited"

    def extract(self, html: str, filing_meta: Dict[str, Any]) -> Dict[str, Any]:
        soup = hx.make_soup(html)
        text = soup.get_text(" ")
        fund = {"fund_name": hx.extract_fund_name(soup), **hx.extract_key_metrics(text)}
        return {
            "processing_tier": self.tier,
            "fund_metadata": {k: v for k, v in fund.items() if v},
            "tables": hx.extract_tables(
                soup,
                max_priority=LIMITED_TIER_MAX_PRIORITY,
                max_tables=MAX_TABLES,
                max_rows=MAX_ROWS_PER_TABLE,
            ),
            "sections": hx.extract_sections(soup, max_sections=MAX_SECTIONS),
        }

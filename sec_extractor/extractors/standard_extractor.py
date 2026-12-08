"""Standard tier (small files): every data table and every text section."""
from typing import Any, Dict

from . import html_extraction as hx


class StandardExtractor:
    tier = "standard"

    def extract(self, html: str, filing_meta: Dict[str, Any]) -> Dict[str, Any]:
        soup = hx.make_soup(html)
        text = soup.get_text(" ")
        fund = {"fund_name": hx.extract_fund_name(soup), **hx.extract_key_metrics(text)}
        return {
            "processing_tier": self.tier,
            "fund_metadata": {k: v for k, v in fund.items() if v},
            "tables": hx.extract_tables(soup),
            "sections": hx.extract_sections(soup),
        }

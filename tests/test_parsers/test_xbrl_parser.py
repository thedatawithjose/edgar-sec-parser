"""XBRLParser on inline XBRL laid out as EDGAR publishes it."""
from pathlib import Path

import pytest

from sec_extractor.parsers.xbrl_parser import SECXBRL_AVAILABLE, XBRLParser

FIXTURE = Path(__file__).parent / "fixtures" / "edgar_inline_xbrl.htm"


@pytest.mark.skipif(not SECXBRL_AVAILABLE, reason="secxbrl library not available")
def test_facts_from_edgar_inline_xbrl():
    """secxbrl returns {_val, _attributes, _context}; names, units and periods must survive."""
    result = XBRLParser().parse(FIXTURE.read_text())

    assert result.success
    facts = {f.name: f for f in result.xbrl_facts}
    assert set(facts) == {"oef:ExpenseRatioPct", "oef:NetAssets", "dei:DocumentType"}

    ratio = facts["oef:ExpenseRatioPct"]
    assert (ratio.value, ratio.unit, ratio.context_ref, ratio.decimals, ratio.scale) == (
        "0.45", "pure", "c1", 4, -2
    )
    assert ratio.additional_attributes["period_startdate"] == "2023-06-01"
    assert ratio.additional_attributes["period_enddate"] == "2024-05-31"
    assert ratio.additional_attributes["entity_identifier"] == "0001084380"

    assets = facts["oef:NetAssets"]
    assert assets.value == "1,234,567,890"
    assert assets.additional_attributes["period_instant"] == "2024-05-31"

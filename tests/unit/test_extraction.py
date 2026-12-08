"""Unit tests for submission splitting, HTML extraction, discovery and timeouts."""
import time
from datetime import date

import pytest

from sec_extractor.core.submission import primary_document, split_submission
from sec_extractor.core.timeout_manager import TimeoutError, timeout_context
from sec_extractor.discovery.daily_feed import DailyFeed
from sec_extractor.extractors import html_extraction as hx
from sec_extractor.storage.database import normalize_filing_fields, normalize_sic

SUBMISSION = """<SEC-HEADER>...</SEC-HEADER>
<DOCUMENT>
<TYPE>EX-99.CERT
<SEQUENCE>2
<FILENAME>cert.txt
<TEXT>
I certify.
</TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>N-CSR
<SEQUENCE>1
<FILENAME>report.htm
<DESCRIPTION>ANNUAL REPORT
<TEXT>
<html><body><table><tr><td>a</td></tr></table></body></html>
</TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>EX-101.INS
<SEQUENCE>3
<FILENAME>data.xml
<TEXT>
<XBRL>
<xbrl>facts</xbrl>
</XBRL>
</TEXT>
</DOCUMENT>"""


def test_split_submission_reads_each_document():
    docs = split_submission(SUBMISSION)
    assert [(d["type"], d["sequence"], d["filename"]) for d in docs] == [
        ("EX-99.CERT", "2", "cert.txt"),
        ("N-CSR", "1", "report.htm"),
        ("EX-101.INS", "3", "data.xml"),
    ]
    assert docs[1]["description"] == "ANNUAL REPORT"
    assert docs[2]["text"] == "<xbrl>facts</xbrl>"  # <XBRL> wrapper removed
    assert [d["is_html"] for d in docs] == [False, True, False]


def test_primary_document_matches_form_type():
    docs = split_submission(SUBMISSION)
    assert primary_document(docs, "N-CSR")["filename"] == "report.htm"
    assert primary_document(docs, None)["filename"] == "report.htm"


def test_bare_html_is_a_single_primary_document():
    [doc] = split_submission("<html><body>report</body></html>")
    assert doc["is_html"] and primary_document([doc], "N-CSR") is doc


@pytest.mark.parametrize(
    "value,expected",
    [("12.5%", "percentage"), ("$1,000", "currency"), ("(1,234.5)", "number"),
     ("May 31, 2024", "date"), ("Apple Inc.", "text"), ("", "null")],
)
def test_value_types(value, expected):
    assert hx.infer_value_type(value) == expected


def test_tables_are_classified_by_nearest_heading():
    soup = hx.make_soup(
        "<h2>Statement of Operations</h2><p>Year ended May 31, 2024</p>"
        "<table><tr><th>Item</th><th>Amount</th></tr><tr><td>Dividends</td><td>$10</td></tr></table>"
        "<h2>Financial Highlights</h2>"
        "<table><tr><th>Per share</th><th>2024</th></tr><tr><td>NAV</td><td>$9.86</td></tr></table>"
    )
    tables = hx.extract_tables(soup)
    assert [(t["table_type"], t["caption"]) for t in tables] == [
        ("operations", "Statement of Operations"),
        ("financial_highlights", "Financial Highlights"),
    ]


def test_column_headers_classify_when_no_heading():
    soup = hx.make_soup(
        "<table><tr><th>Security</th><th>Shares</th><th>Market Value</th></tr>"
        "<tr><td>Apple</td><td>100</td><td>$19,000</td></tr></table>"
    )
    assert hx.extract_tables(soup)[0]["table_type"] == "portfolio_holdings"


def test_colspan_keeps_columns_aligned():
    soup = hx.make_soup(
        "<table><tr><th>Name</th><th colspan='2'>Value</th></tr>"
        "<tr><td>A</td><td>$</td><td>100</td></tr></table>"
    )
    [table] = hx.extract_tables(soup)
    assert table["column_count"] == 3
    assert {(r["col_name"], r["col_value"]) for r in table["rows"]} == {
        ("Name", "A"), ("Value", "$"), ("col_2", "100")
    }


def test_hidden_inline_xbrl_header_is_not_extracted():
    soup = hx.make_soup(
        '<div style="display:none"><ix:header>2023-06-01 0001084380</ix:header></div>'
        "<h2>Fund Expenses</h2><p>Visible text.</p>"
    )
    assert "0001084380" not in soup.get_text()
    assert hx.extract_sections(soup)[0]["text_clean"] == "Visible text."


def test_daily_index_with_compact_dates():
    index = (
        "Description:           Daily Index of EDGAR Dissemination Feed\n"
        "CIK|Company Name|Form Type|Date Filed|File Name\n"
        "--------------------------------------------------------------------------------\n"
        "1084380|TIAA-CREF FUNDS|N-CSR|20240731|edgar/data/1084380/0001193125-24-194739.txt\n"
        "1000045|OTHER CO|10-Q|20240731|edgar/data/1000045/0000950170-24-094536.txt\n"
    )
    class Client:
        BASE_URL = "https://www.sec.gov"

    feed = DailyFeed(http_client=Client())
    [filing] = feed._parse_master_index(index, ["N-CSR", "N-CSRS"])
    assert filing == {
        "cik": "1084380",
        "company_name": "TIAA-CREF FUNDS",
        "form_type": "N-CSR",
        "filing_date": "2024-07-31",
        "accession_number": "0001193125-24-194739",
        "filing_url": "https://www.sec.gov/Archives/edgar/data/1084380/0001193125-24-194739.txt",
    }
    assert feed._build_index_url(date(2024, 7, 31)).endswith("/2024/QTR3/master.20240731.idx")


def test_timeout_interrupts_a_slow_block():
    started = time.time()
    with pytest.raises(TimeoutError):
        with timeout_context(0.2):
            time.sleep(2)
    assert time.time() - started < 1


def test_inner_timeout_does_not_extend_outer_deadline():
    started = time.time()
    with pytest.raises(TimeoutError):
        with timeout_context(0.3):
            with timeout_context(5):
                time.sleep(2)
    assert time.time() - started < 1


def test_outer_deadline_is_restored_after_inner_block():
    started = time.time()
    with pytest.raises(TimeoutError):
        with timeout_context(0.4):
            with timeout_context(5):
                pass
            time.sleep(2)
    assert time.time() - started < 1


@pytest.mark.parametrize(
    "raw,code",
    [("SERVICES-PREPACKAGED SOFTWARE [7372]", "7372"), ("UNKNOWN SIC - 0000 [0000]", "0000"),
     ("6798", "6798"), ("not a code", None)],
)
def test_sic_code_is_extracted(raw, code):
    assert normalize_sic(raw) == code


def test_filing_fields_are_typed_and_fit_columns():
    fields = normalize_filing_fields({
        "filing_date": "20240731",
        "period_of_report": "2024-05-31",
        "state_of_incorporation": "X" * 40,
        "file_size_mb": "1.5",
        "unknown_key": "ignored",
    })
    assert fields == {
        "filed_at": date(2024, 7, 31),
        "period_of_report": date(2024, 5, 31),
        "state_of_incorporation": "X" * 10,
        "file_size_mb": 1.5,
    }

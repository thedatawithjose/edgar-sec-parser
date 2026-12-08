"""End-to-end tests of the ingestion pipeline on an in-memory database."""
import time
from datetime import date, datetime, timedelta

from sec_extractor.config.settings import settings
from sec_extractor.extractors import EXTRACTORS
from sec_extractor.storage import models as m

from .conftest import ACCESSION, CIK, SUBMISSION_URL, make_due


def stored(db, model):
    with db.session_scope() as session:
        return session.query(model).all()


# === Successful processing ===


def test_local_submission_is_fully_stored(processor, db, submission_text):
    result = processor.process_filing({}, content=submission_text)

    assert result["success"], result
    assert result["processing_tier"] == "standard"

    filing = db.get_filing(result["filing_id"])
    assert filing["accession_number"] == ACCESSION
    assert filing["cik"] == CIK
    assert filing["company_name"] == "TIAA-CREF FUNDS"
    assert filing["form_type"] == "N-CSR"
    assert filing["filed_at"] == date(2024, 7, 31)
    assert filing["period_of_report"] == date(2024, 5, 31)
    assert filing["state_of_incorporation"] == "MA"
    assert filing["sic"] == "0000"  # from 'UNKNOWN SIC - 0000 [0000]'
    assert filing["processing_status"] == "completed"
    assert filing["parsing_strategy"] == "hybrid"
    assert filing["xbrl_facts_count"] == 2

    tables = {t.table_type: t for t in stored(db, m.NcsrTable)}
    assert set(tables) == {"portfolio_holdings", "assets_liabilities", "financial_highlights"}
    assert tables["portfolio_holdings"].caption == "Schedule of Investments"
    assert tables["portfolio_holdings"].row_count == 3

    with db.session_scope() as session:
        holdings = session.query(m.NcsrTable).filter_by(table_type="portfolio_holdings").one()
        first_row = {r.col_name: (r.col_value, r.col_type) for r in holdings.rows if r.row_index == 0}
    assert first_row == {
        "Security": ("U.S. Treasury Note 4.25% 2029", "text"),
        "Principal Amount": ("$1,000,000", "currency"),
        "Market Value": ("$985,200", "currency"),
    }

    sections = {s.section_name: s.section_type for s in stored(db, m.NcsrSection)}
    assert sections["Letter to Shareholders"] == "commentary"
    assert sections["Fund Expenses"] == "expenses"

    documents = sorted(stored(db, m.FilingDocument), key=lambda d: d.sequence)
    assert [(d.document_type, d.filename, d.is_primary) for d in documents] == [
        ("N-CSR", "examplebondfund_ncsr.htm", True),
        ("EX-99.CERT", "cert.txt", False),
    ]

    facts = {f.concept: f for f in stored(db, m.XbrlFact)}
    assert facts["oef:ExpenseRatioPct"].value == "0.45"
    assert facts["oef:ExpenseRatioPct"].period_start_date == date(2023, 6, 1)
    assert facts["oef:ExpenseRatioPct"].period_end_date == date(2024, 5, 31)
    assert facts["oef:NetAssets"].unit_ref == "USD"
    assert facts["oef:NetAssets"].period_instant == date(2024, 5, 31)

    fund = stored(db, m.FundMetadata)[0]
    assert fund.fund_name == "Example Bond Fund Annual Report"
    assert float(fund.total_net_assets) == 1_480_000
    assert fund.raw_data["nav_per_share"] == "9.86"  # end of year, not beginning

    [summary] = stored(db, m.ProcessingResult)
    assert (summary.success, summary.table_count, summary.section_count) == (True, 3, 3)
    assert any(log.status == "success" for log in stored(db, m.ProcessingLog))


def test_reprocessing_replaces_previous_extraction(processor, db, submission_text):
    first = processor.process_filing({}, content=submission_text)
    second = processor.process_filing({}, content=submission_text)

    assert first["filing_id"] == second["filing_id"]
    assert len(stored(db, m.Filing)) == 1
    assert len(stored(db, m.NcsrTable)) == 3
    assert len(stored(db, m.XbrlFact)) == 2
    assert len(stored(db, m.ProcessingResult)) == 1


def test_downloads_submission_and_links_documents(processor, db, sec_client, submission_text, discovered_meta):
    sec_client.pages[SUBMISSION_URL] = submission_text

    [result] = processor.process_batch([discovered_meta])

    assert result["success"], result
    assert sec_client.requested == [SUBMISSION_URL]
    # The SGML header is authoritative: zero-padded CIK replaces the index value.
    assert db.get_filing(result["filing_id"])["cik"] == CIK
    primary = [d for d in stored(db, m.FilingDocument) if d.is_primary][0]
    assert primary.url == (
        "https://www.sec.gov/Archives/edgar/data/1084380/examplebondfund_ncsr.htm"
    )


# === Tiers ===


def test_tier_follows_file_size(processor, db, submission_text, tiers):
    size_mb = len(submission_text.encode()) / (1024 * 1024)

    tiers(size_mb / 10, size_mb * 10, size_mb * 100)  # small < size < medium
    assert processor.process_filing({}, content=submission_text)["processing_tier"] == "limited"

    tiers(size_mb / 100, size_mb / 10, size_mb * 10)  # medium < size < large
    result = processor.process_filing({}, content=submission_text)
    assert result["processing_tier"] == "minimal"
    assert result["table_count"] == 0 and result["xbrl_facts_count"] == 0
    assert float(stored(db, m.FundMetadata)[0].total_net_assets) == 1_480_000


def test_limited_tier_keeps_only_key_statements():
    html = """
    <h2>Schedule of Investments</h2>
    <table><tr><th>Security</th><th>Value</th></tr><tr><td>Bond A</td><td>$100</td></tr></table>
    <h2>Average Annual Total Returns</h2>
    <table><tr><th>Class</th><th>1 Year</th></tr><tr><td>Institutional</td><td>3.1%</td></tr></table>
    """
    standard = {t["table_type"] for t in EXTRACTORS["standard"].extract(html, {})["tables"]}
    limited = {t["table_type"] for t in EXTRACTORS["limited"].extract(html, {})["tables"]}
    assert standard == {"portfolio_holdings", "performance"}
    assert limited == {"portfolio_holdings"}


def test_too_large_file_goes_to_dead_letter(processor, db, submission_text, tiers):
    tiers(0.0001, 0.0002, 0.0003)  # the fixture is above the large threshold

    result = processor.process_filing({}, content=submission_text)

    assert not result["success"]
    assert result["error_type"] == "file_too_large"
    entry = processor.dlq.get_entry(result["filing_id"])
    assert entry["failure_type"] == "file_too_large"
    assert entry["retry_eligible"] is False
    assert db.get_filing(result["filing_id"])["processing_status"] == "dead_letter"
    assert stored(db, m.NcsrTable) == []


# === Failures and the dead-letter queue ===


def test_download_failure_is_queued_for_retry(processor, db, discovered_meta):
    result = processor.process_filing(discovered_meta)  # the fake client has no page

    assert not result["success"]
    assert result["error_type"] == "network"
    filing = db.get_filing_by_accession(ACCESSION)
    assert filing["processing_status"] == "dead_letter"
    entry = processor.dlq.get_entry(filing["id"])
    assert entry["attempt_count"] == 1
    assert entry["retry_eligible"] is True
    hours = (entry["next_retry"] - datetime.utcnow()).total_seconds() / 3600
    assert 23.9 < hours <= 24


def test_timeout_is_queued_with_lighter_tier(processor, submission_text, monkeypatch):
    monkeypatch.setattr(settings, "TIMEOUT_STANDARD", 1)

    def slow_extract(html, meta):
        time.sleep(3)

    monkeypatch.setattr(EXTRACTORS["standard"], "extract", slow_extract)

    started = time.time()
    result = processor.process_filing({}, content=submission_text)

    assert time.time() - started < 2.5
    assert result["error_type"] == "timeout"
    entry = processor.dlq.get_entry(result["filing_id"])
    assert entry["failure_type"] == "timeout"
    assert entry["original_tier"] == "standard"
    assert entry["suggested_tier"] == "minimal"


def test_missing_identifiers_are_rejected_without_storing(processor, db):
    result = processor.process_filing({}, content="<html><body><p>no header</p></body></html>")

    assert not result["success"]
    assert "accession_number and cik are required" in result["error"]
    assert stored(db, m.Filing) == []


def test_night_batch_retries_due_entries(processor, db, sec_client, submission_text, discovered_meta):
    failed = processor.process_filing(discovered_meta)  # download fails -> DLQ
    filing_id = failed["filing_id"]

    assert processor.process_night_batch()["processed"] == 0  # not due yet

    make_due(db, filing_id)
    sec_client.pages[SUBMISSION_URL] = submission_text
    summary = processor.process_night_batch()

    assert (summary["processed"], summary["successful"], summary["failed"]) == (1, 1, 0)
    assert processor.dlq.get_entry(filing_id) is None
    assert db.get_filing(filing_id)["processing_status"] == "completed"
    assert len(stored(db, m.NcsrTable)) == 3


def test_failed_retry_backs_off(processor, db, discovered_meta):
    filing_id = processor.process_filing(discovered_meta)["filing_id"]
    make_due(db, filing_id)

    summary = processor.process_night_batch()

    assert summary["failed"] == 1
    entry = processor.dlq.get_entry(filing_id)
    assert entry["attempt_count"] == 2
    hours = (entry["next_retry"] - datetime.utcnow()).total_seconds() / 3600
    assert 47.9 < hours <= 48
    assert db.get_filing(filing_id)["processing_status"] == "dead_letter"


def test_retries_stop_after_max_attempts(processor, db, discovered_meta):
    filing_id = processor.process_filing(discovered_meta)["filing_id"]
    for _ in range(4):
        make_due(db, filing_id)
        processor.process_night_batch()

    entry = processor.dlq.get_entry(filing_id)
    assert entry["attempt_count"] == 5
    assert entry["retry_eligible"] is False
    make_due(db, filing_id)
    assert processor.process_night_batch()["processed"] == 0


# === Reporting and maintenance ===


def test_summary_reports_today_and_dlq(processor, submission_text, discovered_meta):
    processor.process_filing({}, content=submission_text)
    processor.process_filing({**discovered_meta, "accession_number": "0000000000-24-000001"})

    summary = processor.get_processing_summary()

    assert summary["daily_metrics"]["totals"]["successful"] == 1
    assert summary["dlq_statistics"]["total_entries"] == 1
    assert summary["dlq_statistics"]["failure_breakdown"]["network"]["count"] == 1


def test_cleanup_removes_old_finished_filings_only(processor, db, submission_text, discovered_meta):
    done_id = processor.process_filing({}, content=submission_text)["filing_id"]
    queued_id = processor.process_filing(
        {**discovered_meta, "accession_number": "0000000000-24-000001"}
    )["filing_id"]
    with db.engine.begin() as conn:  # direct UPDATE so the ORM onupdate does not reset it
        conn.execute(m.Filing.__table__.update().values(updated_at=datetime.utcnow() - timedelta(days=200)))

    result = processor.cleanup_old_data(days_to_keep=90)

    assert result["filings"] == 1
    assert db.get_filing(done_id) is None
    assert db.get_filing(queued_id) is not None  # still in the DLQ
    assert stored(db, m.NcsrTable) == []


def test_local_file_failures_are_not_retried_automatically(processor, db, submission_text, monkeypatch):
    def broken(html, meta):
        raise ValueError("unexpected layout")

    monkeypatch.setattr(EXTRACTORS["standard"], "extract", broken)
    filing_id = processor.process_filing({}, content=submission_text)["filing_id"]

    assert processor.dlq.get_entry(filing_id)["failure_type"] == "processing"
    make_due(db, filing_id)
    assert processor.process_night_batch()["processed"] == 0  # no URL to download from

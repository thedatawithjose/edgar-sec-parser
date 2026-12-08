"""Fixtures for the ingestion pipeline tests: database, fake SEC client.

Tests use an in-memory SQLite database. Set TEST_DATABASE_URL to run them
against another database, e.g. PostgreSQL; its tables are dropped and
recreated for every test.
"""
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from sec_extractor.config.settings import settings
from sec_extractor.core.tiered_processor import TieredProcessor
from sec_extractor.storage.database import DatabaseManager
from sec_extractor.storage.models import Base, DeadLetterQueue

FIXTURES = Path(__file__).parent / "fixtures"
ACCESSION = "0001193125-24-194739"
CIK = "0001084380"
SUBMISSION_URL = f"https://www.sec.gov/Archives/edgar/data/1084380/{ACCESSION}.txt"


class FakeSECClient:
    """Serves submissions from memory; records requested URLs."""

    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.requested = []

    def get_text(self, url):
        self.requested.append(url)
        return self.pages.get(url, "")


@pytest.fixture
def submission_text():
    return (FIXTURES / "ncsr_submission.txt").read_text()


@pytest.fixture
def db():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        yield DatabaseManager("sqlite:///:memory:")
        return
    manager = DatabaseManager(url)
    Base.metadata.drop_all(manager.engine)
    Base.metadata.create_all(manager.engine)
    yield manager
    manager.engine.dispose()


@pytest.fixture
def sec_client():
    return FakeSECClient()


@pytest.fixture
def processor(db, sec_client):
    return TieredProcessor(db=db, http_client=sec_client)


@pytest.fixture
def discovered_meta():
    """What DailyFeed returns for the fixture filing."""
    return {
        "cik": "1084380",
        "company_name": "TIAA-CREF FUNDS",
        "form_type": "N-CSR",
        "filing_date": "2024-07-31",
        "accession_number": ACCESSION,
        "filing_url": SUBMISSION_URL,
    }


@pytest.fixture
def tiers(monkeypatch):
    """Set the size thresholds (MB) so the tiny fixture lands in any tier."""

    def set_thresholds(small, medium, large):
        monkeypatch.setattr(settings, "SMALL_FILE_THRESHOLD", small)
        monkeypatch.setattr(settings, "MEDIUM_FILE_THRESHOLD", medium)
        monkeypatch.setattr(settings, "LARGE_FILE_THRESHOLD", large)

    return set_thresholds


def make_due(db, filing_id):
    """Move a DLQ entry's next retry into the past."""
    with db.session_scope() as session:
        entry = session.query(DeadLetterQueue).filter_by(filing_id=filing_id).one()
        entry.next_retry = datetime.utcnow() - timedelta(minutes=1)

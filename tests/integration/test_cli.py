"""main.py end to end: local file, discovery by date (network faked), summary."""
import json

import pytest

import main as cli
from sec_extractor.core import http_client as http_module
from sec_extractor.discovery.daily_feed import DailyFeed

from .conftest import FIXTURES, SUBMISSION_URL


@pytest.fixture(autouse=True)
def run_in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # logs/ is created in the working directory
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'edgar.db'}")
    from sec_extractor.config.settings import settings

    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'edgar.db'}")


def test_file_mode(capsys):
    code = cli.main(["--file", str(FIXTURES / "ncsr_submission.txt")])

    assert code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["success"] and result["table_count"] == 3


def test_date_mode_discovers_downloads_and_skips_known(capsys, monkeypatch, submission_text, discovered_meta):
    monkeypatch.setattr(DailyFeed, "get_filings_for_date", lambda self, day, form_types=None: [discovered_meta])
    monkeypatch.setattr(http_module.http_client, "get_text", lambda url: submission_text if url == SUBMISSION_URL else "")

    assert cli.main(["--date", "2024-07-31"]) == 0
    assert cli.main(["--date", "2024-07-31"]) == 0  # already stored: nothing to do

    summary = json.loads(cli_summary(capsys))
    assert summary["daily_metrics"]["totals"]["processed"] == 1


def test_failed_download_gives_nonzero_exit(monkeypatch, discovered_meta):
    monkeypatch.setattr(DailyFeed, "get_filings_for_date", lambda self, day, form_types=None: [discovered_meta])
    monkeypatch.setattr(http_module.http_client, "get_text", lambda url: "")

    assert cli.main(["--date", "2024-07-31"]) == 1


def cli_summary(capsys):
    capsys.readouterr()
    assert cli.main(["--summary"]) == 0
    return capsys.readouterr().out

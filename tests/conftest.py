"""Shared test setup.

Settings require DATABASE_URL and SEC_USER_AGENT at import time. Tests use an
in-memory SQLite database and a dummy user agent unless the variables are set.
"""
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SEC_USER_AGENT", "edgar-sec-parser tests test@example.com")

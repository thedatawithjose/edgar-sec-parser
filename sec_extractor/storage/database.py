"""
Database access layer (SQLAlchemy ORM) for PostgreSQL and SQLite.

All writes for one processed filing happen in a single transaction, so a
failure never leaves half of a filing's tables or facts in the database.
"""

import logging
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterator, List, Optional

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from .models import (
    Base,
    DeadLetterQueue,
    Filing,
    FilingDocument,
    FundMetadata,
    NcsrSection,
    NcsrTable,
    NcsrTableRow,
    ProcessingLog,
    ProcessingResult,
    XbrlFact,
)

logger = logging.getLogger(__name__)

# Filing attributes that callers may set directly from discovery or parsed metadata.
FILING_FIELDS = (
    "cik",
    "company_name",
    "form_type",
    "filed_at",
    "period_of_report",
    "acceptance_datetime",
    "sic",
    "state_of_incorporation",
    "fiscal_year_end",
    "business_address",
    "business_phone",
    "filing_url",
    "filing_html_url",
    "file_size_mb",
)


def parse_date(value: Any) -> Optional[date]:
    """Accept date/datetime objects and 'YYYYMMDD' or 'YYYY-MM-DD' strings."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:10] if "-" in text else text[:8], fmt).date()
        except ValueError:
            continue
    logger.warning(f"Unrecognized date value: {value!r}")
    return None


def parse_datetime(value: Any) -> Optional[datetime]:
    """Accept datetime objects and EDGAR 'YYYYMMDDHHMMSS' strings."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    for fmt in ("%Y%m%d%H%M%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    logger.warning(f"Unrecognized datetime value: {value!r}")
    return None


def _to_decimal(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value).replace(",", "").replace("$", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def normalize_filing_fields(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Map discovery/parser keys to Filing columns with proper Python types."""
    fields: Dict[str, Any] = {}
    for key in FILING_FIELDS:
        if meta.get(key) not in (None, ""):
            fields[key] = meta[key]
    # Accept the names used by discovery and by the parsers.
    if "filed_at" not in fields and meta.get("filing_date"):
        fields["filed_at"] = meta["filing_date"]
    if "filed_at" in fields:
        fields["filed_at"] = parse_date(fields["filed_at"])
    if "period_of_report" in fields:
        fields["period_of_report"] = parse_date(fields["period_of_report"])
    if "acceptance_datetime" in fields:
        fields["acceptance_datetime"] = parse_datetime(fields["acceptance_datetime"])
    if "file_size_mb" in fields:
        fields["file_size_mb"] = float(fields["file_size_mb"])
    if "sic" in fields:
        fields["sic"] = normalize_sic(fields["sic"])
    fields = {k: v for k, v in fields.items() if v is not None}
    return _fit_to_columns(fields)


_SIC_CODE_RE = re.compile(r"\[(\d{3,4})\]|^(\d{3,4})$")


def normalize_sic(value: Any) -> Optional[str]:
    """EDGAR sends e.g. 'SERVICES-PREPACKAGED SOFTWARE [7372]'; keep the code."""
    match = _SIC_CODE_RE.search(str(value).strip())
    if match:
        return match.group(1) or match.group(2)
    logger.warning(f"Unrecognized SIC value: {value!r}")
    return None


def _fit_to_columns(fields: Dict[str, Any]) -> Dict[str, Any]:
    """Truncate strings longer than their Filing column (PostgreSQL rejects them)."""
    columns = Filing.__table__.columns
    for key, value in fields.items():
        column = columns.get(key)
        limit = getattr(getattr(column, "type", None), "length", None)
        if isinstance(value, str) and limit and len(value) > limit:
            logger.warning(f"Truncating {key} to {limit} characters: {value!r}")
            fields[key] = value[:limit]
    return fields


class DatabaseManager:
    """Owns the engine and the session factory; shared by the processor and the DLQ."""

    def __init__(self, database_url: str, echo: bool = False):
        if not database_url:
            raise ValueError("database_url is required")
        self.database_url = database_url
        self.is_sqlite = database_url.startswith("sqlite")

        engine_kwargs: Dict[str, Any] = {"echo": echo}
        if self.is_sqlite:
            engine_kwargs["connect_args"] = {"check_same_thread": False}
            if ":memory:" in database_url or database_url.rstrip("/") == "sqlite:":
                # One shared connection, otherwise every session sees an empty database.
                engine_kwargs["poolclass"] = StaticPool
        else:
            engine_kwargs.update({"pool_size": 10, "max_overflow": 20, "pool_pre_ping": True})

        self.engine = create_engine(database_url, **engine_kwargs)
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)
        Base.metadata.create_all(bind=self.engine)
        logger.info(f"DatabaseManager initialized ({'SQLite' if self.is_sqlite else 'PostgreSQL'})")

    def get_session(self) -> Session:
        return self.SessionLocal()

    @contextmanager
    def session_scope(self) -> Iterator[Session]:
        """Commit on success, roll back on any error, always close."""
        session = self.get_session()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # === Filings ===

    def create_or_update_filing(self, filing_meta: Dict[str, Any]) -> int:
        """Insert a filing or update it by accession number. Returns its id."""
        accession = filing_meta.get("accession_number")
        if not accession:
            raise ValueError("accession_number is required in filing_meta")

        fields = normalize_filing_fields(filing_meta)
        with self.session_scope() as session:
            filing = session.query(Filing).filter(Filing.accession_number == accession).first()
            if filing is None:
                if not fields.get("cik"):
                    raise ValueError("cik is required to create a filing")
                filing = Filing(accession_number=accession, **fields)
                session.add(filing)
                session.flush()
                logger.debug(f"Created filing {filing.id} ({accession})")
            else:
                for key, value in fields.items():
                    setattr(filing, key, value)
                filing.updated_at = datetime.utcnow()
                logger.debug(f"Updated filing {filing.id} ({accession})")
            return filing.id

    def update_filing_processing_status(self, filing_id: int, tier: Optional[str], status: str) -> bool:
        with self.session_scope() as session:
            filing = session.get(Filing, filing_id)
            if filing is None:
                return False
            if tier:
                filing.processing_tier = tier
            filing.processing_status = status
            filing.updated_at = datetime.utcnow()
            return True

    def get_filing(self, filing_id: int) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            filing = session.get(Filing, filing_id)
            return self._filing_to_dict(filing) if filing else None

    def get_filing_by_accession(self, accession_number: str) -> Optional[Dict[str, Any]]:
        with self.session_scope() as session:
            filing = (
                session.query(Filing).filter(Filing.accession_number == accession_number).first()
            )
            return self._filing_to_dict(filing) if filing else None

    def existing_accessions(self, accession_numbers: List[str]) -> set:
        """Return the subset of accession numbers already stored."""
        if not accession_numbers:
            return set()
        with self.session_scope() as session:
            rows = (
                session.query(Filing.accession_number)
                .filter(Filing.accession_number.in_(accession_numbers))
                .all()
            )
            return {acc for (acc,) in rows}

    @staticmethod
    def _filing_to_dict(filing: Filing) -> Dict[str, Any]:
        return {
            "id": filing.id,
            "accession_number": filing.accession_number,
            "cik": filing.cik,
            "company_name": filing.company_name,
            "form_type": filing.form_type,
            "filed_at": filing.filed_at,
            "period_of_report": filing.period_of_report,
            "sic": filing.sic,
            "state_of_incorporation": filing.state_of_incorporation,
            "fiscal_year_end": filing.fiscal_year_end,
            "file_size_mb": filing.file_size_mb,
            "filing_url": filing.filing_url,
            "filing_html_url": filing.filing_html_url,
            "processing_status": filing.processing_status,
            "processing_tier": filing.processing_tier,
            "sgml_parsed": filing.sgml_parsed,
            "xbrl_parsed": filing.xbrl_parsed,
            "parsing_strategy": filing.parsing_strategy,
            "xbrl_facts_count": filing.xbrl_facts_count,
            "created_at": filing.created_at,
            "updated_at": filing.updated_at,
        }

    # === Processing results ===

    def save_processing_result(self, filing_id: int, result: Dict[str, Any], tier: str) -> bool:
        """Persist everything extracted for one filing in a single transaction.

        Re-processing a filing replaces its previous extraction (documents,
        sections, tables, XBRL facts, fund metadata and summary).

        Expected keys in ``result`` (all optional except ``success``):
          metadata, documents, fund_metadata, sections, tables, xbrl_facts,
          parsing (sgml_parsed, xbrl_parsed, parsing_strategy, parsing_time),
          processing_duration, error.
        """
        try:
            with self.session_scope() as session:
                filing = session.get(Filing, filing_id)
                if filing is None:
                    logger.error(f"Filing {filing_id} not found while saving results")
                    return False

                self._clear_extraction(session, filing_id)

                for key, value in normalize_filing_fields(result.get("metadata") or {}).items():
                    setattr(filing, key, value)

                parsing = result.get("parsing") or {}
                filing.sgml_parsed = bool(parsing.get("sgml_parsed", False))
                filing.xbrl_parsed = bool(parsing.get("xbrl_parsed", False))
                filing.parsing_strategy = parsing.get("parsing_strategy")
                filing.integrated_parsing_time = parsing.get("parsing_time")

                for doc in result.get("documents", []):
                    session.add(
                        FilingDocument(
                            filing_id=filing_id,
                            sequence=_to_int(doc.get("sequence")),
                            filename=doc.get("filename"),
                            url=doc.get("url"),
                            document_type=doc.get("type"),
                            description=doc.get("description"),
                            size_bytes=doc.get("size_bytes"),
                            is_primary=bool(doc.get("is_primary", False)),
                        )
                    )

                fund = result.get("fund_metadata") or {}
                if fund:
                    session.add(
                        FundMetadata(
                            filing_id=filing_id,
                            fund_name=fund.get("fund_name"),
                            total_net_assets=_to_decimal(fund.get("total_net_assets")),
                            nav_per_share=_to_decimal(fund.get("nav_per_share")),
                            expense_ratio=_to_decimal(fund.get("expense_ratio")),
                            raw_data=fund,
                        )
                    )

                for section in result.get("sections", []):
                    session.add(
                        NcsrSection(
                            filing_id=filing_id,
                            section_name=section["section_name"][:256],
                            section_type=section.get("section_type", "other"),
                            text_clean=section["text_clean"],
                            word_count=section.get("word_count", len(section["text_clean"].split())),
                        )
                    )

                for table in result.get("tables", []):
                    db_table = NcsrTable(
                        filing_id=filing_id,
                        table_type=table["table_type"],
                        caption=(table.get("caption") or "")[:512] or None,
                        table_html=table.get("table_html", ""),
                        row_count=table.get("row_count", 0),
                        column_count=table.get("column_count", 0),
                    )
                    db_table.rows = [
                        NcsrTableRow(
                            row_index=row["row_index"],
                            col_name=row["col_name"][:256],
                            col_value=row["col_value"],
                            col_type=row.get("col_type", "text"),
                        )
                        for row in table.get("rows", [])
                    ]
                    session.add(db_table)

                facts = result.get("xbrl_facts", [])
                for fact in facts:
                    attrs = fact.get("additional_attributes") or {}
                    session.add(
                        XbrlFact(
                            filing_id=filing_id,
                            concept=str(fact["concept"])[:255],
                            value=None if fact.get("value") is None else str(fact["value"]),
                            unit_ref=fact.get("unit_ref"),
                            context_ref=fact.get("context_ref"),
                            period_start_date=parse_date(attrs.get("period_startdate")),
                            period_end_date=parse_date(attrs.get("period_enddate")),
                            period_instant=parse_date(attrs.get("period_instant")),
                            entity_identifier=attrs.get("entity_identifier"),
                            decimals=_to_int(fact.get("decimals")),
                            scale=_to_int(fact.get("scale")),
                            additional_attributes=attrs or None,
                        )
                    )
                filing.xbrl_facts_count = len(facts)

                success = bool(result.get("success"))
                filing.processing_status = "completed" if success else "failed"
                filing.processing_tier = tier
                filing.updated_at = datetime.utcnow()

                session.add(
                    ProcessingResult(
                        filing_id=filing_id,
                        processing_tier=tier,
                        success=success,
                        error_message=result.get("error"),
                        table_count=len(result.get("tables", [])),
                        section_count=len(result.get("sections", [])),
                        processing_duration=float(result.get("processing_duration", 0.0)),
                    )
                )
                session.add(
                    ProcessingLog(
                        filing_id=filing_id,
                        operation=f"process_{tier}",
                        status="success" if success else "failed",
                        message=result.get("error")
                        or (
                            f"{len(result.get('tables', []))} tables, "
                            f"{len(result.get('sections', []))} sections, {len(facts)} XBRL facts"
                        ),
                        execution_time_ms=int(float(result.get("processing_duration", 0.0)) * 1000),
                    )
                )
            return True
        except (SQLAlchemyError, KeyError, ValueError) as e:
            logger.error(f"Error saving processing result for filing {filing_id}: {e}")
            return False

    @staticmethod
    def _clear_extraction(session: Session, filing_id: int) -> None:
        for model in (FilingDocument, FundMetadata, NcsrSection, XbrlFact, ProcessingResult):
            session.query(model).filter(model.filing_id == filing_id).delete(
                synchronize_session=False
            )
        # Table rows go through the ORM cascade.
        for table in session.query(NcsrTable).filter(NcsrTable.filing_id == filing_id).all():
            session.delete(table)
        session.flush()

    def log_operation(
        self, filing_id: Optional[int], operation: str, status: str, message: str
    ) -> None:
        try:
            with self.session_scope() as session:
                session.add(
                    ProcessingLog(
                        filing_id=filing_id, operation=operation, status=status, message=message
                    )
                )
        except SQLAlchemyError as e:
            logger.error(f"Error writing processing log: {e}")

    # === Reporting and maintenance ===

    def get_daily_metrics(self, day: Optional[date] = None) -> Dict[str, Any]:
        day = day or datetime.utcnow().date()
        start = datetime.combine(day, datetime.min.time())
        with self.session_scope() as session:
            results = (
                session.query(ProcessingResult)
                .filter(
                    ProcessingResult.created_at >= start,
                    ProcessingResult.created_at < start + timedelta(days=1),
                )
                .all()
            )
            by_tier = {"standard": 0, "limited": 0, "minimal": 0}
            for r in results:
                if r.processing_tier in by_tier:
                    by_tier[r.processing_tier] += 1
            return {
                "date": day.isoformat(),
                "by_tier": by_tier,
                "totals": {
                    "processed": len(results),
                    "successful": sum(1 for r in results if r.success),
                    "failed": sum(1 for r in results if not r.success),
                    "total_duration": sum(r.processing_duration for r in results),
                    "total_tables": sum(r.table_count for r in results),
                },
            }

    def cleanup_old_data(self, days_to_keep: int = 90) -> Dict[str, int]:
        """Delete finished filings (and their extracted data) older than the cutoff.

        Filings still in the dead-letter queue are kept so they can be retried.
        """
        cutoff = datetime.utcnow() - timedelta(days=days_to_keep)
        try:
            with self.session_scope() as session:
                old = (
                    session.query(Filing)
                    .filter(
                        Filing.updated_at < cutoff,
                        Filing.processing_status.in_(["completed", "failed"]),
                        ~Filing.id.in_(session.query(DeadLetterQueue.filing_id)),
                    )
                    .all()
                )
                for filing in old:
                    session.delete(filing)  # cascades to all child tables
                logger.info(f"Cleanup removed {len(old)} filings older than {days_to_keep} days")
                return {"filings": len(old)}
        except SQLAlchemyError as e:
            logger.error(f"Error during cleanup: {e}")
            return {}

"""
TieredProcessor: turns one EDGAR submission into stored, structured data.

For each filing:
  1. Download the full submission (.txt) unless the content is given.
  2. Parse the SGML header (accession, CIK, company, form, dates).
  3. Choose a tier from the file size: standard / limited / minimal, or send
     files above the large threshold straight to the dead-letter queue.
  4. Under the tier's time limit: split the submission into documents, pick the
     main HTML report, extract tables and sections with the tier's extractor,
     and read inline XBRL facts.
  5. Save everything in one transaction. Any failure goes to the dead-letter
     queue with a retry schedule; the night batch retries due entries.
"""

import logging
import time
import traceback
from typing import Any, Dict, List, Optional

from ..config.settings import settings
from ..extractors import EXTRACTORS
from ..parsers.base import FilingMetadata, XBRLFact
from ..parsers.sgml_parser import SECSGML_AVAILABLE, SGMLParser
from ..parsers.xbrl_parser import SECXBRL_AVAILABLE, XBRLParser
from ..storage.dead_letter_queue import DeadLetterQueueManager
from ..storage.database import DatabaseManager
from .metrics import ProcessingMetrics
from .submission import primary_document, split_submission
from .timeout_manager import TimeoutError, timeout_context

logger = logging.getLogger(__name__)

BYTES_PER_MB = 1024 * 1024


class ProcessingFailure(Exception):
    """A failure with a known DLQ category (network, parsing, storage...)."""

    def __init__(self, message: str, failure_type: str):
        super().__init__(message)
        self.failure_type = failure_type


class TieredProcessor:
    def __init__(
        self,
        database_url: Optional[str] = None,
        db: Optional[DatabaseManager] = None,
        http_client: Any = None,
    ):
        self.db = db or DatabaseManager(database_url or settings.database_url)
        self.dlq = DeadLetterQueueManager(self.db)
        self._http = http_client
        self.metrics = ProcessingMetrics()
        self.sgml_parser = SGMLParser() if SECSGML_AVAILABLE else None
        self.xbrl_parser = XBRLParser() if SECXBRL_AVAILABLE else None
        if self.sgml_parser is None:
            logger.warning("secsgml not installed: SGML headers will not be parsed")
        if self.xbrl_parser is None:
            logger.warning("secxbrl not installed: inline XBRL facts will not be extracted")

    @property
    def http(self):
        if self._http is None:  # created lazily so offline use needs no network client
            from .http_client import http_client

            self._http = http_client
        return self._http

    # === Public API ===

    def process_filing(
        self,
        filing_meta: Dict[str, Any],
        content: Optional[str] = None,
        force_tier: Optional[str] = None,
        is_retry: bool = False,
    ) -> Dict[str, Any]:
        """Process one filing end to end and return a summary.

        Args:
            filing_meta: at least ``filing_url`` (to download) or ``content``;
                discovery also provides accession_number, cik, company_name,
                form_type and filing_date.
            content: full submission text, if already available.
            force_tier: tier to use instead of the size-based one (DLQ retries).
            is_retry: when True, a failure is reported back to the caller
                instead of being added to the DLQ a second time.
        """
        start = time.time()
        meta = dict(filing_meta)
        filing_id: Optional[int] = None
        tier: Optional[str] = None
        size_mb = float(meta.get("file_size_mb") or 0.0)

        try:
            if content is None:
                content = self._download(meta)
            size_mb = len(content.encode("utf-8", errors="ignore")) / BYTES_PER_MB
            meta["file_size_mb"] = round(size_mb, 3)

            header = self._parse_header(content)
            merged = {**meta, **{k: v for k, v in header.items() if v}}
            if not merged.get("accession_number") or not merged.get("cik"):
                raise ProcessingFailure(
                    "accession_number and cik are required (not in metadata or SGML header)",
                    "parsing",
                )

            filing_id = self.db.create_or_update_filing(merged)
            tier = force_tier or settings.determine_processing_tier(size_mb)
            logger.info(
                f"Filing {filing_id} {merged['accession_number']} "
                f"({size_mb:.2f} MB) -> tier {tier}"
            )

            if tier == "dead_letter":
                message = (
                    f"File too large for processing: {size_mb:.1f} MB > "
                    f"{settings.LARGE_FILE_THRESHOLD} MB"
                )
                self.db.update_filing_processing_status(filing_id, tier, "dead_letter")
                if not is_retry:
                    self.dlq.add_filing(filing_id, message, size_mb, "file_too_large", tier)
                return self._failure(filing_id, tier, message, "file_too_large", start)

            self.db.update_filing_processing_status(filing_id, tier, "processing")
            with timeout_context(settings.get_timeout_for_tier(tier)):
                result = self._extract(content, merged, tier)

            result["metadata"] = header
            result["parsing"]["sgml_parsed"] = bool(header)
            has_facts = result["parsing"]["xbrl_parsed"]
            result["parsing"]["parsing_strategy"] = (
                "hybrid" if header and has_facts else "sgml_only" if header
                else "xbrl_only" if has_facts else None
            )
            result["processing_duration"] = time.time() - start
            if not self.db.save_processing_result(filing_id, result, tier):
                raise ProcessingFailure("Could not save processing result", "storage")

            self.metrics.record_success(tier, result["processing_duration"], size_mb)
            logger.info(
                f"Filing {filing_id} done: {len(result['tables'])} tables, "
                f"{len(result['sections'])} sections, {len(result['xbrl_facts'])} XBRL facts "
                f"in {result['processing_duration']:.2f}s"
            )
            return {
                "success": True,
                "filing_id": filing_id,
                "accession_number": merged["accession_number"],
                "processing_tier": tier,
                "table_count": len(result["tables"]),
                "section_count": len(result["sections"]),
                "xbrl_facts_count": len(result["xbrl_facts"]),
                "processing_duration": result["processing_duration"],
            }

        except TimeoutError as e:
            return self._handle_failure(filing_id, meta, tier, str(e), "timeout", start, is_retry)
        except MemoryError as e:
            return self._handle_failure(filing_id, meta, tier, f"Out of memory: {e}", "memory", start, is_retry)
        except ProcessingFailure as e:
            return self._handle_failure(filing_id, meta, tier, str(e), e.failure_type, start, is_retry)
        except Exception as e:
            return self._handle_failure(
                filing_id, meta, tier, f"{type(e).__name__}: {e}", "processing", start, is_retry,
                details=traceback.format_exc(),
            )

    def process_batch(self, filings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Process discovered filings one by one (each one downloads its submission)."""
        results = []
        started = time.time()
        for i, meta in enumerate(filings, 1):
            results.append(self.process_filing(meta))
            if i % 10 == 0:
                logger.info(f"Batch progress: {i}/{len(filings)}")
        ok = sum(1 for r in results if r["success"])
        logger.info(f"Batch done: {ok}/{len(filings)} successful in {time.time() - started:.1f}s")
        return results

    def process_night_batch(self, batch_size: Optional[int] = None) -> Dict[str, Any]:
        """Retry dead-letter entries whose retry time has come, with their suggested tier."""
        batch = self.dlq.get_night_batch(
            batch_size or settings.night_batch_size, settings.DLQ_MAX_FILE_SIZE_MB
        )
        started = time.time()
        successful = 0
        for entry in batch:
            result = self.process_filing(entry, force_tier=entry["suggested_tier"], is_retry=True)
            self.dlq.mark_as_processed(entry["filing_id"], result["success"], result.get("error"))
            successful += int(result["success"])
        summary = {
            "processed": len(batch),
            "successful": successful,
            "failed": len(batch) - successful,
            "duration": time.time() - started,
        }
        logger.info(f"Night batch: {summary}")
        return summary

    def get_processing_summary(self) -> Dict[str, Any]:
        return {
            "daily_metrics": self.db.get_daily_metrics(),
            "dlq_statistics": self.dlq.get_retry_statistics(),
            "parsers": {"sgml": self.sgml_parser is not None, "xbrl": self.xbrl_parser is not None},
        }

    def cleanup_old_data(self, days_to_keep: Optional[int] = None) -> Dict[str, int]:
        days = days_to_keep or settings.DATA_RETENTION_DAYS
        result = self.db.cleanup_old_data(days)
        result["dlq_entries"] = self.dlq.cleanup_old_entries(days)
        return result

    # === Steps ===

    def _download(self, meta: Dict[str, Any]) -> str:
        url = meta.get("filing_url")
        if not url:
            raise ProcessingFailure("No filing_url to download the submission from", "network")
        text = self.http.get_text(url)
        if not text:
            raise ProcessingFailure(f"Failed to download {url}", "network")
        return text

    def _parse_header(self, content: str) -> Dict[str, Any]:
        """Header fields from the SGML header; empty if there is none or it cannot be parsed."""
        if self.sgml_parser is None or not self.sgml_parser.is_compatible(content[:20000]):
            return {}
        # Only the header is needed here; documents are split separately.
        end = content.find("</SEC-HEADER>")
        header_text = content[: end + len("</SEC-HEADER>")] if end != -1 else content
        result = self.sgml_parser.parse(header_text)
        if not result.success or result.metadata is None:
            logger.warning(f"SGML header not parsed: {result.error_message}")
            return {}
        return self._metadata_to_dict(result.metadata)

    @staticmethod
    def _metadata_to_dict(metadata: FilingMetadata) -> Dict[str, Any]:
        return {
            "accession_number": metadata.accession_number,
            "cik": metadata.cik,
            "company_name": metadata.company_name,
            "form_type": metadata.form_type,
            "filing_date": metadata.filing_date,
            "period_of_report": metadata.period_of_report,
            "sic": metadata.sic,
            "state_of_incorporation": metadata.state_of_incorporation,
            "fiscal_year_end": metadata.fiscal_year_end,
            "business_address": metadata.business_address,
            "business_phone": metadata.business_phone,
        }

    def _extract(self, content: str, meta: Dict[str, Any], tier: str) -> Dict[str, Any]:
        documents = split_submission(content)
        primary = primary_document(documents, meta.get("form_type"))
        base_url = (meta.get("filing_url") or "").rsplit("/", 1)[0]

        doc_records = [
            {
                "sequence": d["sequence"],
                "filename": d["filename"],
                "type": d["type"],
                "description": d["description"],
                "size_bytes": d["size_bytes"],
                "url": f"{base_url}/{d['filename']}" if base_url and d["filename"] else None,
                "is_primary": d is primary,
            }
            for d in documents
        ]

        if primary is None:
            logger.warning("No HTML document in submission: only header data is stored")
            extracted: Dict[str, Any] = {"fund_metadata": {}, "tables": [], "sections": []}
        else:
            extracted = EXTRACTORS[tier].extract(primary["text"], meta)

        facts: List[Dict[str, Any]] = []
        if tier != "minimal" and primary is not None and self.xbrl_parser is not None:
            if self.xbrl_parser.is_compatible(primary["text"][:200000]):
                xbrl_result = self.xbrl_parser.parse(primary["text"])
                if xbrl_result.success:
                    facts = [self._fact_to_dict(f) for f in xbrl_result.xbrl_facts if f.name]
                else:
                    logger.warning(f"Inline XBRL not parsed: {xbrl_result.error_message}")

        return {
            "success": True,
            "documents": doc_records,
            "fund_metadata": extracted["fund_metadata"],
            "tables": extracted["tables"],
            "sections": extracted["sections"],
            "xbrl_facts": facts,
            "parsing": {
                "sgml_parsed": False,  # set by the caller from the header result
                "xbrl_parsed": bool(facts),
            },
        }

    @staticmethod
    def _fact_to_dict(fact: XBRLFact) -> Dict[str, Any]:
        return {
            "concept": fact.name,
            "value": fact.value,
            "unit_ref": fact.unit,
            "context_ref": fact.context_ref,
            "decimals": fact.decimals,
            "scale": fact.scale,
            "additional_attributes": fact.additional_attributes,
        }

    # === Failures ===

    def _handle_failure(
        self,
        filing_id: Optional[int],
        meta: Dict[str, Any],
        tier: Optional[str],
        error: str,
        failure_type: str,
        start: float,
        is_retry: bool,
        details: Optional[str] = None,
    ) -> Dict[str, Any]:
        size_mb = float(meta.get("file_size_mb") or 0.0)
        logger.error(f"Filing {meta.get('accession_number') or filing_id} failed ({failure_type}): {error}")
        self.metrics.record_failure()

        if filing_id is None and meta.get("accession_number") and meta.get("cik"):
            # Failed before the filing was stored (e.g. download): store it so it can be retried.
            try:
                filing_id = self.db.create_or_update_filing(meta)
            except Exception as e:
                logger.error(f"Could not register failed filing: {e}")

        if filing_id is not None:
            self.db.log_operation(filing_id, f"process_{tier or 'unknown'}", "failed", error)
            if is_retry:
                self.db.update_filing_processing_status(filing_id, None, "dead_letter")
            else:
                self.dlq.add_filing(filing_id, error, size_mb, failure_type, tier, details)
        return self._failure(filing_id, tier, error, failure_type, start)

    @staticmethod
    def _failure(filing_id, tier, error, failure_type, start) -> Dict[str, Any]:
        return {
            "success": False,
            "filing_id": filing_id,
            "processing_tier": tier,
            "error": error,
            "error_type": failure_type,
            "processing_duration": time.time() - start,
        }

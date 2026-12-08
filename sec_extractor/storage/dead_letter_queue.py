"""
Dead-letter queue for filings that failed processing.

Failed filings are recorded with the failure type, an exponential backoff for
the next retry and a more conservative suggested tier. The night batch picks
up entries whose retry time has come.
"""
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Union

from sqlalchemy import and_, func

from ..config.settings import settings
from .database import DatabaseManager
from .models import DeadLetterQueue as DLQModel
from .models import Filing

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = settings.DLQ_MAX_ATTEMPTS
BASE_BACKOFF_HOURS = settings.DLQ_RETRY_AFTER_HOURS
MAX_BACKOFF_HOURS = 8 * BASE_BACKOFF_HOURS


class DeadLetterQueueManager:
    """Records failed filings and schedules their retries."""

    def __init__(self, db: Union[DatabaseManager, str]):
        # Share the processor's DatabaseManager so both use the same database and engine.
        self.db = db if isinstance(db, DatabaseManager) else DatabaseManager(db)

    def add_filing(
        self,
        filing_id: Optional[int],
        error: str,
        file_size_mb: float,
        failure_type: str = "processing",
        original_tier: Optional[str] = None,
        error_details: Optional[str] = None,
    ) -> bool:
        """Add a failed filing, or register another failed attempt if already queued."""
        if filing_id is None:
            logger.error(f"Cannot queue a failure without a filing id: {error}")
            return False
        try:
            with self.db.session_scope() as session:
                entry = session.query(DLQModel).filter_by(filing_id=filing_id).first()
                if entry is None:
                    entry = DLQModel(
                        filing_id=filing_id,
                        attempt_count=1,
                        max_attempts=MAX_ATTEMPTS,
                        original_tier=original_tier,
                        priority=self._calculate_priority(file_size_mb, failure_type),
                    )
                    session.add(entry)
                else:
                    entry.attempt_count += 1

                entry.failure_reason = error[:500]
                entry.failure_type = failure_type
                entry.file_size_mb = file_size_mb
                entry.last_attempt = datetime.utcnow()
                entry.error_details = error_details
                entry.system_metrics = self._capture_system_metrics()
                self._schedule_retry(entry)

                filing = session.get(Filing, filing_id)
                if filing is not None:
                    filing.processing_status = "dead_letter"
                    filing.updated_at = datetime.utcnow()

                logger.info(
                    f"DLQ: filing {filing_id} attempt {entry.attempt_count} ({failure_type}): {error}"
                )
            return True
        except Exception as e:
            logger.error(f"Error adding filing {filing_id} to DLQ: {e}")
            return False

    def get_night_batch(
        self, batch_size: int = 50, max_file_size_mb: float = 50.0
    ) -> List[Dict[str, Any]]:
        """Entries due for retry: high priority, small and least-tried first."""
        try:
            with self.db.session_scope() as session:
                rows = (
                    session.query(DLQModel, Filing)
                    .join(Filing, DLQModel.filing_id == Filing.id)
                    .filter(
                        and_(
                            DLQModel.retry_eligible.is_(True),
                            DLQModel.next_retry <= datetime.utcnow(),
                            DLQModel.attempt_count < DLQModel.max_attempts,
                            DLQModel.file_size_mb <= max_file_size_mb,
                            # Local files (--file) have no URL to download them again.
                            Filing.filing_url.isnot(None),
                        )
                    )
                    .order_by(
                        DLQModel.priority.desc(),
                        DLQModel.file_size_mb.asc(),
                        DLQModel.attempt_count.asc(),
                        DLQModel.created_at.asc(),
                    )
                    .limit(batch_size)
                    .all()
                )
                return [
                    {
                        "filing_id": filing.id,
                        "accession_number": filing.accession_number,
                        "cik": filing.cik,
                        "company_name": filing.company_name,
                        "form_type": filing.form_type,
                        "filing_url": filing.filing_url,
                        "filing_html_url": filing.filing_html_url,
                        "file_size_mb": entry.file_size_mb,
                        "attempt_count": entry.attempt_count,
                        "suggested_tier": entry.suggested_tier or "limited",
                        "failure_type": entry.failure_type,
                        "original_tier": entry.original_tier,
                        "priority": entry.priority,
                        "last_failure_reason": entry.failure_reason,
                    }
                    for entry, filing in rows
                ]
        except Exception as e:
            logger.error(f"Error getting night batch: {e}")
            return []

    def mark_as_processed(self, filing_id: int, success: bool, error: Optional[str] = None) -> bool:
        """After a retry: remove the entry on success, otherwise count the attempt and reschedule."""
        try:
            with self.db.session_scope() as session:
                entry = session.query(DLQModel).filter_by(filing_id=filing_id).first()
                if entry is None:
                    return False
                if success:
                    session.delete(entry)
                    logger.info(f"DLQ: filing {filing_id} removed after successful retry")
                else:
                    entry.attempt_count += 1
                    entry.last_attempt = datetime.utcnow()
                    if error:
                        entry.failure_reason = error[:500]
                    self._schedule_retry(entry)
                    logger.info(
                        f"DLQ: filing {filing_id} retry failed, attempt {entry.attempt_count}"
                    )
            return True
        except Exception as e:
            logger.error(f"Error updating DLQ entry for filing {filing_id}: {e}")
            return False

    def get_entry(self, filing_id: int) -> Optional[Dict[str, Any]]:
        with self.db.session_scope() as session:
            entry = session.query(DLQModel).filter_by(filing_id=filing_id).first()
            if entry is None:
                return None
            return {
                "filing_id": entry.filing_id,
                "failure_reason": entry.failure_reason,
                "failure_type": entry.failure_type,
                "attempt_count": entry.attempt_count,
                "retry_eligible": entry.retry_eligible,
                "next_retry": entry.next_retry,
                "suggested_tier": entry.suggested_tier,
                "original_tier": entry.original_tier,
                "priority": entry.priority,
            }

    def get_retry_statistics(self) -> Dict[str, Any]:
        try:
            with self.db.session_scope() as session:
                now = datetime.utcnow()
                total = session.query(func.count(DLQModel.id)).scalar() or 0
                eligible = (
                    session.query(func.count(DLQModel.id))
                    .filter(DLQModel.retry_eligible.is_(True))
                    .scalar()
                    or 0
                )
                ready = (
                    session.query(func.count(DLQModel.id))
                    .filter(DLQModel.retry_eligible.is_(True), DLQModel.next_retry <= now)
                    .scalar()
                    or 0
                )
                breakdown = (
                    session.query(
                        DLQModel.failure_type,
                        func.count(DLQModel.id),
                        func.avg(DLQModel.attempt_count),
                    )
                    .group_by(DLQModel.failure_type)
                    .all()
                )
                return {
                    "total_entries": total,
                    "eligible_for_retry": eligible,
                    "ready_for_retry": ready,
                    "failure_breakdown": {
                        ftype: {"count": count, "avg_attempts": float(avg or 0)}
                        for ftype, count, avg in breakdown
                    },
                }
        except Exception as e:
            logger.error(f"Error getting DLQ statistics: {e}")
            return {}

    def cleanup_old_entries(self, days_to_keep: int = 30) -> int:
        """Delete entries that will never be retried and are older than the cutoff."""
        cutoff = datetime.utcnow() - timedelta(days=days_to_keep)
        try:
            with self.db.session_scope() as session:
                deleted = (
                    session.query(DLQModel)
                    .filter(DLQModel.retry_eligible.is_(False), DLQModel.created_at < cutoff)
                    .delete(synchronize_session=False)
                )
            logger.info(f"DLQ cleanup removed {deleted} entries")
            return deleted
        except Exception as e:
            logger.error(f"Error cleaning up DLQ: {e}")
            return 0

    # === Retry policy ===

    def _schedule_retry(self, entry: DLQModel) -> None:
        entry.retry_eligible = self._calculate_retry_eligibility(
            entry.attempt_count, entry.file_size_mb, entry.failure_type
        )
        if entry.retry_eligible:
            hours = self._calculate_backoff_hours(entry.attempt_count)
            entry.next_retry = datetime.utcnow() + timedelta(hours=hours)
            entry.suggested_tier = self._suggest_tier(
                entry.attempt_count, entry.file_size_mb, entry.failure_type
            )
        else:
            entry.next_retry = None
            entry.suggested_tier = None
        entry.updated_at = datetime.utcnow()

    @staticmethod
    def _calculate_retry_eligibility(attempt_count: int, file_size_mb: float, failure_type: str) -> bool:
        if attempt_count >= MAX_ATTEMPTS:
            return False
        if failure_type == "file_too_large" or file_size_mb > 100:
            return False
        if file_size_mb > 50 and attempt_count >= 2:
            return False
        if failure_type == "memory" and file_size_mb > 25:
            return False
        if failure_type == "parsing" and attempt_count >= 3:
            return False
        return True

    @staticmethod
    def _calculate_backoff_hours(attempt_count: int) -> int:
        """24h, 48h, 96h, then capped at 192h."""
        return min(BASE_BACKOFF_HOURS * (2 ** (attempt_count - 1)), MAX_BACKOFF_HOURS)

    @staticmethod
    def _suggest_tier(attempt_count: int, file_size_mb: float, failure_type: str) -> str:
        """Each retry uses a lighter tier when memory, size or repeated failures suggest it."""
        if failure_type in ("memory", "timeout") or file_size_mb > 30:
            return "minimal"
        if attempt_count >= 2 or file_size_mb > 15:
            return "limited"
        return "standard"

    @staticmethod
    def _calculate_priority(file_size_mb: float, failure_type: str) -> int:
        """1 (low) to 5 (high): small files and transient failures first."""
        priority = 1
        if file_size_mb < 5:
            priority += 2
        elif file_size_mb < 15:
            priority += 1
        if failure_type in ("network", "temporary"):
            priority += 1
        elif failure_type in ("memory", "timeout"):
            priority -= 1
        return max(1, min(5, priority))

    @staticmethod
    def _capture_system_metrics() -> Dict[str, Any]:
        try:
            import psutil

            memory = psutil.virtual_memory()
            return {
                "memory_used_mb": round(memory.used / 1024 / 1024, 1),
                "memory_percent": memory.percent,
                "timestamp": datetime.utcnow().isoformat(),
            }
        except Exception:
            return {}

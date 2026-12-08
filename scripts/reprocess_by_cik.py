#!/usr/bin/env python3
"""
Finds all filings for a given CIK in the database and re-processes them using the TieredProcessor.
Usage: python scripts/reprocess_by_cik.py --cik 887194
"""
import argparse
import os
import sys
import logging
from sqlalchemy.orm import Session

# Add project root to path to resolve imports
sys.path.insert(0, os.getcwd())

from sec_extractor.storage.database import DatabaseManager
from sec_extractor.storage.models import Filing
from sec_extractor.core.tiered_processor import TieredProcessor
from sec_extractor.config.settings import settings

# --- Logging Setup ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    stream=sys.stdout
)
logger = logging.getLogger(__name__)

def get_filings_to_reprocess(db_session: Session, cik: str) -> list[dict]:
    """
    Queries the database for all filings associated with a given CIK.
    """
    logger.info(f"Querying database for filings with CIK {cik}...")
    filings = db_session.query(Filing).filter(Filing.cik == cik).all()
    
    if not filings:
        logger.warning(f"No filings found for CIK {cik}.")
        return []

    filings_meta = []
    for f in filings:
        filings_meta.append({
            "accession_number": f.accession_number,
            "cik": f.cik,
            "company_name": f.company_name,
            "form_type": f.form_type,
            "filing_date": f.filed_at.isoformat() if f.filed_at else None,
            "period_of_report": f.period_of_report.isoformat() if f.period_of_report else None,
            "filing_url": f.filing_url,
            "filing_html_url": f.filing_html_url,
            "file_size_mb": f.file_size_mb,
        })
    
    logger.info(f"Found {len(filings_meta)} filings to reprocess for CIK {cik}.")
    return filings_meta

def main():
    """
    Main function to drive the reprocessing script.
    """
    parser = argparse.ArgumentParser(
        description="Reprocess all filings for a specific CIK."
    )
    parser.add_argument('--cik', required=True, help="The CIK of the company to reprocess.")
    args = parser.parse_args()

    logger.info(f"Starting reprocessing for CIK: {args.cik}")

    db_manager = DatabaseManager(settings.database_url)
    processor = TieredProcessor(settings.database_url)
    
    session = db_manager.get_session()
    try:
        filings_to_process = get_filings_to_reprocess(session, args.cik)
        
        if not filings_to_process:
            return

        # The TieredProcessor's process_batch method handles downloading and processing
        results = processor.process_batch(filings_to_process)
        
        successful = sum(1 for r in results if r.get("success"))
        failed = len(results) - successful
        
        logger.info("--- Reprocessing Summary ---")
        logger.info(f"Total filings processed: {len(results)}")
        logger.info(f"Successful: {successful}")
        logger.info(f"Failed: {failed}")
        logger.info("--------------------------")

    except Exception as e:
        logger.error(f"An unexpected error occurred: {e}", exc_info=True)
    finally:
        session.close()
        logger.info("Reprocessing script finished.")

if __name__ == "__main__":
    main()

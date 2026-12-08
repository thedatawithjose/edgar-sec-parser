# EDGAR SEC Parser

A data ingestion and parsing system for transforming unstructured SEC EDGAR regulatory
filings (SGML / XBRL) into structured, queryable datasets for analytics and downstream
data pipelines.

This project focuses on correctness, reliability, and failure isolation when working
with heterogeneous financial documents where silent parsing errors can lead to
misleading or invalid conclusions.

---

## Status

| Layer | State |
|---|---|
| SGML / XBRL parsers (`sec_extractor/parsers/`) | Working and tested, including a test on a real N-CSR header with the real `secsgml` library |
| Format detection and routing (`FilingParser`) | Working and tested |
| Ingestion and persistence (`TieredProcessor`, ORM storage, dead-letter queue) | **Incomplete.** The tiered table extractors are still placeholders, and 6 of the 9 integration tests in `tests/integration/` fail |
| Discovery of new filings (`discovery/daily_feed.py`) | Present, not covered by tests |

The parsing layer is the part to use and review today.

---

## Quick start

Requires Python 3.11+.

```bash
git clone https://github.com/thedatawithjose/edgar-sec-parser.git
cd edgar-sec-parser
pip install -r requirements.txt pytest

pytest                      # parser tests (default)
pytest tests/integration    # ingestion layer tests (currently failing, see Status)
```

Parse a filing from disk, no database or network needed:

```python
from sec_extractor.parsers.integrated_parser import FilingParser

result = FilingParser().parse_file("tests/test_parsers/fixtures/sample_n_csr.txt")
meta = result.metadata
print(result.success, meta.form_type, meta.company_name, meta.cik, meta.filing_date)
# True N-CSR TIAA-CREF FUNDS 0001084380 20240731
```

The ingestion layer reads its settings from environment variables (see `.env.example`): `DATABASE_URL` (PostgreSQL in production) and `SEC_USER_AGENT`, which the SEC requires on every request (`Your Name your.email@example.com`).

---

## Context

SEC filings are semi-structured documents published in multiple formats, with frequent
inconsistencies, legacy edge cases, and malformed content. Naive parsing approaches
often fail silently, producing partial or incorrect data without clear signals.

This system was designed to ingest SEC filings and normalize their structure into a
relational model that can be safely used for analytics, research, and decision-support
pipelines, prioritizing traceability and reproducibility over raw throughput.

---

## Architecture

![Architecture Diagram](docs/arquitecture.png)

The architecture separates format detection, parsing, and normalization to explicitly
isolate upstream inconsistencies from downstream consumers.

At a high level, the system:
- Detects the document format (SGML, XBRL, or unknown)
- Routes documents to specialized parsers
- Normalizes extracted content into a stable schema
- Persists metadata and extracted facts to PostgreSQL

This separation allows failures and parser-specific issues to be handled without
corrupting the structured data layer.

---

## Data Flow

1. Discover and fetch SEC EDGAR filings
2. Detect document format and structural characteristics
3. Route the document to the appropriate parser (SGML, XBRL, or fallback)
4. Extract and normalize relevant metadata and financial facts
5. Persist structured data to PostgreSQL for querying and downstream use

Processing is batch-oriented to favor reproducibility, auditability, and safe
reprocessing over low-latency ingestion.

---

## Key Design Decisions & Trade-offs

- **Specialized parsers vs a single universal parser**  
  Using dedicated SGML and XBRL parsers increases integration complexity but significantly
  improves correctness across heterogeneous document formats.

- **Normalization layer as a hard boundary**  
  All parser outputs pass through a normalization layer to enforce schema consistency
  and prevent malformed data from leaking into storage.

- **Batch processing over streaming**  
  Batch ingestion simplifies error handling, backfills, and reprocessing at the cost of
  higher end-to-end latency.

- **Relational storage (PostgreSQL)**  
  PostgreSQL was chosen to enable explicit schemas, constraints, and SQL-based analytics,
  trading some flexibility for stronger guarantees.

---

## Assumptions

- SEC filings may be incomplete or malformed
- Schema drift is expected across time and filing types
- Correctness and traceability are more important than ingestion speed
- Reprocessing and backfills must be supported as first-class operations

---

## Failure Scenarios & Handling

The system explicitly accounts for:
- Malformed or partially corrupted SGML/XBRL documents
- Unexpected document structures
- Parser-specific failures
- Inconsistent or missing sections within filings

Failures are logged with sufficient metadata to allow targeted reprocessing without
data loss. When possible, fallback parsing strategies are applied to recover partial
content safely.

---

## Testing

The project includes:
- Unit tests for parser integrations (run in CI on every push)
- Integration tests for ingestion and persistence (currently failing, see Status)
- Basic performance tests to detect regressions

Testing prioritizes correctness, schema consistency, and failure handling rather than
absolute throughput benchmarks.

---

## Project Structure
```
sec_extractor/
├── parsers/      # SGML / XBRL parsers and format routing
├── core/         # Tiered processing, HTTP client, timeouts, metrics
├── extractors/   # Table extractors per processing tier (not yet wired in)
├── discovery/    # Filing discovery from the EDGAR daily feed
├── storage/      # SQLAlchemy models, database manager, dead-letter queue
└── config/       # Settings and table patterns

tests/
├── test_parsers/ # Parser unit tests (run by default and in CI)
├── performance/  # Parser performance checks
└── integration/  # Ingestion and persistence tests

scripts/          # One-off utilities for discovery and reprocessing
notebooks/        # Parser exploration
docs/             # Architecture diagram
```

---

## What This Project Demonstrates

- Designing ingestion pipelines for unreliable external data sources
- Isolating third-party parsing complexity behind stable interfaces
- Making explicit trade-offs between correctness, complexity, and performance
- Treating data quality and silent failures as system-level concerns

---

## Future Improvements

- Incremental ingestion and change detection
- Schema versioning and explicit data contracts
- Observability metrics for ingestion health and failure rates
- Integration into a larger orchestration framework (e.g., Airflow)

---

Built as a practical exercise in data ingestion, reliability, and system design for
decision-critical financial data.

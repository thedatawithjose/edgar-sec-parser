# EDGAR SEC Parser

A data ingestion and parsing system for transforming unstructured SEC EDGAR regulatory
filings (SGML / XBRL) into structured, queryable datasets for analytics and downstream
data pipelines.

This project focuses on correctness, reliability, and failure isolation when working
with heterogeneous financial documents where silent parsing errors can lead to
misleading or invalid conclusions.

---

## What it does

For each N-CSR / N-CSRS filing (mutual fund shareholder reports):

1. **Discover** the day's filings from the EDGAR daily index.
2. **Download** the full submission (`.txt`: SGML header + every document).
3. **Parse the header**: accession number, CIK, company, form, filing and period dates, SIC, state.
4. **Choose a tier by file size**, so large reports do not stall the pipeline:

   | Tier | Default size | What is extracted |
   |---|---|---|
   | standard | ≤ 10 MB | every data table, every text section, inline XBRL facts |
   | limited | 10–50 MB | key statements only (holdings, assets & liabilities, operations, changes in net assets, highlights, expenses), capped in size, plus XBRL facts |
   | minimal | 50–100 MB | headline figures from the text (NAV, net assets, expense ratio, turnover) |
   | dead letter | > 100 MB | not processed, recorded for review |

5. **Extract** from the main HTML report: tables are classified (schedule of investments, statements, highlights...) by the heading right before them and stored row by row with value types; inline XBRL facts are stored with their period and unit.
6. **Store** everything for one filing in a single transaction (PostgreSQL in production, SQLite for tests and local runs). Re-processing replaces the previous extraction.
7. **Handle failures** in a dead-letter queue: download errors, timeouts, memory and parsing errors are retried with exponential backoff (24h, 48h, 96h, max 192h, up to 5 attempts), each time with a lighter tier when needed.

---

## Quick start

Requires Python 3.11+.

```bash
git clone https://github.com/thedatawithjose/edgar-sec-parser.git
cd edgar-sec-parser
pip install -r requirements.txt pytest
cp .env.example .env    # then set DATABASE_URL and SEC_USER_AGENT

pytest                  # 74 tests: parsers, extraction, full pipeline, CLI
```

Process the bundled example submission, no network needed:

```bash
DATABASE_URL=sqlite:///edgar.db SEC_USER_AGENT="Your Name you@example.com" \
  python main.py --file tests/integration/fixtures/ncsr_submission.txt
```

Run against EDGAR (the SEC requires a real name and email in `SEC_USER_AGENT`):

```bash
python main.py --date 2024-07-31 --max-filings 5   # one day
python main.py --backfill 3                        # the last 3 days
python main.py --retry-dlq                         # retry failed filings that are due
python main.py --summary                           # today's metrics and DLQ status
```

Results are printed as JSON on stdout; logs go to stderr and `logs/`. The exit code is 1 if any filing failed.

---

## Data model

| Table | Content |
|---|---|
| `filings` | one row per filing: header fields, size, tier, status |
| `filing_documents` | every document of the submission; `is_primary` marks the main report |
| `ncsr_tables`, `ncsr_table_rows` | extracted tables and their cells in long format (`col_name`, `col_value`, `col_type`) |
| `ncsr_sections` | text between headings, classified (commentary, expenses, portfolio...) |
| `xbrl_facts` | inline XBRL facts with concept, value, unit, period and entity |
| `fund_metadata` | fund name and headline figures |
| `processing_results`, `processing_logs` | outcome and timing of each run |
| `dead_letter_queue` | failed filings with failure type, attempts and next retry |

Tables are created automatically on first run.

---

## Status and limits

- **Tested end to end** on an example submission (real SGML header, made-up report in EDGAR's inline XBRL layout), on SQLite and on PostgreSQL 16. CI runs both.
- **Not yet run against live EDGAR data from this repository's CI**: the network calls are faked in tests. The first real runs may surface layouts the extractors do not handle; failures land in the dead-letter queue rather than stopping the batch.
- Table classification is keyword-based on the heading before each table. Unrecognized tables are stored as `other`.
- Headline figures in `fund_metadata` come from text patterns and are a convenience; when a filing has inline XBRL, the facts in `xbrl_facts` are the authoritative values.
- Timeouts use `SIGALRM`: enforced on Linux/macOS in the main thread only.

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

```bash
pytest                                   # SQLite in memory
TEST_DATABASE_URL=postgresql+psycopg2://user:pass@localhost:5432/edgar_test pytest tests/integration
```

- Parser tests on real-format SGML headers and EDGAR inline XBRL, with the real libraries
- Unit tests for submission splitting, table classification, value types, discovery and timeouts
- End-to-end pipeline tests: download (faked), tiers, storage, re-processing, dead-letter retries and backoff, cleanup, CLI
- CI runs the suite on SQLite and the pipeline tests on PostgreSQL 16

---

## Project Structure
```
main.py           # command line: --date, --backfill, --file, --retry-dlq, --summary
sec_extractor/
├── core/         # TieredProcessor (pipeline), submission splitter, HTTP client, timeouts
├── parsers/      # SGML header and inline XBRL parsers
├── extractors/   # standard / limited / minimal tier extractors and shared HTML helpers
├── discovery/    # EDGAR daily index
├── storage/      # SQLAlchemy models, DatabaseManager, dead-letter queue
└── config/       # settings (environment variables) and table keywords

tests/
├── test_parsers/ # parser tests, including real-format SGML and inline XBRL
├── unit/         # submission splitting, table classification, discovery, timeouts
├── integration/  # full pipeline and CLI (SQLite by default, PostgreSQL with TEST_DATABASE_URL)
└── performance/  # standalone parser benchmark script

scripts/          # reprocess by CIK or date, list filings, process one submission URL
notebooks/        # parser exploration
docs/             # architecture diagram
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

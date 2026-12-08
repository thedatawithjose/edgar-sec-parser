"""
Shared HTML extraction helpers for the tier extractors.

Output formats match the storage layer (DatabaseManager.save_processing_result):
  table   -> {table_type, caption, table_html, row_count, column_count, rows}
  row     -> {row_index, col_name, col_value, col_type}
  section -> {section_name, section_type, text_clean, word_count}
"""
import logging
import re
import warnings
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup, Tag, XMLParsedAsHTMLWarning

from ..config.table_patterns import KEY_METRICS_PATTERNS, TABLE_TYPES

logger = logging.getLogger(__name__)

HEADING_TAGS = ["h1", "h2", "h3", "h4", "h5"]
CONTEXT_CHARS = 300  # how much text before a table is used to classify it
MAX_CELL_CHARS = 2000

_NUMBER_RE = re.compile(r"^\(?-?\$?\s?[\d,]+(\.\d+)?\)?$")
_DATE_RE = re.compile(r"^(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|[A-Za-z]+\.? \d{1,2}, \d{4})$")


_HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE)


def make_soup(html: str) -> BeautifulSoup:
    """Parse HTML and drop content a reader never sees (inline XBRL header, hidden blocks)."""
    with warnings.catch_warnings():
        # Inline XBRL reports start with an XML declaration; they are still HTML.
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all(["ix:header", "script", "style"]):
        tag.decompose()
    for tag in soup.find_all(style=_HIDDEN_STYLE_RE):
        tag.decompose()
    return soup


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def infer_value_type(value: str) -> str:
    text = value.strip()
    if not text:
        return "null"
    if text.endswith("%"):
        return "percentage"
    if "$" in text and _NUMBER_RE.match(text.replace(" ", "")):
        return "currency"
    if _NUMBER_RE.match(text.replace(" ", "")):
        return "number"
    if _DATE_RE.match(text):
        return "date"
    return "text"


def _context_before(table: Tag) -> Tuple[str, Optional[str]]:
    """Text right before the table (for classification) and its title.

    The title is the table's <caption>, else the closest heading before it,
    else the closest text block.
    """
    caption_tag = table.find("caption")
    caption = clean_text(caption_tag.get_text()) if caption_tag else ""
    if caption:
        return caption, caption[:512]

    pieces: List[str] = []
    title: Optional[str] = None
    length = 0
    for node in table.previous_elements:  # lazy walk backwards through the document
        if isinstance(node, Tag):
            if node.name == "table":
                break  # text before the previous table belongs to another context
            if title is None and node.name in HEADING_TAGS:
                title = clean_text(node.get_text()) or None
            continue
        if node.find_parent("table") is not None:
            break
        text = clean_text(str(node))
        if not text:
            continue
        pieces.append(text)
        length += len(text)
        if length >= CONTEXT_CHARS:
            break
    context = clean_text(" ".join(reversed(pieces)))[-CONTEXT_CHARS:]
    if title is None and pieces:
        title = pieces[0]
    return context, (title[:512] if title else None)


def classify_table(context: str, header_cells: List[str]) -> str:
    """Pick the table type whose keywords appear closest to the table."""
    context_lower = context.lower()
    best_type, best_pos = "other", -1
    for table_type, spec in TABLE_TYPES.items():
        for keyword in spec["keywords"]:
            pos = context_lower.rfind(keyword)
            if pos > best_pos:
                best_type, best_pos = table_type, pos
    if best_type != "other":
        return best_type

    headers = " ".join(header_cells).lower()
    for table_type, spec in sorted(TABLE_TYPES.items(), key=lambda kv: kv[1]["priority"]):
        if sum(1 for k in spec["column_keywords"] if k in headers) >= 2:
            return table_type
    return "other"


def table_priority(table_type: str) -> int:
    return TABLE_TYPES.get(table_type, {}).get("priority", 99)


def _table_grid(table: Tag) -> List[List[str]]:
    """Text of each cell, row by row, honouring colspan so columns line up."""
    grid: List[List[str]] = []
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue  # rows of a nested table
        row: List[str] = []
        for cell in tr.find_all(["td", "th"], recursive=False):
            text = clean_text(cell.get_text(" "))[:MAX_CELL_CHARS]
            try:
                span = max(1, min(int(cell.get("colspan", 1)), 50))
            except (TypeError, ValueError):
                span = 1
            row.append(text)
            row.extend([""] * (span - 1))
        if any(row):
            grid.append(row)
    return grid


def parse_table(table: Tag, max_rows: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Normalize one <table> into long format (one record per non-empty cell)."""
    grid = _table_grid(table)
    if len(grid) < 2:
        return None  # layout tables with a single row carry no data
    header = grid[0]
    body = grid[1:]
    if max_rows is not None:
        body = body[:max_rows]
    width = max(len(r) for r in grid)
    col_names = [
        (header[i] if i < len(header) and header[i] else f"col_{i}")[:256] for i in range(width)
    ]

    rows: List[Dict[str, Any]] = []
    for row_index, row in enumerate(body):
        for col_index, value in enumerate(row):
            if not value:
                continue
            rows.append(
                {
                    "row_index": row_index,
                    "col_name": col_names[col_index],
                    "col_value": value,
                    "col_type": infer_value_type(value),
                }
            )
    if not rows:
        return None

    context, title = _context_before(table)
    return {
        "table_type": classify_table(context, header),
        "caption": title,
        "table_html": str(table),
        "row_count": len(body),
        "column_count": width,
        "rows": rows,
    }


def extract_tables(
    soup: BeautifulSoup,
    max_priority: Optional[int] = None,
    max_tables: Optional[int] = None,
    max_rows: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Top-level data tables, optionally only the most important types."""
    tables: List[Dict[str, Any]] = []
    for table in soup.find_all("table"):
        if table.find_parent("table") is not None:
            continue
        parsed = parse_table(table, max_rows=max_rows)
        if parsed is None:
            continue
        if max_priority is not None and table_priority(parsed["table_type"]) > max_priority:
            continue
        tables.append(parsed)
    if max_tables is not None and len(tables) > max_tables:
        tables = sorted(tables, key=lambda t: table_priority(t["table_type"]))[:max_tables]
    return tables


def classify_section(name: str) -> str:
    lower = name.lower()
    for words, section_type in (
        (("portfolio", "holding", "investment"), "portfolio"),
        (("performance", "return", "yield"), "performance"),
        (("expense", "fee", "cost"), "expenses"),
        (("risk",), "risk_factors"),
        (("financial", "statement", "assets", "operations"), "financials"),
        (("management", "discussion", "letter"), "commentary"),
    ):
        if any(w in lower for w in words):
            return section_type
    return "other"


def extract_sections(soup: BeautifulSoup, max_sections: Optional[int] = None) -> List[Dict[str, Any]]:
    """Text between consecutive headings, excluding table contents."""
    sections: List[Dict[str, Any]] = []
    for heading in soup.find_all(HEADING_TAGS):
        name = clean_text(heading.get_text())
        if not name:
            continue
        parts: List[str] = []
        for sibling in heading.find_next_siblings():
            if sibling.name in HEADING_TAGS:
                break
            if sibling.name == "table":
                continue
            text = clean_text(sibling.get_text(" "))
            if text:
                parts.append(text)
        text_clean = " ".join(parts)
        if text_clean:
            sections.append(
                {
                    "section_name": name[:256],
                    "section_type": classify_section(name),
                    "text_clean": text_clean,
                    "word_count": len(text_clean.split()),
                }
            )
        if max_sections is not None and len(sections) >= max_sections:
            break
    return sections


def extract_fund_name(soup: BeautifulSoup) -> Optional[str]:
    for tag in soup.find_all(["title"] + HEADING_TAGS):
        text = clean_text(tag.get_text())
        if any(w in text.lower() for w in ("fund", "trust", "portfolio")):
            return text[:512]
    return None


def extract_key_metrics(text: str) -> Dict[str, str]:
    """Regex search for headline figures in plain text (first matching pattern wins).

    A heuristic: inline XBRL facts, when present, are the authoritative values.
    """
    metrics: Dict[str, str] = {}
    for name, patterns in KEY_METRICS_PATTERNS.items():
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                metrics[name] = match.group(1).replace(",", "")
                break
    return metrics

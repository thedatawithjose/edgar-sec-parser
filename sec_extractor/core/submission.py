"""
Split an EDGAR full submission (.txt) into its documents.

A submission is an SGML header followed by one <DOCUMENT> block per file:

    <DOCUMENT>
    <TYPE>N-CSR
    <SEQUENCE>1
    <FILENAME>report.htm
    <DESCRIPTION>Annual report
    <TEXT>
    ...file content...
    </TEXT>
    </DOCUMENT>

Content that has no <DOCUMENT> blocks (a bare HTML file) is treated as a
single primary document.
"""
import re
from typing import Any, Dict, List, Optional

_DOCUMENT_RE = re.compile(r"<DOCUMENT>(.*?)</DOCUMENT>", re.IGNORECASE | re.DOTALL)
_TEXT_RE = re.compile(r"<TEXT>(.*?)</TEXT>", re.IGNORECASE | re.DOTALL)
_FIELD_RE = {
    field: re.compile(rf"^<{field}>\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
    for field in ("TYPE", "SEQUENCE", "FILENAME", "DESCRIPTION")
}
_HTML_RE = re.compile(r"<html|<body|<table", re.IGNORECASE)


def _strip_wrappers(text: str) -> str:
    """EDGAR wraps some documents in <XBRL> or <XML> tags inside <TEXT>."""
    stripped = text.strip()
    for tag in ("XBRL", "XML"):
        if stripped.upper().startswith(f"<{tag}>") and stripped.upper().endswith(f"</{tag}>"):
            stripped = stripped[len(tag) + 2 : -(len(tag) + 3)].strip()
    return stripped


def split_submission(content: str) -> List[Dict[str, Any]]:
    """Return the documents of a submission in order of appearance."""
    blocks = _DOCUMENT_RE.findall(content)
    if not blocks:
        return [
            {
                "type": None,
                "sequence": 1,
                "filename": None,
                "description": None,
                "text": content,
                "size_bytes": len(content.encode("utf-8")),
                "is_html": bool(_HTML_RE.search(content)),
            }
        ]

    documents: List[Dict[str, Any]] = []
    for block in blocks:
        header_part = block.split("<TEXT>", 1)[0] if "<TEXT>" in block else block
        fields = {
            name.lower(): (match.group(1) if (match := regex.search(header_part)) else None)
            for name, regex in _FIELD_RE.items()
        }
        text_match = _TEXT_RE.search(block)
        text = _strip_wrappers(text_match.group(1)) if text_match else ""
        documents.append(
            {
                "type": fields["type"],
                "sequence": fields["sequence"],
                "filename": fields["filename"],
                "description": fields["description"],
                "text": text,
                "size_bytes": len(text.encode("utf-8")),
                "is_html": bool(_HTML_RE.search(text[:5000])),
            }
        )
    return documents


def primary_document(documents: List[Dict[str, Any]], form_type: Optional[str]) -> Optional[Dict[str, Any]]:
    """The main report: the HTML document whose type matches the form, else the first HTML one."""
    html_docs = [d for d in documents if d["is_html"]]
    if form_type:
        for doc in html_docs:
            if (doc["type"] or "").upper() == form_type.upper():
                return doc
    for doc in html_docs:
        if (doc["type"] or "").upper().startswith("N-CSR"):
            return doc
    return html_docs[0] if html_docs else None

"""
Keywords that identify the main tables of an N-CSR shareholder report.

A table is classified by the text right before it (heading or caption) and,
as a fallback, by its column headers. Priority 1 is the most important.
"""

TABLE_TYPES = {
    "portfolio_holdings": {
        "priority": 1,
        "description": "Schedule of Investments",
        "keywords": ["schedule of investments", "portfolio of investments", "portfolio holdings",
                     "investments in securities"],
        "column_keywords": ["security", "principal amount", "market value", "fair value", "shares"],
    },
    "assets_liabilities": {
        "priority": 2,
        "description": "Statement of Assets and Liabilities",
        "keywords": ["statement of assets and liabilities", "assets and liabilities"],
        "column_keywords": [],
    },
    "operations": {
        "priority": 3,
        "description": "Statement of Operations",
        "keywords": ["statement of operations"],
        "column_keywords": [],
    },
    "changes_in_net_assets": {
        "priority": 4,
        "description": "Statement of Changes in Net Assets",
        "keywords": ["statement of changes in net assets", "changes in net assets"],
        "column_keywords": [],
    },
    "financial_highlights": {
        "priority": 5,
        "description": "Financial Highlights",
        "keywords": ["financial highlights", "per share data", "selected per share"],
        "column_keywords": [],
    },
    "expenses": {
        "priority": 6,
        "description": "Expense Example and Ratios",
        "keywords": ["expense example", "fees and expenses", "expense ratio", "costs of investing"],
        "column_keywords": ["expense ratio", "expenses paid"],
    },
    "performance": {
        "priority": 7,
        "description": "Performance Data",
        "keywords": ["average annual total return", "performance", "total return"],
        "column_keywords": ["1 year", "5 years", "10 years", "since inception"],
    },
    "portfolio_composition": {
        "priority": 8,
        "description": "Portfolio Composition",
        "keywords": ["portfolio composition", "asset allocation", "sector allocation",
                     "holdings by", "top holdings", "largest holdings"],
        "column_keywords": [],
    },
    "accountant_fees": {
        "priority": 9,
        "description": "Principal Accountant Fees",
        "keywords": ["audit fees", "accountant fees", "principal accountant"],
        "column_keywords": [],
    },
}

# Tables with priority up to this value are extracted by the "limited" tier.
LIMITED_TIER_MAX_PRIORITY = 6

# Key figures read straight from the document text by the extractors.
# Patterns are tried in order; the first match wins. This is a heuristic:
# inline XBRL facts, when the filing has them, are the authoritative values.
KEY_METRICS_PATTERNS = {
    "nav_per_share": [
        r"net\s+asset\s+value[^$\d]{0,30}end\s+of\s+(?:year|period)[^$\d]{0,40}\$\s?([\d,]+\.\d+)",
        r"net\s+asset\s+value[^$\d]{0,80}\$\s?([\d,]+\.\d+)",
    ],
    "total_net_assets": [r"total\s+net\s+assets[^$\d]{0,80}\$\s?([\d,]+(?:\.\d+)?)"],
    "expense_ratio": [r"expense\s+ratio[^%\d]{0,80}([\d]+\.?\d*)\s?%"],
    "portfolio_turnover": [r"portfolio\s+turnover(?:\s+rate)?[^%\d]{0,80}([\d]+\.?\d*)\s?%"],
}

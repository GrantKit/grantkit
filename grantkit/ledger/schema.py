"""SQLite schema, exact integer-cent money helpers, and dataclasses.

The grant ledger stores every monetary value as exact integer cents so
reconciliation, allocation caps, MTDC bases, and Beancount double-entry
postings never suffer floating-point drift.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

MoneyInput = int | float | Decimal | str

_CURRENCY_PREFIX_RE = re.compile(r"^[A-Za-z]{3}\s+")
_CURRENCY_SYMBOLS = "$£€¥"
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


class LedgerError(Exception):
    """Raised when ledger inputs, configuration, or database state fail."""


def dollars_to_cents(value: MoneyInput) -> int:
    """Convert a dollar amount to exact integer cents (ROUND_HALF_UP).

    Accepts ``int``, ``float``, ``Decimal``, or formatted strings such as
    ``"$1,234.56"``, ``"(450.00)"``, or ``"-12.5"``. Rejects booleans,
    empty strings, NaN, and infinities.
    """
    if isinstance(value, bool):
        raise LedgerError("Monetary value cannot be a boolean.")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise LedgerError("Monetary value must be finite.")
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        dec = Decimal(str(value))
        if not dec.is_finite():
            raise LedgerError("Monetary value must be finite.")
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise LedgerError("Monetary value cannot be empty.")
        negative = False
        if raw.startswith("(") and raw.endswith(")"):
            negative = True
            raw = raw[1:-1].strip()
        if raw.startswith("-"):
            negative = not negative
            raw = raw[1:].strip()
        elif raw.startswith("+"):
            raw = raw[1:].strip()
        raw = _CURRENCY_PREFIX_RE.sub("", raw).strip()
        raw = raw.lstrip(_CURRENCY_SYMBOLS).strip()
        if raw.startswith("-"):
            negative = not negative
            raw = raw[1:].strip()
        raw = raw.replace(",", "")
        if not raw:
            raise LedgerError(f"Invalid monetary value: {value!r}")
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise LedgerError(f"Invalid monetary value: {value!r}") from exc
        if not dec.is_finite():
            raise LedgerError(f"Monetary value must be finite: {value!r}")
        if negative:
            dec = -dec
    else:
        raise LedgerError(
            f"Unsupported monetary value type: {type(value).__name__}"
        )

    cents = (dec * Decimal("100")).to_integral_value(rounding=ROUND_HALF_UP)
    return int(cents)


def cents_to_dollars(cents: int) -> str:
    """Format integer cents as a fixed 2-decimal dollar string (no commas)."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise LedgerError("Cents value must be an integer.")
    amount = (Decimal(cents) / Decimal("100")).quantize(Decimal("0.01"))
    return f"{amount:.2f}"


def format_dollars(cents: int, *, currency: str = "USD") -> str:
    """Format integer cents for human-readable tables and messages."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise LedgerError("Cents value must be an integer.")
    sign = "-" if cents < 0 else ""
    abs_amount = (Decimal(abs(cents)) / Decimal("100")).quantize(
        Decimal("0.01")
    )
    prefix = "$" if currency.upper() == "USD" else f"{currency.upper()} "
    return f"{sign}{prefix}{abs_amount:,.2f}"


def percent_of_cents(numerator: int, denominator: int) -> float:
    """Compute percentage (0..100+) rounded half-up to 2 decimal places."""
    if denominator == 0:
        return 0.0
    pct = (
        Decimal(numerator) * Decimal("100") / Decimal(denominator)
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(pct)


@dataclass(frozen=True)
class GrantBudgetLine:
    """An optional approved budget line on a grant."""

    grant_id: str
    budget_line: str
    budgeted_cents: int
    variance_warn_pct: Optional[int] = None
    mtdc_excluded: bool = False
    note: str = ""


@dataclass(frozen=True)
class GrantSpec:
    """Metadata and ceiling terms for one grant award."""

    grant_id: str
    name: str
    funder: str = ""
    fund: str = "general"
    start_date: str = ""
    end_date: str = ""
    award_cents: int = 0
    indirect_rate_bps: int = 0
    indirect_base: str = "mtdc"
    pre_award_days: int = 0
    liquidation_days: int = 0
    auto_indirect: bool = False
    status: str = "active"
    currency: str = "USD"


@dataclass(frozen=True)
class TransactionRow:
    """A single imported ledger transaction (cash or non-cash accrual)."""

    tx_id: str
    source: str
    fund: str = "general"
    period: str = ""
    service_date: str = ""
    service_month: str = ""
    paid_date: str = ""
    status: str = "PAID"
    tx_type: str = "expense"
    account: str = ""
    payee: str = ""
    description: str = ""
    cost_cents: int = 0
    is_direct_cash: int = 1
    currency: str = "USD"
    metadata_json: str = "{}"


@dataclass(frozen=True)
class AllocationRow:
    """One grant allocation against a transaction in a named scenario."""

    tx_id: str
    grant_id: str
    scenario: str = "default"
    budget_line: str = ""
    amount_cents: int = 0
    tier: str = "direct"
    mtdc_excluded: bool = False
    rule_cite: str = ""
    window_exception: str = ""
    fund_exception: str = ""
    note: str = ""
    alloc_id: Optional[int] = None


@dataclass(frozen=True)
class SourceTieout:
    """Reconciliation record for one imported source file."""

    source_name: str
    expected_cents: int
    ingested_cents: int
    diff_cents: int
    row_count: int
    status: str
    source_sha256: str = ""
    source_path: str = ""


@dataclass(frozen=True)
class ExcludedTransaction:
    """An auditable duplicate exclusion record."""

    tx_id: str
    duplicate_of: str = ""
    reason: str = ""


SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS grants (
    grant_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    funder TEXT NOT NULL DEFAULT '',
    fund TEXT NOT NULL DEFAULT 'general',
    start_date TEXT NOT NULL DEFAULT '',
    end_date TEXT NOT NULL DEFAULT '',
    award_cents INTEGER NOT NULL DEFAULT 0,
    indirect_rate_bps INTEGER NOT NULL DEFAULT 0,
    indirect_base TEXT NOT NULL DEFAULT 'mtdc',
    pre_award_days INTEGER NOT NULL DEFAULT 0,
    liquidation_days INTEGER NOT NULL DEFAULT 0,
    auto_indirect INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    currency TEXT NOT NULL DEFAULT 'USD'
);

CREATE TABLE IF NOT EXISTS grant_budget_lines (
    grant_id TEXT NOT NULL REFERENCES grants(grant_id) ON DELETE CASCADE,
    budget_line TEXT NOT NULL COLLATE NOCASE,
    budgeted_cents INTEGER NOT NULL DEFAULT 0,
    variance_warn_pct INTEGER DEFAULT NULL,
    mtdc_excluded INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (grant_id, budget_line)
);

CREATE TABLE IF NOT EXISTS transactions (
    tx_id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT '',
    fund TEXT NOT NULL DEFAULT 'general',
    period TEXT NOT NULL DEFAULT '',
    service_date TEXT NOT NULL DEFAULT '',
    service_month TEXT NOT NULL DEFAULT '',
    paid_date TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PAID',
    tx_type TEXT NOT NULL DEFAULT 'expense',
    account TEXT NOT NULL DEFAULT '',
    payee TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    cost_cents INTEGER NOT NULL DEFAULT 0,
    is_direct_cash INTEGER NOT NULL DEFAULT 1,
    currency TEXT NOT NULL DEFAULT 'USD',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS allocations (
    alloc_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_id TEXT NOT NULL REFERENCES transactions(tx_id) ON DELETE CASCADE,
    grant_id TEXT NOT NULL REFERENCES grants(grant_id) ON DELETE CASCADE,
    scenario TEXT NOT NULL DEFAULT 'default',
    budget_line TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL,
    tier TEXT NOT NULL DEFAULT 'direct',
    mtdc_excluded INTEGER NOT NULL DEFAULT 0,
    rule_cite TEXT NOT NULL DEFAULT '',
    window_exception TEXT NOT NULL DEFAULT '',
    fund_exception TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS source_tieouts (
    source_name TEXT PRIMARY KEY,
    expected_cents INTEGER NOT NULL,
    ingested_cents INTEGER NOT NULL,
    diff_cents INTEGER NOT NULL,
    row_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    source_sha256 TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS excluded_transactions (
    tx_id TEXT PRIMARY KEY REFERENCES transactions(tx_id) ON DELETE CASCADE,
    duplicate_of TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_allocations_tx_scenario
    ON allocations(tx_id, scenario);
CREATE INDEX IF NOT EXISTS idx_allocations_grant_scenario
    ON allocations(grant_id, scenario);
CREATE INDEX IF NOT EXISTS idx_transactions_payee_month
    ON transactions(payee, service_month);
CREATE INDEX IF NOT EXISTS idx_transactions_source
    ON transactions(source);

CREATE VIEW IF NOT EXISTS v_tx_alloc_by_scenario AS
SELECT
    tx_id,
    scenario,
    SUM(amount_cents) AS allocated_cents
FROM allocations
GROUP BY tx_id, scenario;

CREATE VIEW IF NOT EXISTS v_overallocated_transactions AS
SELECT
    a.tx_id,
    a.scenario,
    t.payee,
    t.service_date,
    t.cost_cents,
    a.allocated_cents,
    (a.allocated_cents - t.cost_cents) AS excess_cents
FROM v_tx_alloc_by_scenario a
JOIN transactions t ON t.tx_id = a.tx_id
WHERE t.cost_cents > 0
  AND a.allocated_cents > t.cost_cents;

CREATE VIEW IF NOT EXISTS v_person_month_audit AS
WITH payroll_runs AS (
    SELECT
        payee,
        service_month,
        SUM(cost_cents) AS payroll_cents
    FROM transactions
    WHERE lower(tx_type) IN ('payroll', 'payroll_w2', 'payroll_1099')
      AND cost_cents > 0
      AND payee != ''
      AND service_month != ''
      AND tx_id NOT IN (SELECT tx_id FROM excluded_transactions)
    GROUP BY payee, service_month
),
scenarios AS (
    SELECT DISTINCT scenario FROM allocations
),
alloc_runs AS (
    SELECT
        t.payee,
        t.service_month,
        a.scenario,
        SUM(a.amount_cents) AS allocated_cents
    FROM allocations a
    JOIN transactions t ON t.tx_id = a.tx_id
    WHERE lower(t.tx_type) IN ('payroll', 'payroll_w2', 'payroll_1099')
      AND t.cost_cents > 0
      AND t.tx_id NOT IN (SELECT tx_id FROM excluded_transactions)
    GROUP BY t.payee, t.service_month, a.scenario
)
SELECT
    p.payee,
    p.service_month,
    s.scenario,
    p.payroll_cents,
    COALESCE(a.allocated_cents, 0) AS allocated_cents,
    ROUND(COALESCE(a.allocated_cents, 0) * 100.0 / p.payroll_cents, 2)
        AS pct_allocated
FROM payroll_runs p
CROSS JOIN scenarios s
LEFT JOIN alloc_runs a
    ON a.payee = p.payee
   AND a.service_month = p.service_month
   AND a.scenario = s.scenario;

CREATE VIEW IF NOT EXISTS v_grant_burn AS
WITH scenarios AS (
    SELECT DISTINCT scenario FROM allocations
    UNION
    SELECT 'default' WHERE NOT EXISTS (SELECT 1 FROM allocations)
),
grant_allocs AS (
    SELECT
        a.grant_id,
        a.scenario,
        SUM(
            CASE
                WHEN lower(a.tier) = 'indirect'
                  OR lower(a.budget_line) LIKE 'indirect%'
                THEN 0
                ELSE a.amount_cents
            END
        ) AS direct_cents,
        SUM(
            CASE
                WHEN lower(a.tier) = 'indirect'
                  OR lower(a.budget_line) LIKE 'indirect%'
                THEN a.amount_cents
                ELSE 0
            END
        ) AS indirect_cents,
        SUM(
            CASE
                WHEN (
                    lower(a.tier) != 'indirect'
                    AND lower(a.budget_line) NOT LIKE 'indirect%'
                )
                AND (
                    a.mtdc_excluded = 1
                    OR COALESCE(gbl.mtdc_excluded, 0) = 1
                )
                THEN a.amount_cents
                ELSE 0
            END
        ) AS mtdc_excluded_cents,
        SUM(a.amount_cents) AS total_allocated_cents
    FROM allocations a
    LEFT JOIN grant_budget_lines gbl
        ON gbl.grant_id = a.grant_id
       AND gbl.budget_line = a.budget_line
    GROUP BY a.grant_id, a.scenario
)
SELECT
    g.grant_id,
    g.name,
    s.scenario,
    g.award_cents,
    COALESCE(a.direct_cents, 0) AS direct_cents,
    COALESCE(a.indirect_cents, 0) AS indirect_cents,
    COALESCE(a.total_allocated_cents, 0) AS total_allocated_cents,
    (g.award_cents - COALESCE(a.total_allocated_cents, 0))
        AS remaining_cents,
    COALESCE(a.mtdc_excluded_cents, 0) AS mtdc_excluded_cents,
    MAX(
        COALESCE(a.direct_cents, 0) - COALESCE(a.mtdc_excluded_cents, 0),
        0
    ) AS mtdc_base_cents
FROM grants g
CROSS JOIN scenarios s
LEFT JOIN grant_allocs a
    ON a.grant_id = g.grant_id
   AND a.scenario = s.scenario;

CREATE VIEW IF NOT EXISTS v_unassigned_summary AS
WITH scenarios AS (
    SELECT DISTINCT scenario FROM allocations
    UNION
    SELECT 'default' WHERE NOT EXISTS (SELECT 1 FROM allocations)
)
SELECT
    s.scenario,
    t.fund,
    t.period,
    t.tx_type,
    COUNT(*) AS tx_count,
    SUM(t.cost_cents) AS total_cost_cents,
    SUM(COALESCE(a.allocated_cents, 0)) AS allocated_cents,
    SUM(t.cost_cents - COALESCE(a.allocated_cents, 0)) AS unassigned_cents
FROM transactions t
CROSS JOIN scenarios s
LEFT JOIN v_tx_alloc_by_scenario a
    ON a.tx_id = t.tx_id
   AND a.scenario = s.scenario
WHERE t.is_direct_cash = 1
  AND t.tx_id NOT IN (SELECT tx_id FROM excluded_transactions)
GROUP BY s.scenario, t.fund, t.period, t.tx_type;
"""


def init_db(
    db_path: Path | str, *, private: bool = False
) -> sqlite3.Connection:
    """Create or open a ledger SQLite database and apply the canonical DDL.

    When ``private=True`` and ``db_path`` is a filesystem path, the file is
    created and restricted to mode ``0o600``.
    """
    is_memory = str(db_path) == ":memory:"
    if not is_memory:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if private and not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        conn = sqlite3.connect(path)
        if private:
            os.chmod(path, 0o600)
    else:
        conn = sqlite3.connect(":memory:")

    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(SCHEMA_DDL)
    conn.commit()
    return conn


def open_db(db_path: Path | str) -> sqlite3.Connection:
    """Open an existing ledger database (canonical or legacy schema)."""
    if str(db_path) != ":memory:":
        path = Path(db_path)
        if not path.exists():
            raise LedgerError(
                f"Ledger database not found: {path}. "
                "Run 'grantkit ledger init' or 'grantkit ledger build' first."
            )
        conn = sqlite3.connect(path)
    else:
        conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return True if a table or view named ``table_name`` exists."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type IN ('table', 'view') AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    """Return the set of column names for ``table_name``."""
    if not has_table(conn, table_name):
        return set()
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(row["name"]) for row in rows}


def has_column(
    conn: sqlite3.Connection, table_name: str, column_name: str
) -> bool:
    """Return True if ``column_name`` exists on ``table_name``."""
    return column_name in table_columns(conn, table_name)


def get_account_column(conn: sqlite3.Connection) -> str:
    """Resolve canonical ``account`` or legacy ``qb_account`` column name."""
    cols = table_columns(conn, "transactions")
    if "account" in cols:
        return "account"
    if "qb_account" in cols:
        return "qb_account"
    return "account"


def query_unassigned_for_scenario(
    conn: sqlite3.Connection, scenario: str = "default"
) -> list[sqlite3.Row]:
    """Summarize direct-cash cost, allocated, and unassigned for one scenario.

    Works for any scenario name, even when no allocations exist for that
    scenario yet, and tolerates legacy databases without
    ``excluded_transactions``.
    """
    exclude_clause = (
        "AND t.tx_id NOT IN (SELECT tx_id FROM excluded_transactions)"
        if has_table(conn, "excluded_transactions")
        else ""
    )
    sql = f"""
    WITH tx_alloc AS (
        SELECT tx_id, SUM(amount_cents) AS allocated_cents
        FROM allocations
        WHERE scenario = ?
        GROUP BY tx_id
    )
    SELECT
        ? AS scenario,
        t.fund,
        t.period,
        t.tx_type,
        COUNT(*) AS tx_count,
        SUM(t.cost_cents) AS total_cost_cents,
        SUM(COALESCE(a.allocated_cents, 0)) AS allocated_cents,
        SUM(t.cost_cents - COALESCE(a.allocated_cents, 0)) AS unassigned_cents
    FROM transactions t
    LEFT JOIN tx_alloc a ON a.tx_id = t.tx_id
    WHERE t.is_direct_cash = 1
      {exclude_clause}
    GROUP BY t.fund, t.period, t.tx_type
    ORDER BY t.fund, t.period, t.tx_type
    """
    return conn.execute(sql, (scenario, scenario)).fetchall()

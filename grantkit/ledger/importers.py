"""Importers and declarative YAML compiler for the GrantKit grant ledger.

Supports:
* Grant definitions from YAML (including optional ``budget_lines``,
  ``liquidation_days``, and ``auto_indirect``).
* Transaction CSV imports with 4 built-in presets (``canonical``,
  ``quickbooks``, ``rippling``, ``opencollective``) and SHA-256 source
  provenance + cent-exact tie-out verification.
* Allocation imports from YAML or CSV (exact cents, dollar amounts,
  percentages of transaction cost, explicit indirect rows, and
  ``auto_indirect`` calculation respecting MTDC exclusions).
* Auditable duplicate exclusions (``dedup`` / ``excluded_transactions``).
* Atomic declarative builds via ``ledger.yaml``.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import yaml  # type: ignore[import-untyped]

from ..core.checks import CheckResult
from .checks import check_ledger, compute_grant_indirect_base
from .schema import (
    GrantBudgetLine,
    GrantSpec,
    LedgerError,
    SourceTieout,
    TransactionRow,
    dollars_to_cents,
    has_table,
    init_db,
)

VALID_PRESETS = ("canonical", "quickbooks", "rippling", "opencollective")
VALID_ALLOCATION_TIERS = frozenset({"direct", "indirect"})
_INDIRECT_LINE_ALIASES = frozenset(
    {
        "indirect",
        "indirect costs",
        "f&a",
        "overhead",
        "facilities and administrative",
    }
)
_QBO_DATE_HEADERS = frozenset({"date", "transaction date", "txn date"})
_QBO_DATA_HEADERS = frozenset(
    {
        "transaction type",
        "type",
        "name",
        "payee",
        "vendor",
        "amount",
        "debit",
        "credit",
        "account",
        "split",
    }
)
_OC_INFLOW_KINDS = frozenset(
    {
        "CONTRIBUTION",
        "ADDED_FUNDS",
        "HOST_FEE_SHARE",
        "PAYMENT_PROCESSOR_COVER",
    }
)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")
_PERIOD_SPLIT_RE = re.compile(r"\s+(?:-|–|—|to)\s+|\.\.")
_ISO_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_AUTO_INDIRECT_NOTE = "auto_indirect"


def _slugify(raw: str) -> str:
    slug = _SLUG_RE.sub("-", raw.strip().lower()).strip("-")
    return slug or "src"


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off"):
        return False
    raise LedgerError(f"Invalid boolean value: {value!r}")


def _parse_date(value: Any, *, field_name: str = "date") -> str:
    """Parse ISO, US slash, or timestamp strings to canonical YYYY-MM-DD."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value).strip()
    if not raw:
        return ""
    match = _ISO_PREFIX_RE.match(raw)
    if match:
        iso_part = match.group(1)
        try:
            return date.fromisoformat(iso_part).isoformat()
        except ValueError as exc:
            raise LedgerError(f"Invalid {field_name}: {value!r}") from exc
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    raise LedgerError(f"Invalid {field_name} (expected YYYY-MM-DD): {value!r}")


def _parse_strict_iso_date(value: Any, *, field_name: str) -> str:
    """Validate YYYY-MM-DD (or PyYAML date object) for grant definitions."""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise LedgerError(
            f"Invalid {field_name} {value!r}: expected YYYY-MM-DD."
        )
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise LedgerError(
            f"Invalid {field_name} {value!r}: expected valid calendar date."
        ) from exc


def _parse_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool):
        raise LedgerError(f"{field_name} cannot be a boolean.")
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise LedgerError(
            f"Invalid integer for {field_name}: {value!r}"
        ) from exc


def _parse_non_negative_int(value: Any, *, field_name: str) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise LedgerError(f"{field_name} cannot be a boolean.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise LedgerError(
            f"Invalid integer for {field_name}: {value!r}"
        ) from exc
    if parsed < 0:
        raise LedgerError(f"{field_name} must be >= 0 (got {parsed}).")
    return parsed


def _parse_indirect_rate_bps(entry: dict[str, Any]) -> int:
    if entry.get("indirect_rate_bps") is not None:
        bps = _parse_non_negative_int(
            entry["indirect_rate_bps"], field_name="indirect_rate_bps"
        )
    elif entry.get("indirect_rate") is not None:
        raw = entry["indirect_rate"]
        if isinstance(raw, bool):
            raise LedgerError("indirect_rate cannot be a boolean.")
        text = str(raw).strip()
        is_pct = text.endswith("%")
        if is_pct:
            text = text[:-1].strip()
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise LedgerError(f"Invalid indirect_rate: {raw!r}") from exc
        if not dec.is_finite() or dec < 0:
            raise LedgerError(
                f"indirect_rate must be finite and >= 0 (got {raw!r})."
            )
        multiplier = Decimal("100") if is_pct else Decimal("10000")
        bps = int((dec * multiplier).to_integral_value(rounding=ROUND_HALF_UP))
    else:
        bps = 0

    if bps > 10000:
        raise LedgerError(
            f"indirect_rate_bps cannot exceed 10000 (100%); got {bps}."
        )
    return bps


def _parse_grant_budget_lines(
    grant_id: str, raw_lines: Any
) -> list[GrantBudgetLine]:
    if raw_lines is None:
        return []
    entries: list[tuple[str, Any]] = []
    if isinstance(raw_lines, dict):
        for line_name, spec in raw_lines.items():
            entries.append((str(line_name), spec))
    elif isinstance(raw_lines, list):
        for idx, item in enumerate(raw_lines):
            if not isinstance(item, dict):
                raise LedgerError(
                    f"Grant '{grant_id}' budget_lines[{idx}] must be a "
                    "mapping."
                )
            line_name = (
                item.get("budget_line")
                or item.get("name")
                or item.get("line")
                or ""
            )
            entries.append((str(line_name), item))
    else:
        raise LedgerError(
            f"Grant '{grant_id}' budget_lines must be a mapping or list."
        )

    seen_lower: set[str] = set()
    parsed: list[GrantBudgetLine] = []
    for raw_name, spec in entries:
        line_name = raw_name.strip()
        if not line_name:
            raise LedgerError(
                f"Grant '{grant_id}' has a budget line with an empty name."
            )
        key = line_name.lower()
        if key in seen_lower:
            raise LedgerError(
                f"Grant '{grant_id}' defines duplicate budget line "
                f"'{line_name}'."
            )
        seen_lower.add(key)

        if isinstance(spec, dict):
            if spec.get("budgeted_cents") is not None:
                budgeted_cents = _parse_non_negative_int(
                    spec["budgeted_cents"], field_name="budgeted_cents"
                )
            else:
                amt_raw = (
                    spec.get("budget")
                    if spec.get("budget") is not None
                    else (
                        spec.get("budgeted")
                        if spec.get("budgeted") is not None
                        else spec.get("amount")
                    )
                )
                if amt_raw is None:
                    raise LedgerError(
                        f"Grant '{grant_id}' budget line '{line_name}' "
                        "requires 'budget' or 'budgeted_cents'."
                    )
                budgeted_cents = dollars_to_cents(amt_raw)
                if budgeted_cents < 0:
                    raise LedgerError(
                        f"Grant '{grant_id}' budget line '{line_name}' "
                        "budget must be >= 0."
                    )
            warn_raw = spec.get("variance_warn_pct")
            warn_pct = (
                None
                if warn_raw is None or warn_raw == ""
                else _parse_non_negative_int(
                    warn_raw, field_name="variance_warn_pct"
                )
            )
            mtdc_excl = _parse_bool(spec.get("mtdc_excluded"), default=False)
            note = str(spec.get("note", "") or "")
        else:
            budgeted_cents = dollars_to_cents(spec)
            if budgeted_cents < 0:
                raise LedgerError(
                    f"Grant '{grant_id}' budget line '{line_name}' "
                    "budget must be >= 0."
                )
            warn_pct = None
            mtdc_excl = False
            note = ""

        parsed.append(
            GrantBudgetLine(
                grant_id=grant_id,
                budget_line=line_name,
                budgeted_cents=budgeted_cents,
                variance_warn_pct=warn_pct,
                mtdc_excluded=mtdc_excl,
                note=note,
            )
        )
    return parsed


def _load_yaml_file(path: Path) -> Any:
    if not path.exists():
        raise LedgerError(f"YAML file not found: {path}")
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise LedgerError(f"Could not parse YAML file {path}: {exc}") from exc


def import_grants_data(conn: sqlite3.Connection, raw: Any) -> int:
    """Import grant definitions from an already-parsed YAML structure."""
    if isinstance(raw, dict):
        grants_list = raw.get("grants")
        if grants_list is None:
            raise LedgerError("Grants YAML must contain a 'grants' list.")
    elif isinstance(raw, list):
        grants_list = raw
    else:
        raise LedgerError(
            "Grants YAML must be a mapping with 'grants:' or a list."
        )
    if not isinstance(grants_list, list):
        raise LedgerError("'grants' must be a list of grant definitions.")

    count = 0
    for idx, entry in enumerate(grants_list):
        if not isinstance(entry, dict):
            raise LedgerError(f"grants[{idx}] must be a mapping.")
        grant_id = str(entry.get("grant_id") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not grant_id:
            raise LedgerError(f"grants[{idx}] is missing 'grant_id'.")
        if not name:
            raise LedgerError(f"Grant '{grant_id}' is missing 'name'.")

        start_date = _parse_strict_iso_date(
            entry.get("start_date"), field_name=f"{grant_id}.start_date"
        )
        end_date = _parse_strict_iso_date(
            entry.get("end_date"), field_name=f"{grant_id}.end_date"
        )
        if start_date and end_date and start_date > end_date:
            raise LedgerError(
                f"Grant '{grant_id}' start_date ({start_date}) is after "
                f"end_date ({end_date})."
            )

        if entry.get("award_cents") is not None:
            award_cents = _parse_non_negative_int(
                entry["award_cents"], field_name=f"{grant_id}.award_cents"
            )
        else:
            raw_award: Any = (
                entry.get("award")
                if entry.get("award") is not None
                else (
                    entry.get("award_amount")
                    if entry.get("award_amount") is not None
                    else entry.get("amount")
                )
            )
            award_cents = (
                0 if raw_award is None else dollars_to_cents(raw_award)
            )
            if award_cents < 0:
                raise LedgerError(
                    f"Grant '{grant_id}' award must be >= 0 (got {raw_award})."
                )

        indirect_rate_bps = _parse_indirect_rate_bps(entry)
        indirect_base = (
            str(entry.get("indirect_base") or "mtdc").strip().lower()
        )
        pre_award_days = _parse_non_negative_int(
            entry.get("pre_award_days", 0),
            field_name=f"{grant_id}.pre_award_days",
        )
        liquidation_days = _parse_non_negative_int(
            entry.get("liquidation_days", 0),
            field_name=f"{grant_id}.liquidation_days",
        )
        auto_indirect = _parse_bool(entry.get("auto_indirect"), default=False)

        spec = GrantSpec(
            grant_id=grant_id,
            name=name,
            funder=str(entry.get("funder") or "").strip(),
            fund=str(entry.get("fund") or "general").strip() or "general",
            start_date=start_date,
            end_date=end_date,
            award_cents=award_cents,
            indirect_rate_bps=indirect_rate_bps,
            indirect_base=indirect_base,
            pre_award_days=pre_award_days,
            liquidation_days=liquidation_days,
            auto_indirect=auto_indirect,
            status=str(entry.get("status") or "active").strip() or "active",
            currency=(str(entry.get("currency") or "USD").strip().upper()),
        )

        conn.execute(
            """
            INSERT INTO grants (
                grant_id, name, funder, fund, start_date, end_date,
                award_cents, indirect_rate_bps, indirect_base,
                pre_award_days, liquidation_days, auto_indirect,
                status, currency
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(grant_id) DO UPDATE SET
                name = excluded.name,
                funder = excluded.funder,
                fund = excluded.fund,
                start_date = excluded.start_date,
                end_date = excluded.end_date,
                award_cents = excluded.award_cents,
                indirect_rate_bps = excluded.indirect_rate_bps,
                indirect_base = excluded.indirect_base,
                pre_award_days = excluded.pre_award_days,
                liquidation_days = excluded.liquidation_days,
                auto_indirect = excluded.auto_indirect,
                status = excluded.status,
                currency = excluded.currency
            """,
            (
                spec.grant_id,
                spec.name,
                spec.funder,
                spec.fund,
                spec.start_date,
                spec.end_date,
                spec.award_cents,
                spec.indirect_rate_bps,
                spec.indirect_base,
                spec.pre_award_days,
                spec.liquidation_days,
                1 if spec.auto_indirect else 0,
                spec.status,
                spec.currency,
            ),
        )

        if "budget_lines" in entry:
            budget_lines = _parse_grant_budget_lines(
                grant_id, entry.get("budget_lines")
            )
            conn.execute(
                "DELETE FROM grant_budget_lines WHERE grant_id = ?",
                (grant_id,),
            )
            for bl in budget_lines:
                conn.execute(
                    """
                    INSERT INTO grant_budget_lines (
                        grant_id, budget_line, budgeted_cents,
                        variance_warn_pct, mtdc_excluded, note
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bl.grant_id,
                        bl.budget_line,
                        bl.budgeted_cents,
                        bl.variance_warn_pct,
                        1 if bl.mtdc_excluded else 0,
                        bl.note,
                    ),
                )
        count += 1

    conn.commit()
    return count


def import_grants_yaml(conn: sqlite3.Connection, path: Path) -> int:
    """Load grants from a YAML file and upsert them into ``grants``."""
    raw = _load_yaml_file(Path(path))
    return import_grants_data(conn, raw)


# -- CSV transaction importers ------------------------------------------


def _ci_row(raw_row: dict[Optional[str], Optional[str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, val in raw_row.items():
        if key is None:
            continue
        norm_key = " ".join(key.strip().lower().split())
        if not norm_key:
            continue
        out[norm_key] = (val or "").strip()
    return out


def _read_csv_ci_rows(csv_path: Path, preset: str) -> list[dict[str, str]]:
    """Read CSV rows with case-insensitive headers (skipping QBO preamble)."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        if preset == "quickbooks":
            all_rows = list(csv.reader(handle))
            if not all_rows:
                raise LedgerError(f"CSV file has no header row: {csv_path}")
            header_idx = 0
            for idx, cells in enumerate(all_rows):
                norm_cells = {
                    " ".join(c.strip().lower().split())
                    for c in cells
                    if c and c.strip()
                }
                if (norm_cells & _QBO_DATE_HEADERS) and (
                    norm_cells & _QBO_DATA_HEADERS
                ):
                    header_idx = idx
                    break
            headers = all_rows[header_idx]
            if not any(h.strip() for h in headers):
                raise LedgerError(f"CSV file has no header row: {csv_path}")
            out: list[dict[str, str]] = []
            for data_row in all_rows[header_idx + 1 :]:
                mapped: dict[Optional[str], Optional[str]] = {}
                for col_idx, col_name in enumerate(headers):
                    val = data_row[col_idx] if col_idx < len(data_row) else ""
                    mapped[col_name] = val
                out.append(_ci_row(mapped))
            return out

        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise LedgerError(f"CSV file has no header row: {csv_path}")
        return [_ci_row(r) for r in reader]


def _pick(row: dict[str, str], *candidates: str) -> str:
    for name in candidates:
        val = row.get(name.lower(), "")
        if val != "":
            return val
    return ""


def _parse_canonical_rows(
    rows: list[dict[str, str]],
    *,
    source: str,
    fund: str,
    period: str,
) -> list[TransactionRow]:
    out: list[TransactionRow] = []
    slug = _slugify(source)
    for idx, row in enumerate(rows, start=1):
        if not any(row.values()):
            continue
        tx_id = _pick(row, "tx_id", "id") or f"TX-{slug}-{idx:04d}"
        service_date = _parse_date(
            _pick(row, "service_date", "date"), field_name="service_date"
        )
        paid_date = (
            _parse_date(_pick(row, "paid_date"), field_name="paid_date")
            or service_date
        )
        service_month = _pick(row, "service_month") or (
            service_date[:7] if service_date else paid_date[:7]
        )
        if _pick(row, "cost_cents") != "":
            cost_cents = _parse_int(
                _pick(row, "cost_cents"),
                field_name=f"Canonical CSV row {idx} ('{tx_id}').cost_cents",
            )
        else:
            amt = _pick(row, "amount")
            if amt == "":
                raise LedgerError(
                    f"Canonical CSV row {idx} ('{tx_id}') missing 'amount'."
                )
            cost_cents = dollars_to_cents(amt)

        row_fund = _pick(row, "fund") or fund
        row_period = _pick(row, "period") or period
        status = (_pick(row, "status") or "PAID").upper()
        tx_type = (_pick(row, "tx_type", "type") or "expense").lower()
        account = _pick(row, "account", "qb_account")
        payee = _pick(row, "payee", "name")
        description = _pick(row, "description", "memo")
        is_direct_cash = (
            1 if _parse_bool(_pick(row, "is_direct_cash"), default=True) else 0
        )
        currency = (_pick(row, "currency") or "USD").upper()
        meta_raw = _pick(row, "metadata_json") or "{}"

        out.append(
            TransactionRow(
                tx_id=tx_id,
                source=source,
                fund=row_fund,
                period=row_period,
                service_date=service_date,
                service_month=service_month,
                paid_date=paid_date,
                status=status,
                tx_type=tx_type,
                account=account,
                payee=payee,
                description=description,
                cost_cents=cost_cents,
                is_direct_cash=is_direct_cash,
                currency=currency,
                metadata_json=meta_raw,
            )
        )
    return out


def _map_qbo_tx_type(raw_type: str) -> str:
    lower = raw_type.strip().lower()
    if not lower:
        return "expense"
    if "payroll" in lower:
        return "payroll"
    if "journal" in lower:
        return "journal"
    if any(
        tok in lower
        for tok in ("expense", "bill", "check", "credit card", "purchase")
    ):
        return "expense"
    return lower


def _map_qbo_status(
    raw_status: str, *, raw_type: str = "", ap_paid: str = ""
) -> tuple[str, bool]:
    """Return ``(status, is_paid_date_confirmed)`` for a QBO row."""
    upper = raw_status.strip().upper()
    if upper:
        if upper in ("R", "C", "RECONCILED", "CLEARED"):
            return "CLEARED", True
        if upper in ("UNPAID", "OPEN", "PENDING", "DUE"):
            return upper, False
        return upper, True

    ap_lower = ap_paid.strip().lower()
    if ap_lower in ("unpaid", "no", "false", "open"):
        return "UNPAID", False
    if ap_lower in ("paid", "yes", "true"):
        return "PAID", True

    if raw_type.strip().lower() == "bill":
        return "UNPAID", False
    return "PAID", True


def _parse_quickbooks_rows(
    rows: list[dict[str, str]],
    *,
    source: str,
    fund: str,
    period: str,
) -> list[TransactionRow]:
    out: list[TransactionRow] = []
    slug = _slugify(source)
    row_seq = 0
    for row in rows:
        if not any(row.values()):
            continue
        raw_date = _pick(row, "date", "transaction date", "txn date")
        payee = _pick(row, "name", "payee", "vendor")
        # Skip QuickBooks summary/total footer rows (blank date + Total label).
        if not raw_date and (not payee or payee.lower().startswith("total")):
            continue
        if raw_date.lower().startswith("total"):
            continue
        row_seq += 1

        parsed_date = _parse_date(raw_date, field_name="Date")
        raw_type = _pick(row, "transaction type", "type")
        memo = _pick(row, "memo/description", "memo", "description")
        account = _pick(row, "account", "split")
        split = _pick(row, "split")

        raw_amount = _pick(row, "amount")
        if raw_amount != "":
            cost_cents = dollars_to_cents(raw_amount)
        else:
            raw_debit = _pick(row, "debit")
            raw_credit = _pick(row, "credit")
            if raw_debit == "" and raw_credit == "":
                raise LedgerError(
                    f"QuickBooks CSV row {row_seq} missing 'Amount' or "
                    "'Debit'/'Credit'."
                )
            debit_c = dollars_to_cents(raw_debit) if raw_debit != "" else 0
            credit_c = dollars_to_cents(raw_credit) if raw_credit != "" else 0
            cost_cents = debit_c - credit_c

        tx_id = _pick(row, "tx_id") or f"QB-{slug}-{row_seq:04d}"
        status, has_paid_date = _map_qbo_status(
            _pick(row, "status", "clr"),
            raw_type=raw_type,
            ap_paid=_pick(row, "a/p paid", "ap paid", "paid status"),
        )
        paid_date = parsed_date if has_paid_date else ""
        currency = (_pick(row, "currency") or "USD").upper()
        meta: dict[str, str] = {}
        if raw_type:
            meta["qbo_type"] = raw_type
        if split and split != account:
            meta["split"] = split
        num = _pick(row, "num")
        if num:
            meta["num"] = num
        cls = _pick(row, "class")
        if cls:
            meta["class"] = cls

        out.append(
            TransactionRow(
                tx_id=tx_id,
                source=source,
                fund=fund,
                period=period,
                service_date=parsed_date,
                service_month=parsed_date[:7] if parsed_date else "",
                paid_date=paid_date,
                status=status,
                tx_type=_map_qbo_tx_type(raw_type),
                account=account,
                payee=payee,
                description=memo,
                cost_cents=cost_cents,
                is_direct_cash=1,
                currency=currency,
                metadata_json=json.dumps(meta, sort_keys=True),
            )
        )
    return out


def _parse_rippling_period(row: dict[str, str]) -> tuple[str, str]:
    start_raw = _pick(row, "start date", "pay period start", "period start")
    end_raw = _pick(row, "end date", "pay period end", "period end")
    if start_raw or end_raw:
        p_start = _parse_date(start_raw, field_name="Start date")
        p_end = _parse_date(end_raw, field_name="End date")
        return p_start, p_end
    period_raw = _pick(row, "pay period", "period")
    if not period_raw:
        return "", ""
    parts = [
        p.strip() for p in _PERIOD_SPLIT_RE.split(period_raw) if p.strip()
    ]
    if len(parts) >= 2:
        return (
            _parse_date(parts[0], field_name="Pay period start"),
            _parse_date(parts[1], field_name="Pay period end"),
        )
    single = _parse_date(parts[0], field_name="Pay period")
    return single, single


def _parse_rippling_rows(
    rows: list[dict[str, str]],
    *,
    source: str,
    fund: str,
    period: str,
) -> list[TransactionRow]:
    out: list[TransactionRow] = []
    slug = _slugify(source)
    row_seq = 0
    for row in rows:
        if not any(row.values()):
            continue
        employee = _pick(row, "employee", "full name", "employee name", "name")
        if not employee or employee.lower().startswith("total"):
            continue
        row_seq += 1

        p_start, p_end = _parse_rippling_period(row)
        paid_date = _parse_date(
            _pick(row, "pay date", "check date", "paid date", "date"),
            field_name="Pay date",
        )
        service_date = p_end or p_start or paid_date
        if not paid_date:
            paid_date = service_date
        service_month = service_date[:7] if service_date else ""

        total_raw = _pick(
            row, "total employer cost", "total cost", "employer total cost"
        )
        gross_raw = _pick(row, "gross pay", "gross wages", "gross")
        er_tax_raw = _pick(row, "employer taxes", "er taxes", "payroll taxes")
        er_ben_raw = _pick(row, "employer benefits", "er benefits", "benefits")
        er_ret_raw = _pick(
            row, "employer retirement", "employer 401k", "401k match"
        )

        gross_c = dollars_to_cents(gross_raw) if gross_raw != "" else 0
        er_tax_c = dollars_to_cents(er_tax_raw) if er_tax_raw != "" else 0
        er_ben_c = dollars_to_cents(er_ben_raw) if er_ben_raw != "" else 0
        er_ret_c = dollars_to_cents(er_ret_raw) if er_ret_raw != "" else 0

        if total_raw != "":
            cost_cents = dollars_to_cents(total_raw)
        elif any(
            v != "" for v in (gross_raw, er_tax_raw, er_ben_raw, er_ret_raw)
        ):
            cost_cents = gross_c + er_tax_c + er_ben_c + er_ret_c
        else:
            raise LedgerError(
                f"Rippling CSV row {row_seq} ('{employee}') has no payroll "
                "cost columns."
            )

        tx_id = _pick(row, "tx_id") or f"RIP-{slug}-{row_seq:04d}"
        status = (_pick(row, "status") or "PAID").upper()
        account = _pick(row, "account", "department") or "Payroll"
        pay_period_label = (
            f"{p_start}..{p_end}"
            if (p_start and p_end)
            else (p_end or p_start or paid_date)
        )
        description = (
            _pick(row, "description", "pay run", "memo")
            or f"Payroll {pay_period_label}".strip()
        )
        currency = (_pick(row, "currency") or "USD").upper()
        meta: dict[str, Any] = {
            "gross_cents": gross_c,
            "employer_taxes_cents": er_tax_c,
            "employer_benefits_cents": er_ben_c,
        }
        if er_ret_c:
            meta["employer_retirement_cents"] = er_ret_c
        if p_start:
            meta["period_start"] = p_start
        if p_end:
            meta["period_end"] = p_end

        out.append(
            TransactionRow(
                tx_id=tx_id,
                source=source,
                fund=fund,
                period=period,
                service_date=service_date,
                service_month=service_month,
                paid_date=paid_date,
                status=status,
                tx_type="payroll",
                account=account,
                payee=employee,
                description=description,
                cost_cents=cost_cents,
                is_direct_cash=1,
                currency=currency,
                metadata_json=json.dumps(meta, sort_keys=True),
            )
        )
    return out


def _parse_opencollective_rows(
    rows: list[dict[str, str]],
    *,
    source: str,
    fund: str,
    period: str,
) -> list[TransactionRow]:
    out: list[TransactionRow] = []
    slug = _slugify(source)
    for idx, row in enumerate(rows, start=1):
        if not any(row.values()):
            continue
        raw_id = _pick(
            row,
            "transaction id",
            "transactionid",
            "id",
            "shortid",
            "short id",
            "legacyid",
            "legacy id",
            "expense id",
            "expenseid",
        )
        if raw_id:
            tx_id = (
                raw_id if raw_id.upper().startswith("OC-") else f"OC-{raw_id}"
            )
        else:
            tx_id = f"OC-{slug}-{idx:04d}"

        incurred = _parse_date(
            _pick(row, "incurred at", "incurredat", "service_date"),
            field_name="Incurred At",
        )
        created = _parse_date(
            _pick(
                row,
                "effective date",
                "effectivedate",
                "datetime",
                "date",
                "createdat",
                "created at",
                "paid at",
                "paidat",
            ),
            field_name="Date",
        )
        service_date = incurred or created
        paid_date = (
            _parse_date(_pick(row, "paid at", "paidat"), field_name="Paid At")
            or created
            or service_date
        )
        service_month = service_date[:7] if service_date else ""

        payee = _pick(
            row,
            "payee",
            "opposite account name",
            "oppositeaccountname",
            "opposite account",
            "oppositeaccount",
            "account name",
            "accountname",
            "account",
            "vendor",
            "name",
        )
        description = _pick(row, "description", "memo")
        raw_amount = _pick(row, "net amount", "netamount", "amount")
        if raw_amount == "":
            raise LedgerError(
                f"OpenCollective CSV row {idx} ('{tx_id}') missing 'Amount'."
            )
        raw_cents = dollars_to_cents(raw_amount)
        oc_type = _pick(row, "type").upper()
        oc_kind = _pick(row, "kind").upper()

        is_direct_cash = 1
        explicit_tx_type = _pick(row, "tx_type").lower()
        if oc_type == "DEBIT":
            # OpenCollective Transactions CSV records outgoing expenses as
            # negative DEBIT rows; convert to positive expense cost_cents.
            cost_cents = -raw_cents if raw_cents < 0 else raw_cents
            tx_type = explicit_tx_type or "expense"
        elif oc_type == "CREDIT" or oc_kind in _OC_INFLOW_KINDS:
            if oc_kind == "EXPENSE":
                cost_cents = -abs(raw_cents)
                tx_type = explicit_tx_type or "expense"
            else:
                cost_cents = raw_cents
                tx_type = explicit_tx_type or "income"
                is_direct_cash = 0
        else:
            cost_cents = raw_cents
            tx_type = explicit_tx_type or "expense"

        status = (_pick(row, "status") or "PAID").upper()
        tags = _pick(row, "tags", "expensetags", "expense tags")
        account = tags.split(",")[0].strip() if tags else "OpenCollective"
        currency = (_pick(row, "currency") or "USD").upper()
        meta: dict[str, Any] = {}
        if tags:
            meta["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
        if oc_type:
            meta["oc_type"] = oc_type
        if oc_kind:
            meta["oc_kind"] = oc_kind

        out.append(
            TransactionRow(
                tx_id=tx_id,
                source=source,
                fund=fund,
                period=period,
                service_date=service_date,
                service_month=service_month,
                paid_date=paid_date,
                status=status,
                tx_type=tx_type,
                account=account,
                payee=payee,
                description=description,
                cost_cents=cost_cents,
                is_direct_cash=is_direct_cash,
                currency=currency,
                metadata_json=json.dumps(meta, sort_keys=True),
            )
        )
    return out


def import_transactions_csv(
    conn: sqlite3.Connection,
    path: Path,
    *,
    preset: str = "canonical",
    source_name: Optional[str] = None,
    fund: str = "general",
    period: str = "",
    expected_total: Optional[Decimal] = None,
) -> SourceTieout:
    """Import a CSV of transactions using one of the 4 presets.

    Computes a SHA-256 digest of the source file and records a reconciliation
    row in ``source_tieouts``.
    """
    csv_path = Path(path)
    if not csv_path.exists():
        raise LedgerError(f"CSV file not found: {csv_path}")
    preset_norm = preset.strip().lower()
    if preset_norm not in VALID_PRESETS:
        raise LedgerError(
            f"Unknown CSV preset {preset!r}; expected one of "
            f"{', '.join(VALID_PRESETS)}."
        )

    raw_bytes = csv_path.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    src = (source_name or csv_path.stem).strip() or csv_path.stem

    ci_rows = _read_csv_ci_rows(csv_path, preset_norm)

    if preset_norm == "canonical":
        tx_rows = _parse_canonical_rows(
            ci_rows, source=src, fund=fund, period=period
        )
    elif preset_norm == "quickbooks":
        tx_rows = _parse_quickbooks_rows(
            ci_rows, source=src, fund=fund, period=period
        )
    elif preset_norm == "rippling":
        tx_rows = _parse_rippling_rows(
            ci_rows, source=src, fund=fund, period=period
        )
    else:
        tx_rows = _parse_opencollective_rows(
            ci_rows, source=src, fund=fund, period=period
        )

    # Guard 1: reject duplicate tx_ids within a single CSV file.
    seen_tx_ids: set[str] = set()
    for tx in tx_rows:
        if tx.tx_id in seen_tx_ids:
            raise LedgerError(
                f"Duplicate tx_id '{tx.tx_id}' in CSV '{csv_path.name}' "
                f"(source '{src}'); every row must have a unique tx_id."
            )
        seen_tx_ids.add(tx.tx_id)

    # Guard 2: reject tx_ids already owned by a different source in the DB.
    for tx in tx_rows:
        owner = conn.execute(
            "SELECT source FROM transactions WHERE tx_id = ?", (tx.tx_id,)
        ).fetchone()
        if owner is not None and str(owner["source"]) != src:
            raise LedgerError(
                f"tx_id '{tx.tx_id}' from source '{src}' collides with an "
                f"existing transaction owned by source '{owner['source']}'."
            )

    # Guard 3: when re-importing an existing source, remove stale rows no
    # longer present in the CSV without cascading surviving rows.
    existing_src_ids = {
        str(r["tx_id"])
        for r in conn.execute(
            "SELECT tx_id FROM transactions WHERE source = ?", (src,)
        ).fetchall()
    }
    stale_ids = sorted(existing_src_ids - seen_tx_ids)
    for stale_id in stale_ids:
        conn.execute(
            "DELETE FROM transactions WHERE tx_id = ? AND source = ?",
            (stale_id, src),
        )

    for tx in tx_rows:
        conn.execute(
            """
            INSERT INTO transactions (
                tx_id, source, fund, period, service_date, service_month,
                paid_date, status, tx_type, account, payee, description,
                cost_cents, is_direct_cash, currency, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tx_id) DO UPDATE SET
                source = excluded.source,
                fund = excluded.fund,
                period = excluded.period,
                service_date = excluded.service_date,
                service_month = excluded.service_month,
                paid_date = excluded.paid_date,
                status = excluded.status,
                tx_type = excluded.tx_type,
                account = excluded.account,
                payee = excluded.payee,
                description = excluded.description,
                cost_cents = excluded.cost_cents,
                is_direct_cash = excluded.is_direct_cash,
                currency = excluded.currency,
                metadata_json = excluded.metadata_json
            """,
            (
                tx.tx_id,
                tx.source,
                tx.fund,
                tx.period,
                tx.service_date,
                tx.service_month,
                tx.paid_date,
                tx.status,
                tx.tx_type,
                tx.account,
                tx.payee,
                tx.description,
                tx.cost_cents,
                tx.is_direct_cash,
                tx.currency,
                tx.metadata_json,
            ),
        )

    ingested_cents = sum(tx.cost_cents for tx in tx_rows)
    if expected_total is None:
        expected_cents = ingested_cents
        diff_cents = 0
        status = "UNVERIFIED"
    else:
        expected_cents = dollars_to_cents(expected_total)
        diff_cents = ingested_cents - expected_cents
        status = "OK" if diff_cents == 0 else "MISMATCH"
    tieout = SourceTieout(
        source_name=src,
        expected_cents=expected_cents,
        ingested_cents=ingested_cents,
        diff_cents=diff_cents,
        row_count=len(tx_rows),
        status=status,
        source_sha256=source_sha256,
        source_path=csv_path.name,
    )
    conn.execute(
        """
        INSERT INTO source_tieouts (
            source_name, expected_cents, ingested_cents, diff_cents,
            row_count, status, source_sha256, source_path
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_name) DO UPDATE SET
            expected_cents = excluded.expected_cents,
            ingested_cents = excluded.ingested_cents,
            diff_cents = excluded.diff_cents,
            row_count = excluded.row_count,
            status = excluded.status,
            source_sha256 = excluded.source_sha256,
            source_path = excluded.source_path
        """,
        (
            tieout.source_name,
            tieout.expected_cents,
            tieout.ingested_cents,
            tieout.diff_cents,
            tieout.row_count,
            tieout.status,
            tieout.source_sha256,
            tieout.source_path,
        ),
    )
    conn.commit()
    return tieout


# -- Auditable duplicate exclusions -------------------------------------


def import_exclusions(
    conn: sqlite3.Connection, source: Path | list[dict[str, Any]]
) -> int:
    """Record auditable duplicate exclusions in ``excluded_transactions``."""
    entries: list[dict[str, Any]]
    if isinstance(source, Path):
        if source.suffix.lower() == ".csv":
            with source.open("r", encoding="utf-8-sig", newline="") as handle:
                entries = [_ci_row(r) for r in csv.DictReader(handle)]
        else:
            raw = _load_yaml_file(source)
            if isinstance(raw, dict):
                entries = (
                    raw.get("dedup")
                    or raw.get("exclusions")
                    or raw.get("excluded_transactions")
                    or []
                )
            elif isinstance(raw, list):
                entries = raw
            else:
                raise LedgerError(
                    "Exclusions YAML must be a list or mapping with 'dedup:'."
                )
    else:
        entries = source

    parsed_batch: list[tuple[str, str, str]] = []
    batch_tx_ids: set[str] = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise LedgerError(f"dedup[{idx}] must be a mapping.")
        tx_id = str(entry.get("tx_id") or "").strip()
        if not tx_id:
            raise LedgerError(f"dedup[{idx}] is missing 'tx_id'.")
        exists = conn.execute(
            "SELECT 1 FROM transactions WHERE tx_id = ?", (tx_id,)
        ).fetchone()
        if not exists:
            raise LedgerError(f"Cannot exclude unknown transaction '{tx_id}'.")
        dup_of = str(entry.get("duplicate_of") or "").strip()
        if dup_of:
            if dup_of == tx_id:
                raise LedgerError(
                    f"Transaction '{tx_id}' cannot be duplicate_of itself."
                )
            dup_exists = conn.execute(
                "SELECT 1 FROM transactions WHERE tx_id = ?", (dup_of,)
            ).fetchone()
            if not dup_exists:
                raise LedgerError(
                    f"Exclusion for '{tx_id}' references unknown "
                    f"duplicate_of '{dup_of}'."
                )
        reason = str(entry.get("reason") or "").strip()
        parsed_batch.append((tx_id, dup_of, reason))
        batch_tx_ids.add(tx_id)

    # Reject exclusion chains and mutual cycles across existing DB + batch.
    existing_rows = conn.execute(
        "SELECT tx_id, duplicate_of FROM excluded_transactions"
    ).fetchall()
    effective_map: dict[str, str] = {
        str(r["tx_id"]): str(r["duplicate_of"] or "") for r in existing_rows
    }
    for tx_id, dup_of, _ in parsed_batch:
        effective_map[tx_id] = dup_of
    all_excluded = set(effective_map)
    for tx_id, dup_of in effective_map.items():
        if dup_of and dup_of in all_excluded:
            raise LedgerError(
                f"Exclusion chain/cycle detected: '{tx_id}' references "
                f"excluded transaction '{dup_of}' as duplicate_of."
            )

    for tx_id, dup_of, reason in parsed_batch:
        conn.execute(
            """
            INSERT INTO excluded_transactions (tx_id, duplicate_of, reason)
            VALUES (?, ?, ?)
            ON CONFLICT(tx_id) DO UPDATE SET
                duplicate_of = excluded.duplicate_of,
                reason = excluded.reason
            """,
            (tx_id, dup_of, reason),
        )
    conn.commit()
    return len(parsed_batch)


# -- Allocation importer ------------------------------------------------


def _ensure_synthetic_indirect_tx(
    conn: sqlite3.Connection,
    tx_id: str,
    grant_row: sqlite3.Row,
    scenario: str,
) -> None:
    svc_date = str(grant_row["end_date"] or grant_row["start_date"] or "")
    svc_month = svc_date[:7] if svc_date else ""
    payee = str(grant_row["funder"] or grant_row["name"] or "Indirect")
    conn.execute(
        """
        INSERT INTO transactions (
            tx_id, source, fund, period, service_date, service_month,
            paid_date, status, tx_type, account, payee, description,
            cost_cents, is_direct_cash, currency, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tx_id) DO UPDATE SET
            fund = excluded.fund,
            service_date = excluded.service_date,
            service_month = excluded.service_month,
            paid_date = excluded.paid_date,
            payee = excluded.payee,
            description = excluded.description,
            currency = excluded.currency,
            metadata_json = excluded.metadata_json
        """,
        (
            tx_id,
            "indirect_accrual",
            str(grant_row["fund"] or "general"),
            "",
            svc_date,
            svc_month,
            svc_date,
            "ACCRUED",
            "indirect",
            "Indirect Costs",
            payee,
            f"Indirect costs for {grant_row['grant_id']} ({scenario})",
            0,
            0,
            str(grant_row["currency"] or "USD"),
            json.dumps(
                {
                    "synthetic": True,
                    "grant_id": str(grant_row["grant_id"]),
                    "scenario": scenario,
                },
                sort_keys=True,
            ),
        ),
    )


def _resolve_indirect_budget_line(
    conn: sqlite3.Connection, grant_id: str
) -> str:
    """Use a grant's declared indirect budget line name if present."""
    if not has_table(conn, "grant_budget_lines"):
        return "Indirect Costs"
    rows = conn.execute(
        "SELECT budget_line FROM grant_budget_lines WHERE grant_id = ? "
        "ORDER BY rowid",
        (grant_id,),
    ).fetchall()
    for row in rows:
        name = str(row["budget_line"]).strip()
        lower = name.lower()
        if lower.startswith("indirect") or lower in _INDIRECT_LINE_ALIASES:
            return name
    return "Indirect Costs"


def _apply_auto_indirect(
    conn: sqlite3.Connection,
    scenarios: set[str],
    explicit_auto_grants: dict[str, set[str]],
) -> int:
    """Generate/refresh indirect allocations for auto_indirect grants."""
    added = 0
    for scen in sorted(scenarios):
        grant_rows = conn.execute("""
            SELECT grant_id, name, funder, fund, start_date, end_date,
                   indirect_rate_bps, indirect_base, auto_indirect, currency
            FROM grants
            WHERE indirect_rate_bps > 0
            ORDER BY grant_id
            """).fetchall()
        for grow in grant_rows:
            gid = str(grow["grant_id"])
            want_auto = int(
                grow["auto_indirect"] or 0
            ) == 1 or gid in explicit_auto_grants.get(scen, set())
            if not want_auto:
                continue
            # Always clear prior auto_indirect rows first so zeroed/credited
            # direct spend never leaves stale positive indirect behind.
            conn.execute(
                """
                DELETE FROM allocations
                WHERE grant_id = ?
                  AND scenario = ?
                  AND note = ?
                """,
                (gid, scen, _AUTO_INDIRECT_NOTE),
            )
            # Do not double-add if manual/explicit indirect allocations exist.
            manual_ind = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM allocations
                WHERE grant_id = ?
                  AND scenario = ?
                  AND (
                      lower(tier) = 'indirect'
                      OR (
                          lower(tier) != 'direct'
                          AND lower(budget_line) LIKE 'indirect%'
                      )
                  )
                  AND note != ?
                """,
                (gid, scen, _AUTO_INDIRECT_NOTE),
            ).fetchone()["n"]
            if int(manual_ind) > 0:
                continue

            base_kind = str(grow["indirect_base"] or "mtdc")
            _, _, eligible_base = compute_grant_indirect_base(
                conn, gid, scen, base_kind
            )
            rate_bps = int(grow["indirect_rate_bps"] or 0)
            ind_cents = (eligible_base * rate_bps) // 10000
            if ind_cents <= 0:
                continue

            tx_id = f"IND-{gid}-{scen}"
            _ensure_synthetic_indirect_tx(conn, tx_id, grow, scen)
            ind_line = _resolve_indirect_budget_line(conn, gid)
            conn.execute(
                """
                INSERT INTO allocations (
                    tx_id, grant_id, scenario, budget_line,
                    amount_cents, tier, mtdc_excluded, rule_cite, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tx_id,
                    gid,
                    scen,
                    ind_line,
                    ind_cents,
                    "indirect",
                    0,
                    "",
                    _AUTO_INDIRECT_NOTE,
                ),
            )
            added += 1
    return added


def _validate_allocation_amount_bounds(
    *,
    idx: int,
    tx_id: str,
    cost_cents: int,
    is_direct_cash: bool,
    amount_cents: int,
) -> None:
    if is_direct_cash and cost_cents > 0:
        if amount_cents < 0:
            raise LedgerError(
                f"allocations[{idx}] on positive tx '{tx_id}' cannot have "
                f"negative amount ({amount_cents} cents)."
            )
    elif not is_direct_cash:
        if amount_cents < 0:
            raise LedgerError(
                f"allocations[{idx}] on non-cash tx '{tx_id}' cannot have "
                f"negative amount ({amount_cents} cents)."
            )
    elif is_direct_cash and cost_cents < 0:
        if amount_cents > 0 or amount_cents < cost_cents:
            raise LedgerError(
                f"allocations[{idx}] on negative refund tx '{tx_id}' "
                f"(cost {cost_cents} cents) must be between {cost_cents} "
                f"and 0 cents (got {amount_cents})."
            )
    elif is_direct_cash and cost_cents == 0:
        if amount_cents != 0:
            raise LedgerError(
                f"allocations[{idx}] on zero-cost direct-cash tx '{tx_id}' "
                f"must be 0 cents (got {amount_cents})."
            )


def import_allocations_data(
    conn: sqlite3.Connection,
    entries: list[dict[str, Any]],
    *,
    default_scenario: str = "default",
    auto_indirect_all: bool = False,
    auto_indirect_grants: Optional[list[str]] = None,
    replace: bool = True,
) -> int:
    """Insert allocation rows from parsed dicts and refresh auto-indirect.

    When ``replace=True`` (the default for idempotent imports), existing
    allocations in every scenario touched by ``entries`` are atomically
    replaced. Pass ``replace=False`` to append into an existing scenario.
    """
    touched_scenarios: set[str] = set()
    explicit_auto: dict[str, set[str]] = {}
    prepared_rows: list[tuple[Any, ...]] = []
    synthetic_txs: list[tuple[str, sqlite3.Row, str]] = []

    if auto_indirect_all:
        all_gids = {
            str(r["grant_id"])
            for r in conn.execute("SELECT grant_id FROM grants").fetchall()
        }
        explicit_auto.setdefault(default_scenario, set()).update(all_gids)
        touched_scenarios.add(default_scenario)
    if auto_indirect_grants:
        explicit_auto.setdefault(default_scenario, set()).update(
            str(g).strip() for g in auto_indirect_grants if str(g).strip()
        )
        touched_scenarios.add(default_scenario)
    if replace and not entries:
        touched_scenarios.add(default_scenario)

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise LedgerError(f"allocations[{idx}] must be a mapping.")
        grant_id = str(entry.get("grant_id") or "").strip()
        if not grant_id:
            raise LedgerError(f"allocations[{idx}] is missing 'grant_id'.")

        grant_row = conn.execute(
            "SELECT * FROM grants WHERE grant_id = ?", (grant_id,)
        ).fetchone()
        if grant_row is None:
            raise LedgerError(
                f"allocations[{idx}] references unknown grant '{grant_id}'."
            )

        scenario = str(entry.get("scenario") or "").strip() or default_scenario
        touched_scenarios.add(scenario)

        # Support per-entry auto_indirect directive.
        if _parse_bool(entry.get("auto_indirect"), default=False):
            explicit_auto.setdefault(scenario, set()).add(grant_id)
            continue

        budget_line = str(entry.get("budget_line") or "").strip()
        raw_tier = str(entry.get("tier") or "").strip().lower()
        if raw_tier:
            if raw_tier not in VALID_ALLOCATION_TIERS:
                raise LedgerError(
                    f"allocations[{idx}] invalid tier {raw_tier!r}; "
                    "expected 'direct' or 'indirect'."
                )
            tier = raw_tier
            is_indirect = tier == "indirect"
        else:
            is_indirect = budget_line.lower().startswith("indirect")
            tier = "indirect" if is_indirect else "direct"
        if is_indirect and not budget_line:
            budget_line = _resolve_indirect_budget_line(conn, grant_id)

        tx_id = str(entry.get("tx_id") or "").strip()
        if is_indirect:
            if not tx_id:
                tx_id = f"IND-{grant_id}-{scenario}"
            existing_tx = conn.execute(
                "SELECT tx_id, source, cost_cents, is_direct_cash "
                "FROM transactions WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()
            if existing_tx is None or str(existing_tx["source"]) == (
                "indirect_accrual"
            ):
                synthetic_txs.append((tx_id, grant_row, scenario))
                tx_cost_cents = 0
                tx_is_direct_cash = False
            else:
                tx_cost_cents = int(existing_tx["cost_cents"])
                tx_is_direct_cash = (
                    int(existing_tx["is_direct_cash"] or 0) == 1
                )
        else:
            if not tx_id:
                raise LedgerError(
                    f"allocations[{idx}] for grant '{grant_id}' is missing "
                    "'tx_id'."
                )
            tx_row = conn.execute(
                "SELECT tx_id, cost_cents, is_direct_cash "
                "FROM transactions WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()
            if tx_row is None:
                raise LedgerError(
                    f"allocations[{idx}] references unknown transaction "
                    f"'{tx_id}'."
                )
            tx_cost_cents = int(tx_row["cost_cents"])
            tx_is_direct_cash = int(tx_row["is_direct_cash"] or 0) == 1

        raw_cents = entry.get("amount_cents")
        raw_amount = entry.get("amount")
        raw_pct = entry.get("pct")

        if raw_cents is not None and str(raw_cents).strip() != "":
            amount_cents = _parse_int(
                raw_cents, field_name=f"allocations[{idx}].amount_cents"
            )
        elif raw_amount is not None and str(raw_amount).strip() != "":
            amount_cents = dollars_to_cents(raw_amount)
        elif raw_pct is not None and str(raw_pct).strip() != "":
            if isinstance(raw_pct, bool):
                raise LedgerError(
                    f"allocations[{idx}].pct cannot be a boolean."
                )
            pct_str = str(raw_pct).strip().rstrip("%").strip()
            try:
                pct_dec = Decimal(pct_str)
            except InvalidOperation as exc:
                raise LedgerError(
                    f"allocations[{idx}] invalid pct: {raw_pct!r}"
                ) from exc
            if (
                not pct_dec.is_finite()
                or pct_dec < Decimal("0")
                or pct_dec > Decimal("100")
            ):
                raise LedgerError(
                    f"allocations[{idx}] pct must be between 0 and 100 "
                    f"(got {raw_pct!r})."
                )
            amount_cents = int(
                (
                    Decimal(tx_cost_cents) * pct_dec / Decimal("100")
                ).to_integral_value(rounding=ROUND_HALF_UP)
            )
        else:
            raise LedgerError(
                f"allocations[{idx}] for tx '{tx_id}' requires 'amount', "
                "'amount_cents', 'pct', or 'auto_indirect: true'."
            )

        _validate_allocation_amount_bounds(
            idx=idx,
            tx_id=tx_id,
            cost_cents=tx_cost_cents,
            is_direct_cash=tx_is_direct_cash,
            amount_cents=amount_cents,
        )

        mtdc_excluded = _parse_bool(entry.get("mtdc_excluded"), default=False)
        rule_cite = str(entry.get("rule_cite") or "").strip()
        window_exception = str(entry.get("window_exception") or "").strip()
        fund_exception = str(entry.get("fund_exception") or "").strip()
        note = str(entry.get("note") or "").strip()

        prepared_rows.append(
            (
                tx_id,
                grant_id,
                scenario,
                budget_line,
                amount_cents,
                tier,
                1 if mtdc_excluded else 0,
                rule_cite,
                window_exception,
                fund_exception,
                note,
            )
        )

    # All validation succeeded; now mutate atomically.
    if replace:
        for scen in sorted(touched_scenarios):
            conn.execute("DELETE FROM allocations WHERE scenario = ?", (scen,))
    for tx_id, grow, scen in synthetic_txs:
        _ensure_synthetic_indirect_tx(conn, tx_id, grow, scen)
    for params in prepared_rows:
        conn.execute(
            """
            INSERT INTO allocations (
                tx_id, grant_id, scenario, budget_line, amount_cents,
                tier, mtdc_excluded, rule_cite, window_exception,
                fund_exception, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            params,
        )

    inserted = len(prepared_rows)
    inserted += _apply_auto_indirect(conn, touched_scenarios, explicit_auto)
    conn.commit()
    return inserted


def import_allocations(
    conn: sqlite3.Connection,
    path: Path,
    *,
    default_scenario: str = "default",
    replace: bool = True,
) -> int:
    """Import allocations from a YAML or CSV file."""
    alloc_path = Path(path)
    if not alloc_path.exists():
        raise LedgerError(f"Allocations file not found: {alloc_path}")

    suffix = alloc_path.suffix.lower()
    if suffix == ".csv":
        with alloc_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise LedgerError(
                    f"Allocations CSV has no header row: {alloc_path}"
                )
            rows = [_ci_row(r) for r in reader if any((r or {}).values())]
        return import_allocations_data(
            conn, rows, default_scenario=default_scenario, replace=replace
        )

    if suffix in (".yaml", ".yml"):
        raw = _load_yaml_file(alloc_path)
        auto_all = False
        auto_list: Optional[list[str]] = None
        scen = default_scenario
        if isinstance(raw, dict):
            if raw.get("scenario"):
                scen = str(raw["scenario"]).strip() or default_scenario
            auto_raw = raw.get("auto_indirect")
            if isinstance(auto_raw, bool):
                auto_all = auto_raw
            elif isinstance(auto_raw, list):
                auto_list = [str(x) for x in auto_raw]
            entries = raw.get("allocations", [])
            if not isinstance(entries, list):
                raise LedgerError(
                    f"'allocations' in {alloc_path} must be a list."
                )
        elif isinstance(raw, list):
            entries = raw
        else:
            raise LedgerError(
                f"Allocations YAML {alloc_path} must be a mapping or list."
            )
        return import_allocations_data(
            conn,
            entries,
            default_scenario=scen,
            auto_indirect_all=auto_all,
            auto_indirect_grants=auto_list,
            replace=replace,
        )

    raise LedgerError(
        f"Unsupported allocations file extension {suffix!r}; use .yaml/.yml "
        "or .csv."
    )


# -- Declarative ledger.yaml compiler -----------------------------------


def build_ledger_from_yaml(
    config_path: Path,
    output_db: Optional[Path] = None,
    *,
    private: Optional[bool] = None,
) -> tuple[Path, CheckResult]:
    """Compile a declarative ``ledger.yaml`` into a fresh atomic SQLite DB.

    Defaults to owner-only ``0o600`` permissions unless ``private=False`` or
    ``ledger.private: false`` is explicitly requested. Returns
    ``(db_path, CheckResult)``.
    """
    cfg_path = Path(config_path)
    if cfg_path.is_dir():
        cfg_path = cfg_path / "ledger.yaml"
    raw = _load_yaml_file(cfg_path)
    if not isinstance(raw, dict):
        raise LedgerError(f"{cfg_path} must contain a YAML mapping.")

    base_dir = cfg_path.parent.resolve()
    ledger_meta = raw.get("ledger") or {}
    if not isinstance(ledger_meta, dict):
        raise LedgerError("'ledger' block must be a YAML mapping.")

    if output_db is not None:
        target_db = Path(output_db)
    elif ledger_meta.get("db"):
        target_db = (base_dir / str(ledger_meta["db"])).resolve()
    else:
        target_db = (base_dir / "ledger.db").resolve()

    if private is not None:
        is_private = bool(private)
    elif "private" in ledger_meta and ledger_meta["private"] is not None:
        is_private = _parse_bool(ledger_meta["private"], default=True)
    else:
        is_private = True
    target_db.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        dir=target_db.parent, prefix=".grantkit-ledger-", suffix=".db.tmp"
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    if is_private:
        os.chmod(tmp_path, 0o600)

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = init_db(tmp_path, private=is_private)

        # 1. Grants
        grants_cfg = raw.get("grants")
        if isinstance(grants_cfg, str):
            import_grants_yaml(conn, (base_dir / grants_cfg).resolve())
        elif isinstance(grants_cfg, list):
            if grants_cfg and all(isinstance(x, str) for x in grants_cfg):
                for gpath in grants_cfg:
                    import_grants_yaml(conn, (base_dir / gpath).resolve())
            else:
                import_grants_data(conn, grants_cfg)
        elif grants_cfg is not None:
            raise LedgerError("'grants' must be a file path or list.")

        # 2. Sources (reject duplicate resolved source names)
        sources_cfg = raw.get("sources") or []
        if not isinstance(sources_cfg, list):
            raise LedgerError("'sources' must be a list.")
        seen_source_names: set[str] = set()
        for idx, src in enumerate(sources_cfg):
            if not isinstance(src, dict):
                raise LedgerError(f"sources[{idx}] must be a mapping.")
            if not src.get("path"):
                raise LedgerError(f"sources[{idx}] is missing 'path'.")
            src_path = (base_dir / str(src["path"])).resolve()
            explicit_name = str(
                src.get("source")
                or src.get("source_name")
                or src.get("name")
                or ""
            ).strip()
            resolved_name = explicit_name or src_path.stem
            if resolved_name in seen_source_names:
                raise LedgerError(
                    f"Duplicate source name '{resolved_name}' in "
                    f"{cfg_path.name} (sources[{idx}]); set a unique "
                    "'source:' name on each source entry."
                )
            seen_source_names.add(resolved_name)

            exp_raw = src.get("expected_total")
            expected_dec: Optional[Decimal] = None
            if exp_raw is not None and str(exp_raw).strip() != "":
                expected_dec = Decimal(dollars_to_cents(exp_raw)) / Decimal(
                    "100"
                )
            import_transactions_csv(
                conn,
                src_path,
                preset=str(src.get("preset") or "canonical"),
                source_name=resolved_name,
                fund=str(src.get("fund") or "general"),
                period=str(src.get("period") or ""),
                expected_total=expected_dec,
            )

        # 3. Auditable duplicate exclusions (dedup)
        dedup_cfg = (
            raw.get("dedup")
            if raw.get("dedup") is not None
            else (
                raw.get("exclusions")
                if raw.get("exclusions") is not None
                else raw.get("excluded_transactions")
            )
        )
        if isinstance(dedup_cfg, str):
            import_exclusions(conn, (base_dir / dedup_cfg).resolve())
        elif isinstance(dedup_cfg, list) and dedup_cfg:
            if all(isinstance(x, str) for x in dedup_cfg):
                for dpath in dedup_cfg:
                    import_exclusions(conn, (base_dir / dpath).resolve())
            else:
                import_exclusions(conn, dedup_cfg)
        elif dedup_cfg is not None and not isinstance(dedup_cfg, list):
            raise LedgerError("'dedup' must be a path or list.")

        # 4. Allocations (fresh DB -> replace=False so multi-file scenarios merge)
        allocs_cfg = raw.get("allocations") or []
        if isinstance(allocs_cfg, str):
            import_allocations(
                conn, (base_dir / allocs_cfg).resolve(), replace=False
            )
        elif isinstance(allocs_cfg, list):
            inline_entries: list[dict[str, Any]] = []
            for idx, item in enumerate(allocs_cfg):
                if isinstance(item, str):
                    import_allocations(
                        conn, (base_dir / item).resolve(), replace=False
                    )
                elif isinstance(item, dict) and "path" in item:
                    import_allocations(
                        conn,
                        (base_dir / str(item["path"])).resolve(),
                        default_scenario=str(
                            item.get("scenario") or "default"
                        ),
                        replace=False,
                    )
                elif isinstance(item, dict):
                    inline_entries.append(item)
                else:
                    raise LedgerError(
                        f"allocations[{idx}] must be a file path or mapping."
                    )
            if inline_entries:
                import_allocations_data(conn, inline_entries, replace=False)
        else:
            raise LedgerError("'allocations' must be a file path or list.")

        result = check_ledger(conn)
        conn.close()
        conn = None

        if is_private:
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target_db)
        if is_private:
            os.chmod(target_db, 0o600)
        return target_db, result
    except Exception:
        if conn is not None:
            conn.close()
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

"""Fava extension for viewing GrantKit post-award grant burn and audit checks.

Enable in any Beancount journal exported by ``grantkit ledger export-beancount``:

.. code-block:: beancount

    2026-01-01 custom "fava-extension" "grantkit.ledger.fava_ext" "{'db': 'grants_ledger.db', 'scenario': 'default'}"

Works cleanly with stock Fava (``pip install grantkit[fava]``) without forking
Fava. When ``db`` points to a GrantKit SQLite ledger, renders full award caps,
spending windows, scenario switching, person-by-grant totals, and live
``grantkit ledger check`` audit results. Without a companion SQLite DB,
summarizes ``Expenses:Grant:*`` and ``Expenses:Unassigned:*`` postings directly
from the loaded Beancount entries.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional, Sequence

from .checks import check_ledger, normalize_payee
from .reports import grant_burn_report, unassigned_report
from .schema import LedgerError, has_column, open_db

_CUR_SYM = {"USD": "$", "GBP": "£", "EUR": "€"}


def _format_whole_currency(amount: Decimal, currency: str = "USD") -> str:
    """Format a currency amount as exact whole units (no cents, no k suffix)."""
    cur = (currency or "USD").strip().upper() or "USD"
    sym = _CUR_SYM.get(cur, f"{cur} ")
    whole = int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    sign = "-" if whole < 0 else ""
    return f"{sign}{sym}{abs(whole):,}"


def _format_whole_cents(cents: int, currency: str = "USD") -> str:
    """Format integer cents as whole currency units."""
    return _format_whole_currency(Decimal(cents) / Decimal(100), currency)


try:
    from fava.ext import FavaExtensionBase as _FavaBase
except ImportError:  # pragma: no cover - optional dependency

    class _FavaBase:  # type: ignore[no-redef]
        """Fallback base when Fava is not installed."""

        report_title: Optional[str] = None
        has_js_module: bool = False
        config: Any = None
        ledger: Any = None

        def __init__(
            self, ledger: Any = None, config: Optional[str] = None
        ) -> None:
            self.ledger = ledger
            self.config = config


def _summarize_beancount_entries(entries: Sequence[Any]) -> dict[str, Any]:
    """Summarize ``Expenses:Grant:*`` and ``Expenses:Unassigned:*`` postings."""
    grant_direct: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    grant_indirect: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    unassigned_totals: dict[str, Decimal] = defaultdict(Decimal)
    payee_totals: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)

    for entry in entries:
        postings = getattr(entry, "postings", None)
        if not postings:
            continue
        payee = str(getattr(entry, "payee", "") or "(Unspecified)")
        has_indirect_recovery = any(
            str(getattr(p, "account", "") or "").startswith(
                "Income:IndirectRecovery:"
            )
            for p in postings
        )
        for posting in postings:
            acct = str(getattr(posting, "account", "") or "")
            units = getattr(posting, "units", None)
            if units is None:
                continue
            num = getattr(units, "number", None)
            cur = str(getattr(units, "currency", "") or "USD").upper()
            if num is None:
                continue
            amount = Decimal(str(num))
            if acct.startswith("Expenses:Grant:"):
                parts = acct.split(":")
                grant_seg = parts[2] if len(parts) > 2 else "Grant"
                line_seg = parts[3].lower() if len(parts) > 3 else ""
                if has_indirect_recovery or line_seg.startswith("indirect"):
                    grant_indirect[(grant_seg, cur)] += amount
                else:
                    grant_direct[(grant_seg, cur)] += amount
                payee_totals[(cur, payee, grant_seg)] += amount
            elif acct.startswith("Expenses:Unassigned:"):
                unassigned_totals[cur] += amount

    all_grant_keys = sorted(set(grant_direct) | set(grant_indirect))
    grants = []
    for gseg, cur in all_grant_keys:
        direct_amt = grant_direct.get((gseg, cur), Decimal(0))
        indirect_amt = grant_indirect.get((gseg, cur), Decimal(0))
        total_amt = direct_amt + indirect_amt
        grants.append(
            {
                "grant_id": gseg,
                "name": gseg,
                "fund": "",
                "window": "",
                "currency": cur,
                "award": "—",
                "direct": _format_whole_currency(direct_amt, cur),
                "indirect": _format_whole_currency(indirect_amt, cur),
                "allocated": _format_whole_currency(total_amt, cur),
                "remaining": "—",
                "burn_pct": None,
                "is_over": False,
            }
        )

    payees_by_cur: dict[str, dict[str, dict[str, Decimal]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(Decimal))
    )
    for (cur, payee, gseg), amt in payee_totals.items():
        payees_by_cur[cur][payee][gseg] += amt

    payee_tables: list[dict[str, Any]] = []
    for cur in sorted(payees_by_cur):
        g_cols = sorted(
            {g for pmap in payees_by_cur[cur].values() for g in pmap}
        )
        rows = []
        for payee, pmap in sorted(
            payees_by_cur[cur].items(),
            key=lambda kv: -sum(kv[1].values(), Decimal(0)),
        ):
            tot = sum(pmap.values(), Decimal(0))
            rows.append(
                {
                    "payee": payee,
                    "cells": [
                        (
                            _format_whole_currency(pmap[g], cur)
                            if g in pmap
                            else "—"
                        )
                        for g in g_cols
                    ],
                    "total": _format_whole_currency(tot, cur),
                }
            )
        payee_tables.append({"currency": cur, "grants": g_cols, "rows": rows})

    return {
        "mode": "beancount_only",
        "db_note": (
            "Showing grant expenses parsed from the Beancount journal. "
            "Pass {'db': 'grants_ledger.db'} to custom \"fava-extension\" "
            "for award caps, spending windows, scenarios, and 2 CFR 200 "
            "audit checks."
        ),
        "scenarios": [],
        "active_scenario": "",
        "grants": grants,
        "payee_tables": payee_tables,
        "unassigned": [
            {"currency": cur, "total": _format_whole_currency(amt, cur)}
            for cur, amt in sorted(unassigned_totals.items())
        ],
        "checks": None,
    }


def build_fava_report(
    db_path: Optional[Path] = None,
    *,
    scenario: Optional[str] = None,
    entries: Optional[Sequence[Any]] = None,
) -> dict[str, Any]:
    """Build structured report context for the Fava GrantKit extension."""
    if db_path is None or not db_path.is_file():
        report = _summarize_beancount_entries(entries or ())
        if db_path is not None:
            report["db_note"] = (
                f"Configured GrantKit ledger DB not found at '{db_path}'. "
                "Showing grant totals from the Beancount journal."
            )
        return report

    try:
        conn = open_db(db_path)
    except (LedgerError, sqlite3.Error) as exc:
        report = _summarize_beancount_entries(entries or ())
        report["db_note"] = f"Could not read GrantKit DB ({exc})."
        return report
    try:
        scenarios = [
            str(r["scenario"])
            for r in conn.execute(
                "SELECT DISTINCT scenario FROM allocations ORDER BY scenario"
            ).fetchall()
        ]
        if scenario:
            active = scenario
            if active not in scenarios:
                scenarios = sorted([*scenarios, active])
        else:
            if not scenarios:
                scenarios = ["default"]
            active = scenarios[0]

        burn_rows = grant_burn_report(conn, scenario=active)
        grants: list[dict[str, Any]] = []
        for b in burn_rows:
            cur = str(b["currency"] or "").strip().upper() or "USD"
            award_c = int(b["award_cents"])
            alloc_c = int(b["total_allocated_cents"])
            rem_c = int(b["remaining_cents"])
            burn_pct = (
                round((alloc_c / award_c) * 100.0, 1)
                if award_c > 0
                else (100.0 if alloc_c > 0 else 0.0)
            )
            grants.append(
                {
                    "grant_id": b["grant_id"],
                    "name": b["name"],
                    "fund": b["fund"],
                    "window": f"{b['start_date']} → {b['end_date']}",
                    "currency": cur,
                    "award": _format_whole_cents(award_c, cur),
                    "direct": _format_whole_cents(int(b["direct_cents"]), cur),
                    "indirect": _format_whole_cents(
                        int(b["indirect_cents"]), cur
                    ),
                    "allocated": _format_whole_cents(alloc_c, cur),
                    "remaining": _format_whole_cents(rem_c, cur),
                    "burn_pct": burn_pct,
                    "bar_pct": max(0.0, min(100.0, burn_pct)),
                    "is_over": alloc_c > award_c,
                }
            )

        # Person / vendor x grant matrix grouped by currency
        cur_expr = (
            "upper(COALESCE(NULLIF(trim(t.currency), ''), 'USD'))"
            if has_column(conn, "transactions", "currency")
            else "'USD'"
        )
        p_rows = conn.execute(
            f"""
            SELECT t.payee, a.grant_id,
                   {cur_expr} AS currency,
                   SUM(a.amount_cents) AS total_cents
            FROM allocations a
            JOIN transactions t ON t.tx_id = a.tx_id
            WHERE a.scenario = ?
            GROUP BY t.payee, a.grant_id, currency
            """,
            (active,),
        ).fetchall()
        canon_label: dict[str, str] = {}
        by_cur: dict[str, dict[str, dict[str, int]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(int))
        )
        for pr in p_rows:
            raw_p = str(pr["payee"] or "").strip() or "(Unspecified)"
            norm = normalize_payee(raw_p)
            if norm:
                canon_label.setdefault(norm, raw_p)
                label = canon_label[norm]
            else:
                label = raw_p
            by_cur[str(pr["currency"])][label][str(pr["grant_id"])] += int(
                pr["total_cents"] or 0
            )

        payee_tables: list[dict[str, Any]] = []
        for cur in sorted(by_cur):
            g_cols = sorted({g for pmap in by_cur[cur].values() for g in pmap})
            rows = []
            for payee, pmap in sorted(
                by_cur[cur].items(), key=lambda kv: -sum(kv[1].values())
            ):
                tot_c = sum(pmap.values())
                rows.append(
                    {
                        "payee": payee,
                        "cells": [
                            (
                                _format_whole_cents(pmap[g], cur)
                                if pmap.get(g, 0) != 0
                                else "—"
                            )
                            for g in g_cols
                        ],
                        "total": _format_whole_cents(tot_c, cur),
                    }
                )
            payee_tables.append(
                {"currency": cur, "grants": g_cols, "rows": rows}
            )

        check_res = check_ledger(conn, scenario=active)
        order = {"error": 0, "warning": 1, "pass": 2}
        check_items = sorted(
            [
                {
                    "level": item.level,
                    "rule": item.rule,
                    "section": item.section or "—",
                    "message": item.message,
                    "citation": item.citation or "—",
                }
                for item in check_res.items
            ],
            key=lambda x: order.get(x["level"], 9),
        )

        un_by_cur: dict[str, int] = defaultdict(int)
        for urow in unassigned_report(conn, scenario=active):
            un_by_cur[urow["currency"]] += int(urow["unassigned_cents"])
        unassigned_list = [
            {"currency": cur, "total": _format_whole_cents(c, cur)}
            for cur, c in sorted(un_by_cur.items())
            if c != 0
        ]

        return {
            "mode": "sqlite",
            "db_note": f"Connected to GrantKit ledger DB: {db_path.name}",
            "scenarios": scenarios,
            "active_scenario": active,
            "grants": grants,
            "payee_tables": payee_tables,
            "unassigned": unassigned_list,
            "checks": {
                "errors": check_res.errors,
                "warnings": check_res.warnings,
                "passed": sum(1 for i in check_res.items if i.level == "pass"),
                "findings": check_items,
            },
        }
    except (LedgerError, sqlite3.Error) as exc:
        report = _summarize_beancount_entries(entries or ())
        report["db_note"] = f"Could not read GrantKit DB ({exc})."
        return report
    finally:
        conn.close()


class GrantKitLedgerExtension(_FavaBase):
    """Fava extension displaying GrantKit grant burn, matrices, and audit checks."""

    report_title = "GrantKit Grants"
    has_js_module = False

    def _resolve_db_path(self) -> Optional[Path]:
        if not isinstance(self.config, dict):
            return None
        raw_db = self.config.get("db")
        if not raw_db:
            return None
        candidate = Path(str(raw_db))
        if not candidate.is_absolute():
            bc_file = getattr(self.ledger, "beancount_file_path", None)
            if bc_file:
                candidate = Path(str(bc_file)).parent / candidate
        return candidate

    def report_data(self, scenario: Optional[str] = None) -> dict[str, Any]:
        """Return template data for the active Fava request."""
        default_scen = (
            str(self.config.get("scenario"))
            if isinstance(self.config, dict) and self.config.get("scenario")
            else None
        )
        entries = getattr(self.ledger, "all_entries", None)
        return build_fava_report(
            self._resolve_db_path(),
            scenario=scenario or default_scen,
            entries=entries,
        )

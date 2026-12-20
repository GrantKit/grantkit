"""Reporting, scenario comparison, and Beancount export for the grant ledger."""

from __future__ import annotations

import os
import re
import sqlite3
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional

from .checks import (
    SETTLED_STATUSES,
    compute_grant_indirect_base,
    normalize_payee,
)
from .schema import (
    LedgerError,
    cents_to_dollars,
    get_account_column,
    has_column,
    has_table,
    is_indirect_allocation,
    percent_of_cents,
    query_unassigned_for_scenario,
)

_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_SEG_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")


def _validate_month_filter(value: Optional[str], label: str) -> Optional[str]:
    if value is None or value == "":
        return None
    text = value.strip()
    if not _MONTH_RE.match(text):
        raise LedgerError(
            f"Invalid {label} {value!r}: expected YYYY-MM format."
        )
    return text


def _beancount_segment(raw: str, default: str = "General") -> str:
    tokens = [t for t in _SEG_SPLIT_RE.split(raw.strip()) if t]
    if not tokens:
        return default
    formatted = [t[0].upper() + t[1:] for t in tokens]
    seg = "-".join(formatted)
    if not (seg[0].isupper() or seg[0].isdigit()):
        seg = f"X-{seg}"
    return seg


def _beancount_tag(raw: str) -> str:
    """Convert a grant_id into a valid Beancount tag (alnum, -, _, /, .)."""
    cleaned = re.sub(r"[^A-Za-z0-9\-_/.]+", "-", (raw or "").strip()).strip(
        "-"
    )
    return cleaned or "grant"


def _bc_escape(raw: str) -> str:
    return (
        raw.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )


def _delta_pct(a_cents: int, b_cents: int) -> Optional[float]:
    if a_cents == 0:
        return 0.0 if b_cents == 0 else None
    pct = (
        Decimal(b_cents - a_cents) * Decimal("100") / Decimal(abs(a_cents))
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(pct)


def grant_burn_report(
    conn: sqlite3.Connection, scenario: str = "default"
) -> list[dict[str, Any]]:
    """Return grant-level burn status for ``scenario``."""
    g_base_expr = (
        "indirect_base"
        if has_column(conn, "grants", "indirect_base")
        else "'mtdc' AS indirect_base"
    )
    g_cur_expr = (
        "currency"
        if has_column(conn, "grants", "currency")
        else "'USD' AS currency"
    )
    grants = conn.execute(f"""
        SELECT grant_id, name, funder, fund, start_date, end_date,
               award_cents, indirect_rate_bps, {g_base_expr},
               status, {g_cur_expr}
        FROM grants
        ORDER BY grant_id
        """).fetchall()

    ind_rows = conn.execute(
        """
        SELECT
            grant_id,
            SUM(
                CASE
                    WHEN lower(tier) = 'indirect'
                      OR (
                          lower(tier) != 'direct'
                          AND lower(budget_line) LIKE 'indirect%'
                      )
                    THEN amount_cents
                    ELSE 0
                END
            ) AS indirect_cents,
            SUM(amount_cents) AS total_allocated_cents
        FROM allocations
        WHERE scenario = ?
        GROUP BY grant_id
        """,
        (scenario,),
    ).fetchall()
    alloc_by_grant = {str(r["grant_id"]): r for r in ind_rows}

    report: list[dict[str, Any]] = []
    for g in grants:
        gid = str(g["grant_id"])
        award_cents = int(g["award_cents"])
        base_kind = str(g["indirect_base"] or "mtdc")
        direct_cents, mtdc_excl_cents, eligible_base_cents = (
            compute_grant_indirect_base(conn, gid, scenario, base_kind)
        )
        arow = alloc_by_grant.get(gid)
        indirect_cents = int(arow["indirect_cents"]) if arow else 0
        total_cents = int(arow["total_allocated_cents"]) if arow else 0
        remaining_cents = award_cents - total_cents
        report.append(
            {
                "grant_id": gid,
                "name": str(g["name"]),
                "funder": str(g["funder"]),
                "fund": str(g["fund"]),
                "status": str(g["status"]),
                "currency": str(g["currency"] or "USD"),
                "start_date": str(g["start_date"]),
                "end_date": str(g["end_date"]),
                "scenario": scenario,
                "award_cents": award_cents,
                "direct_cents": direct_cents,
                "indirect_cents": indirect_cents,
                "mtdc_excluded_cents": mtdc_excl_cents,
                "indirect_base_cents": eligible_base_cents,
                "total_allocated_cents": total_cents,
                "remaining_cents": remaining_cents,
                "award": cents_to_dollars(award_cents),
                "direct": cents_to_dollars(direct_cents),
                "indirect": cents_to_dollars(indirect_cents),
                "total_allocated": cents_to_dollars(total_cents),
                "remaining": cents_to_dollars(remaining_cents),
                "burn_pct": percent_of_cents(total_cents, award_cents),
            }
        )
    return report


def unassigned_report(
    conn: sqlite3.Connection, scenario: str = "default"
) -> list[dict[str, Any]]:
    """Return direct-cash cost, allocated, and unassigned by fund/period/type."""
    rows = query_unassigned_for_scenario(conn, scenario=scenario)
    out: list[dict[str, Any]] = []
    for row in rows:
        total = int(row["total_cost_cents"])
        alloc = int(row["allocated_cents"])
        unassigned = int(row["unassigned_cents"])
        out.append(
            {
                "scenario": str(row["scenario"]),
                "fund": str(row["fund"]),
                "period": str(row["period"]),
                "tx_type": str(row["tx_type"]),
                "currency": str(row["currency"] or "USD").upper(),
                "tx_count": int(row["tx_count"]),
                "total_cost_cents": total,
                "allocated_cents": alloc,
                "unassigned_cents": unassigned,
                "total_cost": cents_to_dollars(total),
                "allocated": cents_to_dollars(alloc),
                "unassigned": cents_to_dollars(unassigned),
            }
        )
    return out


def grant_category_summary(
    conn: sqlite3.Connection, grant_id: str, scenario: str = "default"
) -> dict[str, Any]:
    """Return a funder-safe aggregate summary by budget line (no payee names).

    When ``grant_budget_lines`` are defined for the grant, each line includes
    Budget vs Actual vs Variance fields.
    """
    grant = conn.execute(
        "SELECT * FROM grants WHERE grant_id = ?", (grant_id,)
    ).fetchone()
    if grant is None:
        raise LedgerError(f"Grant '{grant_id}' not found.")

    has_gbl = has_table(conn, "grant_budget_lines")
    has_alloc_mtdc = has_column(conn, "allocations", "mtdc_excluded")
    mtdc_expr = "MAX(mtdc_excluded)" if has_alloc_mtdc else "0"

    budget_lines_map: dict[str, sqlite3.Row] = {}
    budget_order: list[str] = []
    if has_gbl:
        gbl_rows = conn.execute(
            """
            SELECT budget_line, budgeted_cents, variance_warn_pct,
                   mtdc_excluded, note
            FROM grant_budget_lines
            WHERE grant_id = ?
            ORDER BY rowid
            """,
            (grant_id,),
        ).fetchall()
        for r in gbl_rows:
            key = str(r["budget_line"]).lower()
            budget_lines_map[key] = r
            budget_order.append(key)

    alloc_rows = conn.execute(
        f"""
        SELECT
            CASE
                WHEN TRIM(budget_line) = '' THEN 'Unclassified'
                ELSE TRIM(budget_line)
            END AS budget_line,
            lower(tier) AS tier,
            COUNT(*) AS tx_count,
            SUM(amount_cents) AS amount_cents,
            {mtdc_expr} AS any_mtdc_excluded
        FROM allocations
        WHERE grant_id = ?
          AND scenario = ?
        GROUP BY lower(
            CASE
                WHEN TRIM(budget_line) = '' THEN 'Unclassified'
                ELSE TRIM(budget_line)
            END
        ), lower(tier)
        ORDER BY lower(tier), budget_line
        """,
        (grant_id, scenario),
    ).fetchall()

    direct_cents = 0
    indirect_cents = 0
    actual_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    actual_line_keys_seen: set[str] = set()

    for row in alloc_rows:
        line_name = str(row["budget_line"])
        tier = str(row["tier"] or "direct")
        amt = int(row["amount_cents"])
        cnt = int(row["tx_count"])
        key_lower = line_name.lower()
        is_ind = is_indirect_allocation(tier, line_name)
        if is_ind:
            indirect_cents += amt
        else:
            direct_cents += amt
        actual_line_keys_seen.add(key_lower)
        gbl_row = budget_lines_map.get(key_lower)
        display_name = str(gbl_row["budget_line"]) if gbl_row else line_name
        mtdc_excl = bool(
            int(row["any_mtdc_excluded"] or 0)
            or (gbl_row is not None and int(gbl_row["mtdc_excluded"] or 0))
        )
        actual_by_key[(key_lower, tier)] = {
            "budget_line": display_name,
            "tier": tier,
            "tx_count": cnt,
            "amount_cents": amt,
            "mtdc_excluded": mtdc_excl,
        }

    has_budget_lines = bool(budget_lines_map)
    categories: list[dict[str, Any]] = []

    def _build_cat_entry(
        *,
        line_name: str,
        tier: str,
        tx_count: int,
        amount_cents: int,
        mtdc_excluded: bool,
        gbl_row: Optional[sqlite3.Row],
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "budget_line": line_name,
            "tier": tier,
            "tx_count": tx_count,
            "amount_cents": amount_cents,
            "amount": cents_to_dollars(amount_cents),
            "mtdc_excluded": mtdc_excluded,
        }
        if has_budget_lines:
            if gbl_row is not None:
                budgeted = int(gbl_row["budgeted_cents"])
                variance = budgeted - amount_cents
                entry["budgeted_cents"] = budgeted
                entry["budgeted"] = cents_to_dollars(budgeted)
                entry["variance_cents"] = variance
                entry["variance"] = cents_to_dollars(variance)
                entry["utilization_pct"] = percent_of_cents(
                    amount_cents, budgeted
                )
                entry["variance_warn_pct"] = (
                    int(gbl_row["variance_warn_pct"])
                    if gbl_row["variance_warn_pct"] is not None
                    else None
                )
            else:
                entry["budgeted_cents"] = None
                entry["budgeted"] = None
                entry["variance_cents"] = None
                entry["variance"] = None
                entry["utilization_pct"] = None
                entry["variance_warn_pct"] = None
        return entry

    # Emit budgeted lines first in declared order, then any extra actual lines.
    emitted_keys: set[tuple[str, str]] = set()
    for bkey in budget_order:
        gbl_row = budget_lines_map[bkey]
        matched = [(k, v) for k, v in actual_by_key.items() if k[0] == bkey]
        if matched:
            for k, val in matched:
                emitted_keys.add(k)
                categories.append(
                    _build_cat_entry(
                        line_name=val["budget_line"],
                        tier=val["tier"],
                        tx_count=val["tx_count"],
                        amount_cents=val["amount_cents"],
                        mtdc_excluded=val["mtdc_excluded"],
                        gbl_row=gbl_row,
                    )
                )
        else:
            tier_guess = (
                "indirect" if bkey.startswith("indirect") else "direct"
            )
            categories.append(
                _build_cat_entry(
                    line_name=str(gbl_row["budget_line"]),
                    tier=tier_guess,
                    tx_count=0,
                    amount_cents=0,
                    mtdc_excluded=bool(int(gbl_row["mtdc_excluded"] or 0)),
                    gbl_row=gbl_row,
                )
            )

    for k, val in actual_by_key.items():
        if k in emitted_keys:
            continue
        categories.append(
            _build_cat_entry(
                line_name=val["budget_line"],
                tier=val["tier"],
                tx_count=val["tx_count"],
                amount_cents=val["amount_cents"],
                mtdc_excluded=val["mtdc_excluded"],
                gbl_row=budget_lines_map.get(k[0]),
            )
        )

    award_cents = int(grant["award_cents"])
    total_allocated_cents = direct_cents + indirect_cents
    remaining_cents = award_cents - total_allocated_cents

    grant_keys = set(grant.keys())
    grant_cur = (
        str(grant["currency"] or "USD") if "currency" in grant_keys else "USD"
    )
    grant_base = (
        str(grant["indirect_base"] or "mtdc")
        if "indirect_base" in grant_keys
        else "mtdc"
    )
    return {
        "grant_id": str(grant["grant_id"]),
        "name": str(grant["name"]),
        "funder": str(grant["funder"]),
        "scenario": scenario,
        "start_date": str(grant["start_date"]),
        "end_date": str(grant["end_date"]),
        "currency": grant_cur,
        "indirect_rate_bps": int(grant["indirect_rate_bps"] or 0),
        "indirect_base": grant_base,
        "has_budget_lines": has_budget_lines,
        "award_cents": award_cents,
        "direct_cents": direct_cents,
        "indirect_cents": indirect_cents,
        "total_allocated_cents": total_allocated_cents,
        "remaining_cents": remaining_cents,
        "award": cents_to_dollars(award_cents),
        "direct": cents_to_dollars(direct_cents),
        "indirect": cents_to_dollars(indirect_cents),
        "total_allocated": cents_to_dollars(total_allocated_cents),
        "remaining": cents_to_dollars(remaining_cents),
        "categories": categories,
    }


def person_effort_matrix(
    conn: sqlite3.Connection,
    scenario: str = "default",
    *,
    start_month: Optional[str] = None,
    end_month: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Compute per-person payroll effort shares across grants and free %."""
    start_m = _validate_month_filter(start_month, "start_month")
    end_m = _validate_month_filter(end_month, "end_month")

    exclude_clause = (
        "AND tx_id NOT IN (SELECT tx_id FROM excluded_transactions)"
        if has_table(conn, "excluded_transactions")
        else ""
    )
    t_exclude_clause = (
        "AND t.tx_id NOT IN (SELECT tx_id FROM excluded_transactions)"
        if has_table(conn, "excluded_transactions")
        else ""
    )

    month_clauses: list[str] = []
    params: list[object] = []
    if start_m is not None:
        month_clauses.append("service_month >= ?")
        params.append(start_m)
    if end_m is not None:
        month_clauses.append("service_month <= ?")
        params.append(end_m)
    month_sql = ("AND " + " AND ".join(month_clauses)) if month_clauses else ""

    cur_expr = (
        "upper(COALESCE(NULLIF(trim(currency), ''), 'USD'))"
        if has_column(conn, "transactions", "currency")
        else "'USD'"
    )
    t_cur_expr = (
        "upper(COALESCE(NULLIF(trim(t.currency), ''), 'USD'))"
        if has_column(conn, "transactions", "currency")
        else "'USD'"
    )

    payroll_rows = conn.execute(
        f"""
        SELECT payee, service_month, {cur_expr} AS currency, cost_cents
        FROM transactions
        WHERE lower(tx_type) IN ('payroll', 'payroll_w2', 'payroll_1099')
          AND cost_cents != 0
          AND trim(payee) != ''
          AND service_month != ''
          {exclude_clause}
          {month_sql}
        ORDER BY payee, service_month, tx_id
        """,
        params,
    ).fetchall()

    t_month_clauses: list[str] = []
    alloc_params: list[object] = [scenario]
    if start_m is not None:
        t_month_clauses.append("t.service_month >= ?")
        alloc_params.append(start_m)
    if end_m is not None:
        t_month_clauses.append("t.service_month <= ?")
        alloc_params.append(end_m)
    t_month_sql = (
        ("AND " + " AND ".join(t_month_clauses)) if t_month_clauses else ""
    )

    alloc_rows = conn.execute(
        f"""
        SELECT
            t.payee,
            t.service_month,
            {t_cur_expr} AS currency,
            a.grant_id,
            a.amount_cents
        FROM allocations a
        JOIN transactions t ON t.tx_id = a.tx_id
        WHERE a.scenario = ?
          AND lower(t.tx_type) IN ('payroll', 'payroll_w2', 'payroll_1099')
          AND t.cost_cents != 0
          AND trim(t.payee) != ''
          AND t.service_month != ''
          {t_exclude_clause}
          {t_month_sql}
        ORDER BY t.payee, t.service_month, a.grant_id, a.alloc_id
        """,
        alloc_params,
    ).fetchall()

    # Structure: (norm_payee, currency) -> month -> net payroll_cents
    payroll_by_person: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: defaultdict(int)
    )
    display_name: dict[str, str] = {}
    for row in payroll_rows:
        raw_payee = str(row["payee"]).strip()
        norm = normalize_payee(raw_payee)
        if not norm:
            continue
        display_name.setdefault(norm, raw_payee)
        cur = str(row["currency"] or "USD").upper()
        payroll_by_person[(norm, cur)][str(row["service_month"])] += int(
            row["cost_cents"]
        )

    # Structure: (norm_payee, currency, month) -> grant_id -> net allocated
    alloc_by_pm: dict[tuple[str, str, str], dict[str, int]] = defaultdict(
        lambda: defaultdict(int)
    )
    for row in alloc_rows:
        raw_payee = str(row["payee"]).strip()
        norm = normalize_payee(raw_payee)
        if not norm:
            continue
        display_name.setdefault(norm, raw_payee)
        cur = str(row["currency"] or "USD").upper()
        alloc_by_pm[(norm, cur, str(row["service_month"]))][
            str(row["grant_id"])
        ] += int(row["amount_cents"])

    matrix: list[dict[str, Any]] = []
    for norm, cur in sorted(
        payroll_by_person, key=lambda pair: (display_name[pair[0]], pair[1])
    ):
        payee = display_name[norm]
        months_map = payroll_by_person[(norm, cur)]
        active_months = sorted(months_map)
        total_payroll = sum(months_map.values())
        grant_totals: dict[str, int] = defaultdict(int)
        month_details: list[dict[str, Any]] = []

        for m in active_months:
            m_payroll = months_map[m]
            m_grants = alloc_by_pm.get((norm, cur, m), {})
            m_alloc = sum(m_grants.values())
            for gid, amt in m_grants.items():
                grant_totals[gid] += amt
            month_details.append(
                {
                    "service_month": m,
                    "payroll_cents": m_payroll,
                    "allocated_cents": m_alloc,
                    "pct_allocated": percent_of_cents(m_alloc, m_payroll),
                    "grants": {
                        gid: percent_of_cents(amt, m_payroll)
                        for gid, amt in sorted(m_grants.items())
                    },
                }
            )

        total_allocated = sum(grant_totals.values())
        free_cents = total_payroll - total_allocated
        grant_pct = {
            gid: percent_of_cents(amt, total_payroll)
            for gid, amt in sorted(grant_totals.items())
        }
        matrix.append(
            {
                "payee": payee,
                "currency": cur,
                "scenario": scenario,
                "active_months": active_months,
                "month_count": len(active_months),
                "payroll_cents": total_payroll,
                "payroll": cents_to_dollars(total_payroll),
                "grant_allocations_cents": dict(sorted(grant_totals.items())),
                "grant_pct": grant_pct,
                "total_allocated_cents": total_allocated,
                "total_allocated": cents_to_dollars(total_allocated),
                "total_allocated_pct": percent_of_cents(
                    total_allocated, total_payroll
                ),
                "free_cents": free_cents,
                "free": cents_to_dollars(free_cents),
                "free_pct": percent_of_cents(free_cents, total_payroll),
                "months": month_details,
            }
        )
    return matrix


def scenario_diff(
    conn: sqlite3.Connection, scenario_a: str, scenario_b: str
) -> dict[str, Any]:
    """Compare two allocation scenarios by grant, budget line, and totals."""
    burn_a = {
        row["grant_id"]: row
        for row in grant_burn_report(conn, scenario=scenario_a)
    }
    burn_b = {
        row["grant_id"]: row
        for row in grant_burn_report(conn, scenario=scenario_b)
    }
    all_grant_ids = sorted(set(burn_a) | set(burn_b))

    grants_diff: list[dict[str, Any]] = []
    per_cur_grants: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "a_dir": 0,
            "a_ind": 0,
            "a_tot": 0,
            "b_dir": 0,
            "b_ind": 0,
            "b_tot": 0,
        }
    )

    for gid in all_grant_ids:
        ra = burn_a[gid]
        rb = burn_b[gid]
        cur = str(ra["currency"] or "USD").upper()
        a_dir = int(ra["direct_cents"])
        a_ind = int(ra["indirect_cents"])
        a_tot = int(ra["total_allocated_cents"])
        b_dir = int(rb["direct_cents"])
        b_ind = int(rb["indirect_cents"])
        b_tot = int(rb["total_allocated_cents"])

        bucket = per_cur_grants[cur]
        bucket["a_dir"] += a_dir
        bucket["a_ind"] += a_ind
        bucket["a_tot"] += a_tot
        bucket["b_dir"] += b_dir
        bucket["b_ind"] += b_ind
        bucket["b_tot"] += b_tot

        # Budget-line breakdown across both scenarios for this grant.
        line_rows = conn.execute(
            """
            SELECT
                CASE
                    WHEN TRIM(budget_line) = '' THEN 'Unclassified'
                    ELSE TRIM(budget_line)
                END AS budget_line,
                lower(tier) AS tier,
                scenario,
                SUM(amount_cents) AS amount_cents
            FROM allocations
            WHERE grant_id = ?
              AND scenario IN (?, ?)
            GROUP BY lower(
                CASE
                    WHEN TRIM(budget_line) = '' THEN 'Unclassified'
                    ELSE TRIM(budget_line)
                END
            ), lower(tier), scenario
            """,
            (gid, scenario_a, scenario_b),
        ).fetchall()

        line_map: dict[tuple[str, str], dict[str, Any]] = {}
        for lrow in line_rows:
            lkey = (str(lrow["budget_line"]).lower(), str(lrow["tier"]))
            entry = line_map.setdefault(
                lkey,
                {
                    "budget_line": str(lrow["budget_line"]),
                    "tier": str(lrow["tier"]),
                    "a_cents": 0,
                    "b_cents": 0,
                },
            )
            if str(lrow["scenario"]) == scenario_a:
                entry["a_cents"] += int(lrow["amount_cents"])
            if str(lrow["scenario"]) == scenario_b:
                entry["b_cents"] += int(lrow["amount_cents"])

        budget_lines_diff: list[dict[str, Any]] = []
        for _, entry in sorted(line_map.items()):
            ac = int(entry["a_cents"])
            bc = int(entry["b_cents"])
            dc = bc - ac
            budget_lines_diff.append(
                {
                    "budget_line": entry["budget_line"],
                    "tier": entry["tier"],
                    "a_cents": ac,
                    "b_cents": bc,
                    "delta_cents": dc,
                    "a": cents_to_dollars(ac),
                    "b": cents_to_dollars(bc),
                    "delta": cents_to_dollars(dc),
                    "delta_pct": _delta_pct(ac, bc),
                }
            )

        grants_diff.append(
            {
                "grant_id": gid,
                "name": ra["name"],
                "currency": cur,
                "award_cents": ra["award_cents"],
                "award": ra["award"],
                "a_direct_cents": a_dir,
                "a_indirect_cents": a_ind,
                "a_total_cents": a_tot,
                "b_direct_cents": b_dir,
                "b_indirect_cents": b_ind,
                "b_total_cents": b_tot,
                "delta_direct_cents": b_dir - a_dir,
                "delta_indirect_cents": b_ind - a_ind,
                "delta_total_cents": b_tot - a_tot,
                "a_direct": cents_to_dollars(a_dir),
                "a_indirect": cents_to_dollars(a_ind),
                "a_total": cents_to_dollars(a_tot),
                "b_direct": cents_to_dollars(b_dir),
                "b_indirect": cents_to_dollars(b_ind),
                "b_total": cents_to_dollars(b_tot),
                "delta_direct": cents_to_dollars(b_dir - a_dir),
                "delta_indirect": cents_to_dollars(b_ind - a_ind),
                "delta_total": cents_to_dollars(b_tot - a_tot),
                "delta_pct": _delta_pct(a_tot, b_tot),
                "budget_lines": budget_lines_diff,
            }
        )

    unassigned_a_by_cur: dict[str, int] = defaultdict(int)
    for r in unassigned_report(conn, scenario=scenario_a):
        unassigned_a_by_cur[str(r["currency"]).upper()] += int(
            r["unassigned_cents"]
        )
    unassigned_b_by_cur: dict[str, int] = defaultdict(int)
    for r in unassigned_report(conn, scenario=scenario_b):
        unassigned_b_by_cur[str(r["currency"]).upper()] += int(
            r["unassigned_cents"]
        )

    all_currencies = sorted(
        set(per_cur_grants)
        | set(unassigned_a_by_cur)
        | set(unassigned_b_by_cur)
    )
    if not all_currencies:
        all_currencies = ["USD"]

    totals_by_currency: dict[str, dict[str, Any]] = {}
    for cur in all_currencies:
        b = per_cur_grants[cur]
        ua = unassigned_a_by_cur.get(cur, 0)
        ub = unassigned_b_by_cur.get(cur, 0)
        totals_by_currency[cur] = {
            "currency": cur,
            "a_direct_cents": b["a_dir"],
            "a_indirect_cents": b["a_ind"],
            "a_total_cents": b["a_tot"],
            "b_direct_cents": b["b_dir"],
            "b_indirect_cents": b["b_ind"],
            "b_total_cents": b["b_tot"],
            "delta_direct_cents": b["b_dir"] - b["a_dir"],
            "delta_indirect_cents": b["b_ind"] - b["a_ind"],
            "delta_total_cents": b["b_tot"] - b["a_tot"],
            "a_total": cents_to_dollars(b["a_tot"]),
            "b_total": cents_to_dollars(b["b_tot"]),
            "delta_total": cents_to_dollars(b["b_tot"] - b["a_tot"]),
            "delta_pct": _delta_pct(b["a_tot"], b["b_tot"]),
            "a_unassigned_cents": ua,
            "b_unassigned_cents": ub,
            "delta_unassigned_cents": ub - ua,
            "a_unassigned": cents_to_dollars(ua),
            "b_unassigned": cents_to_dollars(ub),
            "delta_unassigned": cents_to_dollars(ub - ua),
        }

    if len(all_currencies) == 1:
        single_cur = all_currencies[0]
        totals: dict[str, Any] = {
            "heterogeneous_currencies": False,
            **totals_by_currency[single_cur],
        }
    else:
        totals = {
            "heterogeneous_currencies": True,
            "currencies": all_currencies,
            "a_direct_cents": None,
            "a_indirect_cents": None,
            "a_total_cents": None,
            "b_direct_cents": None,
            "b_indirect_cents": None,
            "b_total_cents": None,
            "delta_direct_cents": None,
            "delta_indirect_cents": None,
            "delta_total_cents": None,
            "a_total": None,
            "b_total": None,
            "delta_total": None,
            "delta_pct": None,
            "a_unassigned_cents": None,
            "b_unassigned_cents": None,
            "delta_unassigned_cents": None,
            "a_unassigned": None,
            "b_unassigned": None,
            "delta_unassigned": None,
        }

    return {
        "scenario_a": scenario_a,
        "scenario_b": scenario_b,
        "grants": grants_diff,
        "totals": totals,
        "totals_by_currency": totals_by_currency,
    }


_BEANCOUNT_QUERIES: tuple[tuple[str, str], ...] = (
    (
        "grant-burn",
        "SELECT root(account, 3) AS grant, sum(position) AS total "
        "WHERE account ~ '^Expenses:Grant:' GROUP BY 1 ORDER BY 1",
    ),
    (
        "grant-budget-lines",
        "SELECT account, sum(position) AS total "
        "WHERE account ~ '^Expenses:Grant:' GROUP BY 1 ORDER BY 1",
    ),
    (
        "payee-by-grant",
        "SELECT payee, root(account, 3) AS grant, sum(position) AS total "
        "WHERE account ~ '^Expenses:Grant:' GROUP BY 1, 2 ORDER BY 2, 1",
    ),
    (
        "unassigned-spend",
        "SELECT account, sum(position) AS total "
        "WHERE account ~ '^Expenses:Unassigned:' GROUP BY 1 ORDER BY 1",
    ),
)


def render_beancount(
    conn: sqlite3.Connection,
    scenario: str = "default",
    *,
    title: str = "Grant Allocation Ledger",
    checking_account: str = "Assets:Operating:Checking",
    include_queries: bool = True,
    fava_extension: bool = False,
    fava_db_path: Optional[str] = None,
) -> str:
    """Render a balanced double-entry Beancount journal string for ``scenario``.

    Every emitted transaction sums to exact ``0.00`` in its currency.
    Excluded duplicate transactions are omitted from postings and recorded
    as comments for audit traceability.
    """
    account_col = get_account_column(conn)
    has_excl = has_table(conn, "excluded_transactions")
    excl_map: dict[str, sqlite3.Row] = {}
    if has_excl:
        for row in conn.execute(
            "SELECT tx_id, duplicate_of, reason FROM excluded_transactions"
        ).fetchall():
            excl_map[str(row["tx_id"])] = row

    tx_cur_expr = (
        "currency"
        if has_column(conn, "transactions", "currency")
        else "'USD' AS currency"
    )
    tx_rows = conn.execute(f"""
        SELECT tx_id, source, fund, period, service_date, paid_date,
               status, tx_type, {account_col} AS account, payee,
               description, cost_cents, is_direct_cash, {tx_cur_expr}
        FROM transactions
        ORDER BY service_date, tx_id
        """).fetchall()

    alloc_rows = conn.execute(
        """
        SELECT alloc_id, tx_id, grant_id, budget_line, amount_cents,
               tier, rule_cite, note
        FROM allocations
        WHERE scenario = ?
        ORDER BY alloc_id
        """,
        (scenario,),
    ).fetchall()
    allocs_by_tx: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for arow in alloc_rows:
        allocs_by_tx[str(arow["tx_id"])].append(arow)

    # Track operating currencies strictly from emitted transactions (preserving
    # first-seen order so single-currency journals remain unchanged while
    # multi-currency journals declare every emitted currency without pollution
    # from excluded duplicates or skipped zero-cost/income rows).
    emitted_currencies: list[str] = []
    fallback_date = "2000-01-01"

    def _record_currency(cur_code: str) -> None:
        if cur_code not in emitted_currencies:
            emitted_currencies.append(cur_code)

    accounts_used: set[str] = {checking_account}
    emitted_blocks: list[tuple[str, str, str]] = []
    excluded_comments: list[str] = []

    for tx in tx_rows:
        tx_id = str(tx["tx_id"])
        if tx_id in excl_map:
            erow = excl_map[tx_id]
            dup_str = (
                f" duplicate_of={_bc_escape(str(erow['duplicate_of']))}"
                if erow["duplicate_of"]
                else ""
            )
            reason_str = (
                f" reason={_bc_escape(str(erow['reason']))}"
                if erow["reason"]
                else ""
            )
            excluded_comments.append(
                f"; Excluded duplicate tx {_bc_escape(tx_id)}"
                f"{dup_str}{reason_str}"
            )
            continue

        cur = str(tx["currency"] or "").strip().upper() or "USD"
        raw_svc = str(tx["service_date"] or "").strip()
        raw_paid = str(tx["paid_date"] or "").strip()
        tx_date = (raw_svc or raw_paid or fallback_date)[:10]
        tx_allocs = allocs_by_tx.get(tx_id, [])
        is_cash = int(tx["is_direct_cash"] or 0) == 1
        cost_cents = int(tx["cost_cents"])
        status = str(tx["status"] or "PAID").strip().upper()
        tx_type_lower = str(tx["tx_type"] or "expense").strip().lower()
        flag = "*" if status in SETTLED_STATUSES or not is_cash else "!"
        payee = _bc_escape(str(tx["payee"] or "Unknown"))
        narration = _bc_escape(
            str(tx["description"] or tx["account"] or tx_id)
        )

        if is_cash:
            if cost_cents == 0 and not tx_allocs:
                continue
            postings: list[tuple[str, int, str]] = []
            allocated_sum = 0
            for arow in tx_allocs:
                amt = int(arow["amount_cents"])
                if amt == 0:
                    continue
                allocated_sum += amt
                g_seg = _beancount_segment(str(arow["grant_id"]), "Grant")
                l_seg = _beancount_segment(
                    str(arow["budget_line"] or arow["tier"] or "Direct"),
                    "Direct",
                )
                acct = f"Expenses:Grant:{g_seg}:{l_seg}"
                accounts_used.add(acct)
                comment_parts = [
                    p
                    for p in (
                        str(arow["rule_cite"] or "").strip(),
                        str(arow["note"] or "").strip(),
                    )
                    if p
                ]
                postings.append((acct, amt, " | ".join(comment_parts)))

            remainder = cost_cents - allocated_sum
            if remainder != 0:
                f_seg = _beancount_segment(str(tx["fund"] or "General"))
                t_seg = _beancount_segment(str(tx["tx_type"] or "Expense"))
                unassigned_acct = f"Expenses:Unassigned:{f_seg}:{t_seg}"
                accounts_used.add(unassigned_acct)
                postings.append((unassigned_acct, remainder, ""))

            postings.append((checking_account, -cost_cents, ""))
            if sum(amt for _, amt, _ in postings) != 0:  # pragma: no cover
                raise LedgerError(
                    f"Internal error: unbalanced posting for tx '{tx_id}'."
                )

            grant_tags = sorted(
                {
                    f"#grant-{_beancount_tag(str(a['grant_id']))}"
                    for a in tx_allocs
                    if int(a["amount_cents"]) != 0
                }
            )
            tag_suffix = (" " + " ".join(grant_tags)) if grant_tags else ""
            lines = [
                f'{tx_date} {flag} "{payee}" "{narration}"{tag_suffix}',
                f'  tx_id: "{_bc_escape(tx_id)}"',
                f'  source: "{_bc_escape(str(tx["source"] or ""))}"',
                f'  fund: "{_bc_escape(str(tx["fund"] or ""))}"',
                f'  status: "{_bc_escape(status)}"',
            ]
            for acct, amt, comment in postings:
                suffix = f"  ; {_bc_escape(comment)}" if comment else ""
                lines.append(
                    f"  {acct:<52} {cents_to_dollars(amt):>12} {cur}{suffix}"
                )
            _record_currency(cur)
            emitted_blocks.append((tx_date, tx_id, "\n".join(lines)))
        else:
            # Non-cash rows: indirect recovery vs non-cash direct accruals.
            non_zero_allocs = [
                a for a in tx_allocs if int(a["amount_cents"]) != 0
            ]
            if non_zero_allocs:
                for arow in non_zero_allocs:
                    amt = int(arow["amount_cents"])
                    g_seg = _beancount_segment(str(arow["grant_id"]), "Grant")
                    is_ind = is_indirect_allocation(
                        str(arow["tier"] or ""),
                        str(arow["budget_line"] or ""),
                    )
                    default_line = "Indirect" if is_ind else "Direct"
                    l_seg = _beancount_segment(
                        str(arow["budget_line"] or default_line), default_line
                    )
                    exp_acct = f"Expenses:Grant:{g_seg}:{l_seg}"
                    credit_acct = (
                        f"Income:IndirectRecovery:{g_seg}"
                        if is_ind
                        else "Liabilities:AccruedExpenses"
                    )
                    accounts_used.add(exp_acct)
                    accounts_used.add(credit_acct)
                    gtag = f"#grant-{_beancount_tag(str(arow['grant_id']))}"
                    lines = [
                        f'{tx_date} * "{payee}" "{narration}" {gtag}',
                        f'  tx_id: "{_bc_escape(tx_id)}"',
                        f'  scenario: "{_bc_escape(scenario)}"',
                        f"  {exp_acct:<52} {cents_to_dollars(amt):>12} {cur}",
                        (
                            f"  {credit_acct:<52} "
                            f"{cents_to_dollars(-amt):>12} {cur}"
                        ),
                    ]
                    _record_currency(cur)
                    emitted_blocks.append((tx_date, tx_id, "\n".join(lines)))
            elif tx_type_lower not in ("income", "indirect") and (
                cost_cents != 0
            ):
                f_seg = _beancount_segment(str(tx["fund"] or "General"))
                t_seg = _beancount_segment(str(tx["tx_type"] or "Accrual"))
                unassigned_acct = f"Expenses:Unassigned:{f_seg}:{t_seg}"
                accrual_acct = "Liabilities:AccruedExpenses"
                accounts_used.add(unassigned_acct)
                accounts_used.add(accrual_acct)
                lines = [
                    f'{tx_date} * "{payee}" "{narration}"',
                    f'  tx_id: "{_bc_escape(tx_id)}"',
                    f'  source: "{_bc_escape(str(tx["source"] or ""))}"',
                    f"  {unassigned_acct:<52} {cents_to_dollars(cost_cents):>12} {cur}",
                    (
                        f"  {accrual_acct:<52} "
                        f"{cents_to_dollars(-cost_cents):>12} {cur}"
                    ),
                ]
                _record_currency(cur)
                emitted_blocks.append((tx_date, tx_id, "\n".join(lines)))

    emitted_blocks.sort(key=lambda item: (item[0], item[1]))
    operating_currencies = (
        emitted_currencies if emitted_currencies else ["USD"]
    )
    open_date = (
        min(item[0] for item in emitted_blocks)
        if emitted_blocks
        else fallback_date
    )
    query_date = (
        max(item[0] for item in emitted_blocks)
        if emitted_blocks
        else fallback_date
    )
    tx_blocks = [item[2] for item in emitted_blocks]

    header_lines = [
        f'option "title" "{_bc_escape(title)}"',
        *[f'option "operating_currency" "{c}"' for c in operating_currencies],
        f"; Scenario: {_bc_escape(scenario)}",
    ]
    if fava_extension:
        cfg: dict[str, str] = {"scenario": scenario}
        if fava_db_path:
            cfg["db"] = fava_db_path
        header_lines.append(
            f'{open_date} custom "fava-extension" '
            f'"grantkit.ledger.fava_ext" "{_bc_escape(repr(cfg))}"'
        )
    header_lines.append("")

    query_lines = (
        [
            f'{query_date} query "{_bc_escape(qname)}" "{_bc_escape(qbql)}"'
            for qname, qbql in _BEANCOUNT_QUERIES
        ]
        if include_queries
        else []
    )
    open_lines = [f"{open_date} open {acct}" for acct in sorted(accounts_used)]

    sections = ["\n".join(header_lines)]
    if query_lines:
        sections.append("\n".join(query_lines))
    sections.append("\n".join(open_lines))
    if excluded_comments:
        sections.append("\n".join(excluded_comments))
    if tx_blocks:
        sections.append("\n\n".join(tx_blocks))
    return "\n\n".join(sections).rstrip() + "\n"


def export_beancount(
    conn: sqlite3.Connection,
    out_path: Path,
    scenario: str = "default",
    *,
    title: str = "Grant Allocation Ledger",
    checking_account: str = "Assets:Operating:Checking",
    private: bool = True,
    include_queries: bool = True,
    fava_extension: bool = False,
    fava_db_path: Optional[str] = None,
) -> Path:
    """Export a balanced double-entry Beancount journal for ``scenario``."""
    payload = render_beancount(
        conn,
        scenario=scenario,
        title=title,
        checking_account=checking_account,
        include_queries=include_queries,
        fava_extension=fava_extension,
        fava_db_path=fava_db_path,
    )
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if private:
        fd = os.open(dest, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.chmod(dest, 0o600)
    else:
        dest.write_text(payload, encoding="utf-8")
    return dest

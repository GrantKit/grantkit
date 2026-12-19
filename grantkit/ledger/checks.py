"""Audit invariant checks for the GrantKit grant ledger.

All findings are returned as GrantKit's native :class:`CheckItem` and
:class:`CheckResult` objects from :mod:`grantkit.core.checks`.
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from ..core.checks import CheckItem, CheckResult
from .schema import format_dollars, has_column, has_table

SETTLED_STATUSES = frozenset({"PAID", "CLEARED", "SETTLED"})
_PERSONNEL_LINE_KEYWORDS = (
    "personnel",
    "salary",
    "salaries",
    "fringe",
    "wage",
)
_PAYEE_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_payee(payee: str) -> str:
    """Normalize a payee name for cross-source duplicate matching."""
    cleaned = _PAYEE_NON_ALNUM_RE.sub(" ", payee.lower()).strip()
    return " ".join(cleaned.split())


def _parse_iso_date(raw: str) -> Optional[date]:
    text = (raw or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def compute_grant_indirect_base(
    conn: sqlite3.Connection,
    grant_id: str,
    scenario: str,
    indirect_base: str = "mtdc",
) -> tuple[int, int, int]:
    """Compute ``(direct_cents, excluded_cents, eligible_base_cents)``.

    Supports:
    * ``mtdc`` (2 CFR 200.414(f)): direct costs minus allocations marked
      ``mtdc_excluded`` either on the allocation row or on the grant's
      ``grant_budget_lines`` entry.
    * ``tdc``: total direct costs.
    * ``personnel``: direct costs on payroll transactions or personnel
      budget lines.
    """
    has_alloc_excl = has_column(conn, "allocations", "mtdc_excluded")
    has_gbl = has_table(conn, "grant_budget_lines")

    alloc_excl_expr = "a.mtdc_excluded" if has_alloc_excl else "0"
    if has_gbl:
        gbl_join = (
            "LEFT JOIN grant_budget_lines gbl "
            "ON gbl.grant_id = a.grant_id "
            "AND gbl.budget_line = a.budget_line"
        )
        gbl_excl_expr = "COALESCE(gbl.mtdc_excluded, 0)"
    else:
        gbl_join = ""
        gbl_excl_expr = "0"

    rows = conn.execute(
        f"""
        SELECT
            a.amount_cents,
            a.budget_line,
            a.tier,
            t.tx_type,
            {alloc_excl_expr} AS alloc_mtdc_excl,
            {gbl_excl_expr} AS gbl_mtdc_excl
        FROM allocations a
        JOIN transactions t ON t.tx_id = a.tx_id
        {gbl_join}
        WHERE a.grant_id = ?
          AND a.scenario = ?
        """,
        (grant_id, scenario),
    ).fetchall()

    direct_cents = 0
    mtdc_excluded_cents = 0
    personnel_cents = 0

    for row in rows:
        tier = str(row["tier"] or "").lower()
        line = str(row["budget_line"] or "").lower()
        if tier == "indirect" or line.startswith("indirect"):
            continue
        amt = int(row["amount_cents"])
        direct_cents += amt
        if int(row["alloc_mtdc_excl"] or 0) or int(row["gbl_mtdc_excl"] or 0):
            mtdc_excluded_cents += amt
        tx_type = str(row["tx_type"] or "").lower()
        if tx_type == "payroll" or any(
            kw in line for kw in _PERSONNEL_LINE_KEYWORDS
        ):
            personnel_cents += amt

    base_kind = (indirect_base or "mtdc").strip().lower()
    if base_kind == "mtdc":
        eligible = max(direct_cents - mtdc_excluded_cents, 0)
        return direct_cents, mtdc_excluded_cents, eligible
    if base_kind == "personnel":
        eligible = max(personnel_cents, 0)
        return direct_cents, direct_cents - eligible, eligible
    # "tdc" or any custom direct base falls back to total direct costs.
    eligible = max(direct_cents, 0)
    return direct_cents, 0, eligible


def check_ledger(
    conn: sqlite3.Connection, *, scenario: Optional[str] = None
) -> CheckResult:
    """Run all grant-ledger audit invariants and return a ``CheckResult``.

    If ``scenario`` is ``None``, every scenario present in ``allocations``
    is audited.
    """
    items: list[CheckItem] = []
    items += _check_source_tieouts(conn)
    items += _check_no_overallocated_tx(conn, scenario)
    items += _check_excluded_tx_not_allocated(conn, scenario)
    items += _check_person_month_cap(conn, scenario)
    items += _check_grant_award_cap(conn, scenario)
    items += _check_indirect_cap(conn, scenario)
    items += _check_window_compliance(conn, scenario)
    items += _check_fund_isolation(conn, scenario)
    items += _check_currency_match(conn, scenario)
    items += _check_cross_source_duplicates(conn)
    items += _check_unpaid_allocations(conn, scenario)
    items += _check_budget_line_variance(conn, scenario)
    return CheckResult(items=items)


def _check_source_tieouts(conn: sqlite3.Connection) -> list[CheckItem]:
    rows = conn.execute("""
        SELECT source_name, expected_cents, ingested_cents,
               diff_cents, row_count, status
        FROM source_tieouts
        ORDER BY source_name
        """).fetchall()
    errors: list[CheckItem] = []
    for row in rows:
        diff = int(row["diff_cents"])
        status = str(row["status"])
        if diff != 0 or status.upper() in {
            "MISMATCH",
            "ERROR",
            "FAIL",
            "FAILED",
        }:
            errors.append(
                CheckItem(
                    level="error",
                    rule="ledger_source_tieout",
                    section=str(row["source_name"]),
                    message=(
                        f"Source '{row['source_name']}' tie-out mismatch: "
                        f"ingested {format_dollars(int(row['ingested_cents']))}"
                        f" vs expected "
                        f"{format_dollars(int(row['expected_cents']))} "
                        f"(diff {format_dollars(diff)}, "
                        f"{int(row['row_count'])} row(s))."
                    ),
                )
            )
    if errors:
        return errors
    msg = (
        f"All {len(rows)} source(s) tie out to the cent."
        if rows
        else "No sources recorded in source_tieouts yet."
    )
    return [CheckItem(level="pass", rule="ledger_source_tieout", message=msg)]


def _check_no_overallocated_tx(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    params: list[object] = []
    scen_filter = ""
    if scenario is not None:
        scen_filter = "AND a.scenario = ?"
        params.append(scenario)

    cur_expr = (
        "t.currency"
        if has_column(conn, "transactions", "currency")
        else "'USD' AS currency"
    )
    rows = conn.execute(
        f"""
        SELECT
            a.tx_id,
            a.scenario,
            t.payee,
            t.service_date,
            t.cost_cents,
            t.is_direct_cash,
            {cur_expr},
            SUM(a.amount_cents) AS allocated_cents
        FROM allocations a
        JOIN transactions t ON t.tx_id = a.tx_id
        WHERE 1 = 1 {scen_filter}
        GROUP BY a.tx_id, a.scenario
        ORDER BY a.scenario, a.tx_id
        """,
        params,
    ).fetchall()

    errors: list[CheckItem] = []
    for row in rows:
        cost = int(row["cost_cents"])
        alloc = int(row["allocated_cents"])
        is_cash = int(row["is_direct_cash"])
        cur = str(row["currency"] or "USD")
        over_positive = cost > 0 and alloc > cost
        over_nonpositive_cash = is_cash == 1 and cost <= 0 and alloc > 0
        if over_positive or over_nonpositive_cash:
            excess = alloc - max(cost, 0)
            errors.append(
                CheckItem(
                    level="error",
                    rule="ledger_no_overallocated_tx",
                    section=f"{row['tx_id']} ({row['scenario']})",
                    message=(
                        f"Transaction '{row['tx_id']}' ({row['payee']}, "
                        f"{row['service_date']}) allocated "
                        f"{format_dollars(alloc, currency=cur)} > cost "
                        f"{format_dollars(cost, currency=cur)} in scenario "
                        f"'{row['scenario']}' (excess "
                        f"{format_dollars(excess, currency=cur)})."
                    ),
                )
            )
    if errors:
        return errors
    return [
        CheckItem(
            level="pass",
            rule="ledger_no_overallocated_tx",
            message=(
                f"All {len(rows)} allocated transaction-scenario pair(s) "
                "are within transaction cost."
            ),
        )
    ]


def _check_excluded_tx_not_allocated(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    if not has_table(conn, "excluded_transactions"):
        return []
    params: list[object] = []
    scen_filter = ""
    if scenario is not None:
        scen_filter = "AND a.scenario = ?"
        params.append(scenario)

    rows = conn.execute(
        f"""
        SELECT
            a.tx_id,
            a.scenario,
            e.duplicate_of,
            e.reason,
            SUM(a.amount_cents) AS allocated_cents
        FROM allocations a
        JOIN excluded_transactions e ON e.tx_id = a.tx_id
        WHERE 1 = 1 {scen_filter}
        GROUP BY a.tx_id, a.scenario
        HAVING SUM(a.amount_cents) != 0
        ORDER BY a.scenario, a.tx_id
        """,
        params,
    ).fetchall()
    errors: list[CheckItem] = []
    for row in rows:
        dup_note = (
            f" (duplicate of '{row['duplicate_of']}')"
            if row["duplicate_of"]
            else ""
        )
        errors.append(
            CheckItem(
                level="error",
                rule="ledger_excluded_tx_allocated",
                section=f"{row['tx_id']} ({row['scenario']})",
                message=(
                    f"Excluded duplicate transaction '{row['tx_id']}'"
                    f"{dup_note} has "
                    f"{format_dollars(int(row['allocated_cents']))} allocated "
                    f"in scenario '{row['scenario']}'."
                ),
            )
        )
    return errors


def _check_person_month_cap(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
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

    if scenario is not None:
        scenarios = [scenario]
    else:
        scenarios = [
            str(r["scenario"])
            for r in conn.execute(
                "SELECT DISTINCT scenario FROM allocations ORDER BY scenario"
            ).fetchall()
        ]

    payroll_rows = conn.execute(f"""
        SELECT payee, service_month, SUM(cost_cents) AS payroll_cents
        FROM transactions
        WHERE lower(tx_type) IN ('payroll', 'payroll_w2', 'payroll_1099')
          AND cost_cents > 0
          AND payee != ''
          AND service_month != ''
          {exclude_clause}
        GROUP BY payee, service_month
        ORDER BY payee, service_month
        """).fetchall()
    payroll_map = {
        (str(r["payee"]), str(r["service_month"])): int(r["payroll_cents"])
        for r in payroll_rows
    }

    errors: list[CheckItem] = []
    checked = 0
    for scen in scenarios:
        alloc_rows = conn.execute(
            f"""
            SELECT
                t.payee,
                t.service_month,
                SUM(a.amount_cents) AS allocated_cents
            FROM allocations a
            JOIN transactions t ON t.tx_id = a.tx_id
            WHERE a.scenario = ?
              AND lower(t.tx_type) IN ('payroll', 'payroll_w2', 'payroll_1099')
              AND t.cost_cents > 0
              AND t.payee != ''
              AND t.service_month != ''
              {t_exclude_clause}
            GROUP BY t.payee, t.service_month
            ORDER BY t.payee, t.service_month
            """,
            (scen,),
        ).fetchall()
        for row in alloc_rows:
            key = (str(row["payee"]), str(row["service_month"]))
            payroll_cents = payroll_map.get(key, 0)
            allocated_cents = int(row["allocated_cents"])
            checked += 1
            if payroll_cents > 0 and allocated_cents > payroll_cents:
                pct = (
                    Decimal(allocated_cents)
                    * Decimal("100")
                    / Decimal(payroll_cents)
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                pct_str = ">100.00%" if pct == Decimal("100.00") else f"{pct}%"
                errors.append(
                    CheckItem(
                        level="error",
                        rule="ledger_person_month_cap",
                        section=f"{key[0]} ({key[1]}, {scen})",
                        message=(
                            f"{key[0]} in {key[1]} (scenario '{scen}') "
                            f"allocated {format_dollars(allocated_cents)} on "
                            f"{format_dollars(payroll_cents)} positive payroll"
                            f" ({pct_str}), exceeding 100.00% effort cap."
                        ),
                        citation="2 CFR 200.430(g)(1)(iii)",
                    )
                )

    if errors:
        return errors
    return [
        CheckItem(
            level="pass",
            rule="ledger_person_month_cap",
            message=(
                f"All {checked} allocated person-month(s) are <= 100.00% "
                "of positive payroll runs."
            ),
            citation="2 CFR 200.430(g)(1)(iii)",
        )
    ]


def _check_grant_award_cap(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    if scenario is not None:
        scenarios = [scenario]
    else:
        scenarios = [
            str(r["scenario"])
            for r in conn.execute(
                "SELECT DISTINCT scenario FROM allocations ORDER BY scenario"
            ).fetchall()
        ]
        if not scenarios:
            scenarios = ["default"]

    g_cur_expr = (
        "currency"
        if has_column(conn, "grants", "currency")
        else "'USD' AS currency"
    )
    grants = conn.execute(
        f"SELECT grant_id, name, award_cents, {g_cur_expr} FROM grants "
        "ORDER BY grant_id"
    ).fetchall()

    errors: list[CheckItem] = []
    checked = 0
    for scen in scenarios:
        alloc_map = {
            str(r["grant_id"]): int(r["total_cents"])
            for r in conn.execute(
                """
                SELECT grant_id, SUM(amount_cents) AS total_cents
                FROM allocations
                WHERE scenario = ?
                GROUP BY grant_id
                """,
                (scen,),
            ).fetchall()
        }
        for grant in grants:
            gid = str(grant["grant_id"])
            award = int(grant["award_cents"])
            cur = str(grant["currency"] or "USD")
            total = alloc_map.get(gid, 0)
            checked += 1
            if total > award:
                errors.append(
                    CheckItem(
                        level="error",
                        rule="ledger_grant_award_cap",
                        section=f"{gid} ({scen})",
                        message=(
                            f"Grant '{gid}' ({grant['name']}) in scenario "
                            f"'{scen}' allocated "
                            f"{format_dollars(total, currency=cur)} > award "
                            f"{format_dollars(award, currency=cur)} (over by "
                            f"{format_dollars(total - award, currency=cur)})."
                        ),
                    )
                )

    if errors:
        return errors
    return [
        CheckItem(
            level="pass",
            rule="ledger_grant_award_cap",
            message=(
                f"All {checked} grant-scenario pair(s) are within award caps."
            ),
        )
    ]


def _check_indirect_cap(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    if scenario is not None:
        scenarios = [scenario]
    else:
        scenarios = [
            str(r["scenario"])
            for r in conn.execute(
                "SELECT DISTINCT scenario FROM allocations ORDER BY scenario"
            ).fetchall()
        ]
        if not scenarios:
            scenarios = ["default"]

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
        SELECT grant_id, name, indirect_rate_bps, {g_base_expr}, {g_cur_expr}
        FROM grants
        ORDER BY grant_id
        """).fetchall()

    errors: list[CheckItem] = []
    for scen in scenarios:
        ind_map = {
            str(r["grant_id"]): int(r["indirect_cents"])
            for r in conn.execute(
                """
                SELECT grant_id, SUM(amount_cents) AS indirect_cents
                FROM allocations
                WHERE scenario = ?
                  AND (
                      lower(tier) = 'indirect'
                      OR lower(budget_line) LIKE 'indirect%'
                  )
                GROUP BY grant_id
                """,
                (scen,),
            ).fetchall()
        }
        for grant in grants:
            gid = str(grant["grant_id"])
            rate_bps = int(grant["indirect_rate_bps"] or 0)
            base_kind = str(grant["indirect_base"] or "mtdc").lower()
            cur = str(grant["currency"] or "USD")
            indirect_cents = ind_map.get(gid, 0)
            direct_cents, excluded_cents, eligible_base = (
                compute_grant_indirect_base(conn, gid, scen, base_kind)
            )
            max_indirect = (eligible_base * rate_bps) // 10000
            tolerance = 1 if rate_bps > 0 else 0
            if indirect_cents > max_indirect + tolerance:
                rate_pct = Decimal(rate_bps) / Decimal("100")
                excl_note = (
                    f" after {format_dollars(excluded_cents, currency=cur)} "
                    f"{base_kind.upper()} exclusions"
                    if excluded_cents > 0
                    else ""
                )
                cite = "2 CFR 200.414(f)" if base_kind == "mtdc" else None
                errors.append(
                    CheckItem(
                        level="error",
                        rule="ledger_indirect_cap",
                        section=f"{gid} ({scen})",
                        message=(
                            f"Grant '{gid}' in scenario '{scen}' indirect "
                            f"{format_dollars(indirect_cents, currency=cur)} "
                            f"exceeds cap "
                            f"{format_dollars(max_indirect, currency=cur)} "
                            f"({rate_pct:.2f}% of "
                            f"{format_dollars(eligible_base, currency=cur)} "
                            f"{base_kind.upper()} base{excl_note}, direct "
                            f"{format_dollars(direct_cents, currency=cur)})."
                        ),
                        citation=cite,
                    )
                )

    if errors:
        return errors
    return [
        CheckItem(
            level="pass",
            rule="ledger_indirect_cap",
            message=(
                "All grant indirect allocations are within authorized "
                "rate caps."
            ),
        )
    ]


def _check_window_compliance(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    has_liq = has_column(conn, "grants", "liquidation_days")
    liq_expr = "g.liquidation_days" if has_liq else "0 AS liquidation_days"
    has_pre = has_column(conn, "grants", "pre_award_days")
    pre_expr = "g.pre_award_days" if has_pre else "0 AS pre_award_days"
    has_win_exc = has_column(conn, "allocations", "window_exception")
    win_exc_expr = (
        "a.window_exception" if has_win_exc else "'' AS window_exception"
    )

    params: list[object] = []
    scen_filter = ""
    if scenario is not None:
        scen_filter = "AND a.scenario = ?"
        params.append(scenario)

    rows = conn.execute(
        f"""
        SELECT
            a.alloc_id,
            a.tx_id,
            a.grant_id,
            a.scenario,
            {win_exc_expr},
            t.payee,
            t.service_date,
            t.paid_date,
            t.is_direct_cash,
            g.start_date,
            g.end_date,
            {pre_expr},
            {liq_expr}
        FROM allocations a
        JOIN transactions t ON t.tx_id = a.tx_id
        JOIN grants g ON g.grant_id = a.grant_id
        WHERE 1 = 1 {scen_filter}
        ORDER BY a.scenario, a.grant_id, t.service_date, a.tx_id
        """,
        params,
    ).fetchall()

    findings: list[CheckItem] = []
    for row in rows:
        win_exc = str(row["window_exception"] or "").strip()
        start = _parse_iso_date(str(row["start_date"] or ""))
        end = _parse_iso_date(str(row["end_date"] or ""))
        svc = _parse_iso_date(str(row["service_date"] or ""))
        pre_days = int(row["pre_award_days"] or 0)
        liq_days = int(row["liquidation_days"] or 0)

        earliest = start - timedelta(days=pre_days) if start else None
        if svc is not None:
            before_start = earliest is not None and svc < earliest
            after_end = end is not None and svc > end
            if before_start or after_end:
                window_str = (
                    f"[{earliest.isoformat() if earliest else '...'}.."
                    f"{end.isoformat() if end else '...'}]"
                )
                if win_exc:
                    findings.append(
                        CheckItem(
                            level="warning",
                            rule="ledger_window_compliance",
                            section=f"{row['grant_id']} ({row['scenario']})",
                            message=(
                                f"Allocation on tx '{row['tx_id']}' "
                                f"({row['payee']}, service_date "
                                f"{svc.isoformat()}) is outside grant "
                                f"'{row['grant_id']}' window {window_str} "
                                f"(pre_award_days={pre_days}; "
                                f"window_exception: {win_exc})."
                            ),
                            citation="2 CFR 200.403(h)",
                        )
                    )
                else:
                    findings.append(
                        CheckItem(
                            level="error",
                            rule="ledger_window_compliance",
                            section=f"{row['grant_id']} ({row['scenario']})",
                            message=(
                                f"Allocation on tx '{row['tx_id']}' "
                                f"({row['payee']}, service_date "
                                f"{svc.isoformat()}) is outside grant "
                                f"'{row['grant_id']}' window {window_str} "
                                f"(pre_award_days={pre_days}; set "
                                "window_exception for an authorized "
                                "exception)."
                            ),
                            citation="2 CFR 200.403(h)",
                        )
                    )

        if (
            liq_days > 0
            and end is not None
            and int(row["is_direct_cash"] or 0) == 1
        ):
            paid = _parse_iso_date(str(row["paid_date"] or ""))
            liq_deadline = end + timedelta(days=liq_days)
            if paid is not None and paid > liq_deadline:
                if win_exc:
                    findings.append(
                        CheckItem(
                            level="warning",
                            rule="ledger_window_compliance",
                            section=f"{row['grant_id']} ({row['scenario']})",
                            message=(
                                f"Allocation on tx '{row['tx_id']}' "
                                f"({row['payee']}, paid_date "
                                f"{paid.isoformat()}) exceeds grant "
                                f"'{row['grant_id']}' liquidation deadline "
                                f"{liq_deadline.isoformat()} "
                                f"(end_date + {liq_days}d; "
                                f"window_exception: {win_exc})."
                            ),
                            citation="2 CFR 200.344(b)",
                        )
                    )
                else:
                    findings.append(
                        CheckItem(
                            level="error",
                            rule="ledger_window_compliance",
                            section=f"{row['grant_id']} ({row['scenario']})",
                            message=(
                                f"Allocation on tx '{row['tx_id']}' "
                                f"({row['payee']}, paid_date "
                                f"{paid.isoformat()}) exceeds grant "
                                f"'{row['grant_id']}' liquidation deadline "
                                f"{liq_deadline.isoformat()} "
                                f"(end_date + {liq_days}d; set "
                                "window_exception for an authorized "
                                "exception)."
                            ),
                            citation="2 CFR 200.344(b)",
                        )
                    )

    if findings:
        return findings
    return [
        CheckItem(
            level="pass",
            rule="ledger_window_compliance",
            message=(
                "All allocated transactions fall within grant performance "
                "and liquidation windows."
            ),
        )
    ]


def _check_fund_isolation(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    has_fund_exc = has_column(conn, "allocations", "fund_exception")
    fund_exc_expr = (
        "a.fund_exception" if has_fund_exc else "'' AS fund_exception"
    )

    params: list[object] = []
    scen_filter = ""
    if scenario is not None:
        scen_filter = "AND a.scenario = ?"
        params.append(scenario)

    rows = conn.execute(
        f"""
        SELECT
            a.tx_id,
            a.grant_id,
            a.scenario,
            {fund_exc_expr},
            t.payee,
            t.fund AS tx_fund,
            g.fund AS grant_fund
        FROM allocations a
        JOIN transactions t ON t.tx_id = a.tx_id
        JOIN grants g ON g.grant_id = a.grant_id
        WHERE t.is_direct_cash = 1
          {scen_filter}
        ORDER BY a.scenario, a.grant_id, a.tx_id
        """,
        params,
    ).fetchall()

    findings: list[CheckItem] = []
    for row in rows:
        tx_fund = str(row["tx_fund"] or "").strip()
        grant_fund = str(row["grant_fund"] or "").strip()
        if (
            not tx_fund
            or not grant_fund
            or tx_fund.lower() == grant_fund.lower()
        ):
            continue
        fund_exc = str(row["fund_exception"] or "").strip()
        if fund_exc:
            findings.append(
                CheckItem(
                    level="warning",
                    rule="ledger_fund_isolation",
                    section=f"{row['grant_id']} ({row['scenario']})",
                    message=(
                        f"Cross-fund allocation on tx '{row['tx_id']}' "
                        f"({row['payee']}, tx fund '{tx_fund}') -> grant "
                        f"'{row['grant_id']}' (grant fund '{grant_fund}'; "
                        f"fund_exception: {fund_exc})."
                    ),
                )
            )
        else:
            findings.append(
                CheckItem(
                    level="error",
                    rule="ledger_fund_isolation",
                    section=f"{row['grant_id']} ({row['scenario']})",
                    message=(
                        f"Cross-fund allocation on tx '{row['tx_id']}' "
                        f"({row['payee']}, tx fund '{tx_fund}') -> grant "
                        f"'{row['grant_id']}' (grant fund '{grant_fund}'; "
                        "set fund_exception to document an authorized "
                        "cross-fund recharge)."
                    ),
                )
            )

    if findings:
        return findings
    return [
        CheckItem(
            level="pass",
            rule="ledger_fund_isolation",
            message=(
                "All allocated direct-cash transactions match their "
                "grant's fund."
            ),
        )
    ]


def _check_currency_match(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    tx_cur_expr = (
        "t.currency"
        if has_column(conn, "transactions", "currency")
        else "'USD'"
    )
    g_cur_expr = (
        "g.currency" if has_column(conn, "grants", "currency") else "'USD'"
    )

    params: list[object] = []
    scen_filter = ""
    if scenario is not None:
        scen_filter = "AND a.scenario = ?"
        params.append(scenario)

    rows = conn.execute(
        f"""
        SELECT
            a.tx_id,
            a.grant_id,
            a.scenario,
            t.payee,
            {tx_cur_expr} AS tx_currency,
            {g_cur_expr} AS grant_currency
        FROM allocations a
        JOIN transactions t ON t.tx_id = a.tx_id
        JOIN grants g ON g.grant_id = a.grant_id
        WHERE 1 = 1 {scen_filter}
        ORDER BY a.scenario, a.grant_id, a.tx_id
        """,
        params,
    ).fetchall()

    errors: list[CheckItem] = []
    for row in rows:
        tx_cur = str(row["tx_currency"] or "USD").strip().upper()
        grant_cur = str(row["grant_currency"] or "USD").strip().upper()
        if tx_cur != grant_cur:
            errors.append(
                CheckItem(
                    level="error",
                    rule="ledger_currency_match",
                    section=f"{row['grant_id']} ({row['scenario']})",
                    message=(
                        f"Currency mismatch on tx '{row['tx_id']}' "
                        f"({row['payee']}, {tx_cur}) allocated to grant "
                        f"'{row['grant_id']}' ({grant_cur}); convert "
                        "transaction to grant currency before allocating."
                    ),
                )
            )

    if errors:
        return errors
    return [
        CheckItem(
            level="pass",
            rule="ledger_currency_match",
            message=(
                "All allocated transactions match their grant's currency."
            ),
        )
    ]


def _check_cross_source_duplicates(
    conn: sqlite3.Connection,
) -> list[CheckItem]:
    has_excl = has_table(conn, "excluded_transactions")
    exclude_clause = (
        "AND tx_id NOT IN (SELECT tx_id FROM excluded_transactions)"
        if has_excl
        else ""
    )
    excl_count = (
        int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM excluded_transactions"
            ).fetchone()["n"]
        )
        if has_excl
        else 0
    )

    tx_cur_expr = (
        "currency"
        if has_column(conn, "transactions", "currency")
        else "'USD' AS currency"
    )
    rows = conn.execute(f"""
        SELECT tx_id, source, payee, paid_date, cost_cents, {tx_cur_expr}
        FROM transactions
        WHERE is_direct_cash = 1
          AND cost_cents > 0
          AND payee != ''
          AND paid_date != ''
          {exclude_clause}
        ORDER BY paid_date, source, tx_id
        """).fetchall()

    buckets: dict[tuple[str, int], list[tuple[sqlite3.Row, date]]] = (
        defaultdict(list)
    )
    for row in rows:
        norm = normalize_payee(str(row["payee"]))
        paid = _parse_iso_date(str(row["paid_date"]))
        if not norm or paid is None:
            continue
        buckets[(norm, int(row["cost_cents"]))].append((row, paid))

    warnings: list[CheckItem] = []
    for entries in buckets.values():
        if len(entries) < 2:
            continue
        for idx, (row_a, date_a) in enumerate(entries):
            for row_b, date_b in entries[idx + 1 :]:
                if str(row_a["source"]) == str(row_b["source"]):
                    continue
                delta_days = abs((date_b - date_a).days)
                if delta_days <= 7:
                    cur = str(row_a["currency"] or "USD")
                    cost = int(row_a["cost_cents"])
                    warnings.append(
                        CheckItem(
                            level="warning",
                            rule="ledger_cross_source_duplicates",
                            section=f"{row_a['tx_id']} / {row_b['tx_id']}",
                            message=(
                                f"Possible cross-source duplicate for "
                                f"'{row_a['payee']}' "
                                f"({format_dollars(cost, currency=cur)}): "
                                f"'{row_a['tx_id']}' (source "
                                f"'{row_a['source']}', paid "
                                f"{row_a['paid_date']}) vs "
                                f"'{row_b['tx_id']}' (source "
                                f"'{row_b['source']}', paid "
                                f"{row_b['paid_date']}, {delta_days}d apart)."
                            ),
                        )
                    )

    if warnings:
        return warnings
    suffix = (
        f" ({excl_count} audited exclusion(s) recorded)."
        if excl_count > 0
        else "."
    )
    return [
        CheckItem(
            level="pass",
            rule="ledger_cross_source_duplicates",
            message=(
                "No unresolved cross-source duplicate direct-cash "
                f"transactions detected{suffix}"
            ),
        )
    ]


def _check_unpaid_allocations(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    params: list[object] = []
    scen_filter = ""
    if scenario is not None:
        scen_filter = "AND a.scenario = ?"
        params.append(scenario)

    t_cur_expr = (
        "t.currency"
        if has_column(conn, "transactions", "currency")
        else "'USD' AS currency"
    )
    rows = conn.execute(
        f"""
        SELECT
            a.tx_id,
            a.scenario,
            t.payee,
            t.service_date,
            t.status,
            {t_cur_expr},
            SUM(a.amount_cents) AS allocated_cents
        FROM allocations a
        JOIN transactions t ON t.tx_id = a.tx_id
        WHERE t.is_direct_cash = 1
          {scen_filter}
        GROUP BY a.tx_id, a.scenario
        ORDER BY a.scenario, a.tx_id
        """,
        params,
    ).fetchall()

    warnings: list[CheckItem] = []
    for row in rows:
        status = str(row["status"] or "").strip().upper()
        if status not in SETTLED_STATUSES:
            cur = str(row["currency"] or "USD")
            alloc = int(row["allocated_cents"])
            warnings.append(
                CheckItem(
                    level="warning",
                    rule="ledger_unpaid_allocations",
                    section=f"{row['tx_id']} ({row['scenario']})",
                    message=(
                        f"Allocated direct-cash tx '{row['tx_id']}' "
                        f"({row['payee']}, {row['service_date']}, "
                        f"{format_dollars(alloc, currency=cur)}) in scenario "
                        f"'{row['scenario']}' has status '{row['status']}' "
                        "(expected PAID/CLEARED/SETTLED)."
                    ),
                )
            )

    if warnings:
        return warnings
    return [
        CheckItem(
            level="pass",
            rule="ledger_unpaid_allocations",
            message=(
                "All allocated direct-cash transactions have "
                "PAID/CLEARED/SETTLED status."
            ),
        )
    ]


def _check_budget_line_variance(
    conn: sqlite3.Connection, scenario: Optional[str]
) -> list[CheckItem]:
    if not has_table(conn, "grant_budget_lines"):
        return []
    declared = conn.execute("""
        SELECT
            gbl.grant_id,
            gbl.budget_line,
            gbl.budgeted_cents,
            gbl.variance_warn_pct,
            g.currency
        FROM grant_budget_lines gbl
        JOIN grants g ON g.grant_id = gbl.grant_id
        ORDER BY gbl.grant_id, gbl.budget_line
        """).fetchall()
    if not declared:
        return []

    if scenario is not None:
        scenarios = [scenario]
    else:
        scenarios = [
            str(r["scenario"])
            for r in conn.execute(
                "SELECT DISTINCT scenario FROM allocations ORDER BY scenario"
            ).fetchall()
        ]
        if not scenarios:
            scenarios = ["default"]

    by_grant: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in declared:
        by_grant[str(row["grant_id"])].append(row)

    warnings: list[CheckItem] = []
    for scen in scenarios:
        for grant_id, line_rows in by_grant.items():
            actual_rows = conn.execute(
                """
                SELECT
                    budget_line,
                    tier,
                    SUM(amount_cents) AS actual_cents
                FROM allocations
                WHERE grant_id = ?
                  AND scenario = ?
                GROUP BY lower(budget_line), lower(tier)
                """,
                (grant_id, scen),
            ).fetchall()

            actual_by_lower: dict[str, int] = defaultdict(int)
            non_indirect_lines: dict[str, tuple[str, int]] = {}
            for arow in actual_rows:
                raw_line = str(arow["budget_line"] or "").strip()
                key = raw_line.lower()
                amt = int(arow["actual_cents"])
                actual_by_lower[key] += amt
                tier = str(arow["tier"] or "").lower()
                if tier != "indirect" and not key.startswith("indirect"):
                    prev_name, prev_amt = non_indirect_lines.get(
                        key, (raw_line or "Unclassified", 0)
                    )
                    non_indirect_lines[key] = (prev_name, prev_amt + amt)

            declared_keys: set[str] = set()
            cur = str(line_rows[0]["currency"] or "USD")
            for line_row in line_rows:
                line_name = str(line_row["budget_line"])
                key = line_name.lower()
                declared_keys.add(key)
                budgeted = int(line_row["budgeted_cents"])
                warn_pct = line_row["variance_warn_pct"]
                actual = actual_by_lower.get(key, 0)
                if warn_pct is not None:
                    ceiling = (budgeted * (100 + int(warn_pct))) // 100
                    threshold_desc = (
                        f"budget {format_dollars(budgeted, currency=cur)} "
                        f"(+{int(warn_pct)}% variance cap "
                        f"{format_dollars(ceiling, currency=cur)})"
                    )
                else:
                    ceiling = budgeted
                    threshold_desc = (
                        f"approved budget "
                        f"{format_dollars(budgeted, currency=cur)}"
                    )
                if actual > ceiling:
                    warnings.append(
                        CheckItem(
                            level="warning",
                            rule="ledger_budget_line_variance",
                            section=f"{grant_id}/{line_name} ({scen})",
                            message=(
                                f"Grant '{grant_id}' line '{line_name}' in "
                                f"scenario '{scen}' actual "
                                f"{format_dollars(actual, currency=cur)} "
                                f"exceeds {threshold_desc}."
                            ),
                        )
                    )

            for key, (display_name, amt) in sorted(non_indirect_lines.items()):
                if key not in declared_keys and amt > 0:
                    warnings.append(
                        CheckItem(
                            level="warning",
                            rule="ledger_budget_line_variance",
                            section=f"{grant_id}/{display_name} ({scen})",
                            message=(
                                f"Grant '{grant_id}' in scenario '{scen}' has "
                                f"{format_dollars(amt, currency=cur)} "
                                f"allocated to unbudgeted line "
                                f"'{display_name}'."
                            ),
                        )
                    )

    if warnings:
        return warnings
    return [
        CheckItem(
            level="pass",
            rule="ledger_budget_line_variance",
            message=(
                f"All {len(declared)} approved grant budget line(s) are "
                "within variance thresholds."
            ),
        )
    ]

"""Comprehensive tests for grantkit.ledger using purely synthetic fixtures."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import stat
from decimal import Decimal
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]
from click.testing import CliRunner

from grantkit.cli import main
from grantkit.ledger import (
    LedgerError,
    build_ledger_from_yaml,
    cents_to_dollars,
    check_ledger,
    dollars_to_cents,
    export_beancount,
    grant_burn_report,
    grant_category_summary,
    import_allocations,
    import_exclusions,
    import_grants_yaml,
    import_transactions_csv,
    init_db,
    person_effort_matrix,
    scenario_diff,
    unassigned_report,
)


def _rule_items(result, rule: str):
    return [item for item in result.items if item.rule == rule]


def _parse_beancount_balances(text: str) -> list[tuple[str, Decimal]]:
    """Parse every Beancount transaction and return (header, posting sum)."""
    tx_header_re = re.compile(r"^\d{4}-\d{2}-\d{2}\s+[*!]\s+")
    posting_re = re.compile(
        r"^\s+[A-Z][A-Za-z0-9:-]+\s+(-?\d+\.\d{2})\s+[A-Z]{3}"
    )
    results: list[tuple[str, Decimal]] = []
    current_header: str | None = None
    current_sum = Decimal("0.00")
    posting_count = 0

    for line in text.splitlines():
        if tx_header_re.match(line):
            if current_header is not None:
                assert (
                    posting_count >= 2
                ), f"Too few postings: {current_header}"
                results.append((current_header, current_sum))
            current_header = line
            current_sum = Decimal("0.00")
            posting_count = 0
        elif current_header is not None:
            match = posting_re.match(line)
            if match:
                current_sum += Decimal(match.group(1))
                posting_count += 1

    if current_header is not None:
        assert posting_count >= 2, f"Too few postings: {current_header}"
        results.append((current_header, current_sum))
    return results


# -- Money & schema tests -----------------------------------------------


def test_money_helpers_exact_cents():
    assert dollars_to_cents(100) == 10000
    assert dollars_to_cents(Decimal("12.345")) == 1235
    assert dollars_to_cents(Decimal("-12.345")) == -1235
    assert dollars_to_cents("$1,234.56") == 123456
    assert dollars_to_cents("(450.00)") == -45000
    assert dollars_to_cents("-$0.05") == -5
    assert dollars_to_cents("USD 2,500.10") == 250010

    assert cents_to_dollars(123456) == "1234.56"
    assert cents_to_dollars(0) == "0.00"
    assert cents_to_dollars(-50) == "-0.50"
    assert cents_to_dollars(5) == "0.05"
    assert dollars_to_cents(cents_to_dollars(-987654)) == -987654

    for bad in (True, False, "", "abc", float("nan"), float("inf")):
        with pytest.raises(LedgerError):
            dollars_to_cents(bad)  # type: ignore[arg-type]


def test_init_db_private_permissions_and_views(tmp_path: Path):
    db_path = tmp_path / "private_ledger.db"
    conn = init_db(db_path, private=True)
    try:
        mode = stat.S_IMODE(db_path.stat().st_mode)
        assert mode == 0o600

        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert fk == 1

        views = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'view'"
            ).fetchall()
        }
        assert {
            "v_tx_alloc_by_scenario",
            "v_overallocated_transactions",
            "v_person_month_audit",
            "v_grant_burn",
            "v_unassigned_summary",
        }.issubset(views)
    finally:
        conn.close()


def test_legacy_qb_account_schema_supported(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE grants (
            grant_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            funder TEXT DEFAULT '',
            fund TEXT DEFAULT 'general',
            start_date TEXT DEFAULT '',
            end_date TEXT DEFAULT '',
            award_cents INTEGER DEFAULT 0,
            indirect_rate_bps INTEGER DEFAULT 0,
            indirect_base TEXT DEFAULT 'mtdc',
            pre_award_days INTEGER DEFAULT 0,
            status TEXT DEFAULT 'active',
            currency TEXT DEFAULT 'USD'
        );
        CREATE TABLE transactions (
            tx_id TEXT PRIMARY KEY,
            source TEXT DEFAULT '',
            fund TEXT DEFAULT 'general',
            period TEXT DEFAULT '',
            service_date TEXT DEFAULT '',
            service_month TEXT DEFAULT '',
            paid_date TEXT DEFAULT '',
            status TEXT DEFAULT 'PAID',
            tx_type TEXT DEFAULT 'expense',
            qb_account TEXT DEFAULT '',
            payee TEXT DEFAULT '',
            description TEXT DEFAULT '',
            cost_cents INTEGER DEFAULT 0,
            is_direct_cash INTEGER DEFAULT 1,
            currency TEXT DEFAULT 'USD',
            metadata_json TEXT DEFAULT '{}'
        );
        CREATE TABLE allocations (
            alloc_id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_id TEXT NOT NULL,
            grant_id TEXT NOT NULL,
            scenario TEXT DEFAULT 'default',
            budget_line TEXT DEFAULT '',
            amount_cents INTEGER NOT NULL,
            tier TEXT DEFAULT 'direct',
            rule_cite TEXT DEFAULT '',
            note TEXT DEFAULT ''
        );
        CREATE TABLE source_tieouts (
            source_name TEXT PRIMARY KEY,
            expected_cents INTEGER NOT NULL,
            ingested_cents INTEGER NOT NULL,
            diff_cents INTEGER NOT NULL,
            row_count INTEGER NOT NULL,
            status TEXT NOT NULL
        );
        INSERT INTO grants (grant_id, name, funder, fund, start_date, end_date, award_cents)
        VALUES ('grant-legacy', 'Legacy Grant', 'Foundation Alpha', 'main', '2026-01-01', '2026-12-31', 5000000);
        INSERT INTO transactions
            (tx_id, source, fund, period, service_date, service_month, paid_date,
             status, tx_type, qb_account, payee, description, cost_cents, is_direct_cash)
        VALUES
            ('TX-1', 'legacy_qbo', 'main', '2026-Q1', '2026-02-01', '2026-02',
             '2026-02-01', 'PAID', 'expense', 'Cloud Compute', 'Cloud Vendor Co',
             'Compute cluster', 250000, 1);
        INSERT INTO allocations (tx_id, grant_id, scenario, budget_line, amount_cents, tier)
        VALUES ('TX-1', 'grant-legacy', 'default', 'Cloud', 250000, 'direct');
        INSERT INTO source_tieouts VALUES ('legacy_qbo', 250000, 250000, 0, 1, 'OK');
        """)
    conn.commit()
    try:
        res = check_ledger(conn)
        assert res.errors == 0
        assert res.warnings == 0
        burn = grant_burn_report(conn)
        assert burn[0]["direct_cents"] == 250000
        unassigned = unassigned_report(conn)
        assert unassigned[0]["unassigned_cents"] == 0
        summary = grant_category_summary(conn, "grant-legacy")
        assert summary["has_budget_lines"] is False
        bc_path = export_beancount(conn, tmp_path / "legacy.beancount")
        balances = _parse_beancount_balances(bc_path.read_text("utf-8"))
        assert len(balances) == 1
        assert balances[0][1] == Decimal("0.00")
    finally:
        conn.close()


# -- Importer preset tests ----------------------------------------------


def test_all_four_csv_presets_and_source_tieouts(tmp_path: Path):
    conn = init_db(":memory:")
    try:
        # 1. Canonical preset
        canon_csv = tmp_path / "canonical.csv"
        canon_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,"
            "description,amount\n"
            "CAN-1,2026-01-10,2026-01-12,PAID,expense,Software,Cloud Vendor Co,"
            "Hosting,1200.50\n"
            "CAN-2,2026-01-20,2026-01-20,PENDING,expense,Travel,Rail Transit,"
            "Conference trip,300.00\n",
            encoding="utf-8",
        )
        t_canon = import_transactions_csv(
            conn,
            canon_csv,
            preset="canonical",
            source_name="canon_src",
            fund="main",
            period="2026-Q1",
            expected_total=Decimal("1500.50"),
        )
        assert t_canon.status == "OK"
        assert t_canon.diff_cents == 0
        assert t_canon.ingested_cents == 150050
        assert (
            t_canon.source_sha256
            == hashlib.sha256(canon_csv.read_bytes()).hexdigest()
        )

        # 2. QuickBooks preset (MM/DD/YYYY + Debit/Credit + Total footer)
        qbo_csv = tmp_path / "qbo.csv"
        qbo_csv.write_text(
            "Date,Transaction Type,Name,Memo/Description,Account,Debit,Credit,Clr\n"
            '01/15/2026,Expense,Lab Hardware Inc,Test bench,Equipment,"4,500.00",,R\n'
            "2026-01-18,Bill,Lab Hardware Inc,Refund,Equipment,,100.00,C\n"
            ",Total,,,,4500.00,100.00,\n",
            encoding="utf-8",
        )
        t_qbo = import_transactions_csv(
            conn,
            qbo_csv,
            preset="quickbooks",
            source_name="qbo_q1",
            fund="main",
            period="2026-Q1",
            expected_total=Decimal("4400.00"),
        )
        assert t_qbo.status == "OK"
        assert t_qbo.row_count == 2
        assert t_qbo.ingested_cents == 440000
        qbo_rows = conn.execute(
            "SELECT tx_id, service_date, status, cost_cents FROM transactions "
            "WHERE source = 'qbo_q1' ORDER BY tx_id"
        ).fetchall()
        assert qbo_rows[0]["tx_id"].startswith("QB-")
        assert qbo_rows[0]["service_date"] == "2026-01-15"
        assert qbo_rows[0]["status"] == "CLEARED"
        assert qbo_rows[1]["cost_cents"] == -10000

        # 3. Rippling preset (positive payroll + negative FUTA adjustment)
        rip_csv = tmp_path / "rippling.csv"
        rip_csv.write_text(
            "Employee,Pay period,Pay date,Gross pay,Employer taxes,Employer benefits\n"
            "Ada Lovelace,2026-01-01 - 2026-01-15,2026-01-20,4000.00,320.00,680.00\n"
            "Ada Lovelace,2026-01-16 - 2026-01-31,2026-02-05,4000.00,320.00,680.00\n"
            "Ada Lovelace,2026-01-16 - 2026-01-31,2026-02-05,0.00,-150.00,0.00\n"
            "Total,,,8000.00,490.00,1360.00\n",
            encoding="utf-8",
        )
        t_rip = import_transactions_csv(
            conn,
            rip_csv,
            preset="rippling",
            source_name="rippling_jan",
            fund="main",
            period="2026-Q1",
            expected_total=Decimal("9850.00"),
        )
        assert t_rip.status == "OK"
        assert t_rip.row_count == 3
        assert t_rip.ingested_cents == 985000
        rip_rows = conn.execute(
            "SELECT tx_type, service_month, cost_cents FROM transactions "
            "WHERE source = 'rippling_jan' ORDER BY tx_id"
        ).fetchall()
        assert all(r["tx_type"] == "payroll" for r in rip_rows)
        assert [r["cost_cents"] for r in rip_rows] == [500000, 500000, -15000]
        assert all(r["service_month"] == "2026-01" for r in rip_rows)

        # 4. OpenCollective preset + deliberate tie-out mismatch
        oc_csv = tmp_path / "oc.csv"
        oc_csv.write_text(
            "Expense ID,createdAt,Payee,Description,Amount,Status,Tags\n"
            '10042,2026-02-10T15:30:00Z,Grace Hopper,Research stipend,2500.00,PAID,"research,stipend"\n',
            encoding="utf-8",
        )
        t_oc = import_transactions_csv(
            conn,
            oc_csv,
            preset="opencollective",
            source_name="oc_feb",
            fund="fiscal",
            period="2026-Q1",
            expected_total=Decimal("2600.00"),
        )
        assert t_oc.status == "MISMATCH"
        assert t_oc.diff_cents == -10000
        oc_row = conn.execute(
            "SELECT tx_id, service_date, account FROM transactions "
            "WHERE source = 'oc_feb'"
        ).fetchone()
        assert oc_row["tx_id"] == "OC-10042"
        assert oc_row["service_date"] == "2026-02-10"
        assert oc_row["account"] == "research"

        # Check tieout catches mismatch
        res = check_ledger(conn)
        tieout_errs = [
            i
            for i in _rule_items(res, "ledger_source_tieout")
            if i.level == "error"
        ]
        assert len(tieout_errs) == 1
        assert "oc_feb" in tieout_errs[0].message
    finally:
        conn.close()


# -- All invariant checks (pass & fail/warn cases) ----------------------


def _seed_core_ledger(tmp_path: Path):
    conn = init_db(":memory:")
    grants_yml = tmp_path / "grants.yaml"
    grants_yml.write_text(
        yaml.safe_dump(
            {
                "grants": [
                    {
                        "grant_id": "grant-alpha",
                        "name": "Alpha Open Science",
                        "funder": "Foundation Alpha",
                        "fund": "main",
                        "start_date": "2026-01-01",
                        "end_date": "2026-12-31",
                        "award": "50000.00",
                        "indirect_rate": 0.15,
                        "indirect_base": "mtdc",
                        "pre_award_days": 30,
                        "liquidation_days": 90,
                        "budget_lines": {
                            "Personnel": {
                                "budget": "20000.00",
                                "variance_warn_pct": 10,
                            },
                            "Equipment": {
                                "budget": "10000.00",
                                "mtdc_excluded": True,
                            },
                        },
                    },
                    {
                        "grant_id": "grant-beta",
                        "name": "Beta Data Tools",
                        "funder": "Agency Beta",
                        "fund": "main",
                        "start_date": "2026-01-01",
                        "end_date": "2026-06-30",
                        "award": "25000.00",
                        "indirect_rate_bps": 1000,
                        "indirect_base": "tdc",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    import_grants_yaml(conn, grants_yml)
    return conn


def test_negative_futa_credit_does_not_cause_false_person_month_error(
    tmp_path: Path,
):
    conn = _seed_core_ledger(tmp_path)
    try:
        rip_csv = tmp_path / "payroll.csv"
        rip_csv.write_text(
            "Employee,Start date,End date,Pay date,Gross pay,Employer taxes,Employer benefits\n"
            "Ada Lovelace,2026-01-01,2026-01-15,2026-01-20,4000,500,500\n"
            "Ada Lovelace,2026-01-16,2026-01-31,2026-02-05,4000,500,500\n"
            "Ada Lovelace,2026-01-16,2026-01-31,2026-02-05,0,-150,0\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn,
            rip_csv,
            preset="rippling",
            source_name="rippling",
            fund="main",
        )
        # Allocate 100% of BOTH positive payroll runs ($5k + $5k = $10k)
        # across grant-alpha and grant-beta. Negative -$150 credit must NOT
        # shrink denominator to $9,850!
        alloc_yml = tmp_path / "alloc.yaml"
        alloc_yml.write_text(
            yaml.safe_dump(
                {
                    "allocations": [
                        {
                            "tx_id": "RIP-rippling-0001",
                            "grant_id": "grant-alpha",
                            "budget_line": "Personnel",
                            "pct": 60,
                        },
                        {
                            "tx_id": "RIP-rippling-0001",
                            "grant_id": "grant-beta",
                            "budget_line": "Personnel",
                            "pct": 40,
                        },
                        {
                            "tx_id": "RIP-rippling-0002",
                            "grant_id": "grant-alpha",
                            "budget_line": "Personnel",
                            "pct": 100,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, alloc_yml)

        res = check_ledger(conn)
        assert res.errors == 0
        assert res.warnings == 0
        pm_items = _rule_items(res, "ledger_person_month_cap")
        assert len(pm_items) == 1
        assert pm_items[0].level == "pass"

        # Verify SQL view v_person_month_audit directly too
        view_row = conn.execute(
            "SELECT payroll_cents, allocated_cents, pct_allocated "
            "FROM v_person_month_audit "
            "WHERE payee = 'Ada Lovelace' AND service_month = '2026-01'"
        ).fetchone()
        assert view_row["payroll_cents"] == 1000000
        assert view_row["allocated_cents"] == 1000000
        assert view_row["pct_allocated"] == 100.0

        # Now add 1 cent over-allocation -> MUST trigger both over-tx & person-month error!
        conn.execute(
            "INSERT INTO allocations (tx_id, grant_id, scenario, budget_line, amount_cents) "
            "VALUES ('RIP-rippling-0002', 'grant-beta', 'default', 'Personnel', 1)"
        )
        conn.commit()
        res_bad = check_ledger(conn)
        pm_errs = [
            i
            for i in _rule_items(res_bad, "ledger_person_month_cap")
            if i.level == "error"
        ]
        tx_errs = [
            i
            for i in _rule_items(res_bad, "ledger_no_overallocated_tx")
            if i.level == "error"
        ]
        assert len(pm_errs) == 1
        assert pm_errs[0].citation == "2 CFR 200.430(g)(1)(iii)"
        assert len(tx_errs) == 1
    finally:
        conn.close()


def test_mtdc_indirect_cap_and_tdc_comparison(tmp_path: Path):
    conn = _seed_core_ledger(tmp_path)
    try:
        tx_csv = tmp_path / "tx.csv"
        tx_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            "TX-PER,2026-02-01,2026-02-01,PAID,payroll,Payroll,Grace Hopper,Salary,10000.00\n"
            "TX-EQP,2026-02-10,2026-02-10,PAID,expense,Equipment,Lab Hardware Inc,Server,5000.00\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn, tx_csv, preset="canonical", source_name="src", fund="main"
        )

        # grant-alpha: indirect_base=mtdc, 15%. Equipment has mtdc_excluded=true.
        # Eligible MTDC base = $10,000 -> max indirect = $1,500 (+ $0.01 tol = $1,500.01).
        # Naive claim of 15% of $15,000 ($2,250) MUST error!
        bad_alloc = tmp_path / "bad_mtdc.yaml"
        bad_alloc.write_text(
            yaml.safe_dump(
                {
                    "scenario": "over_mtdc",
                    "allocations": [
                        {
                            "tx_id": "TX-PER",
                            "grant_id": "grant-alpha",
                            "budget_line": "Personnel",
                            "amount": "10000.00",
                        },
                        {
                            "tx_id": "TX-EQP",
                            "grant_id": "grant-alpha",
                            "budget_line": "Equipment",
                            "amount": "5000.00",
                        },
                        {
                            "grant_id": "grant-alpha",
                            "tier": "indirect",
                            "budget_line": "Indirect Costs",
                            "amount": "2250.00",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, bad_alloc)
        res_bad = check_ledger(conn, scenario="over_mtdc")
        ind_errs = [
            i
            for i in _rule_items(res_bad, "ledger_indirect_cap")
            if i.level == "error"
        ]
        assert len(ind_errs) == 1
        assert ind_errs[0].citation == "2 CFR 200.414(f)"
        assert "$1,500.00" in ind_errs[0].message

        # Compliant scenario: $1,500.01 (within +1 cent tolerance) on grant-alpha,
        # and grant-beta (tdc, 10%) gets 10% of $15,000 = $1,500.00 (no MTDC exclusion).
        ok_alloc = tmp_path / "ok_mtdc.yaml"
        ok_alloc.write_text(
            yaml.safe_dump(
                {
                    "scenario": "ok_mtdc",
                    "allocations": [
                        {
                            "tx_id": "TX-PER",
                            "grant_id": "grant-alpha",
                            "budget_line": "Personnel",
                            "amount": "10000.00",
                        },
                        {
                            "tx_id": "TX-EQP",
                            "grant_id": "grant-alpha",
                            "budget_line": "Equipment",
                            "amount": "5000.00",
                        },
                        {
                            "grant_id": "grant-alpha",
                            "tier": "indirect",
                            "budget_line": "Indirect Costs",
                            "amount": "1500.01",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, ok_alloc)
        res_ok = check_ledger(conn, scenario="ok_mtdc")
        assert res_ok.errors == 0
        assert res_ok.warnings == 0

        # Verify synthetic IND row is non-cash and doesn't pollute unassigned cash!
        ind_tx = conn.execute(
            "SELECT is_direct_cash, cost_cents FROM transactions "
            "WHERE tx_id = 'IND-grant-alpha-ok_mtdc'"
        ).fetchone()
        assert ind_tx["is_direct_cash"] == 0
        assert ind_tx["cost_cents"] == 0
        unassigned = unassigned_report(conn, scenario="ok_mtdc")
        assert sum(r["total_cost_cents"] for r in unassigned) == 1500000
        assert sum(r["allocated_cents"] for r in unassigned) == 1500000
        assert sum(r["unassigned_cents"] for r in unassigned) == 0
    finally:
        conn.close()


def test_award_cap_window_liquidation_unpaid_and_budget_variance(
    tmp_path: Path,
):
    conn = _seed_core_ledger(tmp_path)
    try:
        tx_csv = tmp_path / "edge_tx.csv"
        tx_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            # Pre-award within 30 days (2025-12-10 >= 2025-12-02) -> OK!
            "TX-PRE-OK,2025-12-10,2025-12-15,PAID,expense,Supplies,Cloud Vendor Co,Pre-award OK,1000.00\n"
            # Pre-award BEFORE 30 days (2025-11-15 < 2025-12-02) without cite -> WARN!
            "TX-PRE-BAD,2025-11-15,2025-11-20,PAID,expense,Supplies,Cloud Vendor Co,Too early,1000.00\n"
            # Same early date WITH rule_cite -> OK!
            "TX-PRE-CITED,2025-11-15,2025-11-20,PAID,expense,Supplies,Cloud Vendor Co,Approved waiver,1000.00\n"
            # Late liquidation: service in 2026-12-20, paid 2027-05-01 (> 2026-12-31 + 90d) -> WARN!
            "TX-LATE-LIQ,2026-12-20,2027-05-01,PAID,expense,Supplies,Cloud Vendor Co,Late payout,500.00\n"
            # Unpaid PENDING transaction -> WARN!
            "TX-UNPAID,2026-03-01,2026-03-01,PENDING,expense,Personnel,Alan Turing,Pending invoice,23000.00\n"
            # Over award cap on grant-beta ($25,000 award -> $26,000 alloc) -> ERROR!
            "TX-BIG,2026-03-15,2026-03-15,CLEARED,expense,Services,Cloud Vendor Co,Large build,26000.00\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn, tx_csv, preset="canonical", source_name="edges"
        )

        alloc_csv = tmp_path / "allocs.csv"
        alloc_csv.write_text(
            "tx_id,grant_id,scenario,budget_line,amount,rule_cite,window_exception\n"
            "TX-PRE-OK,grant-alpha,default,Equipment,1000.00,,\n"
            # Generic rule_cite MUST NOT bypass window error!
            "TX-PRE-BAD,grant-alpha,default,Equipment,1000.00,Grant Budget Row 3,\n"
            # Explicit window_exception downgrades error -> visible warning!
            "TX-PRE-CITED,grant-alpha,default,Equipment,1000.00,,2 CFR 200.458 written waiver\n"
            "TX-LATE-LIQ,grant-alpha,default,Equipment,500.00,,\n"
            # Personnel budget on grant-alpha is $20,000 + 10% = $22,000; $23,000 triggers variance warning!
            "TX-UNPAID,grant-alpha,default,Personnel,23000.00,,\n"
            "TX-BIG,grant-beta,default,Services,26000.00,,\n",
            encoding="utf-8",
        )
        import_allocations(conn, alloc_csv)

        res = check_ledger(conn)
        assert [
            i.level for i in _rule_items(res, "ledger_grant_award_cap")
        ] == ["error"]
        win_items = _rule_items(res, "ledger_window_compliance")
        win_errs = [i for i in win_items if i.level == "error"]
        win_warns = [i for i in win_items if i.level == "warning"]
        # TX-PRE-BAD (even with rule_cite!) and TX-LATE-LIQ -> hard ERRORS;
        # TX-PRE-CITED (explicit window_exception) -> visible WARNING; TX-PRE-OK -> clean!
        assert len(win_errs) == 2
        assert any("TX-PRE-BAD" in e.message for e in win_errs)
        assert any(
            "TX-LATE-LIQ" in e.message and e.citation == "2 CFR 200.344(b)"
            for e in win_errs
        )
        assert len(win_warns) == 1
        assert "TX-PRE-CITED" in win_warns[0].message
        assert "window_exception" in win_warns[0].message

        unpaid_warns = [
            i
            for i in _rule_items(res, "ledger_unpaid_allocations")
            if i.level == "warning"
        ]
        assert len(unpaid_warns) == 1
        assert "TX-UNPAID" in unpaid_warns[0].message

        var_warns = [
            i
            for i in _rule_items(res, "ledger_budget_line_variance")
            if i.level == "warning"
        ]
        assert len(var_warns) == 1
        assert "Personnel" in var_warns[0].message
    finally:
        conn.close()


def test_cross_source_duplicates_and_auditable_dedup_exclusions(
    tmp_path: Path,
):
    conn = _seed_core_ledger(tmp_path)
    try:
        rip_csv = tmp_path / "rip.csv"
        rip_csv.write_text(
            "Employee,Start date,End date,Pay date,Total employer cost\n"
            "Ada Lovelace,2026-01-01,2026-01-15,2026-01-20,5000.00\n",
            encoding="utf-8",
        )
        qbo_csv = tmp_path / "qbo.csv"
        qbo_csv.write_text(
            "Date,Transaction Type,Name,Memo/Description,Account,Amount\n"
            "01/22/2026,Payroll,ada  lovelace.,Payroll bank feed,Payroll,5000.00\n"
            "02/15/2026,Expense,Ada Lovelace,Reimbursement >7d away,Travel,5000.00\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn,
            rip_csv,
            preset="rippling",
            source_name="rippling",
            expected_total=Decimal("5000.00"),
        )
        import_transactions_csv(
            conn,
            qbo_csv,
            preset="quickbooks",
            source_name="qbo",
            expected_total=Decimal("10000.00"),
        )

        # Unresolved duplicate fires warning (2 days apart, normalized payee matches).
        # The 02/15 row is >7 days apart so it must NOT trigger.
        res_warn = check_ledger(conn)
        dup_warns = [
            i
            for i in _rule_items(res_warn, "ledger_cross_source_duplicates")
            if i.level == "warning"
        ]
        assert len(dup_warns) == 1
        assert "QB-qbo-0001" in dup_warns[0].message

        # Record auditable exclusion (source_tieouts remain untouched!).
        import_exclusions(
            conn,
            [
                {
                    "tx_id": "QB-qbo-0001",
                    "duplicate_of": "RIP-rippling-0001",
                    "reason": "QBO payroll bank debit duplicates Rippling detail",
                }
            ],
        )
        res_clean = check_ledger(conn)
        assert res_clean.errors == 0
        assert res_clean.warnings == 0
        # Unassigned direct cash is $10,000 ($5k Rippling + $5k QBO travel), NOT $15,000!
        unassigned = unassigned_report(conn)
        assert sum(r["total_cost_cents"] for r in unassigned) == 1000000

        # Allocating an excluded transaction MUST produce an error!
        conn.execute(
            "INSERT INTO allocations (tx_id, grant_id, scenario, budget_line, amount_cents) "
            "VALUES ('QB-qbo-0001', 'grant-alpha', 'default', 'Personnel', 100000)"
        )
        conn.commit()
        res_bad = check_ledger(conn)
        excl_errs = _rule_items(res_bad, "ledger_excluded_tx_allocated")
        assert len(excl_errs) == 1
        assert excl_errs[0].level == "error"
    finally:
        conn.close()


# -- Declarative build, reports, diff, and Beancount export -------------


def _build_synthetic_project(tmp_path: Path) -> Path:
    (tmp_path / "grants.yaml").write_text(
        yaml.safe_dump(
            {
                "grants": [
                    {
                        "grant_id": "grant-alpha",
                        "name": "Alpha Open Modeling",
                        "funder": "Foundation Alpha",
                        "fund": "main",
                        "start_date": "2026-01-01",
                        "end_date": "2026-12-31",
                        "award": "100000.00",
                        "indirect_rate": 0.15,
                        "indirect_base": "mtdc",
                        "auto_indirect": True,
                        "budget_lines": {
                            "Personnel": {"budget": "60000.00"},
                            "Equipment": {
                                "budget": "15000.00",
                                "mtdc_excluded": True,
                            },
                        },
                    },
                    {
                        "grant_id": "grant-beta",
                        "name": "Beta Microdata Lab",
                        "funder": "Agency Beta",
                        "fund": "main",
                        "start_date": "2026-01-01",
                        "end_date": "2026-12-31",
                        "award": "50000.00",
                        "indirect_rate": 0.10,
                        "indirect_base": "tdc",
                        "auto_indirect": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    (tmp_path / "payroll.csv").write_text(
        "Employee,Pay period,Pay date,Gross pay,Employer taxes,Employer benefits\n"
        "Ada Lovelace,2026-01-01 - 2026-01-31,2026-01-31,8000.00,800.00,1200.00\n"
        "Ada Lovelace,2026-02-01 - 2026-02-28,2026-02-28,8000.00,800.00,1200.00\n"
        "Grace Hopper,2026-01-01 - 2026-01-31,2026-01-31,6000.00,600.00,900.00\n"
        "Grace Hopper,2026-01-01 - 2026-01-31,2026-01-31,0.00,-100.00,0.00\n",
        encoding="utf-8",
    )

    (tmp_path / "qbo.csv").write_text(
        "Date,Transaction Type,Name,Memo/Description,Account,Amount\n"
        "01/31/2026,Payroll,Ada Lovelace,Payroll bank debit dup,Payroll,10000.00\n"
        "02/05/2026,Expense,Lab Hardware Inc,GPU workstation,Equipment,5000.00\n",
        encoding="utf-8",
    )

    (tmp_path / "alloc_records.yaml").write_text(
        yaml.safe_dump(
            {
                "scenario": "records_only",
                "allocations": [
                    {
                        "tx_id": "RIP-rippling-q1-0001",
                        "grant_id": "grant-alpha",
                        "budget_line": "Personnel",
                        "pct": 50,
                    },
                    {
                        "tx_id": "RIP-rippling-q1-0003",
                        "grant_id": "grant-beta",
                        "budget_line": "Personnel",
                        "pct": 40,
                    },
                    {
                        "tx_id": "QB-qbo-q1-0002",
                        "grant_id": "grant-alpha",
                        "budget_line": "Equipment",
                        "amount": "5000.00",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    (tmp_path / "alloc_effort.yaml").write_text(
        yaml.safe_dump(
            {
                "scenario": "effort_certified",
                "allocations": [
                    {
                        "tx_id": "RIP-rippling-q1-0001",
                        "grant_id": "grant-alpha",
                        "budget_line": "Personnel",
                        "pct": 80,
                    },
                    {
                        "tx_id": "RIP-rippling-q1-0001",
                        "grant_id": "grant-beta",
                        "budget_line": "Personnel",
                        "pct": 20,
                    },
                    {
                        "tx_id": "RIP-rippling-q1-0002",
                        "grant_id": "grant-alpha",
                        "budget_line": "Personnel",
                        "pct": 60,
                    },
                    {
                        "tx_id": "RIP-rippling-q1-0003",
                        "grant_id": "grant-beta",
                        "budget_line": "Personnel",
                        "pct": 80,
                    },
                    {
                        "tx_id": "QB-qbo-q1-0002",
                        "grant_id": "grant-alpha",
                        "budget_line": "Equipment",
                        "amount": "5000.00",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    config_path = tmp_path / "ledger.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "ledger": {
                    "name": "Synthetic 2026 Closeout",
                    "db": "ledger.db",
                    "private": True,
                },
                "grants": "grants.yaml",
                "sources": [
                    {
                        "path": "payroll.csv",
                        "preset": "rippling",
                        "source": "rippling_q1",
                        "fund": "main",
                        "period": "2026-Q1",
                        "expected_total": "27400.00",
                    },
                    {
                        "path": "qbo.csv",
                        "preset": "quickbooks",
                        "source": "qbo_q1",
                        "fund": "main",
                        "period": "2026-Q1",
                        "expected_total": "15000.00",
                    },
                ],
                "dedup": [
                    {
                        "tx_id": "QB-qbo-q1-0001",
                        "duplicate_of": "RIP-rippling-q1-0001",
                        "reason": "Bank debit duplicates Rippling payroll",
                    }
                ],
                "allocations": [
                    "alloc_records.yaml",
                    "alloc_effort.yaml",
                ],
            }
        ),
        encoding="utf-8",
    )
    return config_path


def test_declarative_build_reports_diff_and_beancount(tmp_path: Path):
    config_path = _build_synthetic_project(tmp_path)
    db_path, result = build_ledger_from_yaml(config_path)

    assert db_path == (tmp_path / "ledger.db").resolve()
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert result.errors == 0
    assert result.warnings == 0

    conn = init_db(db_path)
    try:
        # Auto-indirect for grant-alpha (MTDC 15%):
        # records_only: Personnel $5,000 + Equipment $5,000 (excluded) -> indirect = $750.00!
        burn_rec = {
            r["grant_id"]: r
            for r in grant_burn_report(conn, scenario="records_only")
        }
        assert burn_rec["grant-alpha"]["direct_cents"] == 1000000
        assert burn_rec["grant-alpha"]["mtdc_excluded_cents"] == 500000
        assert burn_rec["grant-alpha"]["indirect_cents"] == 75000
        assert burn_rec["grant-alpha"]["total_allocated_cents"] == 1075000
        assert burn_rec["grant-beta"]["direct_cents"] == 300000
        assert burn_rec["grant-beta"]["indirect_cents"] == 30000

        # Sanitized grant summary: ZERO staff/vendor names + Budget vs Actual!
        summary = grant_category_summary(
            conn, "grant-alpha", scenario="effort_certified"
        )
        serialized = json.dumps(summary)
        for forbidden in ("Ada Lovelace", "Grace Hopper", "Lab Hardware Inc"):
            assert forbidden not in serialized
        assert summary["has_budget_lines"] is True
        by_line = {c["budget_line"]: c for c in summary["categories"]}
        # effort_certified: Personnel = $8,000 + $6,000 = $14,000; budget $60,000 -> variance $46,000
        assert by_line["Personnel"]["amount_cents"] == 1400000
        assert by_line["Personnel"]["budgeted_cents"] == 6000000
        assert by_line["Personnel"]["variance_cents"] == 4600000
        assert by_line["Equipment"]["mtdc_excluded"] is True
        # Indirect = 15% of $14,000 MTDC = $2,100
        assert by_line["Indirect Costs"]["amount_cents"] == 210000

        # FTE effort matrix (Ada active 2026-01 & 2026-02; Grace active 2026-01, -$100 credit ignored)
        fte = {
            p["payee"]: p
            for p in person_effort_matrix(conn, scenario="effort_certified")
        }
        assert fte["Ada Lovelace"]["active_months"] == ["2026-01", "2026-02"]
        assert fte["Ada Lovelace"]["payroll_cents"] == 2000000
        assert fte["Ada Lovelace"]["grant_pct"] == {
            "grant-alpha": 70.0,
            "grant-beta": 10.0,
        }
        assert fte["Ada Lovelace"]["free_pct"] == 20.0
        assert fte["Grace Hopper"]["payroll_cents"] == 750000
        assert fte["Grace Hopper"]["grant_pct"] == {"grant-beta": 80.0}
        assert fte["Grace Hopper"]["free_pct"] == 20.0

        # Month-filtered FTE
        fte_feb = person_effort_matrix(
            conn,
            scenario="effort_certified",
            start_month="2026-02",
            end_month="2026-02",
        )
        assert [p["payee"] for p in fte_feb] == ["Ada Lovelace"]
        assert fte_feb[0]["grant_pct"] == {"grant-alpha": 60.0}

        # Scenario diff: records_only -> effort_certified
        diff = scenario_diff(conn, "records_only", "effort_certified")
        diff_grants = {g["grant_id"]: g for g in diff["grants"]}
        # grant-alpha: $10,750 -> $21,100 (+$10,350)
        assert diff_grants["grant-alpha"]["a_total_cents"] == 1075000
        assert diff_grants["grant-alpha"]["b_total_cents"] == 2110000
        assert diff_grants["grant-alpha"]["delta_total_cents"] == 1035000
        # grant-beta: $3,300 -> $8,800 (+$5,500, +166.67%)
        assert diff_grants["grant-beta"]["delta_total_cents"] == 550000
        assert diff_grants["grant-beta"]["delta_pct"] == 166.67
        # Unassigned cash dropped by $14,000 ($9k Ada + $3k Grace + $2k Ada) -> -$14,000
        assert diff["totals"]["delta_unassigned_cents"] == -1400000

        # Beancount export: EVERY transaction sums to exact Decimal("0.00")!
        bc_path = export_beancount(
            conn,
            tmp_path / "closeout.beancount",
            scenario="effort_certified",
            title="Synthetic Closeout 2026",
            private=True,
        )
        assert stat.S_IMODE(bc_path.stat().st_mode) == 0o600
        bc_text = bc_path.read_text(encoding="utf-8")
        assert "; Excluded duplicate tx QB-qbo-q1-0001" in bc_text
        balances = _parse_beancount_balances(bc_text)
        # 4 Rippling rows + 1 non-dup QBO row + 2 synthetic indirect rows = 7 transactions
        assert len(balances) == 7
        for header, total in balances:
            assert total == Decimal("0.00"), f"Unbalanced tx {header}: {total}"
    finally:
        conn.close()


# -- End-to-end Click CLI tests for every subcommand --------------------


def test_cli_end_to_end_all_subcommands(tmp_path: Path):
    runner = CliRunner()
    config_path = _build_synthetic_project(tmp_path)
    db_path = tmp_path / "built.db"

    # 1. ledger build (--json)
    res_build = runner.invoke(
        main,
        [
            "ledger",
            "build",
            str(config_path),
            "--output",
            str(db_path),
            "--private",
            "--json",
            "--strict",
        ],
    )
    assert res_build.exit_code == 0, res_build.output
    build_json = json.loads(res_build.output)
    assert build_json["errors"] == 0
    assert build_json["warnings"] == 0
    assert Path(build_json["db"]) == db_path

    # 2. ledger check (Rich & --json)
    res_check = runner.invoke(main, ["ledger", "check", "--db", str(db_path)])
    assert res_check.exit_code == 0
    assert "ledger_source_tieout" in res_check.output

    res_check_json = runner.invoke(
        main,
        [
            "ledger",
            "check",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
            "--json",
        ],
    )
    assert res_check_json.exit_code == 0
    check_payload = json.loads(res_check_json.output)
    assert check_payload["errors"] == 0
    assert check_payload["warnings"] == 0

    # 3. ledger status (Rich & --json)
    res_status = runner.invoke(
        main,
        [
            "ledger",
            "status",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
        ],
    )
    assert res_status.exit_code == 0
    assert "grant-alpha" in res_status.output

    res_status_json = runner.invoke(
        main,
        [
            "ledger",
            "status",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
            "--json",
        ],
    )
    assert res_status_json.exit_code == 0
    status_payload = json.loads(res_status_json.output)
    assert status_payload["scenario"] == "effort_certified"
    assert len(status_payload["grants"]) == 2

    # 4. ledger unassigned (Rich & --json)
    res_unassigned_rich = runner.invoke(
        main,
        [
            "ledger",
            "unassigned",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
        ],
    )
    assert res_unassigned_rich.exit_code == 0
    assert "Total" in res_unassigned_rich.output

    res_unassigned = runner.invoke(
        main,
        [
            "ledger",
            "unassigned",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
            "--json",
        ],
    )
    assert res_unassigned.exit_code == 0
    unassigned_payload = json.loads(res_unassigned.output)
    assert unassigned_payload["totals"]["total_cost_cents"] == 3240000

    # 5. ledger grant (Rich with & without budget_lines, & --json, strictly no staff names!)
    res_grant = runner.invoke(
        main,
        [
            "ledger",
            "grant",
            "grant-alpha",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
        ],
    )
    assert res_grant.exit_code == 0
    assert "Personnel" in res_grant.output
    assert "Ada Lovelace" not in res_grant.output

    res_grant_beta = runner.invoke(
        main,
        [
            "ledger",
            "grant",
            "grant-beta",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
        ],
    )
    assert res_grant_beta.exit_code == 0
    assert "Personnel" in res_grant_beta.output
    assert "Grace Hopper" not in res_grant_beta.output

    res_grant_json = runner.invoke(
        main,
        [
            "ledger",
            "grant",
            "grant-alpha",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
            "--json",
        ],
    )
    assert res_grant_json.exit_code == 0
    grant_payload = json.loads(res_grant_json.output)
    assert grant_payload["grant_id"] == "grant-alpha"
    assert "Ada Lovelace" not in res_grant_json.output

    # 6. ledger fte (Rich & --json)
    res_fte = runner.invoke(
        main,
        [
            "ledger",
            "fte",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
            "--start",
            "2026-01",
            "--end",
            "2026-02",
        ],
    )
    assert res_fte.exit_code == 0
    assert "Ada Lovelace" in res_fte.output

    res_fte_json = runner.invoke(
        main,
        [
            "ledger",
            "fte",
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
            "--json",
        ],
    )
    assert res_fte_json.exit_code == 0
    assert len(json.loads(res_fte_json.output)["people"]) == 2

    # 7. ledger diff (Rich & --json)
    res_diff = runner.invoke(
        main,
        [
            "ledger",
            "diff",
            "records_only",
            "effort_certified",
            "--db",
            str(db_path),
        ],
    )
    assert res_diff.exit_code == 0
    assert "grant-alpha" in res_diff.output

    res_diff_json = runner.invoke(
        main,
        [
            "ledger",
            "diff",
            "records_only",
            "effort_certified",
            "--db",
            str(db_path),
            "--json",
        ],
    )
    assert res_diff_json.exit_code == 0
    diff_payload = json.loads(res_diff_json.output)
    assert diff_payload["totals"]["delta_total_cents"] == 1585000

    # 8. ledger export-beancount
    bc_out = tmp_path / "cli_out.beancount"
    res_bc = runner.invoke(
        main,
        [
            "ledger",
            "export-beancount",
            str(bc_out),
            "--db",
            str(db_path),
            "--scenario",
            "effort_certified",
            "--title",
            "CLI Test Ledger",
        ],
    )
    assert res_bc.exit_code == 0
    assert bc_out.exists()
    balances = _parse_beancount_balances(bc_out.read_text("utf-8"))
    assert all(bal == Decimal("0.00") for _, bal in balances)


def test_cli_imperative_workflow_and_exit_codes(tmp_path: Path):
    runner = CliRunner()
    db_path = tmp_path / "step.db"

    # Missing DB exits 2 cleanly with no traceback
    res_missing = runner.invoke(
        main, ["ledger", "check", "--db", str(db_path)]
    )
    assert res_missing.exit_code == 2
    assert "Traceback" not in res_missing.output

    # init --private
    res_init = runner.invoke(
        main, ["ledger", "init", str(db_path), "--private"]
    )
    assert res_init.exit_code == 0
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    # import-grants
    grants_file = tmp_path / "g.yaml"
    grants_file.write_text(
        yaml.safe_dump(
            {
                "grants": [
                    {
                        "grant_id": "grant-alpha",
                        "name": "Alpha",
                        "start_date": "2026-01-01",
                        "end_date": "2026-12-31",
                        "award": "10000.00",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            main,
            [
                "ledger",
                "import-grants",
                str(grants_file),
                "--db",
                str(db_path),
            ],
        ).exit_code
        == 0
    )

    # import with matching total + duplicate across two sources
    c1 = tmp_path / "c1.csv"
    c1.write_text(
        "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
        "T1,2026-03-01,2026-03-01,PAID,expense,Cloud,Cloud Vendor Co,Server,2000.00\n",
        encoding="utf-8",
    )
    c2 = tmp_path / "c2.csv"
    c2.write_text(
        "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
        "T2,2026-03-02,2026-03-02,PAID,expense,Cloud,Cloud Vendor Co,Server dup,2000.00\n",
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            main,
            [
                "ledger",
                "import",
                str(c1),
                "--preset",
                "canonical",
                "--source",
                "s1",
                "--expected-total",
                "2000.00",
                "--db",
                str(db_path),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "ledger",
                "import",
                str(c2),
                "--preset",
                "canonical",
                "--source",
                "s2",
                "--expected-total",
                "2000.00",
                "--db",
                str(db_path),
            ],
        ).exit_code
        == 0
    )

    # allocate
    a1 = tmp_path / "a1.yaml"
    a1.write_text(
        yaml.safe_dump(
            [
                {
                    "tx_id": "T1",
                    "grant_id": "grant-alpha",
                    "budget_line": "Cloud",
                    "amount": "2000.00",
                }
            ]
        ),
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            main,
            [
                "ledger",
                "allocate",
                str(a1),
                "--scenario",
                "default",
                "--db",
                str(db_path),
            ],
        ).exit_code
        == 0
    )

    # Warning on unresolved cross-source dup: exit 0 normally, exit 1 with --strict
    assert (
        runner.invoke(
            main, ["ledger", "check", "--db", str(db_path)]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main, ["ledger", "check", "--strict", "--db", str(db_path)]
        ).exit_code
        == 1
    )

    # Exclude T2 via CLI -> --strict now exits 0!
    res_excl = runner.invoke(
        main,
        [
            "ledger",
            "exclude",
            "T2",
            "--duplicate-of",
            "T1",
            "--reason",
            "Duplicate bank feed entry",
            "--db",
            str(db_path),
        ],
    )
    assert res_excl.exit_code == 0
    assert (
        runner.invoke(
            main, ["ledger", "check", "--strict", "--db", str(db_path)]
        ).exit_code
        == 0
    )


def test_edge_cases_mtdc_alloc_flag_personnel_base_unbudgeted_and_rollback(
    tmp_path: Path,
):
    conn = init_db(":memory:")
    try:
        grants_yml = tmp_path / "g_edge.yaml"
        grants_yml.write_text(
            yaml.safe_dump(
                {
                    "grants": [
                        {
                            "grant_id": "g-mtdc-flag",
                            "name": "Ad-hoc MTDC Grant",
                            "start_date": "2026-01-01",
                            "end_date": "2026-12-31",
                            "award": "50000.00",
                            "indirect_rate": "10%",
                            "indirect_base": "mtdc",
                        },
                        {
                            "grant_id": "g-pers-base",
                            "name": "Personnel Base Grant",
                            "start_date": "2026-01-01",
                            "end_date": "2026-12-31",
                            "award": "50000.00",
                            "indirect_rate": 0.20,
                            "indirect_base": "personnel",
                            "auto_indirect": True,
                        },
                        {
                            "grant_id": "g-zero-ind",
                            "name": "Zero Indirect Grant",
                            "start_date": "2026-01-01",
                            "end_date": "2026-12-31",
                            "award": "20000.00",
                            "indirect_rate": 0,
                            "budget_lines": {"Personnel": "15000.00"},
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        import_grants_yaml(conn, grants_yml)

        tx_csv = tmp_path / "t_edge.csv"
        tx_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            "E1,2026-02-01,2026-02-01,PAID,payroll,Payroll,Ada Lovelace,Pay,10000.00\n"
            "E2,2026-02-05,2026-02-05,PAID,expense,Subaward,Partner Org,Subaward excess,5000.00\n"
            "E3,2026-02-10,2026-02-10,PAID,expense,Travel,Rail Transit,Trip,1.01\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn, tx_csv, preset="canonical", source_name="s"
        )

        # 1. Allocation-level mtdc_excluded (no grant_budget_lines on g-mtdc-flag)
        # 2. Personnel-only indirect_base auto_indirect on g-pers-base (only E1 counts, not E2)
        # 3. 50% of $1.01 -> 51 cents (ROUND_HALF_UP) + unbudgeted Travel line + $0.01 indirect on 0%-rate grant
        a_yml = tmp_path / "a_edge.yaml"
        a_yml.write_text(
            yaml.safe_dump(
                {
                    "scenario": "s1",
                    "allocations": [
                        {
                            "tx_id": "E1",
                            "grant_id": "g-mtdc-flag",
                            "budget_line": "Personnel",
                            "pct": 50,
                        },
                        {
                            "tx_id": "E2",
                            "grant_id": "g-mtdc-flag",
                            "budget_line": "Subaward",
                            "amount": "2000.00",
                            "mtdc_excluded": True,
                        },
                        {
                            "grant_id": "g-mtdc-flag",
                            "tier": "indirect",
                            "amount": "600.00",  # > 10% of $5,000 ($500) -> error!
                        },
                        {
                            "tx_id": "E1",
                            "grant_id": "g-pers-base",
                            "budget_line": "Personnel",
                            "pct": 50,
                        },
                        {
                            "tx_id": "E2",
                            "grant_id": "g-pers-base",
                            "budget_line": "Subaward",
                            "amount": "3000.00",
                        },
                        {
                            "tx_id": "E3",
                            "grant_id": "g-zero-ind",
                            "budget_line": "Travel",
                            "pct": 50,
                        },
                        {
                            "grant_id": "g-zero-ind",
                            "tier": "indirect",
                            "amount_cents": 1,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, a_yml)

        # Verify 50% of $1.01 rounded half-up to 51 cents
        travel_amt = conn.execute(
            "SELECT amount_cents FROM allocations WHERE tx_id = 'E3'"
        ).fetchone()["amount_cents"]
        assert travel_amt == 51

        # Verify g-pers-base auto_indirect = 20% of $5,000 payroll = $1,000 (not $1,600)
        burn = {
            r["grant_id"]: r for r in grant_burn_report(conn, scenario="s1")
        }
        assert burn["g-pers-base"]["indirect_cents"] == 100000

        # Check catches BOTH indirect violations (g-mtdc-flag AND g-zero-ind) + unbudgeted Travel line
        res = check_ledger(conn)
        ind_errs = [
            i
            for i in _rule_items(res, "ledger_indirect_cap")
            if i.level == "error"
        ]
        assert len(ind_errs) == 2
        var_warns = [
            i
            for i in _rule_items(res, "ledger_budget_line_variance")
            if i.level == "warning"
        ]
        assert len(var_warns) == 1
        assert "unbudgeted line 'Travel'" in var_warns[0].message

        # Grant without budget_lines returns has_budget_lines=False cleanly
        no_bl = grant_category_summary(conn, "g-pers-base", scenario="s1")
        assert no_bl["has_budget_lines"] is False
    finally:
        conn.close()

    # Atomic rollback test: existing DB preserved when broken ledger.yaml fails
    existing_db = tmp_path / "existing.db"
    existing_db.write_bytes(b"ORIGINAL_DB_SENTINEL")
    bad_cfg = tmp_path / "bad_ledger.yaml"
    bad_cfg.write_text(
        yaml.safe_dump(
            {
                "ledger": {"db": "existing.db"},
                "grants": [
                    {
                        "grant_id": "bad",
                        "name": "Bad Dates",
                        "start_date": "2026-12-31",
                        "end_date": "2026-01-01",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(LedgerError, match="start_date"):
        build_ledger_from_yaml(bad_cfg)
    assert existing_db.read_bytes() == b"ORIGINAL_DB_SENTINEL"
    assert not list(tmp_path.glob(".grantkit-ledger-*.db.tmp"))


def test_validation_errors_clean(tmp_path: Path):
    conn = init_db(":memory:")
    try:
        # Duplicate case-insensitive budget lines
        bad_grants = tmp_path / "dup_bl.yaml"
        bad_grants.write_text(
            yaml.safe_dump(
                {
                    "grants": [
                        {
                            "grant_id": "g1",
                            "name": "G1",
                            "budget_lines": [
                                {"budget_line": "Personnel", "budget": 100},
                                {"budget_line": "personnel", "budget": 200},
                            ],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(LedgerError, match="duplicate budget line"):
            import_grants_yaml(conn, bad_grants)

        # Invalid preset
        dummy_csv = tmp_path / "d.csv"
        dummy_csv.write_text("tx_id,amount\nT1,10\n", encoding="utf-8")
        with pytest.raises(LedgerError, match="Unknown CSV preset"):
            import_transactions_csv(conn, dummy_csv, preset="bogus")

        # Unknown grant_id in grant_category_summary
        with pytest.raises(LedgerError, match="not found"):
            grant_category_summary(conn, "does-not-exist")

        # Invalid month filter in person_effort_matrix
        with pytest.raises(LedgerError, match="YYYY-MM"):
            person_effort_matrix(conn, start_month="2026/01")
    finally:
        conn.close()


def test_minimal_legacy_schema_payroll_variants_and_exact_tie(tmp_path: Path):
    """Minimal DBs (no currency/indirect_base/pre_award_days, payroll_w2,
    EXACT_TIE status) still run check, status, grant, fte, and beancount."""
    db_path = tmp_path / "minimal.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript("""
            CREATE TABLE grants (
                grant_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                funder TEXT NOT NULL,
                fund TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                award_cents INTEGER NOT NULL,
                indirect_rate_bps INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL
            );
            CREATE TABLE transactions (
                tx_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                fund TEXT NOT NULL,
                period TEXT NOT NULL,
                service_date TEXT NOT NULL,
                service_month TEXT NOT NULL,
                paid_date TEXT NOT NULL,
                status TEXT NOT NULL,
                tx_type TEXT NOT NULL,
                qb_account TEXT NOT NULL,
                payee TEXT NOT NULL,
                description TEXT NOT NULL,
                cost_cents INTEGER NOT NULL,
                is_direct_cash INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE allocations (
                alloc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                tx_id TEXT NOT NULL,
                grant_id TEXT NOT NULL,
                scenario TEXT NOT NULL,
                budget_line TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                tier TEXT NOT NULL,
                rule_cite TEXT NOT NULL,
                note TEXT NOT NULL
            );
            CREATE TABLE source_tieouts (
                source_name TEXT PRIMARY KEY,
                expected_cents INTEGER NOT NULL,
                ingested_cents INTEGER NOT NULL,
                diff_cents INTEGER NOT NULL,
                row_count INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            """)
        conn.execute(
            "INSERT INTO grants VALUES "
            "('g-min','Minimal Grant','Funder','main','2026-01-01',"
            "'2026-12-31',2000000,1000,'active')"
        )
        conn.execute(
            "INSERT INTO transactions VALUES "
            "('P1','payroll.csv','main','2026-Q1','2026-01-31','2026-01',"
            "'2026-01-31','PAID','payroll_w2','Payroll','Ada Lovelace',"
            "'Jan salary',1000000,1),"
            "('P2','payroll.csv','main','2026-Q1','2026-01-31','2026-01',"
            "'2026-01-31','PAID','payroll_admin','Payroll Fee','Payroll Co',"
            "'Admin fee',5000,1)"
        )
        conn.execute(
            "INSERT INTO allocations "
            "(tx_id,grant_id,scenario,budget_line,amount_cents,tier,"
            "rule_cite,note) VALUES "
            "('P1','g-min','s1','Personnel',500000,'direct','','')"
        )
        conn.execute(
            "INSERT INTO source_tieouts VALUES "
            "('payroll.csv',1005000,1005000,0,2,'EXACT_TIE')"
        )
        conn.commit()

        result = check_ledger(conn, scenario="s1")
        assert result.errors == 0
        assert result.warnings == 0
        assert len(grant_burn_report(conn, scenario="s1")) == 1
        summary = grant_category_summary(conn, "g-min", scenario="s1")
        assert summary["currency"] == "USD"
        assert summary["direct_cents"] == 500000

        fte = person_effort_matrix(conn, scenario="s1")
        assert len(fte) == 1
        assert fte[0]["payee"] == "Ada Lovelace"
        assert fte[0]["total_allocated_pct"] == pytest.approx(50.0, abs=0.01)

        bc_path = export_beancount(conn, tmp_path / "min.beancount", "s1")
        assert bc_path.exists()
    finally:
        conn.close()


def test_fund_isolation_and_currency_match_guards(tmp_path: Path):
    """Cross-fund allocations error unless fund_exception is set (visible warn);
    mismatched currencies always error."""
    conn = _seed_core_ledger(tmp_path)
    try:
        tx_csv = tmp_path / "cross.csv"
        tx_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,"
            "description,amount,fund,currency\n"
            "TX-OTHER-FUND,2026-03-01,2026-03-01,PAID,expense,Services,"
            "Vendor X,Wrong fund,500.00,sister_org,USD\n"
            "TX-RECHARGE,2026-03-02,2026-03-02,PAID,expense,Services,"
            "Vendor Y,Approved recharge,400.00,sister_org,USD\n"
            "TX-GBP,2026-03-03,2026-03-03,PAID,expense,Services,"
            "UK Vendor,Unconverted GBP,300.00,main,GBP\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn, tx_csv, preset="canonical", source_name="cross", fund="main"
        )

        alloc_yaml = tmp_path / "cross_alloc.yaml"
        alloc_yaml.write_text(
            yaml.safe_dump(
                {
                    "scenario": "default",
                    "allocations": [
                        {
                            "tx_id": "TX-OTHER-FUND",
                            "grant_id": "grant-alpha",
                            "budget_line": "Equipment",
                            "amount": "500.00",
                        },
                        {
                            "tx_id": "TX-RECHARGE",
                            "grant_id": "grant-alpha",
                            "budget_line": "Equipment",
                            "amount": "400.00",
                            "fund_exception": "Shared closeout recharge",
                        },
                        {
                            "tx_id": "TX-GBP",
                            "grant_id": "grant-alpha",
                            "budget_line": "Equipment",
                            "amount": "300.00",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, alloc_yaml)

        res = check_ledger(conn)
        fund_items = _rule_items(res, "ledger_fund_isolation")
        fund_errs = [i for i in fund_items if i.level == "error"]
        fund_warns = [i for i in fund_items if i.level == "warning"]
        assert len(fund_errs) == 1
        assert "TX-OTHER-FUND" in fund_errs[0].message
        assert len(fund_warns) == 1
        assert "TX-RECHARGE" in fund_warns[0].message
        assert "Shared closeout recharge" in fund_warns[0].message

        cur_items = _rule_items(res, "ledger_currency_match")
        assert [i.level for i in cur_items] == ["error"]
        assert "TX-GBP" in cur_items[0].message
        assert "GBP" in cur_items[0].message
    finally:
        conn.close()

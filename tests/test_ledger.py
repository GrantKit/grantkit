"""Comprehensive tests for grantkit.ledger using purely synthetic fixtures."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import sqlite3
import stat
import threading
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml  # type: ignore[import-untyped]
from click.testing import CliRunner

from grantkit.cli import main
from grantkit.ledger import (
    GrantKitLedgerExtension,
    LedgerError,
    build_fava_report,
    build_ledger_from_yaml,
    cents_to_dollars,
    check_ledger,
    create_ledger_server,
    dollars_to_cents,
    export_beancount,
    export_html,
    grant_burn_report,
    grant_category_summary,
    import_allocations,
    import_allocations_data,
    import_exclusions,
    import_grants_data,
    import_grants_yaml,
    import_transactions_csv,
    init_db,
    ledger_group,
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


def test_net_payroll_voided_checks_and_futa_applicable_credits(
    tmp_path: Path,
):
    """Net payroll enforces 2 CFR 200.430(g)(1)(iii) and 2 CFR 200.406 credits,
    catching voided-paycheck double billing and uncredited tax refunds while
    handling post-termination negative-net months safely."""
    conn = _seed_core_ledger(tmp_path)
    try:
        rip_csv = tmp_path / "payroll.csv"
        rip_csv.write_text(
            "Employee,Start date,End date,Pay date,Gross pay,Employer taxes,Employer benefits\n"
            # Ada Jan: $5k + $5k - $150 FUTA credit = $9,850 net
            "Ada Lovelace,2026-01-01,2026-01-15,2026-01-20,4000,500,500\n"
            "Ada Lovelace,2026-01-16,2026-01-31,2026-02-05,4000,500,500\n"
            "Ada Lovelace,2026-01-16,2026-01-31,2026-02-05,0,-150,0\n"
            # Grace Feb: original $5k + void -$5k + reissue $5k = $5,000 net
            "Grace Hopper,2026-02-01,2026-02-15,2026-02-20,4000,500,500\n"
            "Grace Hopper,2026-02-01,2026-02-15,2026-02-20,-4000,-500,-500\n"
            "Grace Hopper,2026-02-01,2026-02-15,2026-02-22,4000,500,500\n"
            # Alan Mar: post-termination -$150 tax credit only ($0 wages -> -$150 net)
            "Alan Turing,2026-03-01,2026-03-15,2026-03-20,0,-150,0\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn,
            rip_csv,
            preset="rippling",
            source_name="rippling",
            fund="main",
        )

        # (a) Uncredited FUTA refund ($10,000 billed on $9,850 net) AND
        #     voided+reissued check double billing ($10,000 billed on $5,000 net)
        #     MUST both fail ledger_person_month_cap!
        bad_alloc = tmp_path / "bad_payroll_alloc.yaml"
        bad_alloc.write_text(
            yaml.safe_dump(
                {
                    "scenario": "uncredited",
                    "allocations": [
                        {
                            "tx_id": "RIP-rippling-0001",
                            "grant_id": "grant-alpha",
                            "budget_line": "Personnel",
                            "pct": 100,
                        },
                        {
                            "tx_id": "RIP-rippling-0002",
                            "grant_id": "grant-alpha",
                            "budget_line": "Personnel",
                            "pct": 100,
                        },
                        {
                            "tx_id": "RIP-rippling-0004",
                            "grant_id": "grant-alpha",
                            "budget_line": "Personnel",
                            "pct": 100,
                        },
                        {
                            "tx_id": "RIP-rippling-0006",
                            "grant_id": "grant-beta",
                            "budget_line": "Personnel",
                            "pct": 100,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, bad_alloc)
        res_bad = check_ledger(conn, scenario="uncredited")
        pm_errs = [
            i
            for i in _rule_items(res_bad, "ledger_person_month_cap")
            if i.level == "error"
        ]
        assert len(pm_errs) == 2
        assert any("Ada Lovelace" in e.message for e in pm_errs)
        assert any("Grace Hopper" in e.message for e in pm_errs)
        assert all(e.citation == "2 CFR 200.430(g)(1)(iii)" for e in pm_errs)

        # (b) Properly crediting -$150 FUTA refund back to grant-alpha,
        #     billing only the reissued paycheck for Grace ($5k net), and
        #     crediting Alan's post-termination -$150 refund -> 0 errors, no div-by-zero!
        ok_alloc = tmp_path / "ok_payroll_alloc.yaml"
        ok_alloc.write_text(
            yaml.safe_dump(
                {
                    "scenario": "credited",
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
                        {
                            "tx_id": "RIP-rippling-0003",
                            "grant_id": "grant-alpha",
                            "budget_line": "Personnel",
                            "amount": "-150.00",
                        },
                        {
                            "tx_id": "RIP-rippling-0006",
                            "grant_id": "grant-beta",
                            "budget_line": "Personnel",
                            "pct": 100,
                        },
                        {
                            "tx_id": "RIP-rippling-0007",
                            "grant_id": "grant-beta",
                            "budget_line": "Personnel",
                            "amount": "-150.00",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, ok_alloc)
        res_ok = check_ledger(conn, scenario="credited")
        assert res_ok.errors == 0
        assert res_ok.warnings == 0

        # Verify SQL view v_person_month_audit directly on net payroll
        ada_view = conn.execute(
            "SELECT payroll_cents, allocated_cents, pct_allocated "
            "FROM v_person_month_audit "
            "WHERE payee = 'Ada Lovelace' AND service_month = '2026-01' "
            "AND scenario = 'credited'"
        ).fetchone()
        assert ada_view["payroll_cents"] == 985000
        assert ada_view["allocated_cents"] == 985000
        assert ada_view["pct_allocated"] == 100.0

        # (c) Net positive allocation (+$50 net = -$150 + $200) on Alan's
        #     negative-net month (-$150) -> ERROR!
        conn.execute(
            "INSERT INTO allocations "
            "(tx_id, grant_id, scenario, budget_line, amount_cents) "
            "VALUES ('RIP-rippling-0007', 'grant-beta', 'credited', 'Personnel', 20000)"
        )
        conn.commit()
        res_pos_on_neg = check_ledger(conn, scenario="credited")
        assert any(
            i.level == "error" and "Alan Turing" in i.message
            for i in _rule_items(res_pos_on_neg, "ledger_person_month_cap")
        )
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

        # FTE effort matrix (Ada active 2026-01 & 2026-02; Grace net payroll = $7,500 - $100 = $7,400)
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
        assert fte["Grace Hopper"]["payroll_cents"] == 740000
        assert fte["Grace Hopper"]["grant_pct"] == {"grant-beta": 81.08}
        assert fte["Grace Hopper"]["free_pct"] == 18.92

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


# -- Regression tests for Carbon PR #28 audit findings ------------------


def test_must_fix_1_duplicate_tx_id_source_collision_and_db_tieout(
    tmp_path: Path,
):
    conn = _seed_core_ledger(tmp_path)
    try:
        # 1a. Duplicate tx_id within a single CSV must fail loudly.
        dup_csv = tmp_path / "dup_in_csv.csv"
        dup_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            "DUP-1,2026-01-10,2026-01-10,PAID,expense,Cloud,Vendor A,Part 1,600.00\n"
            "DUP-1,2026-01-10,2026-01-10,PAID,expense,Cloud,Vendor A,Part 2,400.00\n",
            encoding="utf-8",
        )
        with pytest.raises(LedgerError, match="Duplicate tx_id 'DUP-1'"):
            import_transactions_csv(
                conn, dup_csv, preset="canonical", source_name="s_dup"
            )

        # 1b. Cross-source tx_id collision must fail loudly.
        s1_csv = tmp_path / "s1.csv"
        s1_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            "SHARED-1,2026-01-10,2026-01-10,PAID,expense,Cloud,Vendor A,Row 1,100.00\n"
            "SHARED-2,2026-01-11,2026-01-11,PAID,expense,Cloud,Vendor A,Row 2,200.00\n",
            encoding="utf-8",
        )
        s2_csv = tmp_path / "s2.csv"
        s2_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            "SHARED-1,2026-01-10,2026-01-10,PAID,expense,Cloud,Vendor A,Collision,100.00\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn,
            s1_csv,
            preset="canonical",
            source_name="src_one",
            fund="main",
            expected_total=Decimal("300.00"),
        )
        with pytest.raises(LedgerError, match="collides with an existing"):
            import_transactions_csv(
                conn, s2_csv, preset="canonical", source_name="src_two"
            )

        # 1c. Re-importing a shortened CSV removes stale rows while preserving
        #     existing allocations on surviving rows.
        alloc_yml = tmp_path / "a.yaml"
        alloc_yml.write_text(
            yaml.safe_dump(
                [
                    {
                        "tx_id": "SHARED-1",
                        "grant_id": "grant-alpha",
                        "budget_line": "Equipment",
                        "amount": "100.00",
                    }
                ]
            ),
            encoding="utf-8",
        )
        import_allocations(conn, alloc_yml)

        s1_short = tmp_path / "s1_short.csv"
        s1_short.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            "SHARED-1,2026-01-10,2026-01-10,PAID,expense,Cloud,Vendor A,Row 1,100.00\n",
            encoding="utf-8",
        )
        t_re = import_transactions_csv(
            conn,
            s1_short,
            preset="canonical",
            source_name="src_one",
            fund="main",
            expected_total=Decimal("100.00"),
        )
        assert t_re.status == "OK"
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE source = 'src_one'"
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM allocations WHERE tx_id = 'SHARED-1'"
            ).fetchone()[0]
            == 1
        )

        # 1d. DB drift (row tampered after import) caught by _check_source_tieouts!
        conn.execute(
            "UPDATE transactions SET cost_cents = 5000 WHERE tx_id = 'SHARED-1'"
        )
        conn.commit()
        res_drift = check_ledger(conn)
        tie_errs = [
            i
            for i in _rule_items(res_drift, "ledger_source_tieout")
            if i.level == "error"
        ]
        assert len(tie_errs) == 1
        assert "DB drift" in tie_errs[0].message
    finally:
        conn.close()

    # 1e. Duplicate resolved source names in ledger.yaml rejected.
    (tmp_path / "d1").mkdir()
    (tmp_path / "d2").mkdir()
    (tmp_path / "d1" / "q1.csv").write_text(
        "tx_id,service_date,amount\nA1,2026-01-01,10.00\n", encoding="utf-8"
    )
    (tmp_path / "d2" / "q1.csv").write_text(
        "tx_id,service_date,amount\nB1,2026-01-02,20.00\n", encoding="utf-8"
    )
    cfg = tmp_path / "dup_sources.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "sources": [
                    {"path": "d1/q1.csv"},
                    {"path": "d2/q1.csv"},
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(LedgerError, match="Duplicate source name 'q1'"):
        build_ledger_from_yaml(cfg)

    # 1f. Legacy external DB with descriptive source_tieouts label (0 rows in
    #     transactions matching that descriptive string, blank source_path)
    #     still passes when diff_cents == 0.
    legacy = init_db(":memory:")
    try:
        legacy.execute(
            "INSERT INTO transactions (tx_id, source, fund, service_date, "
            "service_month, paid_date, status, tx_type, cost_cents) "
            "VALUES ('L1', 'export.xlsx row 2', 'main', '2026-01-05', "
            "'2026-01', '2026-01-05', 'PAID', 'expense', 50000)"
        )
        legacy.execute(
            "INSERT INTO source_tieouts "
            "(source_name, expected_cents, ingested_cents, diff_cents, "
            "row_count, status, source_sha256, source_path) "
            "VALUES ('Descriptive Export Label', 50000, 50000, 0, 1, 'OK', '', '')"
        )
        legacy.commit()
        res_leg = check_ledger(legacy)
        assert [
            i.level for i in _rule_items(res_leg, "ledger_source_tieout")
        ] == ["pass"]
    finally:
        legacy.close()


def test_must_fix_2_per_row_sign_bounds_and_no_sign_cancellation(
    tmp_path: Path,
):
    conn = _seed_core_ledger(tmp_path)
    try:
        tx_csv = tmp_path / "sign_tx.csv"
        tx_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            "POS-1,2026-02-01,2026-02-01,PAID,expense,Supplies,Vendor A,Positive,100.00\n"
            "REF-1,2026-02-02,2026-02-02,PAID,expense,Supplies,Vendor A,Refund,-100.00\n"
            "ZERO-1,2026-02-03,2026-02-03,PAID,expense,Supplies,Vendor A,Zero,0.00\n"
            "DUP-1,2026-02-04,2026-02-04,PAID,expense,Supplies,Vendor B,Dup,1000.00\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn, tx_csv, preset="canonical", source_name="signs", fund="main"
        )
        import_exclusions(conn, [{"tx_id": "DUP-1", "reason": "Dup"}])

        # Importer rejects every sign-bound violation up front.
        for bad_entry in (
            {
                "tx_id": "POS-1",
                "grant_id": "grant-alpha",
                "budget_line": "Equipment",
                "amount": "-50.00",
            },
            {
                "tx_id": "REF-1",
                "grant_id": "grant-alpha",
                "budget_line": "Equipment",
                "amount": "50.00",
            },
            {
                "tx_id": "REF-1",
                "grant_id": "grant-alpha",
                "budget_line": "Equipment",
                "amount": "-200.00",
            },
            {
                "tx_id": "ZERO-1",
                "grant_id": "grant-alpha",
                "budget_line": "Equipment",
                "amount": "-10.00",
            },
            {
                "grant_id": "grant-alpha",
                "tier": "indirect",
                "amount": "-10.00",
            },
        ):
            bad_yml = tmp_path / "bad_sign.yaml"
            bad_yml.write_text(yaml.safe_dump([bad_entry]), encoding="utf-8")
            with pytest.raises(LedgerError):
                import_allocations(conn, bad_yml)

        # Direct SQL sign-cancellation attack on POS-1 (-$50k + +$50.1k = $100),
        # unbounded negative credit on REF-1 (-$50k), non-zero on ZERO-1 (-$100),
        # and +/-$1k cancellation on excluded DUP-1 MUST all be caught!
        conn.executemany(
            "INSERT INTO allocations (tx_id, grant_id, scenario, budget_line, amount_cents) "
            "VALUES (?, ?, 'attack', 'Equipment', ?)",
            [
                ("POS-1", "grant-alpha", -5000000),
                ("POS-1", "grant-beta", 5010000),
                ("REF-1", "grant-alpha", -5000000),
                ("ZERO-1", "grant-alpha", -10000),
                ("DUP-1", "grant-alpha", 100000),
                ("DUP-1", "grant-beta", -100000),
            ],
        )
        conn.commit()

        # SQL view v_overallocated_transactions catches POS-1, REF-1, ZERO-1
        bad_view_ids = {
            r["tx_id"]
            for r in conn.execute(
                "SELECT tx_id FROM v_overallocated_transactions "
                "WHERE scenario = 'attack'"
            ).fetchall()
        }
        assert {"POS-1", "REF-1", "ZERO-1"}.issubset(bad_view_ids)

        res = check_ledger(conn, scenario="attack")
        over_errs = [
            i
            for i in _rule_items(res, "ledger_no_overallocated_tx")
            if i.level == "error"
        ]
        assert any("POS-1" in e.message for e in over_errs)
        assert any("REF-1" in e.message for e in over_errs)
        assert any("ZERO-1" in e.message for e in over_errs)

        excl_errs = [
            i
            for i in _rule_items(res, "ledger_excluded_tx_allocated")
            if i.level == "error"
        ]
        assert len(excl_errs) == 1
        assert "DUP-1" in excl_errs[0].message
    finally:
        conn.close()


def test_must_fix_4_blank_dates_and_blank_tx_fund(tmp_path: Path):
    conn = _seed_core_ledger(tmp_path)
    try:
        conn.execute(
            "INSERT INTO transactions (tx_id, source, fund, period, service_date, "
            "service_month, paid_date, status, tx_type, account, payee, "
            "description, cost_cents, is_direct_cash, currency) VALUES "
            "('NO-SVC', 's', 'main', '', '', '', '2026-03-01', 'PAID', 'expense', "
            "'Equipment', 'Vendor A', 'Missing service_date', 10000, 1, 'USD'),"
            "('NO-PAID', 's', 'main', '', '2026-03-01', '2026-03', '', 'PAID', 'expense', "
            "'Equipment', 'Vendor A', 'Missing paid_date', 10000, 1, 'USD'),"
            "('NO-FUND', 's', '', '', '2026-03-01', '2026-03', '2026-03-01', 'PAID', "
            "'expense', 'Equipment', 'Vendor A', 'Blank fund', 10000, 1, 'USD')"
        )
        conn.executemany(
            "INSERT INTO allocations (tx_id, grant_id, scenario, budget_line, "
            "amount_cents, window_exception, fund_exception) "
            "VALUES (?, 'grant-alpha', 'default', 'Equipment', 10000, ?, ?)",
            [
                ("NO-SVC", "", ""),
                ("NO-PAID", "", ""),
                ("NO-FUND", "", ""),
            ],
        )
        conn.commit()

        res = check_ledger(conn)
        win_errs = [
            i
            for i in _rule_items(res, "ledger_window_compliance")
            if i.level == "error"
        ]
        assert len(win_errs) == 2
        assert any("NO-SVC" in e.message for e in win_errs)
        assert any(
            "NO-PAID" in e.message
            and "is marked PAID but is missing a valid paid_date" in e.message
            and e.citation == "2 CFR 200.344(b)"
            for e in win_errs
        )

        # Unpaid tx without paid_date should state it is not yet paid, not missing data
        conn.execute(
            "UPDATE transactions SET status = 'PAY_BY_DEC29' "
            "WHERE tx_id = 'NO-PAID'"
        )
        conn.commit()
        res_unpaid = check_ledger(conn)
        unpaid_win_errs = [
            i
            for i in _rule_items(res_unpaid, "ledger_window_compliance")
            if i.level == "error" and "NO-PAID" in i.message
        ]
        assert len(unpaid_win_errs) == 1
        assert "Not yet paid:" in unpaid_win_errs[0].message
        assert "status 'PAY_BY_DEC29'" in unpaid_win_errs[0].message
        assert "must be disbursed by grant" in unpaid_win_errs[0].message
        assert "missing a valid paid_date" not in unpaid_win_errs[0].message

        conn.execute(
            "UPDATE transactions SET status = 'PAID' WHERE tx_id = 'NO-PAID'"
        )
        conn.commit()

        fund_errs = [
            i
            for i in _rule_items(res, "ledger_fund_isolation")
            if i.level == "error"
        ]
        assert len(fund_errs) == 1
        assert "NO-FUND" in fund_errs[0].message

        # window_exception downgrades missing-date errors to warnings.
        conn.execute(
            "UPDATE allocations SET window_exception = 'Approved archive estimate' "
            "WHERE tx_id IN ('NO-SVC', 'NO-PAID')"
        )
        conn.commit()
        res_exc = check_ledger(conn)
        assert all(
            i.level == "warning"
            for i in _rule_items(res_exc, "ledger_window_compliance")
        )
    finally:
        conn.close()


def test_must_fix_5_opencollective_debit_credit_and_camelcase(tmp_path: Path):
    conn = init_db(":memory:")
    try:
        oc_csv = tmp_path / "oc_v2.csv"
        oc_csv.write_text(
            "transactionId,effectiveDate,incurredAt,paidAt,type,kind,"
            "oppositeAccountName,description,netAmount,currency,status,tags\n"
            "5001,2026-02-10T10:00:00Z,2026-02-08,2026-02-10,DEBIT,EXPENSE,"
            "Cloud Vendor Co,Server hosting,-2500.00,USD,PAID,hosting\n"
            "5002,2026-02-12T10:00:00Z,,2026-02-12,CREDIT,CONTRIBUTION,"
            "Foundation Alpha,Grant deposit,50000.00,USD,PAID,grant\n"
            "5003,2026-02-14T10:00:00Z,2026-02-13,2026-02-14,CREDIT,EXPENSE,"
            "Cloud Vendor Co,Billing refund,100.00,USD,PAID,hosting\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn,
            oc_csv,
            preset="opencollective",
            source_name="oc_v2",
            fund="main",
        )
        rows = {
            r["tx_id"]: r
            for r in conn.execute("SELECT * FROM transactions").fetchall()
        }
        # DEBIT expense converted to positive direct-cash cost
        assert rows["OC-5001"]["cost_cents"] == 250000
        assert rows["OC-5001"]["tx_type"] == "expense"
        assert rows["OC-5001"]["is_direct_cash"] == 1
        assert rows["OC-5001"]["service_date"] == "2026-02-08"
        assert rows["OC-5001"]["payee"] == "Cloud Vendor Co"
        # CREDIT contribution marked as non-direct-cash income (excluded from unassigned cash)
        assert rows["OC-5002"]["tx_type"] == "income"
        assert rows["OC-5002"]["is_direct_cash"] == 0
        # CREDIT expense refund converted to negative direct-cash expense
        assert rows["OC-5003"]["cost_cents"] == -10000
        assert rows["OC-5003"]["tx_type"] == "expense"
        assert rows["OC-5003"]["is_direct_cash"] == 1

        unassigned = unassigned_report(conn)
        # Only OC-5001 (+$2,500) + OC-5003 (-$100) = $2,400 direct cash (NOT +$50k donation!)
        assert sum(r["total_cost_cents"] for r in unassigned) == 240000
    finally:
        conn.close()


def test_must_fix_6_beancount_open_date_and_noncash_accruals(tmp_path: Path):
    conn = _seed_core_ledger(tmp_path)
    try:
        tx_csv = tmp_path / "bc_edge.csv"
        tx_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,"
            "description,amount,is_direct_cash\n"
            # Blank service_date, earlier paid_date 2025-11-01!
            "EARLY-1,,2025-11-01,PAID,expense,Supplies,Vendor A,Early deposit,500.00,1\n"
            # Normal later tx
            "LATE-1,2026-02-15,2026-02-15,PAID,expense,Supplies,Vendor B,Later item,1000.00,1\n"
            # Non-cash direct expense accrual (e.g. accrued legal/audit fee)
            "ACCR-1,2026-03-01,2026-03-01,ACCRUED,accrual,Audit,Auditor Co,Accrued audit,2000.00,0\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn, tx_csv, preset="canonical", source_name="bc_src", fund="main"
        )
        alloc_yml = tmp_path / "bc_alloc.yaml"
        alloc_yml.write_text(
            yaml.safe_dump(
                [
                    {
                        "tx_id": "LATE-1",
                        "grant_id": "grant-alpha",
                        "budget_line": "Personnel",
                        "amount": "1000.00",
                    },
                    {
                        "tx_id": "ACCR-1",
                        "grant_id": "grant-alpha",
                        "budget_line": "Personnel",
                        "tier": "direct",
                        "amount": "2000.00",
                    },
                    {
                        "grant_id": "grant-alpha",
                        "tier": "indirect",
                        "budget_line": "Indirect Costs",
                        "amount": "300.00",
                    },
                ]
            ),
            encoding="utf-8",
        )
        import_allocations(conn, alloc_yml)

        bc_path = export_beancount(conn, tmp_path / "edge.beancount")
        bc_text = bc_path.read_text(encoding="utf-8")

        # Every open directive must be <= earliest transaction date (2025-11-01)
        open_dates = re.findall(r"^(\d{4}-\d{2}-\d{2}) open ", bc_text, re.M)
        tx_dates = re.findall(r"^(\d{4}-\d{2}-\d{2}) [*!] ", bc_text, re.M)
        assert open_dates and tx_dates
        assert min(open_dates) == "2025-11-01"
        assert max(open_dates) <= min(tx_dates)

        # Non-cash direct accrual uses Liabilities:AccruedExpenses, NOT Income:IndirectRecovery
        assert "Liabilities:AccruedExpenses" in bc_text
        assert "Income:IndirectRecovery:Grant-Alpha" in bc_text
        accr_block = [
            b for b in bc_text.split("\n\n") if 'tx_id: "ACCR-1"' in b
        ][0]
        assert "Liabilities:AccruedExpenses" in accr_block
        assert "Income:IndirectRecovery" not in accr_block

        balances = _parse_beancount_balances(bc_text)
        assert len(balances) == 4
        assert all(bal == Decimal("0.00") for _, bal in balances)
    finally:
        conn.close()


def test_must_fix_7_exclusion_chains_and_cycles(tmp_path: Path):
    conn = _seed_core_ledger(tmp_path)
    try:
        tx_csv = tmp_path / "chain.csv"
        tx_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
            "TX-A,2026-01-10,2026-01-10,PAID,expense,Cloud,Vendor A,Copy A,100.00\n"
            "TX-B,2026-01-10,2026-01-10,PAID,expense,Cloud,Vendor A,Copy B,100.00\n"
            "TX-C,2026-01-10,2026-01-10,PAID,expense,Cloud,Vendor A,Copy C,100.00\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn, tx_csv, preset="canonical", source_name="c"
        )

        # Mutual cycle in one batch rejected
        with pytest.raises(LedgerError, match="Exclusion chain/cycle"):
            import_exclusions(
                conn,
                [
                    {"tx_id": "TX-A", "duplicate_of": "TX-B"},
                    {"tx_id": "TX-B", "duplicate_of": "TX-A"},
                ],
            )

        # Valid single exclusion: TX-B -> TX-A
        import_exclusions(conn, [{"tx_id": "TX-B", "duplicate_of": "TX-A"}])

        # Chaining TX-C -> TX-B (excluded) rejected
        with pytest.raises(LedgerError, match="Exclusion chain/cycle"):
            import_exclusions(
                conn, [{"tx_id": "TX-C", "duplicate_of": "TX-B"}]
            )

        # Excluding TX-A (already referenced as canonical by TX-B) rejected
        with pytest.raises(LedgerError, match="Exclusion chain/cycle"):
            import_exclusions(
                conn, [{"tx_id": "TX-A", "duplicate_of": "TX-C"}]
            )

        # Direct SQL tampering creating a mutual cycle caught by check_ledger
        conn.execute(
            "INSERT INTO excluded_transactions (tx_id, duplicate_of, reason) "
            "VALUES ('TX-A', 'TX-B', 'tampered cycle')"
        )
        conn.commit()
        res = check_ledger(conn)
        chain_errs = _rule_items(res, "ledger_exclusion_chain")
        assert len(chain_errs) == 2
        assert all(e.level == "error" for e in chain_errs)
    finally:
        conn.close()


def test_must_fix_8_multicurrency_grouping(tmp_path: Path):
    db_path = tmp_path / "multicur.db"
    conn = init_db(db_path)
    try:
        grants_yml = tmp_path / "mc_grants.yaml"
        grants_yml.write_text(
            yaml.safe_dump(
                {
                    "grants": [
                        {
                            "grant_id": "g-usd",
                            "name": "US Program",
                            "fund": "us",
                            "start_date": "2026-01-01",
                            "end_date": "2026-12-31",
                            "award": "50000.00",
                            "currency": "USD",
                        },
                        {
                            "grant_id": "g-gbp",
                            "name": "UK Program",
                            "fund": "uk",
                            "start_date": "2026-01-01",
                            "end_date": "2026-12-31",
                            "award": "40000.00",
                            "currency": "GBP",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        import_grants_yaml(conn, grants_yml)

        tx_csv = tmp_path / "mc_tx.csv"
        tx_csv.write_text(
            "tx_id,service_date,paid_date,status,tx_type,account,payee,"
            "description,amount,fund,currency\n"
            "U1,2026-01-31,2026-01-31,PAID,payroll,Payroll,Ada Lovelace,US pay,10000.00,us,USD\n"
            "G1,2026-01-31,2026-01-31,PAID,payroll,Payroll,Ada Lovelace,UK pay,8000.00,uk,GBP\n",
            encoding="utf-8",
        )
        import_transactions_csv(
            conn, tx_csv, preset="canonical", source_name="mc"
        )

        a1 = tmp_path / "mc_a1.yaml"
        a1.write_text(
            yaml.safe_dump(
                {
                    "scenario": "s1",
                    "allocations": [
                        {
                            "tx_id": "U1",
                            "grant_id": "g-usd",
                            "budget_line": "Personnel",
                            "amount": "5000.00",
                        },
                        {
                            "tx_id": "G1",
                            "grant_id": "g-gbp",
                            "budget_line": "Personnel",
                            "amount": "4000.00",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        a2 = tmp_path / "mc_a2.yaml"
        a2.write_text(
            yaml.safe_dump(
                {
                    "scenario": "s2",
                    "allocations": [
                        {
                            "tx_id": "U1",
                            "grant_id": "g-usd",
                            "budget_line": "Personnel",
                            "amount": "8000.00",
                        },
                        {
                            "tx_id": "G1",
                            "grant_id": "g-gbp",
                            "budget_line": "Personnel",
                            "amount": "6000.00",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, a1)
        import_allocations(conn, a2)

        assert check_ledger(conn).errors == 0

        # Unassigned report separates USD and GBP
        unassigned = unassigned_report(conn, scenario="s1")
        assert {r["currency"] for r in unassigned} == {"USD", "GBP"}

        # FTE keeps USD and GBP payroll rows separate per currency
        fte = person_effort_matrix(conn, scenario="s1")
        assert len(fte) == 2
        assert {
            (p["payee"], p["currency"], p["payroll_cents"]) for p in fte
        } == {
            ("Ada Lovelace", "USD", 1000000),
            ("Ada Lovelace", "GBP", 800000),
        }

        # Scenario diff reports totals_by_currency without mixing USD + GBP
        diff = scenario_diff(conn, "s1", "s2")
        assert diff["totals"]["heterogeneous_currencies"] is True
        assert diff["totals"]["delta_total_cents"] is None
        assert diff["totals_by_currency"]["USD"]["delta_total_cents"] == 300000
        assert diff["totals_by_currency"]["GBP"]["delta_total_cents"] == 200000
    finally:
        conn.close()

    # CLI unassigned & diff render per-currency totals cleanly
    runner = CliRunner()
    res_u = runner.invoke(
        main,
        ["ledger", "unassigned", "--db", str(db_path), "--scenario", "s1"],
    )
    assert res_u.exit_code == 0
    assert "Total (USD)" in res_u.output
    assert "Total (GBP)" in res_u.output

    res_d = runner.invoke(
        main, ["ledger", "diff", "s1", "s2", "--db", str(db_path)]
    )
    assert res_d.exit_code == 0
    assert "Total (USD)" in res_d.output
    assert "Total (GBP)" in res_d.output


def test_should_fix_all_six_improvements(tmp_path: Path):
    runner = CliRunner()

    # SF #2: dollars_to_cents handles $(450.00), USD (450.00), rejects (-12.50)
    assert dollars_to_cents("$(450.00)") == -45000
    assert dollars_to_cents("USD (450.00)") == -45000
    assert dollars_to_cents("($450.00)") == -45000
    for bad in ("(-12.50)", "--12.50", "-(12.50)", "-$(450.00)"):
        with pytest.raises(LedgerError):
            dollars_to_cents(bad)

    # SF #6: default 0600 on init/import-grants/import + --no-private opt-out
    priv_db = tmp_path / "default_priv.db"
    res_init = runner.invoke(main, ["ledger", "init", str(priv_db)])
    assert res_init.exit_code == 0
    assert stat.S_IMODE(priv_db.stat().st_mode) == 0o600

    # SF #1 + #3: auto_indirect matches declared F&A budget line, clears stale
    # auto_indirect when direct drops to 0, updates IND-* metadata on grant edit,
    # validates tier, keeps explicit tier='direct' on "Indirect Calorimetry",
    # supports payroll_w2 in indirect_base='personnel', warns on unexcluded Equipment
    grants_yml = tmp_path / "sf_grants.yaml"
    grants_yml.write_text(
        yaml.safe_dump(
            {
                "grants": [
                    {
                        "grant_id": "g-fa",
                        "name": "F&A Grant",
                        "fund": "main",
                        "start_date": "2026-01-01",
                        "end_date": "2026-06-30",
                        "award": "100000.00",
                        "indirect_rate": 0.15,
                        "indirect_base": "mtdc",
                        "auto_indirect": True,
                        "budget_lines": {
                            "Indirect Calorimetry": {"budget": "10000.00"},
                            "Equipment": {"budget": "10000.00"},
                            "F&A": {"budget": "5000.00"},
                        },
                    },
                    {
                        "grant_id": "g-w2",
                        "name": "Personnel W2 Base",
                        "fund": "main",
                        "start_date": "2026-01-01",
                        "end_date": "2026-12-31",
                        "award": "50000.00",
                        "indirect_rate": 0.10,
                        "indirect_base": "personnel",
                        "auto_indirect": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            main,
            ["ledger", "import-grants", str(grants_yml), "--db", str(priv_db)],
        ).exit_code
        == 0
    )

    # SF #4: QuickBooks CSV with 3-line preamble + unpaid Bill
    qbo_csv = tmp_path / "qbo_preamble.csv"
    qbo_csv.write_text(
        "Example Nonprofit Inc\n"
        "Transaction Detail by Account\n"
        "January - March 2026\n"
        "\n"
        "Date,Transaction Type,Name,Memo/Description,Account,Amount,A/P Paid\n"
        "01/31/2026,Payroll,ada  lovelace,Month-end payroll accrual,Payroll,5000.00,\n"
        "02/05/2026,Bill,Lab Hardware Inc,Unpaid equipment invoice,Equipment,2000.00,Unpaid\n"
        "02/06/2026,Expense,Sensor Corp,\x1b[31mCalorimeter\x1b[0m,Lab,1000.00,\n",
        encoding="utf-8",
    )
    # SF #6: explicit --expected-total mismatch exits 1!
    res_mismatch = runner.invoke(
        main,
        [
            "ledger",
            "import",
            str(qbo_csv),
            "--preset",
            "quickbooks",
            "--source",
            "qbo_p",
            "--fund",
            "main",
            "--expected-total",
            "9999.00",
            "--db",
            str(priv_db),
        ],
    )
    assert res_mismatch.exit_code == 1
    assert "MISMATCH" in res_mismatch.output

    # Re-import without --expected-total -> UNVERIFIED, exit 0
    res_unv = runner.invoke(
        main,
        [
            "ledger",
            "import",
            str(qbo_csv),
            "--preset",
            "quickbooks",
            "--source",
            "qbo_p",
            "--fund",
            "main",
            "--db",
            str(priv_db),
        ],
    )
    assert res_unv.exit_code == 0
    assert "UNVERIFIED" in res_unv.output

    # SF #5: Rippling arrears payday 10d after QBO accrual (0d service_date diff!)
    # + normalized payee ("Ada Lovelace" vs "ada  lovelace") + payroll_w2 row
    rip_csv = tmp_path / "rip_arrears.csv"
    rip_csv.write_text(
        "Employee,Start date,End date,Pay date,Total employer cost\n"
        "Ada Lovelace,2026-01-16,2026-01-31,2026-02-10,5000.00\n",
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            main,
            [
                "ledger",
                "import",
                str(rip_csv),
                "--preset",
                "rippling",
                "--source",
                "rip_p",
                "--fund",
                "main",
                "--expected-total",
                "5000.00",
                "--db",
                str(priv_db),
            ],
        ).exit_code
        == 0
    )

    # Canonical payroll_w2 row + malformed cost_cents error handling (SF #2)
    bad_canon = tmp_path / "bad_int.csv"
    bad_canon.write_text(
        "tx_id,service_date,cost_cents\nX1,2026-01-01,not-an-int\n",
        encoding="utf-8",
    )
    res_bad_int = runner.invoke(
        main,
        ["ledger", "import", str(bad_canon), "--db", str(priv_db)],
    )
    assert res_bad_int.exit_code == 2
    assert "Traceback" not in res_bad_int.output

    w2_csv = tmp_path / "w2.csv"
    w2_csv.write_text(
        "tx_id,service_date,paid_date,status,tx_type,account,payee,description,amount\n"
        "W2-1,2026-02-15,2026-02-15,PAID,payroll_w2,Payroll,Grace Hopper,W2 salary,4000.00\n",
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            main,
            [
                "ledger",
                "import",
                str(w2_csv),
                "--source",
                "w2_src",
                "--fund",
                "main",
                "--expected-total",
                "4000.00",
                "--db",
                str(priv_db),
            ],
        ).exit_code
        == 0
    )

    # SF #3: invalid tier rejected cleanly
    bad_tier = tmp_path / "bad_tier.yaml"
    bad_tier.write_text(
        yaml.safe_dump(
            [
                {
                    "tx_id": "QB-qbo-p-0003",
                    "grant_id": "g-fa",
                    "tier": "indrect",
                    "amount": "100.00",
                }
            ]
        ),
        encoding="utf-8",
    )
    res_tier = runner.invoke(
        main, ["ledger", "allocate", str(bad_tier), "--db", str(priv_db)]
    )
    assert res_tier.exit_code == 2
    assert "invalid tier" in res_tier.output

    # Allocate explicit tier="direct" on "Indirect Calorimetry" + unexcluded Equipment + W2-1
    alloc_ok = tmp_path / "sf_alloc.yaml"
    alloc_ok.write_text(
        yaml.safe_dump(
            [
                {
                    "tx_id": "QB-qbo-p-0003",
                    "grant_id": "g-fa",
                    "budget_line": "Indirect Calorimetry",
                    "tier": "direct",
                    "amount": "1000.00",
                },
                {
                    "tx_id": "QB-qbo-p-0002",
                    "grant_id": "g-fa",
                    "budget_line": "Equipment",
                    "tier": "direct",
                    "amount": "2000.00",
                },
                {
                    "tx_id": "W2-1",
                    "grant_id": "g-w2",
                    "budget_line": "Personnel",
                    "amount": "4000.00",
                },
            ]
        ),
        encoding="utf-8",
    )
    # SF #1: running allocate TWICE idempotently does NOT duplicate rows!
    assert (
        runner.invoke(
            main, ["ledger", "allocate", str(alloc_ok), "--db", str(priv_db)]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main, ["ledger", "allocate", str(alloc_ok), "--db", str(priv_db)]
        ).exit_code
        == 0
    )

    conn = init_db(priv_db)
    try:
        # Idempotent allocate: direct on g-fa is $3,000 (not $6,000!),
        # auto_indirect landed on declared "F&A" line ($450 = 15% of $3,000),
        # and g-w2 auto_indirect picked up payroll_w2 ($400 = 10% of $4,000)!
        burn = {r["grant_id"]: r for r in grant_burn_report(conn)}
        assert burn["g-fa"]["direct_cents"] == 300000
        assert burn["g-fa"]["indirect_cents"] == 45000
        assert burn["g-w2"]["indirect_cents"] == 40000

        fa_summary = grant_category_summary(conn, "g-fa")
        fa_lines = {c["budget_line"]: c for c in fa_summary["categories"]}
        assert fa_lines["Indirect Calorimetry"]["tier"] == "direct"
        assert fa_lines["Indirect Calorimetry"]["amount_cents"] == 100000
        assert fa_lines["F&A"]["amount_cents"] == 45000

        # Check flags:
        # - QBO unpaid Bill (QB-qbo-p-0002) -> ledger_unpaid_allocations warning
        # - QBO accrual vs Rippling arrears payday (0d service_date diff) -> ledger_cross_source_duplicates warning
        # - Unexcluded Equipment under MTDC -> ledger_mtdc_exclusion_review warning
        res_chk = check_ledger(conn)
        assert any(
            i.level == "warning" and "QB-qbo-p-0002" in i.message
            for i in _rule_items(res_chk, "ledger_unpaid_allocations")
        )
        assert any(
            i.level == "warning" and "QB-qbo-p-0001" in i.message
            for i in _rule_items(res_chk, "ledger_cross_source_duplicates")
        )
        assert any(
            i.level == "warning" and "Equipment" in i.message
            for i in _rule_items(res_chk, "ledger_mtdc_exclusion_review")
        )

        # Normalized payee merges "Ada Lovelace" + "ada  lovelace" in FTE
        fte_names = [p["payee"] for p in person_effort_matrix(conn)]
        assert len(fte_names) == 2  # Ada (merged!) + Grace (W2)

        # SF #1: Updating grant end_date propagates to IND-g-fa-default via ON CONFLICT DO UPDATE,
        # and emptying allocations deletes stale auto_indirect rows!
        grants_updated = tmp_path / "sf_grants_v2.yaml"
        grants_updated.write_text(
            yaml.safe_dump(
                {
                    "grants": [
                        {
                            "grant_id": "g-fa",
                            "name": "F&A Grant",
                            "fund": "main",
                            "start_date": "2026-01-01",
                            "end_date": "2026-12-31",
                            "award": "100000.00",
                            "indirect_rate": 0.15,
                            "indirect_base": "mtdc",
                            "auto_indirect": True,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        import_grants_yaml(conn, grants_updated)
        import_allocations(conn, alloc_ok)
        ind_date = conn.execute(
            "SELECT service_date FROM transactions "
            "WHERE tx_id = 'IND-g-fa-default'"
        ).fetchone()["service_date"]
        assert ind_date == "2026-12-31"

        # Zero direct spend on g-fa clears stale auto_indirect!
        empty_alloc = tmp_path / "empty_alloc.yaml"
        empty_alloc.write_text(
            yaml.safe_dump(
                [
                    {
                        "tx_id": "W2-1",
                        "grant_id": "g-w2",
                        "budget_line": "Personnel",
                        "amount": "4000.00",
                    }
                ]
            ),
            encoding="utf-8",
        )
        import_allocations(conn, empty_alloc)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM allocations WHERE grant_id = 'g-fa'"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()

    # SF #6: hostile ANSI escape sequence in CSV is escaped in Rich CLI output
    res_check_cli = runner.invoke(
        main, ["ledger", "check", "--db", str(priv_db)]
    )
    assert "\x1b[" not in res_check_cli.output


def test_opencollective_v2_multi_row_expense_empty_alloc_and_multiline_bc(
    tmp_path: Path,
):
    """OC v2 Transactions CSV uses shortId/id ahead of many-to-one expenseId,
    parses default datetime & expenseTags, emptied allocations clear scenario,
    and multi-line exclusion reasons don't break Beancount comments."""
    conn = _seed_core_ledger(tmp_path)
    try:
        oc_v2 = tmp_path / "oc_v2.csv"
        oc_v2.write_text(
            "datetime,shortId,expenseId,type,kind,oppositeAccountName,"
            "description,netAmount,currency,expenseTags\n"
            "2026-03-10T14:22:00Z,abc111,9901,DEBIT,EXPENSE,Travel Vendor,"
            'Flight booking,-600.00,USD,"travel,conference"\n'
            "2026-03-12T09:00:00Z,abc112,9901,CREDIT,EXPENSE,Travel Vendor,"
            "Partial flight refund,100.00,USD,travel\n"
            "2026-03-12T09:05:00Z,abc113,9901,DEBIT,PAYMENT_PROCESSOR_FEE,"
            "Stripe,Processor fee,-5.00,USD,fees\n",
            encoding="utf-8",
        )
        tie = import_transactions_csv(
            conn,
            oc_v2,
            preset="opencollective",
            source_name="oc_v2",
            fund="main",
            expected_total=Decimal("505.00"),
        )
        assert tie.status == "OK"
        assert tie.row_count == 3
        rows = {
            r["tx_id"]: r
            for r in conn.execute(
                "SELECT tx_id, service_date, paid_date, cost_cents, account "
                "FROM transactions WHERE source = 'oc_v2'"
            ).fetchall()
        }
        assert set(rows) == {"OC-abc111", "OC-abc112", "OC-abc113"}
        assert rows["OC-abc111"]["service_date"] == "2026-03-10"
        assert rows["OC-abc111"]["cost_cents"] == 60000
        assert rows["OC-abc111"]["account"] == "travel"
        assert rows["OC-abc112"]["cost_cents"] == -10000
        assert rows["OC-abc113"]["cost_cents"] == 500

        # Allocate, check passes window compliance, then clear with empty list
        alloc_yml = tmp_path / "oc_alloc.yaml"
        alloc_yml.write_text(
            yaml.safe_dump(
                {
                    "scenario": "default",
                    "allocations": [
                        {
                            "tx_id": "OC-abc111",
                            "grant_id": "grant-alpha",
                            "budget_line": "Equipment",
                            "amount": "600.00",
                        },
                        {
                            "tx_id": "OC-abc112",
                            "grant_id": "grant-alpha",
                            "budget_line": "Equipment",
                            "amount": "-100.00",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        import_allocations(conn, alloc_yml)
        assert check_ledger(conn).errors == 0

        # Multi-line exclusion reason must stay on one Beancount comment line
        import_exclusions(
            conn,
            [
                {
                    "tx_id": "OC-abc113",
                    "duplicate_of": "OC-abc111",
                    "reason": "Fee already covered\nby host invoice",
                }
            ],
        )
        bc = export_beancount(conn, tmp_path / "v2.beancount", "default")
        text = bc.read_text(encoding="utf-8")
        assert "\nby host invoice" not in text
        assert "Fee already covered by host invoice" in text

        # Re-importing an emptied allocations list clears default scenario
        cleared_yml = tmp_path / "cleared.yaml"
        cleared_yml.write_text(
            yaml.safe_dump({"scenario": "default", "allocations": []}),
            encoding="utf-8",
        )
        import_allocations(conn, cleared_yml)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM allocations WHERE scenario = 'default'"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()


def test_cross_currency_fte_warning_and_error(tmp_path: Path) -> None:
    """Same payee allocated in USD + GBP flags warnings, >100.00% boundary, and <=0 net errors."""
    db_path = tmp_path / "xcur.db"
    conn = init_db(db_path)
    try:
        import_grants_data(
            conn,
            [
                {
                    "grant_id": "us_grant",
                    "name": "US Grant",
                    "funder": "US Funder",
                    "fund": "US",
                    "start_date": "2026-09-01",
                    "end_date": "2026-12-31",
                    "award": "100000.00",
                    "currency": "USD",
                },
                {
                    "grant_id": "uk_grant",
                    "name": "UK Grant",
                    "funder": "UK Funder",
                    "fund": "UK",
                    "start_date": "2026-09-01",
                    "end_date": "2026-12-31",
                    "award": "100000.00",
                    "currency": "GBP",
                },
            ],
        )
        conn.executemany(
            """
            INSERT INTO transactions (
                tx_id, source, fund, period, service_date, service_month,
                paid_date, status, tx_type, account, payee, description,
                cost_cents, is_direct_cash, currency
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "US-PAY-1",
                    "rippling",
                    "US",
                    "2026-Q3",
                    "2026-09-30",
                    "2026-09",
                    "2026-09-30",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Alice Researcher",
                    "Sep US payroll",
                    500000,
                    1,
                    "USD",
                ),
                (
                    "UK-PAY-1",
                    "xero_uk",
                    "UK",
                    "2026-Q3",
                    "2026-09-30",
                    "2026-09",
                    "2026-09-30",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Alice Researcher",
                    "Sep UK payroll",
                    400000,
                    1,
                    "GBP",
                ),
            ],
        )
        conn.commit()

        # 60% US + 60% UK = 120% sum of per-payroll shares -> high-priority warning
        import_allocations_data(
            conn,
            [
                {
                    "tx_id": "US-PAY-1",
                    "grant_id": "us_grant",
                    "budget_line": "Personnel",
                    "amount": "3000.00",
                },
                {
                    "tx_id": "UK-PAY-1",
                    "grant_id": "uk_grant",
                    "budget_line": "Personnel",
                    "amount": "2400.00",
                },
            ],
            default_scenario="over",
        )
        res_over = check_ledger(conn, scenario="over")
        assert res_over.errors == 0
        xc_high = [
            i
            for i in res_over.items
            if i.rule == "ledger_cross_currency_fte" and i.level == "warning"
        ]
        assert len(xc_high) == 1
        assert "120.00%" in xc_high[0].message
        assert "double-charged" in xc_high[0].message

        # 40% US + 50% UK = 90% combined -> standard cross-entity warning
        import_allocations_data(
            conn,
            [
                {
                    "tx_id": "US-PAY-1",
                    "grant_id": "us_grant",
                    "budget_line": "Personnel",
                    "amount": "2000.00",
                },
                {
                    "tx_id": "UK-PAY-1",
                    "grant_id": "uk_grant",
                    "budget_line": "Personnel",
                    "amount": "2000.00",
                },
            ],
            default_scenario="ok_split",
        )
        res_ok = check_ledger(conn, scenario="ok_split")
        assert res_ok.errors == 0
        xc_warn = [
            i
            for i in res_ok.items
            if i.rule == "ledger_cross_currency_fte" and i.level == "warning"
        ]
        assert len(xc_warn) == 1
        assert "90.00%" in xc_warn[0].message

        # Multi-currency Beancount declares both USD & GBP and tags grants,
        # while ignoring excluded duplicate currencies and stripping whitespace.
        conn.execute("""
            INSERT INTO transactions (
                tx_id, source, fund, period, service_date, service_month,
                paid_date, status, tx_type, account, payee, description,
                cost_cents, is_direct_cash, currency
            ) VALUES
                ('EXCL-EUR-1', 'xero', 'EU', '2026-Q3', '2026-09-15', '2026-09',
                 '2026-09-15', 'PAID', 'expense', 'Cloud', 'Vendor', 'Dup',
                 10000, 1, 'EUR'),
                ('WS-CUR-1', 'qbo', 'US', '2026-Q3', '2026-09-20', '2026-09',
                 '2026-09-20', 'PAID', 'expense', 'Cloud', 'Vendor', 'Spaces',
                 2500, 1, '   ')
            """)
        conn.execute("""
            INSERT INTO excluded_transactions (tx_id, duplicate_of, reason)
            VALUES ('EXCL-EUR-1', 'US-PAY-1', 'Duplicate in EUR')
            """)
        conn.commit()
        bc_path = export_beancount(
            conn, tmp_path / "multi.beancount", "ok_split"
        )
        bc_text = bc_path.read_text(encoding="utf-8")
        assert 'option "operating_currency" "USD"' in bc_text
        assert 'option "operating_currency" "GBP"' in bc_text
        assert 'option "operating_currency" "EUR"' not in bc_text
        assert "25.00 USD" in bc_text
        assert "#grant-us_grant" in bc_text
        assert "#grant-uk_grant" in bc_text

        # Exact Fraction test: 1/11 + 10/11 == 1 (NOT >100%) and tiny >100% -> ">100.00%"
        conn.executemany(
            """
            INSERT INTO transactions (
                tx_id, source, fund, period, service_date, service_month,
                paid_date, status, tx_type, account, payee, description,
                cost_cents, is_direct_cash, currency
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "US-FRAC",
                    "rippling",
                    "US",
                    "2026-Q4",
                    "2026-10-31",
                    "2026-10",
                    "2026-10-31",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Bob Frac",
                    "Oct US",
                    110000,
                    1,
                    "USD",
                ),
                (
                    "UK-FRAC",
                    "xero",
                    "UK",
                    "2026-Q4",
                    "2026-10-31",
                    "2026-10",
                    "2026-10-31",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Bob Frac",
                    "Oct UK",
                    110000,
                    1,
                    "GBP",
                ),
                # Negative net payroll denominator triggers error branch
                (
                    "US-NEG-1",
                    "rippling",
                    "US",
                    "2026-Q4",
                    "2026-11-30",
                    "2026-11",
                    "2026-11-30",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Carol Neg",
                    "Nov US",
                    100000,
                    1,
                    "USD",
                ),
                (
                    "US-NEG-2",
                    "rippling",
                    "US",
                    "2026-Q4",
                    "2026-11-30",
                    "2026-11",
                    "2026-11-30",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Carol Neg",
                    "Nov US reversal",
                    -100000,
                    1,
                    "USD",
                ),
                (
                    "UK-NEG-1",
                    "xero",
                    "UK",
                    "2026-Q4",
                    "2026-11-30",
                    "2026-11",
                    "2026-11-30",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Carol Neg",
                    "Nov UK",
                    100000,
                    1,
                    "GBP",
                ),
            ],
        )
        conn.commit()
        import_allocations_data(
            conn,
            [
                {
                    "tx_id": "US-FRAC",
                    "grant_id": "us_grant",
                    "budget_line": "Personnel",
                    "amount": "100.00",
                },
                {
                    "tx_id": "UK-FRAC",
                    "grant_id": "uk_grant",
                    "budget_line": "Personnel",
                    "amount": "1000.00",
                },
            ],
            default_scenario="exact_one",
        )
        res_exact = check_ledger(conn, scenario="exact_one")
        xc_exact = [
            i for i in res_exact.items if i.rule == "ledger_cross_currency_fte"
        ]
        assert len(xc_exact) == 1
        assert "double-charged" not in xc_exact[0].message
        assert "100.00%" in xc_exact[0].message

        import_allocations_data(
            conn,
            [
                {
                    "tx_id": "US-FRAC",
                    "grant_id": "us_grant",
                    "budget_line": "Personnel",
                    "amount": "100.01",
                },
                {
                    "tx_id": "UK-FRAC",
                    "grant_id": "uk_grant",
                    "budget_line": "Personnel",
                    "amount": "1000.00",
                },
            ],
            default_scenario="eps_over",
        )
        # Verify tiny excess above 100% triggers double-charged warning
        res_eps = check_ledger(conn, scenario="eps_over")
        xc_eps = [
            i for i in res_eps.items if i.rule == "ledger_cross_currency_fte"
        ]
        assert len(xc_eps) == 1
        assert "double-charged" in xc_eps[0].message

        # Non-positive net payroll denominator emits error
        import_allocations_data(
            conn,
            [
                {
                    "tx_id": "US-NEG-1",
                    "grant_id": "us_grant",
                    "budget_line": "Personnel",
                    "amount": "500.00",
                },
                {
                    "tx_id": "UK-NEG-1",
                    "grant_id": "uk_grant",
                    "budget_line": "Personnel",
                    "amount": "500.00",
                },
            ],
            default_scenario="neg_denom",
        )
        res_neg = check_ledger(conn, scenario="neg_denom")
        xc_neg = [
            i
            for i in res_neg.items
            if i.rule == "ledger_cross_currency_fte" and i.level == "error"
        ]
        assert len(xc_neg) == 1
        assert "non-positive net payroll" in xc_neg[0].message
    finally:
        conn.close()


def test_export_html_viewer_and_cli(tmp_path: Path) -> None:
    """export-html produces a self-contained, XSS-safe, multi-currency HTML viewer."""
    db_path = tmp_path / "viewer.db"
    conn = init_db(db_path)
    try:
        import_grants_data(
            conn,
            [
                {
                    "grant_id": "alpha_us",
                    "name": "Alpha US </script><img onerror=alert(1)>",
                    "funder": "Funder A",
                    "fund": "US",
                    "start_date": "2026-01-01",
                    "end_date": "2026-12-31",
                    "award": "50000.00",
                    "currency": "USD",
                },
                {
                    "grant_id": "beta_uk",
                    "name": "Beta UK",
                    "funder": "Funder B",
                    "fund": "UK",
                    "start_date": "2026-01-01",
                    "end_date": "2026-12-31",
                    "award": "20000.00",
                    "currency": "GBP",
                },
            ],
        )
        conn.executemany(
            """
            INSERT INTO transactions (
                tx_id, source, fund, period, service_date, service_month,
                paid_date, status, tx_type, account, payee, description,
                cost_cents, is_direct_cash, currency
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "TX-US-1",
                    "qbo",
                    "US",
                    "2026-Q1",
                    "2026-03-15",
                    "2026-03",
                    "2026-03-15",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Jane Doe",
                    "March salary",
                    1000000,
                    1,
                    "USD",
                ),
                (
                    "TX-UK-1",
                    "xero",
                    "UK",
                    "2026-Q1",
                    "2026-03-15",
                    "2026-03",
                    "2026-03-15",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    'Acme "Labs" \'><img src=x onerror=alert(1)>',
                    "March UK salary",
                    500000,
                    1,
                    "GBP",
                ),
                (
                    "IND-ALPHA",
                    "auto_indirect",
                    "US",
                    "2026-Q1",
                    "2026-03-31",
                    "2026-03",
                    "",
                    "ACCRUED",
                    "indirect",
                    "Indirect",
                    "Indirect Recovery",
                    "10% de minimis",
                    0,
                    0,
                    "USD",
                ),
                (
                    "TX-REFUND",
                    "qbo",
                    "US",
                    "2026-Q1",
                    "",
                    "2026-03",
                    "2026-03-20",
                    "PAID",
                    "payroll_w2",
                    "Taxes",
                    "Jane Doe",
                    "FUTA credit",
                    -4200,
                    1,
                    "USD",
                ),
            ],
        )
        conn.commit()
        import_allocations_data(
            conn,
            [
                {
                    "tx_id": "TX-US-1",
                    "grant_id": "alpha_us",
                    "budget_line": "Personnel",
                    "amount": "6000.00",
                    "note": "Test </script> escape",
                },
                {
                    "tx_id": "IND-ALPHA",
                    "grant_id": "alpha_us",
                    "budget_line": "Indirect Costs",
                    "amount": "600.00",
                    "tier": "indirect",
                },
                {
                    "tx_id": "TX-REFUND",
                    "grant_id": "alpha_us",
                    "budget_line": "Personnel",
                    "amount": "-42.00",
                },
                {
                    "tx_id": "TX-UK-1",
                    "grant_id": "beta_uk",
                    "budget_line": "Personnel",
                    "amount": "5000.00",
                },
            ],
            default_scenario="base'quote",
        )

        out_private = export_html(
            conn, tmp_path / "explorer.html", title="Test <Title>"
        )
        assert out_private.exists()
        assert (out_private.stat().st_mode & 0o777) == 0o600
        html = out_private.read_text(encoding="utf-8")
        assert "<title>Test &lt;Title&gt;</title>" in html
        assert html.lower().count("</script>") == 1
        assert "<\\/script>" in html
        assert "alpha_us" in html and "beta_uk" in html
        assert "GBP" in html and "USD" in html
        # No string interpolation in onclick handlers (numeric index handlers only)
        assert "togglePayeeIdx(" in html
        assert "setScenarioIdx(" in html
        assert "toggleMonthIdx(" in html
        assert "togglePayee('" not in html
        assert "setScenario('" not in html
        # Non-cash indirect row preserves is_direct_cash=0 and service_month
        assert "isSettledRow(" in html
        assert '"IND-ALPHA"' in html
        # Exact whole-dollar formatting (no cents, no 'k' abbreviations)
        assert "minimumFractionDigits: 0, maximumFractionDigits: 0" in html
        assert "fmtShort(" not in html
        assert ".toFixed(1) + 'k'" not in html
    finally:
        conn.close()

    # CLI test with --no-private
    cli_out = tmp_path / "cli_explorer.html"
    runner = CliRunner()
    res = runner.invoke(
        ledger_group,
        [
            "export-html",
            str(cli_out),
            "--db",
            str(db_path),
            "--no-private",
        ],
    )
    assert res.exit_code == 0, res.output
    assert cli_out.exists()
    assert "Exported interactive HTML grant explorer" in res.output


def test_beancount_queries_and_fava_extension(tmp_path: Path) -> None:
    """export_beancount emits BQL queries & optional Fava extension; fava_ext works with or without SQLite."""
    db_path = tmp_path / "fava_test.db"
    conn = init_db(db_path)
    try:
        import_grants_data(
            conn,
            [
                {
                    "grant_id": "us_alpha",
                    "name": "Alpha US",
                    "funder": "Funder A",
                    "fund": "US",
                    "start_date": "2026-01-01",
                    "end_date": "2026-12-31",
                    "award": "10000.00",
                    "indirect_rate_bps": 1000,
                    "auto_indirect": 1,
                    "currency": "USD",
                },
                {
                    "grant_id": "uk_beta",
                    "name": "Beta UK",
                    "funder": "Funder B",
                    "fund": "UK",
                    "start_date": "2026-01-01",
                    "end_date": "2026-12-31",
                    "award": "5000.00",
                    "currency": "GBP",
                },
            ],
        )
        conn.executemany(
            """
            INSERT INTO transactions (
                tx_id, source, fund, period, service_date, service_month,
                paid_date, status, tx_type, account, payee, description,
                cost_cents, is_direct_cash, currency
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "T1",
                    "qbo",
                    "US",
                    "2026-Q1",
                    "2026-02-15",
                    "2026-02",
                    "2026-02-15",
                    "PAID",
                    "payroll_w2",
                    "Salaries",
                    "Alice Analyst",
                    "Feb pay",
                    600000,
                    1,
                    "USD",
                ),
                (
                    "T2",
                    "xero",
                    "UK",
                    "2026-Q1",
                    "2026-02-20",
                    "2026-02",
                    "2026-02-20",
                    "PAID",
                    "expense",
                    "Cloud",
                    "Cloud Corp",
                    "UK cloud",
                    200000,
                    1,
                    "GBP",
                ),
            ],
        )
        conn.commit()
        import_allocations_data(
            conn,
            [
                {
                    "tx_id": "T1",
                    "grant_id": "us_alpha",
                    "budget_line": "Personnel",
                    "amount": "4000.00",
                },
                {
                    "tx_id": "T2",
                    "grant_id": "uk_beta",
                    "budget_line": "Cloud",
                    "amount": "2000.00",
                },
            ],
            default_scenario="s1",
        )

        # Default export includes all 4 BQL query directives
        bc_path = export_beancount(
            conn,
            tmp_path / "with_queries.beancount",
            scenario="s1",
            fava_extension=True,
            fava_db_path="fava_test.db",
        )
        bc_text = bc_path.read_text(encoding="utf-8")
        assert 'query "grant-burn"' in bc_text
        assert 'query "grant-budget-lines"' in bc_text
        assert 'query "payee-by-grant"' in bc_text
        assert 'query "unassigned-spend"' in bc_text
        assert 'custom "fava-extension" "grantkit.ledger.fava_ext"' in bc_text
        assert "fava_test.db" in bc_text

        # --no-queries omits query directives
        bc_noq = export_beancount(
            conn,
            tmp_path / "no_queries.beancount",
            scenario="s1",
            include_queries=False,
        )
        assert 'query "grant-burn"' not in bc_noq.read_text(encoding="utf-8")
    finally:
        conn.close()

    # CLI flags --fava-extension and --no-queries
    runner = CliRunner()
    cli_bc = tmp_path / "cli.beancount"
    res = runner.invoke(
        ledger_group,
        [
            "export-beancount",
            str(cli_bc),
            "--db",
            str(db_path),
            "--scenario",
            "s1",
            "--fava-extension",
            "--no-private",
        ],
    )
    assert res.exit_code == 0, res.output
    cli_text = cli_bc.read_text(encoding="utf-8")
    assert 'custom "fava-extension" "grantkit.ledger.fava_ext"' in cli_text
    assert 'query "grant-burn"' in cli_text

    # Fava extension SQLite mode via GrantKitLedgerExtension
    fake_ledger = SimpleNamespace(
        beancount_file_path=str(cli_bc),
        all_entries=[],
    )
    ext = GrantKitLedgerExtension(fake_ledger)
    ext.config = {"db": "fava_test.db", "scenario": "s1"}
    rep = ext.report_data()
    assert rep["mode"] == "sqlite"
    assert rep["active_scenario"] == "s1"
    assert len(rep["grants"]) == 2
    assert rep["checks"]["errors"] == 0
    assert len(rep["checks"]["findings"]) > 0
    assert {pt["currency"] for pt in rep["payee_tables"]} == {"USD", "GBP"}

    # 0-allocation configured scenario stays selected (never silently switches)
    empty_rep = build_fava_report(db_path, scenario="empty_scen")
    assert empty_rep["mode"] == "sqlite"
    assert empty_rep["active_scenario"] == "empty_scen"
    assert "empty_scen" in empty_rep["scenarios"]

    # Corrupt SQLite file falls back cleanly to Beancount entries without raising
    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"not a sqlite file")
    corrupt_rep = build_fava_report(bad_db, entries=[])
    assert corrupt_rep["mode"] == "beancount_only"
    assert "Could not read GrantKit DB" in corrupt_rep["db_note"]

    # Fava extension Beancount-only fallback separates Direct vs Indirect postings
    mock_entries = [
        SimpleNamespace(
            payee="Alice Analyst",
            postings=[
                SimpleNamespace(
                    account="Expenses:Grant:Us-Alpha:Personnel",
                    units=SimpleNamespace(
                        number=Decimal("4000.00"), currency="USD"
                    ),
                ),
                SimpleNamespace(
                    account="Expenses:Unassigned:US:Payroll",
                    units=SimpleNamespace(
                        number=Decimal("2000.00"), currency="USD"
                    ),
                ),
            ],
        ),
        SimpleNamespace(
            payee="Indirect Recovery",
            postings=[
                SimpleNamespace(
                    account="Expenses:Grant:Us-Alpha:Indirect-Costs",
                    units=SimpleNamespace(
                        number=Decimal("400.00"), currency="USD"
                    ),
                ),
                SimpleNamespace(
                    account="Income:IndirectRecovery:Us-Alpha",
                    units=SimpleNamespace(
                        number=Decimal("-400.00"), currency="USD"
                    ),
                ),
            ],
        ),
    ]
    fallback = build_fava_report(None, entries=mock_entries)
    assert fallback["mode"] == "beancount_only"
    assert len(fallback["grants"]) == 1
    assert fallback["grants"][0]["grant_id"] == "Us-Alpha"
    assert fallback["grants"][0]["direct"] == "$4,000"
    assert fallback["grants"][0]["indirect"] == "$400"
    assert fallback["grants"][0]["allocated"] == "$4,400"
    assert fallback["unassigned"][0]["currency"] == "USD"
    assert fallback["unassigned"][0]["total"] == "$2,000"

    # Query directives use latest tx date (CLOSE cutoff: 2026-12-31 auto_indirect), not earliest open_date
    assert '2026-12-31 query "grant-burn"' in cli_text
    assert "2026-02-15 open " in cli_text


def test_ledger_serve_live_crud_and_security(tmp_path: Path) -> None:
    """grantkit ledger serve enforces host/CSRF/read-only security and supports live CRUD + exports."""
    db_path = tmp_path / "live.db"
    conn = init_db(db_path)
    try:
        import_grants_data(
            conn,
            [
                {
                    "grant_id": "g_us",
                    "name": "US Grant",
                    "funder": "Funder A",
                    "fund": "US",
                    "start_date": "2026-01-01",
                    "end_date": "2026-12-31",
                    "award": "10000.00",
                    "indirect_rate_bps": 1000,
                    "auto_indirect": 1,
                    "currency": "USD",
                },
            ],
        )
        conn.execute("""
            INSERT INTO transactions (
                tx_id, source, fund, period, service_date, service_month,
                paid_date, status, tx_type, account, payee, description,
                cost_cents, is_direct_cash, currency
            ) VALUES (
                'TX-LIVE-1', 'qbo', 'US', '2026-Q1', '2026-03-10', '2026-03',
                '2026-03-10', 'PAID', 'expense', 'Cloud', 'Cloud Vendor',
                'Compute bill', 150000, 1, 'USD'
            )
            """)
        conn.commit()
    finally:
        conn.close()

    # Refuses non-loopback host in writable mode
    with pytest.raises(LedgerError, match="non-loopback"):
        create_ledger_server(
            db_path, host="0.0.0.0", port=0, writable=True, quiet=True
        )

    httpd = create_ledger_server(
        db_path,
        host="127.0.0.1",
        port=0,
        title="Live Test Explorer",
        writable=True,
        quiet=True,
    )
    port = httpd.server_address[1]
    token = httpd.csrf_token
    assert len(token) >= 20
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:

        def _req(
            method: str,
            path: str,
            body: dict | None = None,
            headers: dict[str, str] | None = None,
        ) -> tuple[int, bytes, dict[str, str]]:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            hdrs = dict(headers or {})
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            c.request(method, path, body=payload, headers=hdrs)
            resp = c.getresponse()
            data = resp.read()
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            c.close()
            return resp.status, data, resp_hdrs

        # 1. GET / serves live editable HTML with CSRF token
        status, raw, hdrs = _req("GET", "/")
        assert status == 200
        html = raw.decode("utf-8")
        assert '"live":true' in html
        assert '"writable":true' in html
        assert token in html
        assert hdrs.get("cache-control") == "no-store"

        # 2. DNS-rebinding defense rejects disallowed Host header
        status, _, _ = _req(
            "GET", "/api/state", headers={"Host": "evil.example.com"}
        )
        assert status == 403

        # 3. Export HTML never leaks CSRF token and has live=false
        status, exp_html, _ = _req("GET", "/api/export/html")
        assert status == 200
        exp_text = exp_html.decode("utf-8")
        assert '"live":false' in exp_text
        assert token not in exp_text

        # 4. CSRF (including non-ASCII header!) & Content-Type enforcement
        status, _, _ = _req(
            "POST",
            "/api/allocations",
            body={
                "tx_id": "TX-LIVE-1",
                "grant_id": "g_us",
                "scenario": "base",
                "budget_line": "Cloud",
                "amount": "1500.00",
            },
        )
        assert status == 403
        status, _, _ = _req(
            "POST",
            "/api/allocations",
            body={"tx_id": "TX-LIVE-1"},
            headers={"X-GrantKit-Token": "bad\xfftoken"},
        )
        assert status == 403
        status, _, _ = _req(
            "POST",
            "/api/allocations",
            body={"tx_id": "TX-LIVE-1"},
            headers={
                "X-GrantKit-Token": token,
                "Content-Type": "text/plain",
            },
        )
        assert status == 415

        # 5. Valid POST creates allocation AND refreshes auto_indirect live
        status, data, _ = _req(
            "POST",
            "/api/allocations",
            body={
                "tx_id": "TX-LIVE-1",
                "grant_id": "g_us",
                "scenario": "base",
                "budget_line": "Cloud",
                "amount": "1000.00",
                "note": "Initial split",
            },
            headers={"X-GrantKit-Token": token},
        )
        assert status == 201, data
        res_post = json.loads(data)
        alloc_id = res_post["alloc_id"]
        assert alloc_id > 0
        # 1 direct ($1000) + 1 auto_indirect ($100 at 10%) = 2 rows, 0 audit errors
        assert len(res_post["state"]["data"]["base"]["allocs"]) == 2
        assert res_post["state"]["data"]["base"]["checks"]["errors"] == 0
        assert res_post["state"]["data"]["base"]["unassigned"][0][9] == 500.0

        # 6. Export Beancount reflects the live allocation + query directives
        status, bc_raw, _ = _req("GET", "/api/export/beancount?scenario=base")
        assert status == 200
        bc_out = bc_raw.decode("utf-8")
        assert "#grant-g_us" in bc_out
        assert 'query "grant-burn"' in bc_out

        # 7. Valid PATCH updates amount & refreshes auto_indirect ($150)
        status, data, _ = _req(
            "PATCH",
            f"/api/allocations/{alloc_id}",
            body={"amount": "1500.00", "note": "Full allocation"},
            headers={"X-GrantKit-Token": token},
        )
        assert status == 200, data
        res_patch = json.loads(data)
        assert res_patch["state"]["data"]["base"]["unassigned"] == []
        assert res_patch["state"]["data"]["base"]["checks"]["errors"] == 0
        ind_rows = [
            a
            for a in res_patch["state"]["data"]["base"]["allocs"]
            if a[11] == 1
        ]
        assert len(ind_rows) == 1 and ind_rows[0][10] == 150.0

        # 8. Invalid inputs (bad tier, null scenario, 0 amount, missing ID) return 400 / 404
        status, _, _ = _req(
            "PATCH",
            f"/api/allocations/{alloc_id}",
            body={"scenario": None},
            headers={"X-GrantKit-Token": token},
        )
        assert status == 400
        status, _, _ = _req(
            "POST",
            "/api/allocations",
            body={
                "tx_id": "TX-LIVE-1",
                "grant_id": "g_us",
                "scenario": "base",
                "budget_line": "Cloud",
                "amount": "100.00",
                "tier": "bogus_tier",
            },
            headers={"X-GrantKit-Token": token},
        )
        assert status == 400
        status, _, _ = _req(
            "POST",
            "/api/allocations",
            body={
                "tx_id": "TX-LIVE-1",
                "grant_id": "g_us",
                "scenario": "base",
                "budget_line": "Cloud",
                "amount": "0.00",
            },
            headers={"X-GrantKit-Token": token},
        )
        assert status == 400
        status, _, _ = _req(
            "DELETE",
            "/api/allocations/999999",
            headers={"X-GrantKit-Token": token},
        )
        assert status == 404

        # 9. Valid DELETE removes allocation AND cleans up auto_indirect (0 stale errors)
        status, data, _ = _req(
            "DELETE",
            f"/api/allocations/{alloc_id}",
            headers={"X-GrantKit-Token": token},
        )
        assert status == 200, data
        res_del = json.loads(data)
        assert res_del["deleted_id"] == alloc_id
        assert res_del["state"]["data"]["default"]["checks"]["errors"] == 0
    finally:
        httpd.shutdown()
        httpd.server_close()

    # 10. Read-only mode embeds no CSRF token and blocks mutations
    ro_httpd = create_ledger_server(
        db_path, host="127.0.0.1", port=0, writable=False, quiet=True
    )
    ro_port = ro_httpd.server_address[1]
    assert ro_httpd.csrf_token == ""
    ro_thread = threading.Thread(target=ro_httpd.serve_forever, daemon=True)
    ro_thread.start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", ro_port, timeout=5)
        c.request(
            "POST",
            "/api/allocations",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
        resp = c.getresponse()
        assert resp.status == 403
        c.close()
    finally:
        ro_httpd.shutdown()
        ro_httpd.server_close()

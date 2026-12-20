"""Click CLI subcommands for ``grantkit ledger``."""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

import click
from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from ..core.checks import CheckResult
from .checks import check_ledger
from .html_viewer import export_html
from .importers import (
    VALID_PRESETS,
    build_ledger_from_yaml,
    import_allocations,
    import_exclusions,
    import_grants_yaml,
    import_transactions_csv,
)
from .reports import (
    export_beancount,
    grant_burn_report,
    grant_category_summary,
    person_effort_matrix,
    scenario_diff,
    unassigned_report,
)
from .schema import (
    LedgerError,
    dollars_to_cents,
    format_dollars,
    init_db,
    open_db,
)
from .server import serve_ledger

console = Console()
err_console = Console(stderr=True)

DB_OPTION = click.option(
    "--db",
    "db_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("ledger.db"),
    show_default=True,
    help="Path to the SQLite ledger database.",
)


def _cell(value: object, *, style: Optional[str] = None) -> Text:
    """Build Rich text escaping C0/C1 control chars for hostile CSV inputs."""
    safe = str(value).encode("utf-8", "backslashreplace").decode("utf-8")
    escaped: list[str] = []
    for char in safe:
        codepoint = ord(char)
        if char in "\n\t" or not (codepoint < 32 or 0x7F <= codepoint <= 0x9F):
            escaped.append(char)
        elif codepoint <= 0xFF:
            escaped.append(f"\\x{codepoint:02x}")
        else:  # pragma: no cover - C1 controls are all <= 0xff
            escaped.append(f"\\u{codepoint:04x}")
    payload = "".join(escaped)
    return Text(payload, style=style) if style is not None else Text(payload)


def _emit_json(payload: object) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, allow_nan=False) + "\n")


def _print_check_result(result: CheckResult) -> None:
    table = Table(show_header=True, header_style="bold")
    table.add_column("Level", no_wrap=True)
    table.add_column("Rule", no_wrap=True)
    table.add_column("Scope")
    table.add_column("Message")
    passed = 0
    for item in result.items:
        if item.level == "error":
            color = "red"
        elif item.level == "warning":
            color = "yellow"
        else:
            color = "green"
            passed += 1
        msg = item.message
        if item.citation:
            msg = f"{msg} [{item.citation}]"
        table.add_row(
            _cell(item.level, style=color),
            _cell(item.rule),
            _cell(item.section or "-"),
            _cell(msg),
        )
    console.print(table)
    console.print(
        f"\n[bold]{result.errors}[/bold] error(s), "
        f"[bold]{result.warnings}[/bold] warning(s), "
        f"[bold]{passed}[/bold] passed."
    )


def _fail_usage(exc: Exception) -> None:
    err_console.print(_cell(str(exc), style="red"))
    raise SystemExit(2)


@click.group("ledger")
def ledger_group() -> None:
    """Post-award grant accounting, allocation invariants, and audit ledger."""


@ledger_group.command("init")
@click.argument(
    "db_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("ledger.db"),
    required=False,
)
@click.option(
    "--private/--no-private",
    default=True,
    show_default=True,
    help="Restrict database file permissions to 0600 (owner read/write only).",
)
def ledger_init(db_path: Path, private: bool) -> None:
    """Initialize a new SQLite grant ledger database."""
    try:
        conn = init_db(db_path, private=private)
        conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
    mode_note = " (mode 0600)" if private else ""
    console.print(
        _cell(
            f"Initialized grant ledger at {db_path}{mode_note}",
            style="green",
        )
    )


@ledger_group.command("build")
@click.argument(
    "config_path",
    type=click.Path(path_type=Path),
    default=Path("ledger.yaml"),
    required=False,
)
@click.option(
    "--output",
    "output_db",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Override output SQLite database path.",
)
@click.option(
    "--private/--no-private",
    default=None,
    help=(
        "Restrict compiled DB to mode 0600 (default: ledger.yaml setting, "
        "or private/0600 if unspecified)."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
@click.option(
    "--strict", is_flag=True, help="Treat check warnings as failures too."
)
def ledger_build(
    config_path: Path,
    output_db: Optional[Path],
    private: Optional[bool],
    as_json: bool,
    strict: bool,
) -> None:
    """Atomically compile a declarative ledger.yaml into SQLite and audit it."""
    try:
        db_path, result = build_ledger_from_yaml(
            config_path, output_db=output_db, private=private
        )
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return  # unreachable; keeps mypy narrow

    if as_json:
        _emit_json({"db": str(db_path), **result.to_dict()})
    else:
        console.print(_cell(f"Built grant ledger: {db_path}", style="green"))
        _print_check_result(result)
    raise SystemExit(1 if result.failed(strict=strict) else 0)


@ledger_group.command("import-grants")
@click.argument(
    "grants_yaml", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@DB_OPTION
@click.option(
    "--private/--no-private",
    default=True,
    show_default=True,
    help="Restrict database file permissions to 0600 when creating/updating.",
)
def ledger_import_grants(
    grants_yaml: Path, db_path: Path, private: bool
) -> None:
    """Import or update grant definitions from a YAML file."""
    try:
        conn = init_db(db_path, private=private)
        try:
            count = import_grants_yaml(conn, grants_yaml)
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return
    console.print(
        _cell(
            f"Imported {count} grant(s) from {grants_yaml} into {db_path}.",
            style="green",
        )
    )


@ledger_group.command("import")
@click.argument(
    "csv_path", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--preset",
    type=click.Choice(list(VALID_PRESETS), case_sensitive=False),
    default="canonical",
    show_default=True,
    help="CSV source format preset.",
)
@DB_OPTION
@click.option(
    "--source",
    "source_name",
    default=None,
    help="Logical source name recorded in source_tieouts (default: file stem).",
)
@click.option(
    "--fund",
    default="general",
    show_default=True,
    help="Fund label applied to imported rows when not present in CSV.",
)
@click.option(
    "--period",
    default="",
    help="Accounting period label (e.g. 2026-Q1).",
)
@click.option(
    "--expected-total",
    "expected_total",
    default=None,
    help="Expected total dollar amount for source tie-out reconciliation.",
)
@click.option(
    "--private/--no-private",
    default=True,
    show_default=True,
    help="Restrict database file permissions to 0600 when creating/updating.",
)
def ledger_import(
    csv_path: Path,
    preset: str,
    db_path: Path,
    source_name: Optional[str],
    fund: str,
    period: str,
    expected_total: Optional[str],
    private: bool,
) -> None:
    """Import transactions from a CSV export and record source tie-out."""
    try:
        expected_dec: Optional[Decimal] = None
        if expected_total is not None:
            expected_dec = Decimal(dollars_to_cents(expected_total)) / Decimal(
                "100"
            )
        conn = init_db(db_path, private=private)
        try:
            tieout = import_transactions_csv(
                conn,
                csv_path,
                preset=preset,
                source_name=source_name,
                fund=fund,
                period=period,
                expected_total=expected_dec,
            )
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return

    if tieout.status == "OK":
        style = "green"
    elif tieout.status == "UNVERIFIED":
        style = "yellow"
    else:
        style = "red"
    sha_short = tieout.source_sha256[:12] if tieout.source_sha256 else "-"
    console.print(
        _cell(
            f"Imported {tieout.row_count} row(s) for source "
            f"'{tieout.source_name}' ({preset}): ingested "
            f"{format_dollars(tieout.ingested_cents)}, expected "
            f"{format_dollars(tieout.expected_cents)}, diff "
            f"{format_dollars(tieout.diff_cents)} [{tieout.status}] "
            f"(sha256:{sha_short})",
            style=style,
        )
    )
    if tieout.status == "MISMATCH":
        raise SystemExit(1)


@ledger_group.command("allocate")
@click.argument(
    "alloc_path", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@DB_OPTION
@click.option(
    "--scenario",
    default="default",
    show_default=True,
    help="Default scenario name when entries omit scenario.",
)
@click.option(
    "--append",
    is_flag=True,
    help=(
        "Append to existing allocations in the touched scenario(s) instead "
        "of replacing them idempotently."
    ),
)
def ledger_allocate(
    alloc_path: Path, db_path: Path, scenario: str, append: bool
) -> None:
    """Import grant allocations from a YAML or CSV file."""
    try:
        conn = open_db(db_path)
        try:
            count = import_allocations(
                conn,
                alloc_path,
                default_scenario=scenario,
                replace=not append,
            )
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return
    mode = "Appended" if append else "Imported"
    console.print(
        _cell(
            f"{mode} {count} allocation(s) from {alloc_path} into "
            f"{db_path} (default scenario '{scenario}').",
            style="green",
        )
    )


@ledger_group.command("exclude")
@click.argument("tx_id")
@click.option(
    "--duplicate-of",
    "duplicate_of",
    default="",
    help="Canonical transaction id that this row duplicates.",
)
@click.option(
    "--reason",
    default="",
    help="Audit explanation for excluding this duplicate row.",
)
@DB_OPTION
def ledger_exclude(
    tx_id: str, duplicate_of: str, reason: str, db_path: Path
) -> None:
    """Record an auditable duplicate exclusion without deleting source rows."""
    try:
        conn = open_db(db_path)
        try:
            import_exclusions(
                conn,
                [
                    {
                        "tx_id": tx_id,
                        "duplicate_of": duplicate_of,
                        "reason": reason,
                    }
                ],
            )
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return
    console.print(
        _cell(f"Recorded duplicate exclusion for '{tx_id}'.", style="green")
    )


@ledger_group.command("check")
@DB_OPTION
@click.option(
    "--scenario",
    default=None,
    help="Audit a single scenario (default: all scenarios in the ledger).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON findings.")
@click.option(
    "--strict", is_flag=True, help="Treat warnings as failures (exit 1)."
)
def ledger_check(
    db_path: Path, scenario: Optional[str], as_json: bool, strict: bool
) -> None:
    """Run all grant-ledger audit invariants."""
    try:
        conn = open_db(db_path)
        try:
            result = check_ledger(conn, scenario=scenario)
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return

    if as_json:
        _emit_json(result.to_dict())
    else:
        _print_check_result(result)
    raise SystemExit(1 if result.failed(strict=strict) else 0)


@ledger_group.command("status")
@DB_OPTION
@click.option(
    "--scenario",
    default="default",
    show_default=True,
    help="Allocation scenario to summarize.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
def ledger_status(db_path: Path, scenario: str, as_json: bool) -> None:
    """Show grant burn status (award, direct, indirect, total, remaining)."""
    try:
        conn = open_db(db_path)
        try:
            rows = grant_burn_report(conn, scenario=scenario)
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return

    if as_json:
        _emit_json({"scenario": scenario, "grants": rows})
        return

    if not rows:
        console.print("[dim]No grants found in ledger.[/dim]")
        return

    table = Table(
        title=f"Grant Burn Status (scenario: {scenario})",
        show_header=True,
        header_style="bold",
        box=box.SIMPLE_HEAD,
        pad_edge=False,
        collapse_padding=True,
    )
    table.add_column("Grant", no_wrap=True)
    table.add_column("Award", justify="right", no_wrap=True)
    table.add_column("Direct", justify="right", no_wrap=True)
    table.add_column("Indirect", justify="right", no_wrap=True)
    table.add_column("Allocated", justify="right", no_wrap=True)
    table.add_column("Remaining", justify="right", no_wrap=True)
    table.add_column("Burn", justify="right", no_wrap=True)
    for row in rows:
        cur = row["currency"]
        rem_style = "red" if row["remaining_cents"] < 0 else "green"
        table.add_row(
            _cell(row["grant_id"]),
            _cell(format_dollars(row["award_cents"], currency=cur)),
            _cell(format_dollars(row["direct_cents"], currency=cur)),
            _cell(format_dollars(row["indirect_cents"], currency=cur)),
            _cell(format_dollars(row["total_allocated_cents"], currency=cur)),
            _cell(
                format_dollars(row["remaining_cents"], currency=cur),
                style=rem_style,
            ),
            _cell(f"{row['burn_pct']:.1f}%"),
        )
    console.print(table)


@ledger_group.command("unassigned")
@DB_OPTION
@click.option(
    "--scenario",
    default="default",
    show_default=True,
    help="Allocation scenario to summarize.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
def ledger_unassigned(db_path: Path, scenario: str, as_json: bool) -> None:
    """Show direct-cash costs vs allocated vs unassigned by fund/period/type."""
    try:
        conn = open_db(db_path)
        try:
            rows = unassigned_report(conn, scenario=scenario)
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return

    per_cur: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "tx_count": 0,
            "total_cost_cents": 0,
            "allocated_cents": 0,
            "unassigned_cents": 0,
        }
    )
    for r in rows:
        cur = str(r.get("currency") or "USD").upper()
        bucket = per_cur[cur]
        bucket["tx_count"] += int(r["tx_count"])
        bucket["total_cost_cents"] += int(r["total_cost_cents"])
        bucket["allocated_cents"] += int(r["allocated_cents"])
        bucket["unassigned_cents"] += int(r["unassigned_cents"])

    currencies = sorted(per_cur)
    totals_by_currency: dict[str, dict[str, Any]] = {
        cur: {"currency": cur, **per_cur[cur]} for cur in currencies
    }
    if len(currencies) <= 1:
        only_cur = currencies[0] if currencies else "USD"
        b = (
            per_cur[only_cur]
            if currencies
            else {
                "total_cost_cents": 0,
                "allocated_cents": 0,
                "unassigned_cents": 0,
            }
        )
        totals: dict[str, Any] = {
            "currency": only_cur,
            "heterogeneous_currencies": False,
            "total_cost_cents": b["total_cost_cents"],
            "allocated_cents": b["allocated_cents"],
            "unassigned_cents": b["unassigned_cents"],
        }
    else:
        totals = {
            "heterogeneous_currencies": True,
            "currencies": currencies,
            "total_cost_cents": None,
            "allocated_cents": None,
            "unassigned_cents": None,
        }

    if as_json:
        _emit_json(
            {
                "scenario": scenario,
                "groups": rows,
                "totals": totals,
                "totals_by_currency": totals_by_currency,
            }
        )
        return

    if not rows:
        console.print("[dim]No direct-cash transactions in ledger.[/dim]")
        return

    multi_cur = len(currencies) > 1
    table = Table(
        title=f"Unassigned Direct Cash (scenario: {scenario})",
        show_header=True,
        header_style="bold",
        box=box.SIMPLE_HEAD,
        pad_edge=False,
        collapse_padding=True,
    )
    table.add_column("Fund", no_wrap=True)
    table.add_column("Period", no_wrap=True)
    table.add_column("Type", no_wrap=True)
    if multi_cur:
        table.add_column("Cur", no_wrap=True)
    table.add_column("Rows", justify="right", no_wrap=True)
    table.add_column("Total Cost", justify="right", no_wrap=True)
    table.add_column("Allocated", justify="right", no_wrap=True)
    table.add_column("Unassigned", justify="right", no_wrap=True)
    for row in rows:
        cur = str(row.get("currency") or "USD").upper()
        cells = [
            _cell(row["fund"]),
            _cell(row["period"] or "-"),
            _cell(row["tx_type"]),
        ]
        if multi_cur:
            cells.append(_cell(cur))
        cells += [
            _cell(row["tx_count"]),
            _cell(format_dollars(row["total_cost_cents"], currency=cur)),
            _cell(format_dollars(row["allocated_cents"], currency=cur)),
            _cell(format_dollars(row["unassigned_cents"], currency=cur)),
        ]
        table.add_row(*cells)
    table.add_section()
    for cur in currencies:
        b = per_cur[cur]
        label = f"Total ({cur})" if multi_cur else "Total"
        t_cells = [_cell(label, style="bold"), _cell(""), _cell("")]
        if multi_cur:
            t_cells.append(_cell(cur, style="bold"))
        t_cells += [
            _cell(b["tx_count"], style="bold"),
            _cell(
                format_dollars(b["total_cost_cents"], currency=cur),
                style="bold",
            ),
            _cell(
                format_dollars(b["allocated_cents"], currency=cur),
                style="bold",
            ),
            _cell(
                format_dollars(b["unassigned_cents"], currency=cur),
                style="bold",
            ),
        ]
        table.add_row(*t_cells)
    console.print(table)


@ledger_group.command("grant")
@click.argument("grant_id")
@DB_OPTION
@click.option(
    "--scenario",
    default="default",
    show_default=True,
    help="Allocation scenario to summarize.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
def ledger_grant(
    grant_id: str, db_path: Path, scenario: str, as_json: bool
) -> None:
    """Show sanitized funder-safe totals by budget line (no individual names)."""
    try:
        conn = open_db(db_path)
        try:
            summary = grant_category_summary(
                conn, grant_id=grant_id, scenario=scenario
            )
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return

    if as_json:
        _emit_json(summary)
        return

    cur = summary["currency"]
    console.print(
        _cell(
            f"{summary['grant_id']} — {summary['name']} "
            f"(scenario: {scenario})",
            style="bold",
        )
    )
    console.print(
        _cell(
            f"Award: {format_dollars(summary['award_cents'], currency=cur)} | "
            f"Direct: {format_dollars(summary['direct_cents'], currency=cur)} | "
            f"Indirect: "
            f"{format_dollars(summary['indirect_cents'], currency=cur)} | "
            f"Remaining: "
            f"{format_dollars(summary['remaining_cents'], currency=cur)}"
        )
    )

    has_bl = bool(summary["has_budget_lines"])
    table = Table(
        show_header=True,
        header_style="bold",
        box=box.SIMPLE_HEAD,
        pad_edge=False,
        collapse_padding=True,
    )
    table.add_column("Budget Line", no_wrap=True)
    table.add_column("Tier", no_wrap=True)
    if has_bl:
        table.add_column("Budgeted", justify="right", no_wrap=True)
        table.add_column("Actual", justify="right", no_wrap=True)
        table.add_column("Variance", justify="right", no_wrap=True)
        table.add_column("Util %", justify="right", no_wrap=True)
        table.add_column("MTDC Excl.", no_wrap=True)
    else:
        table.add_column("Items", justify="right", no_wrap=True)
        table.add_column("Actual", justify="right", no_wrap=True)

    for cat in summary["categories"]:
        if has_bl:
            b_cents = cat["budgeted_cents"]
            v_cents = cat["variance_cents"]
            b_str = (
                format_dollars(b_cents, currency=cur)
                if b_cents is not None
                else "-"
            )
            v_str = (
                format_dollars(v_cents, currency=cur)
                if v_cents is not None
                else "-"
            )
            v_style = (
                "red"
                if (v_cents is not None and v_cents < 0)
                else ("green" if v_cents is not None else None)
            )
            u_str = (
                f"{cat['utilization_pct']:.2f}%"
                if cat["utilization_pct"] is not None
                else "-"
            )
            table.add_row(
                _cell(cat["budget_line"]),
                _cell(cat["tier"]),
                _cell(b_str),
                _cell(format_dollars(cat["amount_cents"], currency=cur)),
                _cell(v_str, style=v_style),
                _cell(u_str),
                _cell("yes" if cat["mtdc_excluded"] else "no"),
            )
        else:
            table.add_row(
                _cell(cat["budget_line"]),
                _cell(cat["tier"]),
                _cell(cat["tx_count"]),
                _cell(format_dollars(cat["amount_cents"], currency=cur)),
            )
    console.print(table)


@ledger_group.command("fte")
@DB_OPTION
@click.option(
    "--scenario",
    default="default",
    show_default=True,
    help="Allocation scenario to analyze.",
)
@click.option(
    "--start",
    "start_month",
    default=None,
    metavar="YYYY-MM",
    help="Inclusive start service month filter.",
)
@click.option(
    "--end",
    "end_month",
    default=None,
    metavar="YYYY-MM",
    help="Inclusive end service month filter.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
def ledger_fte(
    db_path: Path,
    scenario: str,
    start_month: Optional[str],
    end_month: Optional[str],
    as_json: bool,
) -> None:
    """Show per-person payroll effort allocation matrix across grants."""
    try:
        conn = open_db(db_path)
        try:
            people = person_effort_matrix(
                conn,
                scenario=scenario,
                start_month=start_month,
                end_month=end_month,
            )
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return

    if as_json:
        _emit_json(
            {
                "scenario": scenario,
                "start_month": start_month,
                "end_month": end_month,
                "people": people,
            }
        )
        return

    if not people:
        console.print("[dim]No payroll runs found.[/dim]")
        return

    grant_cols = sorted(
        {gid for person in people for gid in person["grant_pct"]}
    )
    currencies_present = {
        str(p.get("currency") or "USD").upper() for p in people
    }
    multi_cur = len(currencies_present) > 1
    table = Table(
        title=f"Payroll Effort Matrix (scenario: {scenario})",
        show_header=True,
        header_style="bold",
        box=box.SIMPLE_HEAD,
        pad_edge=False,
        collapse_padding=True,
    )
    table.add_column("Person", no_wrap=True)
    if multi_cur:
        table.add_column("Cur", no_wrap=True)
    table.add_column("Months", justify="right", no_wrap=True)
    table.add_column("Payroll", justify="right", no_wrap=True)
    for gid in grant_cols:
        table.add_column(gid, justify="right", no_wrap=True)
    table.add_column("Alloc %", justify="right", no_wrap=True)
    table.add_column("Free %", justify="right", no_wrap=True)

    for person in people:
        cur = str(person.get("currency") or "USD").upper()
        alloc_style = (
            "red" if person["total_allocated_pct"] > 100.0 else "green"
        )
        row_cells = [_cell(person["payee"])]
        if multi_cur:
            row_cells.append(_cell(cur))
        row_cells += [
            _cell(person["month_count"]),
            _cell(format_dollars(person["payroll_cents"], currency=cur)),
        ]
        for gid in grant_cols:
            pct = person["grant_pct"].get(gid, 0.0)
            row_cells.append(_cell(f"{pct:.2f}%" if pct else "-"))
        row_cells.append(
            _cell(f"{person['total_allocated_pct']:.2f}%", style=alloc_style)
        )
        row_cells.append(_cell(f"{person['free_pct']:.2f}%"))
        table.add_row(*row_cells)
    console.print(table)


@ledger_group.command("diff")
@click.argument("scenario_a")
@click.argument("scenario_b")
@DB_OPTION
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
def ledger_diff(
    scenario_a: str, scenario_b: str, db_path: Path, as_json: bool
) -> None:
    """Compare dollar and percentage deltas between two allocation scenarios."""
    try:
        conn = open_db(db_path)
        try:
            diff = scenario_diff(conn, scenario_a, scenario_b)
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return

    if as_json:
        _emit_json(diff)
        return

    table = Table(
        title=f"Scenario Diff: {scenario_a} -> {scenario_b}",
        show_header=True,
        header_style="bold",
        box=box.SIMPLE_HEAD,
        pad_edge=False,
        collapse_padding=True,
    )
    table.add_column("Grant", no_wrap=True)
    table.add_column(scenario_a, justify="right", no_wrap=True)
    table.add_column(scenario_b, justify="right", no_wrap=True)
    table.add_column("Delta ($)", justify="right", no_wrap=True)
    table.add_column("Delta (%)", justify="right", no_wrap=True)

    for g in diff["grants"]:
        cur = g["currency"]
        dc = int(g["delta_total_cents"])
        d_style = "green" if dc > 0 else ("red" if dc < 0 else "dim")
        sign = "+" if dc > 0 else ""
        pct_str = (
            f"{'+' if g['delta_pct'] > 0 else ''}{g['delta_pct']:.2f}%"
            if g["delta_pct"] is not None
            else "n/a"
        )
        table.add_row(
            _cell(g["grant_id"]),
            _cell(format_dollars(g["a_total_cents"], currency=cur)),
            _cell(format_dollars(g["b_total_cents"], currency=cur)),
            _cell(f"{sign}{format_dollars(dc, currency=cur)}", style=d_style),
            _cell(pct_str, style=d_style),
        )

    totals_by_cur = diff["totals_by_currency"]
    multi_cur = len(totals_by_cur) > 1
    table.add_section()
    for cur in sorted(totals_by_cur):
        tot = totals_by_cur[cur]
        tdc = int(tot["delta_total_cents"])
        t_style = "green" if tdc > 0 else ("red" if tdc < 0 else "dim")
        t_sign = "+" if tdc > 0 else ""
        t_pct = (
            f"{'+' if tot['delta_pct'] > 0 else ''}{tot['delta_pct']:.2f}%"
            if tot["delta_pct"] is not None
            else "n/a"
        )
        label = f"Total ({cur})" if multi_cur else "Total"
        table.add_row(
            _cell(label, style="bold"),
            _cell(
                format_dollars(tot["a_total_cents"], currency=cur),
                style="bold",
            ),
            _cell(
                format_dollars(tot["b_total_cents"], currency=cur),
                style="bold",
            ),
            _cell(
                f"{t_sign}{format_dollars(tdc, currency=cur)}",
                style=f"bold {t_style}",
            ),
            _cell(t_pct, style=f"bold {t_style}"),
        )
    console.print(table)

    # Budget-line delta table when lines exist.
    line_rows = [
        (g["grant_id"], g["currency"], bl)
        for g in diff["grants"]
        for bl in g["budget_lines"]
    ]
    if line_rows:
        bl_table = Table(
            title="By Budget Line",
            show_header=True,
            header_style="bold",
            box=box.SIMPLE_HEAD,
            pad_edge=False,
            collapse_padding=True,
        )
        bl_table.add_column("Grant")
        bl_table.add_column("Budget Line")
        bl_table.add_column("Tier")
        bl_table.add_column(scenario_a, justify="right")
        bl_table.add_column(scenario_b, justify="right")
        bl_table.add_column("Delta ($)", justify="right")
        bl_table.add_column("Delta (%)", justify="right")
        for gid, cur, bl in line_rows:
            dc = int(bl["delta_cents"])
            d_style = "green" if dc > 0 else ("red" if dc < 0 else "dim")
            sign = "+" if dc > 0 else ""
            pct_str = (
                f"{'+' if bl['delta_pct'] > 0 else ''}{bl['delta_pct']:.2f}%"
                if bl["delta_pct"] is not None
                else "n/a"
            )
            bl_table.add_row(
                _cell(gid),
                _cell(bl["budget_line"]),
                _cell(bl["tier"]),
                _cell(format_dollars(bl["a_cents"], currency=cur)),
                _cell(format_dollars(bl["b_cents"], currency=cur)),
                _cell(
                    f"{sign}{format_dollars(dc, currency=cur)}",
                    style=d_style,
                ),
                _cell(pct_str, style=d_style),
            )
        console.print(bl_table)


@ledger_group.command("export-beancount")
@click.argument("out_path", type=click.Path(dir_okay=False, path_type=Path))
@DB_OPTION
@click.option(
    "--scenario",
    default="default",
    show_default=True,
    help="Allocation scenario to export.",
)
@click.option(
    "--title",
    default="Grant Allocation Ledger",
    show_default=True,
    help="Beancount ledger title option.",
)
@click.option(
    "--checking-account",
    default="Assets:Operating:Checking",
    show_default=True,
    help="Balancing cash account for direct-cash transactions.",
)
@click.option(
    "--private/--no-private",
    default=True,
    show_default=True,
    help="Restrict exported file permissions to 0600.",
)
@click.option(
    "--queries/--no-queries",
    default=True,
    show_default=True,
    help="Include saved Beancount BQL query directives (for stock Fava).",
)
@click.option(
    "--fava-extension/--no-fava-extension",
    default=False,
    show_default=True,
    help="Emit a custom 'fava-extension' directive for grantkit.ledger.fava_ext.",
)
def ledger_export_beancount(
    out_path: Path,
    db_path: Path,
    scenario: str,
    title: str,
    checking_account: str,
    private: bool,
    queries: bool,
    fava_extension: bool,
) -> None:
    """Export a balanced double-entry Beancount journal for a scenario."""
    try:
        conn = open_db(db_path)
        try:
            fava_db: Optional[str] = None
            if fava_extension:
                try:
                    fava_db = str(
                        db_path.resolve().relative_to(
                            out_path.resolve().parent
                        )
                    )
                except ValueError:
                    fava_db = str(db_path.resolve())
            dest = export_beancount(
                conn,
                out_path,
                scenario=scenario,
                title=title,
                checking_account=checking_account,
                private=private,
                include_queries=queries,
                fava_extension=fava_extension,
                fava_db_path=fava_db,
            )
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return
    mode_note = " (mode 0600)" if private else ""
    console.print(
        _cell(
            f"Exported Beancount journal to {dest}{mode_note} "
            f"(scenario '{scenario}').",
            style="green",
        )
    )


@ledger_group.command("export-html")
@click.argument("out_path", type=click.Path(dir_okay=False, path_type=Path))
@DB_OPTION
@click.option(
    "--scenario",
    default=None,
    help="Export only a single scenario (default: all scenarios in DB).",
)
@click.option(
    "--title",
    default="Grant Allocation Explorer",
    show_default=True,
    help="HTML page title.",
)
@click.option(
    "--private/--no-private",
    default=True,
    show_default=True,
    help="Restrict exported file permissions to 0600.",
)
def ledger_export_html(
    out_path: Path,
    db_path: Path,
    scenario: Optional[str],
    title: str,
    private: bool,
) -> None:
    """Export a zero-dependency interactive HTML grant expense explorer."""
    try:
        conn = open_db(db_path)
        try:
            dest = export_html(
                conn,
                out_path,
                scenario=scenario,
                title=title,
                private=private,
            )
        finally:
            conn.close()
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return
    mode_note = " (mode 0600)" if private else ""
    scen_note = f"scenario '{scenario}'" if scenario else "all scenarios"
    console.print(
        _cell(
            f"Exported interactive HTML grant explorer to {dest}{mode_note} "
            f"({scen_note}).",
            style="green",
        )
    )


@ledger_group.command("serve")
@DB_OPTION
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Host interface to bind (loopback required unless --read-only).",
)
@click.option(
    "--port",
    default=8787,
    show_default=True,
    type=int,
    help="TCP port to listen on.",
)
@click.option(
    "--title",
    default="Grant Allocation Explorer",
    show_default=True,
    help="HTML page title.",
)
@click.option(
    "--read-only",
    is_flag=True,
    default=False,
    help="Disable live allocation editing APIs.",
)
@click.option(
    "--open/--no-open",
    "open_browser",
    default=True,
    show_default=True,
    help="Open the viewer automatically in your default browser.",
)
def ledger_serve(
    db_path: Path,
    host: str,
    port: int,
    title: str,
    read_only: bool,
    open_browser: bool,
) -> None:
    """Launch the interactive local GrantKit ledger viewer & editor."""
    mode_label = "read-only" if read_only else "editable"

    def _announce(url: str) -> None:
        console.print(
            _cell(
                f"Serving GrantKit ledger ({mode_label}) at {url}  "
                "(Ctrl+C to stop)",
                style="green",
            )
        )

    try:
        serve_ledger(
            db_path,
            host=host,
            port=port,
            title=title,
            writable=not read_only,
            open_browser=open_browser,
            on_start=_announce,
        )
    except (LedgerError, OSError) as exc:
        _fail_usage(exc)
        return

"""Self-contained interactive HTML explorer for GrantKit post-award ledgers."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

from .checks import check_ledger, normalize_payee
from .schema import (
    LedgerError,
    get_account_column,
    has_column,
    has_table,
    is_indirect_allocation,
)


def _safe_json_for_script(payload: Any) -> str:
    """Serialize JSON safely for embedding inside an HTML ``<script>`` tag."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _canonical_payee_label(payee: str, existing: dict[str, str]) -> str:
    raw = (payee or "").strip() or "(Unspecified)"
    norm = normalize_payee(raw)
    if norm and norm in existing:
        return existing[norm]
    if norm:
        existing[norm] = raw
    return raw


def build_viewer_payload(
    conn: sqlite3.Connection,
    *,
    scenario: Optional[str] = None,
    title: str = "Grant Allocation Explorer",
    live: bool = False,
    writable: bool = False,
    csrf_token: str = "",
) -> dict[str, Any]:
    """Collect the complete JSON payload powering the HTML viewer & live server."""
    if not has_table(conn, "grants") or not has_table(conn, "transactions"):
        raise LedgerError(
            "Ledger database is missing required tables ('grants', 'transactions')."
        )
    account_col = get_account_column(conn)
    has_excl = has_table(conn, "excluded_transactions")
    excl_ids: set[str] = set()
    if has_excl:
        excl_ids = {
            str(r["tx_id"])
            for r in conn.execute(
                "SELECT tx_id FROM excluded_transactions"
            ).fetchall()
        }

    g_cur_expr = (
        "upper(COALESCE(NULLIF(trim(currency), ''), 'USD'))"
        if has_column(conn, "grants", "currency")
        else "'USD'"
    )
    t_cur_expr = (
        "upper(COALESCE(NULLIF(trim(currency), ''), 'USD'))"
        if has_column(conn, "transactions", "currency")
        else "'USD'"
    )

    grant_rows = conn.execute(f"""
        SELECT grant_id, name, funder, fund, start_date, end_date,
               award_cents, indirect_rate_bps, {g_cur_expr} AS currency, status
        FROM grants
        ORDER BY currency, start_date, grant_id
        """).fetchall()
    grants = [
        {
            "grant_id": str(r["grant_id"] or ""),
            "name": str(r["name"] or r["grant_id"] or ""),
            "funder": str(r["funder"] or ""),
            "fund": str(r["fund"] or ""),
            "start_date": str(r["start_date"] or ""),
            "end_date": str(r["end_date"] or ""),
            "award": round(int(r["award_cents"] or 0) / 100.0, 2),
            "indirect_rate_bps": int(r["indirect_rate_bps"] or 0),
            "currency": str(r["currency"] or "USD").upper(),
            "status": str(r["status"] or ""),
        }
        for r in grant_rows
    ]
    grant_idx_map = {g["grant_id"]: i for i, g in enumerate(grants)}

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

    tx_rows = conn.execute(f"""
        SELECT tx_id, source, fund, service_date, service_month, paid_date,
               status, tx_type, {account_col} AS account, payee, description,
               cost_cents, is_direct_cash, {t_cur_expr} AS currency
        FROM transactions
        ORDER BY service_date, tx_id
        """).fetchall()

    tx_by_id: dict[str, dict[str, Any]] = {}
    payee_canon: dict[str, str] = {}
    for r in tx_rows:
        tid = str(r["tx_id"])
        svc_date = str(r["service_date"] or "")
        paid_date = str(r["paid_date"] or "")
        svc_month = (
            str(r["service_month"] or "").strip()
            or svc_date[:7]
            or paid_date[:7]
        )
        payee_disp = _canonical_payee_label(str(r["payee"] or ""), payee_canon)
        tx_by_id[tid] = {
            "tx_id": tid,
            "source": str(r["source"] or ""),
            "fund": str(r["fund"] or ""),
            "service_date": svc_date,
            "service_month": svc_month,
            "paid_date": paid_date,
            "status": str(r["status"] or "PAID").strip().upper(),
            "tx_type": str(r["tx_type"] or ""),
            "payee": payee_disp,
            "description": str(r["description"] or r["account"] or ""),
            "cost_cents": int(r["cost_cents"] or 0),
            "is_direct_cash": int(r["is_direct_cash"] or 0) == 1,
            "currency": str(r["currency"] or "USD").upper(),
            "excluded": tid in excl_ids,
        }

    payees: list[str] = []
    payee_idx_map: dict[str, int] = {}
    lines: list[str] = []
    line_idx_map: dict[str, int] = {}

    def _pidx(name: str) -> int:
        if name not in payee_idx_map:
            payee_idx_map[name] = len(payees)
            payees.append(name)
        return payee_idx_map[name]

    def _lidx(name: str) -> int:
        clean = (name or "Direct").strip()
        if clean not in line_idx_map:
            line_idx_map[clean] = len(lines)
            lines.append(clean)
        return line_idx_map[clean]

    scenario_data: dict[str, Any] = {}
    for scen in scenarios:
        arows = conn.execute(
            """
            SELECT alloc_id, tx_id, grant_id, budget_line, amount_cents,
                   tier, rule_cite, note
            FROM allocations
            WHERE scenario = ?
            ORDER BY alloc_id
            """,
            (scen,),
        ).fetchall()

        alloc_tuples: list[list[Any]] = []
        alloc_by_tx: dict[str, int] = defaultdict(int)
        for ar in arows:
            tid = str(ar["tx_id"])
            gid = str(ar["grant_id"])
            if tid not in tx_by_id or gid not in grant_idx_map:
                continue
            tx = tx_by_id[tid]
            amt_cents = int(ar["amount_cents"])
            alloc_by_tx[tid] += amt_cents
            is_ind = is_indirect_allocation(
                str(ar["tier"] or ""), str(ar["budget_line"] or "")
            )
            alloc_tuples.append(
                [
                    tid,
                    tx["service_date"],
                    tx["paid_date"],
                    tx["status"],
                    tx["currency"],
                    tx["fund"],
                    _pidx(tx["payee"]),
                    grant_idx_map[gid],
                    _lidx(str(ar["budget_line"] or ar["tier"] or "Direct")),
                    round(tx["cost_cents"] / 100.0, 2),
                    round(amt_cents / 100.0, 2),
                    1 if is_ind else 0,
                    str(ar["rule_cite"] or ""),
                    str(ar["note"] or ""),
                    1 if tx["is_direct_cash"] else 0,
                    tx["service_month"],
                    int(ar["alloc_id"]),
                    "indirect" if is_ind else "direct",
                ]
            )

        unassigned_rows: list[list[Any]] = []
        unassigned_by_cur: dict[str, int] = defaultdict(int)
        for tid, tx in tx_by_id.items():
            if tx["excluded"] or not tx["is_direct_cash"]:
                continue
            rem_cents = tx["cost_cents"] - alloc_by_tx.get(tid, 0)
            if rem_cents == 0:
                continue
            unassigned_by_cur[tx["currency"]] += rem_cents
            unassigned_rows.append(
                [
                    tid,
                    tx["service_date"],
                    tx["paid_date"],
                    tx["status"],
                    tx["currency"],
                    tx["fund"],
                    _pidx(tx["payee"]),
                    tx["tx_type"],
                    round(tx["cost_cents"] / 100.0, 2),
                    round(rem_cents / 100.0, 2),
                    tx["description"][:140],
                    tx["service_month"],
                ]
            )
        unassigned_rows.sort(key=lambda r: -abs(float(r[9])))

        check_res = check_ledger(conn, scenario=scen)
        checks_list = [
            {
                "level": item.level,
                "rule": item.rule,
                "section": item.section or "",
                "message": item.message,
                "citation": item.citation or "",
            }
            for item in check_res.items
        ]
        scenario_data[scen] = {
            "allocs": alloc_tuples,
            "unassigned": unassigned_rows,
            "unassigned_totals": {
                cur: round(cents / 100.0, 2)
                for cur, cents in sorted(unassigned_by_cur.items())
            },
            "checks": {
                "errors": check_res.errors,
                "warnings": check_res.warnings,
                "passed": sum(1 for i in check_res.items if i.level == "pass"),
                "items": checks_list,
            },
        }

    active_txs = [tx for tx in tx_by_id.values() if not tx["excluded"]]
    all_currencies: list[str] = sorted(
        {str(g["currency"]) for g in grants}
        | {str(tx["currency"]) for tx in active_txs}
        or {"USD"}
    )
    all_funds: list[str] = sorted(
        {str(g["fund"]) for g in grants if g["fund"]}
        | {str(tx["fund"]) for tx in active_txs if tx["fund"]}
    )

    payload: dict[str, Any] = {
        "title": title,
        "live": bool(live),
        "writable": bool(live and writable),
        "scenarios": scenarios,
        "currencies": all_currencies,
        "funds": all_funds,
        "grants": grants,
        "payees": payees,
        "lines": lines,
        "data": scenario_data,
    }
    if live and writable and csrf_token:
        payload["csrf_token"] = csrf_token
    return payload


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>__TITLE__</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=IBM+Plex+Sans:ital,wght@0,400;0,500;0,600;1,400&family=IBM+Plex+Mono:wght@400;500&display=swap" rel="stylesheet" />
<style>
  /* GrantKit design system — "Manuscript + Terminal" (matches grantkit.io & app.grantkit.io) */
  :root {
    color-scheme: light;
    --color-paper: #f5f1e8;
    --color-paper-warm: #efe8d5;
    --color-paper-deep: #e8decf;
    --color-ink: #1a140e;
    --color-ink-soft: #2b241c;
    --color-ink-muted: #6b6359;
    --color-ink-faint: #9a9185;
    --color-rule: #d9cfbe;
    --color-rule-soft: #e6ddca;
    --color-accent: #b83d24;
    --color-accent-deep: #8a2c18;
    --color-accent-soft: rgba(184, 61, 36, 0.10);
    --color-accent-wash: rgba(184, 61, 36, 0.04);
    --color-mark: #e9c84a;
    --color-mark-soft: rgba(233, 200, 74, 0.24);
    --color-success: #4f6b3e;
    --color-warning: #b78a2a;
    --color-danger: #8a2c18;

    --font-display: 'Instrument Serif', 'Times New Roman', Georgia, serif;
    --font-body: 'IBM Plex Sans', system-ui, -apple-system, sans-serif;
    --font-mono: 'IBM Plex Mono', ui-monospace, 'SFMono-Regular', Menlo, monospace;

    /* Semantic aliases */
    --bg: var(--color-paper);
    --card: var(--color-paper);
    --card-warm: var(--color-paper-warm);
    --border: var(--color-rule);
    --border-soft: var(--color-rule-soft);
    --fg: var(--color-ink);
    --muted: var(--color-ink-muted);
    --faint: var(--color-ink-faint);
    --accent: var(--color-paper-warm);
    --primary: var(--color-ink);
    --primary-fg: var(--color-paper);
    --brand-red: var(--color-accent);
    --success: var(--color-success);
    --warning: var(--color-warning);
    --error: var(--color-danger);

    /* Earthy editorial series pigments */
    --c0: #b83d24; --c1: #2f6b6f; --c2: #4f6b3e; --c3: #b78a2a;
    --c4: #5c4b6e; --c5: #8a5a32; --c6: #3d5a73; --c7: #7d6f5d;
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --color-paper: #161512;
    --color-paper-warm: #1e1c18;
    --color-paper-deep: #26231d;
    --color-ink: #ece8df;
    --color-ink-soft: #d5cfc3;
    --color-ink-muted: #a6a094;
    --color-ink-faint: #736e63;
    --color-rule: #322e27;
    --color-rule-soft: #26231d;
    --color-accent: #df7256;
    --color-accent-deep: #e88a70;
    --color-accent-soft: rgba(223, 114, 86, 0.16);
    --color-accent-wash: rgba(223, 114, 86, 0.06);
    --color-mark: #e9c84a;
    --color-mark-soft: rgba(233, 200, 74, 0.20);
    --color-success: #8ab072;
    --color-warning: #e0b254;
    --color-danger: #e88a70;

    --c0: #df7256; --c1: #6fb2b6; --c2: #8ab072; --c3: #e0b254;
    --c4: #a993c2; --c5: #c98f5e; --c6: #7ba3c4; --c7: #a89c8a;
  }
  * { box-sizing: border-box; }
  html { background: var(--color-paper); color: var(--color-ink); }
  body {
    margin: 0; padding: 0; background: var(--color-paper); color: var(--color-ink);
    font-family: var(--font-body); font-size: 14px; line-height: 1.55;
    -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;
  }
  ::selection { background: var(--color-accent); color: var(--color-paper); }
  :focus-visible { outline: 2px solid var(--color-accent); outline-offset: 2px; border-radius: 1px; }
  .wrap { max-width: 1320px; margin: 0 auto; padding: 24px clamp(16px, 3vw, 32px) 56px; }

  /* Masthead & editorial rules */
  .masthead {
    display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between;
    gap: 12px; padding-bottom: 14px; border-bottom: 1px solid var(--color-rule); margin-bottom: 18px;
  }
  .brand { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }
  .brand-wordmark {
    font-family: var(--font-display); font-size: 1.75rem; font-weight: 400;
    letter-spacing: -0.02em; line-height: 1; color: var(--color-ink);
  }
  .brand-section {
    font-family: var(--font-display); font-style: italic; font-size: 1.35rem;
    color: var(--color-accent); line-height: 1;
  }
  .eyebrow {
    font-family: var(--font-mono); font-size: 0.7rem; letter-spacing: 0.16em;
    text-transform: uppercase; color: var(--color-ink-muted);
  }
  .header {
    display: flex; flex-wrap: wrap; justify-content: space-between;
    align-items: flex-end; gap: 16px; padding-bottom: 16px;
    border-bottom: 1px solid var(--color-rule); margin-bottom: 20px;
  }
  .header h1 {
    margin: 0; font-family: var(--font-display); font-size: clamp(1.75rem, 3vw, 2.35rem);
    font-weight: 400; letter-spacing: -0.015em; line-height: 1.05; color: var(--color-ink);
  }
  .sub {
    font-family: var(--font-mono); font-size: 11.5px; color: var(--color-ink-muted);
    margin-top: 5px; letter-spacing: 0.01em;
  }
  .rule-double {
    border: none; border-top: 1px solid var(--color-rule);
    border-bottom: 1px solid var(--color-rule); height: 5px; margin: 28px 0 14px;
  }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }

  /* Controls & Buttons — sharp editorial geometry */
  .seg {
    display: inline-flex; background: var(--color-paper-warm);
    border: 1px solid var(--color-rule); border-radius: 0; padding: 2px; gap: 2px;
  }
  button, select, input { font: inherit; font-size: 12px; color: var(--color-ink); }
  .btn {
    display: inline-flex; align-items: center; justify-content: center; gap: 5px;
    border: 1px solid var(--color-rule); background: var(--color-paper);
    color: var(--color-ink); border-radius: 0; padding: 6px 11px;
    cursor: pointer; font-family: var(--font-mono); font-size: 11.5px;
    letter-spacing: 0.02em; transition: background 140ms ease, color 140ms ease, border-color 140ms ease, transform 120ms ease;
  }
  .btn:hover { border-color: var(--color-ink); background: var(--color-paper-warm); }
  .btn.active {
    background: var(--color-ink); color: var(--color-paper); border-color: var(--color-ink);
  }
  .seg .btn { border: 1px solid transparent; background: transparent; padding: 5px 10px; }
  .seg .btn:hover { background: var(--color-paper); border-color: var(--color-rule); }
  .seg .btn.active {
    background: var(--color-ink); color: var(--color-paper); border-color: var(--color-ink);
  }
  .btn-sm { padding: 3px 8px; font-size: 11px; }
  .btn-primary {
    background: var(--color-ink); color: var(--color-paper); border-color: var(--color-ink);
    box-shadow: 0 2px 0 0 var(--color-ink); transform: translate(-1px, -1px);
  }
  .btn-primary:hover {
    background: var(--color-accent); color: var(--color-paper);
    border-color: var(--color-accent); transform: translate(0, 0); box-shadow: none;
  }
  .btn-danger { color: var(--color-accent); border-color: var(--color-rule); }
  .btn-danger:hover { background: var(--color-accent); color: var(--color-paper); border-color: var(--color-accent); }
  .search {
    border: 1px solid var(--color-rule); background: var(--color-paper);
    border-radius: 0; padding: 6px 10px; width: 250px; max-width: 100%;
    font-family: var(--font-mono); font-size: 12px;
  }
  .search:focus { outline: none; border-color: var(--color-ink); }

  /* Grant cards */
  .cards {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
    gap: 12px; margin-bottom: 20px;
  }
  .card {
    background: var(--color-paper); border: 1px solid var(--color-rule);
    border-top: 2px solid var(--color-rule); border-radius: 0;
    padding: 14px 15px; text-align: left; cursor: pointer;
    transition: border-color 140ms ease, background 140ms ease, transform 120ms ease;
  }
  .card:hover { border-color: var(--color-ink); background: var(--color-paper-warm); }
  .card.active {
    border-color: var(--color-ink); border-top: 3px solid var(--color-accent);
    background: var(--color-paper-warm); box-shadow: 0 2px 0 0 var(--color-ink);
  }
  .card-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12.5px; }
  .dot { width: 8px; height: 8px; border-radius: 999px; display: inline-block; flex-shrink: 0; }
  .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
  .big {
    font-family: var(--font-display); font-size: 1.65rem; font-weight: 400;
    line-height: 1.1; margin-top: 7px; letter-spacing: -0.01em; color: var(--color-ink);
  }
  .bar-bg { height: 5px; border-radius: 0; background: var(--color-paper-deep); overflow: hidden; margin-top: 9px; }
  .bar-fg { height: 100%; border-radius: 0; }
  .card-foot {
    display: flex; justify-content: space-between; align-items: baseline; gap: 6px;
    font-family: var(--font-mono); font-size: 11px; color: var(--color-ink-muted); margin-top: 9px;
  }

  /* Toolbar & Panels */
  .toolbar {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 10px; background: var(--color-paper-warm); border: 1px solid var(--color-rule);
    border-radius: 0; padding: 10px 12px; margin-bottom: 16px;
  }
  .panel {
    background: var(--color-paper); border: 1px solid var(--color-rule);
    border-radius: 0; padding: 18px 20px; margin-bottom: 18px; overflow-x: auto;
  }
  .panel h2 {
    margin: 0 0 4px; font-family: var(--font-display); font-size: 1.45rem;
    font-weight: 400; letter-spacing: -0.01em; color: var(--color-ink);
  }
  .panel h2::before {
    content: "§ "; font-family: var(--font-display); font-style: italic;
    color: var(--color-accent); margin-right: 2px;
  }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .chip {
    display: inline-flex; align-items: center; gap: 6px;
    font-family: var(--font-mono); font-size: 11px; text-transform: uppercase;
    letter-spacing: 0.06em; background: var(--color-paper);
    border: 1px solid var(--color-ink); border-radius: 0; padding: 3px 8px;
  }
  .chip button { border: none; background: transparent; cursor: pointer; padding: 0; color: var(--color-accent); font-weight: 600; }

  /* Tables */
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th {
    text-align: left; font-family: var(--font-mono); font-size: 10.5px;
    letter-spacing: 0.1em; text-transform: uppercase; color: var(--color-ink-muted);
    font-weight: 500; padding: 9px 8px; background: var(--color-paper-warm);
    border-top: 1px solid var(--color-rule); border-bottom: 1px solid var(--color-ink);
    white-space: nowrap;
  }
  th.num, td.num { text-align: right; }
  th.sortable { cursor: pointer; }
  th.sortable:hover { color: var(--color-accent); }
  td { padding: 7px 8px; border-top: 1px solid var(--color-rule-soft); vertical-align: middle; }
  tbody tr:hover { background: var(--color-paper-warm); }
  .clickable { cursor: pointer; }

  /* Badges — GrantKit manuscript proofreader style */
  .badge {
    display: inline-flex; align-items: center; gap: 4px;
    font-family: var(--font-mono); font-size: 10.5px; font-weight: 500;
    letter-spacing: 0.08em; text-transform: uppercase;
    padding: 2px 6px; border-radius: 0; border: 1px solid var(--color-rule);
    background: var(--color-paper-warm); color: var(--color-ink-muted);
  }
  .b-pass { border-color: var(--color-success); background: rgba(79, 107, 62, 0.10); color: var(--color-success); }
  .b-warn { border-color: var(--color-warning); background: var(--color-mark-soft); color: var(--color-ink); }
  .b-err  { border-color: var(--color-accent); background: var(--color-accent-soft); color: var(--color-accent-deep); }
  :root[data-theme="dark"] .b-warn { color: var(--color-warning); }
  :root[data-theme="dark"] .b-err { color: var(--color-danger); }

  .stack-bar { display: flex; height: 10px; width: 160px; background: var(--color-paper-deep); border-radius: 0; overflow: hidden; }
  .audit-pill {
    display: inline-flex; gap: 6px; align-items: center; padding: 4px 9px;
    border-radius: 0; border: 1px solid var(--color-rule); background: var(--color-paper);
    cursor: pointer; font-family: var(--font-mono); font-size: 11px;
  }
  .audit-pill:hover { border-color: var(--color-ink); }
  .live-bar { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-top: 10px; }

  /* Modal dialog */
  dialog.gk-dialog {
    background: var(--color-paper); color: var(--color-ink);
    border: 1px solid var(--color-ink); border-top: 3px solid var(--color-accent);
    border-radius: 0; padding: 20px 22px; width: 490px; max-width: calc(100vw - 24px);
    box-shadow: 0 24px 48px -20px rgba(26, 20, 14, 0.35);
  }
  dialog.gk-dialog::backdrop { background: rgba(26, 20, 14, 0.45); }
  .gk-form { display: grid; gap: 11px; margin-top: 12px; }
  .gk-form label {
    display: grid; gap: 4px; font-family: var(--font-mono); font-size: 10.5px;
    letter-spacing: 0.1em; text-transform: uppercase; color: var(--color-ink-muted);
  }
  .gk-form input, .gk-form select {
    border: 1px solid var(--color-rule); background: var(--color-paper); color: var(--color-ink);
    border-radius: 0; padding: 7px 9px; font-family: var(--font-body); font-size: 13px;
    text-transform: none; letter-spacing: 0; width: 100%;
  }
  .gk-form input:focus, .gk-form select:focus { outline: none; border-color: var(--color-ink); }
  .gk-form-row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .gk-dialog-foot { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }
  .gk-err-box {
    padding: 8px 10px; border-radius: 0; border-left: 2px solid var(--color-accent);
    font-family: var(--font-mono); font-size: 11.5px;
    background: var(--color-accent-soft); color: var(--color-accent-deep);
  }
  .toast {
    position: fixed; right: 20px; bottom: 20px; z-index: 99;
    background: var(--color-ink); color: var(--color-paper);
    border-left: 3px solid var(--color-accent); padding: 10px 14px; border-radius: 0;
    font-family: var(--font-mono); font-size: 11.5px;
    box-shadow: 0 10px 28px rgba(26, 20, 14, 0.28);
  }
  .colophon {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline;
    gap: 10px; font-family: var(--font-mono); font-size: 11px; color: var(--color-ink-faint);
  }
  .hidden { display: none; }
</style>
</head>
<body>
<div class="wrap">
  <div class="masthead">
    <div class="brand">
      <span class="brand-wordmark">GrantKit</span>
      <span class="brand-section" aria-hidden="true">&sect;</span>
      <span class="eyebrow">Post-Award Grant Ledger</span>
    </div>
    <div class="controls">
      <div id="scenario-seg" class="seg"></div>
      <div id="currency-seg" class="seg hidden"></div>
      <div id="fund-seg" class="seg hidden"></div>
      <button id="btn-unpaid" class="btn" onclick="toggleUnpaid()">Unpaid only</button>
      <button id="audit-pill" class="audit-pill" onclick="setTab('checks')"></button>
      <button class="btn" onclick="toggleTheme()" title="Toggle paper / dark theme">Theme</button>
    </div>
  </div>

  <header class="header">
    <div>
      <h1 id="page-title">Grant Allocation Explorer</h1>
      <div class="sub">Click any grant card, month bar, or payee row to filter across views</div>
      <div id="live-bar" class="live-bar hidden">
        <span id="live-badge" class="badge b-pass">Live SQLite</span>
        <button class="btn btn-sm" onclick="refreshFromServer()">Refresh</button>
        <button class="btn btn-sm" onclick="downloadExport('html')">Export HTML</button>
        <button class="btn btn-sm" onclick="downloadExport('beancount')">Export Beancount</button>
      </div>
    </div>
  </header>

  <section id="grant-cards" class="cards"></section>

  <section class="toolbar">
    <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
      <div class="seg" id="tab-seg">
        <button data-tab="timeline" class="btn" onclick="setTab('timeline')">Monthly Timeline</button>
        <button data-tab="payees" class="btn" onclick="setTab('payees')">Person &times; Grant</button>
        <button data-tab="lines" class="btn" onclick="setTab('lines')">Budget Lines</button>
        <button data-tab="txs" class="btn" onclick="setTab('txs')">Transactions</button>
        <button data-tab="unassigned" class="btn" onclick="setTab('unassigned')">Unassigned</button>
        <button data-tab="checks" class="btn" onclick="setTab('checks')">Audit Checks</button>
      </div>
      <div id="chips" class="chips"></div>
    </div>
    <div style="display:flex;gap:8px;align-items:center;">
      <input id="search" class="search" type="search" placeholder="Search payee, tx ID, budget line..." oninput="setSearch(this.value)" />
      <button id="btn-clear" class="btn hidden" onclick="resetFilters()">Clear</button>
    </div>
  </section>

  <section id="main-panel" class="panel"></section>
  <section id="drill-panel" class="panel hidden"></section>

  <hr class="rule-double" />
  <footer class="colophon">
    <span>GrantKit &middot; Post-Award Grant Accounting &amp; Audit Ledger</span>
    <span>Exact integer-cent SQLite + Beancount invariants</span>
  </footer>
</div>

<dialog id="alloc-dialog" class="gk-dialog">
  <h2 id="dlg-title" style="margin:0;font-family:var(--font-display);font-size:1.5rem;font-weight:400;">Assign Transaction to Grant</h2>
  <div id="dlg-meta" class="sub"></div>
  <div id="dlg-error" class="gk-err-box hidden" style="margin-top:8px;"></div>
  <form id="alloc-form" class="gk-form" onsubmit="submitAllocForm(event)">
    <label>Grant
      <select id="f-grant" required></select>
    </label>
    <div class="gk-form-row">
      <label>Amount
        <input id="f-amount" type="text" required placeholder="0.00" />
      </label>
      <label>Scenario
        <input id="f-scenario" type="text" required list="scenario-opts" />
      </label>
    </div>
    <div class="gk-form-row">
      <label>Budget Line
        <input id="f-line" type="text" required list="line-opts" placeholder="Personnel" />
      </label>
      <label>Tier
        <select id="f-tier">
          <option value="direct">direct</option>
          <option value="indirect">indirect</option>
        </select>
      </label>
    </div>
    <label>Rule Citation (optional)
      <input id="f-cite" type="text" placeholder="e.g. 2 CFR 200.430" />
    </label>
    <label>Note (optional)
      <input id="f-note" type="text" placeholder="Audit justification or split basis" />
    </label>
    <datalist id="line-opts"></datalist>
    <datalist id="scenario-opts"></datalist>
    <div class="gk-dialog-foot">
      <button type="button" class="btn" onclick="closeAllocDialog()">Cancel</button>
      <button type="submit" id="dlg-submit" class="btn btn-primary">Save Allocation</button>
    </div>
  </form>
</dialog>
<div id="toast" class="toast hidden"></div>

<script>
let LEDGER = __PAYLOAD__;
const COLORS = ['var(--c0)','var(--c1)','var(--c2)','var(--c3)','var(--c4)','var(--c5)','var(--c6)','var(--c7)'];
const SYM = { USD: '$', GBP: '\\u00a3', EUR: '\\u20ac', CAD: 'CA$', AUD: 'A$' };

const state = {
  scenario: LEDGER.scenarios[0] || 'default',
  currency: LEDGER.currencies.length > 1 ? 'ALL' : (LEDGER.currencies[0] || 'USD'),
  fund: 'ALL',
  tab: 'timeline',
  grantIdx: null,
  month: null,
  payeeIdx: null,
  unpaidOnly: false,
  search: '',
  sortCol: 'service_date',
  sortDir: -1,
  _months: [],
  _unassigned: [],
  _dialogMode: null,
  _dialogTxId: null,
  _dialogAllocId: null
};
const SETTLED = new Set(['PAID', 'CLEARED', 'SETTLED']);

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function isSettledRow(status, isDirectCash) {
  return isDirectCash === 0 || SETTLED.has(status);
}
function defaultCur() {
  if (state.currency !== 'ALL') return state.currency;
  return LEDGER.currencies.length === 1 ? LEDGER.currencies[0] : 'USD';
}
function fmtMoney(n, cur) {
  const c = (cur || 'USD').toUpperCase();
  const sym = SYM[c] || (c + ' ');
  const val = Math.abs(n) < 0.005 ? 0 : n;
  const sign = val < 0 ? '-' : '';
  return sign + sym + Math.abs(val).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtShort(n, cur) {
  const c = (cur || 'USD').toUpperCase();
  const sym = SYM[c] || (c + ' ');
  const val = Math.abs(n) < 0.005 ? 0 : n;
  const sign = val < 0 ? '-' : '';
  const a = Math.abs(val);
  return sign + sym + (a >= 1000 ? (a/1000).toFixed(1) + 'k' : (a > 0 && a < 1 ? a.toFixed(2) : a.toFixed(0)));
}
function gColor(i) { return COLORS[i % COLORS.length]; }
function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme');
  const next = cur === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
}
function setScenarioIdx(idx) {
  if (idx >= 0 && idx < LEDGER.scenarios.length) { state.scenario = LEDGER.scenarios[idx]; render(); }
}
function setCurrencyIdx(idx) {
  const opts = ['ALL', ...LEDGER.currencies];
  if (idx >= 0 && idx < opts.length) { state.currency = opts[idx]; state.grantIdx = null; render(); }
}
function setFundIdx(idx) {
  const opts = ['ALL', ...LEDGER.funds];
  if (idx >= 0 && idx < opts.length) { state.fund = opts[idx]; state.grantIdx = null; render(); }
}
function setTab(t) { state.tab = t; render(); }
function toggleGrant(i) { state.grantIdx = state.grantIdx === i ? null : i; render(); }
function toggleMonthIdx(idx) {
  const m = state._months[idx];
  if (m) { state.month = state.month === m ? null : m; render(); }
}
function clearMonth() { state.month = null; render(); }
function togglePayeeIdx(pidx) { state.payeeIdx = state.payeeIdx === pidx ? null : pidx; render(); }
function clearPayee() { state.payeeIdx = null; render(); }
function toggleUnpaid() { state.unpaidOnly = !state.unpaidOnly; render(); }
function setSearch(v) { state.search = v; render(); }
function setSort(c) {
  if (state.sortCol === c) state.sortDir *= -1;
  else { state.sortCol = c; state.sortDir = (c === 'alloc_amt' || c === 'tx_amt') ? -1 : 1; }
  render();
}
function resetFilters() {
  state.grantIdx = null; state.month = null; state.payeeIdx = null;
  state.unpaidOnly = false; state.search = '';
  if (LEDGER.currencies.length > 1) state.currency = 'ALL';
  state.fund = 'ALL';
  document.getElementById('search').value = '';
  render();
}

function getRows() {
  const sc = LEDGER.data[state.scenario] || { allocs: [] };
  return sc.allocs.map(r => ({
    tx_id: r[0], service_date: r[1],
    month: r[15] || (r[1] || '').slice(0, 7) || (r[2] || '').slice(0, 7),
    paid_date: r[2], status: r[3], currency: r[4], fund: r[5],
    payee_idx: r[6], payee: LEDGER.payees[r[6]], grant_idx: r[7], grant_id: LEDGER.grants[r[7]].grant_id,
    line: LEDGER.lines[r[8]], tx_amt: r[9], alloc_amt: r[10],
    is_ind: r[11] === 1, rule_cite: r[12], note: r[13],
    is_direct_cash: r[14] === 0 ? 0 : 1,
    alloc_id: r[16] || 0,
    tier: r[17] || 'direct'
  }));
}

function filterRows(rows, ignoreMonth) {
  const q = state.search.trim().toLowerCase();
  return rows.filter(r => {
    if (state.currency !== 'ALL' && r.currency !== state.currency) return false;
    if (state.fund !== 'ALL' && r.fund !== state.fund) return false;
    if (state.grantIdx !== null && r.grant_idx !== state.grantIdx) return false;
    if (!ignoreMonth && state.month && r.month !== state.month) return false;
    if (state.payeeIdx !== null && r.payee_idx !== state.payeeIdx) return false;
    if (state.unpaidOnly && isSettledRow(r.status, r.is_direct_cash)) return false;
    if (q) {
      const hay = (r.tx_id + ' ' + r.payee + ' ' + r.grant_id + ' ' + r.line + ' ' + r.note).toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function filterUnassignedRows(rows, curOverride) {
  const q = state.search.trim().toLowerCase();
  return rows.filter(u => {
    if (curOverride) {
      if (u[4] !== curOverride) return false;
    } else if (state.currency !== 'ALL' && u[4] !== state.currency) return false;
    if (state.fund !== 'ALL' && u[5] !== state.fund) return false;
    const m = u[11] || (u[1] || '').slice(0, 7) || (u[2] || '').slice(0, 7);
    if (state.month && m !== state.month) return false;
    if (state.payeeIdx !== null && u[6] !== state.payeeIdx) return false;
    if (state.unpaidOnly && SETTLED.has(u[3])) return false;
    const pn = LEDGER.payees[u[6]];
    if (q && !(u[0] + ' ' + pn + ' ' + u[7] + ' ' + u[10]).toLowerCase().includes(q)) return false;
    return true;
  });
}

function renderCards(allRows) {
  const totals = LEDGER.grants.map(() => 0);
  const unpaid = LEDGER.grants.map(() => 0);
  for (const r of allRows) {
    totals[r.grant_idx] += r.alloc_amt;
    if (!isSettledRow(r.status, r.is_direct_cash)) unpaid[r.grant_idx] += r.alloc_amt;
  }
  const visible = LEDGER.grants
    .map((g, i) => ({ g, i, alloc: totals[i], unp: unpaid[i] }))
    .filter(x => (state.currency === 'ALL' || x.g.currency === state.currency) && (state.fund === 'ALL' || x.g.fund === state.fund));

  document.getElementById('grant-cards').innerHTML = visible.map(({ g, i, alloc, unp }) => {
    const rawPct = g.award > 0 ? (alloc / g.award) * 100 : (alloc >= 0.005 ? 100 : 0);
    const barW = Math.max(0, Math.min(100, rawPct));
    const isOver = (alloc - g.award) >= 0.005;
    const rem = g.award - alloc;
    const hasUnp = Math.abs(unp) >= 0.005;
    const active = state.grantIdx === i ? 'active' : '';
    const pctColor = isOver ? 'var(--error)' : (rawPct >= 99.9 ? 'var(--success)' : (rawPct > 0 ? 'var(--warning)' : 'var(--muted)'));
    const barColor = isOver ? 'var(--error)' : gColor(i);
    let footRight = '';
    let footColor = 'var(--muted)';
    if (isOver) {
      footColor = 'var(--error)';
      footRight = fmtShort(alloc - g.award, g.currency) + ' over' + (hasUnp ? ' · ' + fmtShort(unp, g.currency) + ' unpaid' : '');
    } else if (hasUnp) {
      footColor = 'var(--warning)';
      footRight = fmtShort(unp, g.currency) + ' unpaid';
    } else if (rem >= 0.005) {
      footRight = fmtShort(rem, g.currency) + ' left';
    } else {
      footRight = fmtShort(0, g.currency) + ' left';
    }
    return `<button class="card ${active}" onclick="toggleGrant(${i})">
      <div class="card-top">
        <span style="display:flex;align-items:center;gap:7px;min-width:0;">
          <span class="dot" style="background:${gColor(i)}"></span>
          <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(g.name)}</strong>
        </span>
        <span class="mono" style="color:${pctColor};font-weight:650;">${rawPct.toFixed(1)}%</span>
      </div>
      <div class="big">${esc(fmtMoney(alloc, g.currency))} <span class="mono" style="font-size:11.5px;font-weight:400;color:var(--muted);">/ ${esc(fmtShort(g.award, g.currency))}</span></div>
      <div class="bar-bg"><div class="bar-fg" style="width:${barW}%;background:${barColor}"></div></div>
      <div class="card-foot">
        <span>${esc(g.fund)} · ${esc(g.start_date.slice(0,7))} &rarr; ${esc(g.end_date.slice(0,7))}</span>
        <span class="mono" style="color:${footColor}">${esc(footRight)}</span>
      </div>
    </button>`;
  }).join('');
}

function renderTimeline(allRows, filtered) {
  const base = filterRows(allRows, true);
  const currenciesPresent = [...new Set(base.map(r => r.currency))].sort();
  state._months = [...new Set(base.map(r => r.month))].filter(Boolean).sort();
  const monthIdxMap = {};
  state._months.forEach((m, idx) => { monthIdxMap[m] = idx; });
  if (!currenciesPresent.length) {
    return '<h2>Monthly Grant Allocations</h2><p class="sub">No allocated transactions match the active filters.</p>';
  }
  return currenciesPresent.map(cur => {
    const cRows = base.filter(r => r.currency === cur);
    const months = [...new Set(cRows.map(r => r.month))].filter(Boolean).sort();
    const map = {};
    for (const m of months) map[m] = LEDGER.grants.map(() => 0);
    for (const r of cRows) if (r.month && Math.abs(r.alloc_amt) >= 0.005) map[r.month][r.grant_idx] += r.alloc_amt;
    const maxVal = Math.max(100, ...months.map(m => map[m].reduce((a, b) => a + Math.max(0, b), 0)));
    const W = Math.max(720, months.length * 36 + 80), H = 250, pL = 66, pR = 16, pT = 18, pB = 46;
    const plotW = W - pL - pR, plotH = H - pT - pB;
    const step = plotW / Math.max(1, months.length), barW = Math.max(14, step - 8);

    const ticks = [0, 0.25, 0.5, 0.75, 1].map(f => {
      const y = pT + plotH * (1 - f);
      return `<line x1="${pL}" y1="${y}" x2="${W-pR}" y2="${y}" stroke="var(--border)" stroke-dasharray="${f===0?'':'3,3'}" />
              <text x="${pL-8}" y="${y+4}" text-anchor="end" font-family="var(--font-mono)" font-size="11" fill="var(--muted)">${esc(fmtShort(maxVal*f, cur))}</text>`;
    }).join('');

    const bars = months.map((m, mi) => {
      const mIdx = monthIdxMap[m];
      const x = pL + mi * step + (step - barW) / 2;
      const tot = map[m].reduce((a, b) => a + b, 0);
      const posSum = map[m].reduce((a, b) => a + Math.max(0, b), 0);
      const sel = state.month === m;
      const escM = esc(m);
      let y = pT + plotH;
      let segs = map[m].map((v, gi) => {
        if (v < 0.005) return '';
        const h = (v / maxVal) * plotH;
        y -= h;
        return `<rect x="${x}" y="${y}" width="${barW}" height="${Math.max(1, h)}" fill="${gColor(gi)}" opacity="${state.month && !sel ? 0.35 : 0.92}">
          <title>${escM} · ${esc(LEDGER.grants[gi].name)}: ${esc(fmtMoney(v, cur))} (month net ${esc(fmtMoney(tot, cur))})</title>
        </rect>`;
      }).join('');
      if (posSum < 0.005 && tot <= -0.005) {
        segs = `<rect x="${x}" y="${pT + plotH - 4}" width="${barW}" height="4" fill="var(--error)" opacity="${state.month && !sel ? 0.35 : 0.9}">
          <title>${escM}: net credit ${esc(fmtMoney(tot, cur))}</title>
        </rect>`;
      }
      return `<g class="clickable" onclick="toggleMonthIdx(${mIdx})">
        <rect x="${x-3}" y="${pT}" width="${barW+6}" height="${plotH}" fill="${sel ? 'var(--color-accent-soft)' : 'transparent'}" stroke="${sel ? 'var(--color-accent)' : 'none'}" stroke-width="1"><title>${escM}: ${esc(fmtMoney(tot, cur))}</title></rect>
        ${segs}
        <text x="${x+barW/2}" y="${H-12}" text-anchor="middle" font-family="var(--font-mono)" font-size="11" fill="${sel ? 'var(--color-accent)' : 'var(--muted)'}" font-weight="${sel ? 600 : 400}" transform="rotate(-35 ${x+barW/2} ${H-12})">${esc(m.slice(2))}</text>
      </g>`;
    }).join('');

    const shownTot = filtered.filter(r => r.currency === cur).reduce((s, r) => s + r.alloc_amt, 0);
    return `<div style="margin-bottom:18px;">
      <h2>Monthly Grant Allocations (${esc(cur)})</h2>
      <div class="sub">Allocated shown: <strong class="mono">${esc(fmtMoney(shownTot, cur))}</strong> · Click any bar to filter by service month</div>
      <div style="overflow-x:auto;margin-top:8px;"><svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">${ticks}${bars}</svg></div>
    </div>`;
  }).join('');
}

function renderPayees(filtered) {
  const sc = LEDGER.data[state.scenario] || { unassigned: [] };
  const currencies = [...new Set(filtered.map(r => r.currency))].sort();
  if (!currencies.length) return '<h2>Person / Vendor &times; Grant</h2><p class="sub">No matching allocations.</p>';

  return currencies.map(cur => {
    const cGrants = LEDGER.grants.map((g, i) => ({ g, i })).filter(x => x.g.currency === cur && filtered.some(r => r.grant_idx === x.i));
    const unMap = {};
    for (const u of filterUnassignedRows(sc.unassigned, cur)) {
      unMap[u[6]] = (unMap[u[6]] || 0) + u[9];
    }
    const map = {};
    for (const r of filtered) {
      if (r.currency !== cur) continue;
      if (!map[r.payee_idx]) map[r.payee_idx] = { pidx: r.payee_idx, payee: r.payee, byG: {}, tot: 0, cnt: 0 };
      map[r.payee_idx].byG[r.grant_idx] = (map[r.payee_idx].byG[r.grant_idx] || 0) + r.alloc_amt;
      map[r.payee_idx].tot += r.alloc_amt;
      map[r.payee_idx].cnt += 1;
    }
    const list = Object.values(map).sort((a, b) => b.tot - a.tot);
    const maxTot = Math.max(1, ...list.map(x => Math.max(0, x.tot)));
    const headCols = cGrants.map(x => `<th class="num">${esc(x.g.grant_id)}</th>`).join('');
    const body = list.map(x => {
      const segs = cGrants.map(({ i }) => {
        const v = x.byG[i] || 0;
        return v >= 0.005 ? `<div style="width:${(v/maxTot)*100}%;background:${gColor(i)}" title="${esc(LEDGER.grants[i].name)}: ${esc(fmtMoney(v, cur))}"></div>` : '';
      }).join('');
      const cols = cGrants.map(({ i }) => {
        const v = x.byG[i] || 0;
        return `<td class="num mono">${Math.abs(v) >= 0.005 ? esc(fmtMoney(v, cur)) : '—'}</td>`;
      }).join('');
      const un = unMap[x.pidx] || 0;
      return `<tr class="clickable" onclick="togglePayeeIdx(${x.pidx})">
        <td><strong>${esc(x.payee)}</strong> <span style="color:var(--muted)">(${x.cnt})</span></td>
        <td><div class="stack-bar">${segs}</div></td>
        ${cols}
        <td class="num mono"><strong>${esc(fmtMoney(x.tot, cur))}</strong></td>
        <td class="num mono" style="color:var(--muted)">${Math.abs(un) >= 0.005 ? esc(fmtMoney(un, cur)) : '—'}</td>
      </tr>`;
    }).join('');
    return `<div style="margin-bottom:20px;">
      <h2>Person / Vendor &times; Grant (${esc(cur)})</h2>
      <div class="sub">Click any row to filter transactions below</div>
      <table style="margin-top:8px;">
        <thead><tr><th>Payee</th><th>Mix</th>${headCols}<th class="num">Allocated</th><th class="num">Unassigned (${esc(cur)})</th></tr></thead>
        <tbody>${body}</tbody>
      </table>
    </div>`;
  }).join('');
}

function renderLines(filtered) {
  const map = {};
  for (const r of filtered) {
    const k = r.grant_idx + '|' + r.line;
    if (!map[k]) map[k] = { gi: r.grant_idx, cur: r.currency, line: r.line, paid: 0, unpaid: 0, cnt: 0 };
    if (isSettledRow(r.status, r.is_direct_cash)) map[k].paid += r.alloc_amt;
    else map[k].unpaid += r.alloc_amt;
    map[k].cnt += 1;
  }
  const list = Object.values(map).sort((a, b) => a.gi - b.gi || (b.paid + b.unpaid) - (a.paid + a.unpaid));
  const body = list.map(x => {
    const hasUnp = Math.abs(x.unpaid) >= 0.005;
    return `<tr>
      <td style="white-space:nowrap;"><span class="dot" style="background:${gColor(x.gi)};margin-right:6px;"></span>${esc(LEDGER.grants[x.gi].grant_id)}</td>
      <td>${esc(x.line)} <span style="color:var(--muted)">(${x.cnt})</span></td>
      <td class="num mono">${esc(fmtMoney(x.paid, x.cur))}</td>
      <td class="num mono" style="color:${hasUnp ? 'var(--warning)' : 'var(--muted)'}">${hasUnp ? esc(fmtMoney(x.unpaid, x.cur)) : '—'}</td>
      <td class="num mono"><strong>${esc(fmtMoney(x.paid + x.unpaid, x.cur))}</strong></td>
    </tr>`;
  }).join('');
  return `<h2>Budget Lines by Grant</h2><div class="sub">${list.length} lines</div>
    <table style="margin-top:8px;"><thead><tr><th>Grant</th><th>Budget Line</th><th class="num">Paid / Settled</th><th class="num">Unpaid / Draft</th><th class="num">Total</th></tr></thead>
    <tbody>${body || '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:18px;">No matching lines</td></tr>'}</tbody></table>`;
}

function renderTxs(filtered, limit) {
  const sorted = [...filtered].sort((a, b) => {
    const av = a[state.sortCol], bv = b[state.sortCol];
    if (typeof av === 'number') return (av - bv) * state.sortDir;
    return String(av || '').localeCompare(String(bv || '')) * state.sortDir;
  });
  const shown = limit ? sorted.slice(0, limit) : sorted;
  const arr = c => state.sortCol === c ? (state.sortDir > 0 ? ' ▲' : ' ▼') : '';
  const totalsByCur = {};
  for (const r of filtered) totalsByCur[r.currency] = (totalsByCur[r.currency] || 0) + r.alloc_amt;
  const totStr = Object.entries(totalsByCur).map(([c, v]) => fmtMoney(v, c)).join(' + ') || fmtMoney(0, defaultCur());

  const canEdit = Boolean(LEDGER.live && LEDGER.writable);
  const body = shown.map(r => {
    const pct = Math.abs(r.tx_amt) >= 0.005 ? Math.round((r.alloc_amt / r.tx_amt) * 100) : 100;
    const isSettled = isSettledRow(r.status, r.is_direct_cash);
    const actCell = canEdit
      ? `<td style="white-space:nowrap;">${r.alloc_id ? `<button class="btn btn-sm" onclick="openEditAlloc(${r.alloc_id})">Edit</button> <button class="btn btn-sm btn-danger" onclick="deleteAlloc(${r.alloc_id})" title="Delete allocation">&times;</button>` : ''}</td>`
      : '';
    return `<tr>
      <td class="mono" style="white-space:nowrap;">${esc(r.tx_id)}</td>
      <td class="mono" style="white-space:nowrap;">${esc(r.service_date || r.month)}</td>
      <td><span class="badge ${isSettled ? 'b-pass' : 'b-warn'}">${esc(r.status)}</span></td>
      <td style="white-space:nowrap;"><strong>${esc(r.payee)}</strong></td>
      <td style="white-space:nowrap;"><span class="dot" style="background:${gColor(r.grant_idx)};margin-right:5px;"></span>${esc(r.grant_id)}</td>
      <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(r.line)}">${esc(r.line)}</td>
      <td class="num mono" style="color:var(--muted)">${esc(fmtMoney(r.tx_amt, r.currency))}</td>
      <td class="num mono"><strong>${esc(fmtMoney(r.alloc_amt, r.currency))}</strong></td>
      <td class="num mono" style="color:var(--muted)">${pct}%</td>
      <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted);" title="${esc(r.note)}">${esc(r.note)}</td>
      ${actCell}
    </tr>`;
  }).join('');

  const colSpan = canEdit ? 11 : 10;
  return `<h2>Allocated Transactions (${filtered.length} rows · <span class="mono">${esc(totStr)}</span>)</h2>
    ${limit && filtered.length > limit ? `<div class="sub">Showing top ${limit} of ${filtered.length} — <button class="btn" style="padding:2px 7px;" onclick="setTab('txs')">Show all</button></div>` : ''}
    <table style="margin-top:8px;"><thead><tr>
      <th class="sortable" onclick="setSort('tx_id')">Tx ID${arr('tx_id')}</th>
      <th class="sortable" onclick="setSort('service_date')">Service Date${arr('service_date')}</th>
      <th class="sortable" onclick="setSort('status')">Status${arr('status')}</th>
      <th class="sortable" onclick="setSort('payee')">Payee${arr('payee')}</th>
      <th class="sortable" onclick="setSort('grant_id')">Grant${arr('grant_id')}</th>
      <th>Budget Line</th>
      <th class="num sortable" onclick="setSort('tx_amt')">Tx Total${arr('tx_amt')}</th>
      <th class="num sortable" onclick="setSort('alloc_amt')">Allocated${arr('alloc_amt')}</th>
      <th class="num">Share</th>
      <th>Note</th>
      ${canEdit ? '<th>Actions</th>' : ''}
    </tr></thead><tbody>${body || `<tr><td colspan="${colSpan}" style="text-align:center;color:var(--muted);padding:18px;">No matching allocations</td></tr>`}</tbody></table>`;
}

function renderUnassigned() {
  const sc = LEDGER.data[state.scenario] || { unassigned: [], unassigned_totals: {} };
  const rows = filterUnassignedRows(sc.unassigned, null);
  const shown = rows.slice(0, 250);
  state._unassigned = shown;
  const canEdit = Boolean(LEDGER.live && LEDGER.writable);
  const totByCur = {};
  for (const u of rows) totByCur[u[4]] = (totByCur[u[4]] || 0) + u[9];
  const totStr = Object.entries(totByCur).map(([c, v]) => fmtMoney(v, c)).join(' + ') || fmtMoney(0, defaultCur());
  const body = shown.map((u, idx) => `<tr>
    <td class="mono" style="white-space:nowrap;">${esc(u[0])}</td>
    <td class="mono" style="white-space:nowrap;">${esc(u[1] || u[11])}</td>
    <td>${esc(u[5])}</td>
    <td><strong>${esc(LEDGER.payees[u[6]])}</strong></td>
    <td>${esc(u[7])}</td>
    <td class="num mono" style="color:var(--muted)">${esc(fmtMoney(u[8], u[4]))}</td>
    <td class="num mono"><strong>${esc(fmtMoney(u[9], u[4]))}</strong></td>
    <td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted);" title="${esc(u[10])}">${esc(u[10])}</td>
    ${canEdit ? `<td style="white-space:nowrap;"><button class="btn btn-sm btn-primary" onclick="openAssignIdx(${idx})">Assign &rarr;</button></td>` : ''}
  </tr>`).join('');
  const colSpan = canEdit ? 9 : 8;
  return `<h2>Unassigned Direct-Cash Spend (${rows.length} rows · <span class="mono">${esc(totStr)}</span>)</h2>
    <div class="sub">Direct-cash expenses not yet assigned to any grant in scenario <strong>${esc(state.scenario)}</strong>${rows.length > 250 ? ' (showing top 250 by magnitude)' : ''}</div>
    <table style="margin-top:8px;"><thead><tr><th>Tx ID</th><th>Service Date</th><th>Fund</th><th>Payee</th><th>Type</th><th class="num">Tx Total</th><th class="num">Unassigned</th><th>Description</th>${canEdit ? '<th>Action</th>' : ''}</tr></thead>
    <tbody>${body || `<tr><td colspan="${colSpan}" style="text-align:center;color:var(--muted);padding:18px;">No unassigned expenses matching filter</td></tr>`}</tbody></table>`;
}

function renderChecks() {
  const ch = (LEDGER.data[state.scenario] || {}).checks || { errors: 0, warnings: 0, passed: 0, items: [] };
  const q = state.search.trim().toLowerCase();
  const order = { error: 0, warning: 1, pass: 2 };
  const items = [...ch.items]
    .filter(i => !q || (i.rule + ' ' + i.section + ' ' + i.message + ' ' + i.citation).toLowerCase().includes(q))
    .sort((a, b) => (order[a.level] ?? 9) - (order[b.level] ?? 9));
  const body = items.map(i => {
    const cls = i.level === 'error' ? 'b-err' : (i.level === 'warning' ? 'b-warn' : 'b-pass');
    return `<tr>
      <td><span class="badge ${cls}">${esc(i.level.toUpperCase())}</span></td>
      <td class="mono">${esc(i.rule)}</td>
      <td style="white-space:nowrap;">${esc(i.section || '—')}</td>
      <td>${esc(i.message)}</td>
      <td class="mono" style="white-space:nowrap;color:var(--muted);">${esc(i.citation || '—')}</td>
    </tr>`;
  }).join('');
  return `<h2>Audit Invariant Checks (${ch.errors} errors · ${ch.warnings} warnings · ${ch.passed} passed)</h2>
    <div class="sub">Live output of <code>grantkit ledger check --scenario ${esc(state.scenario)}</code></div>
    <table style="margin-top:8px;"><thead><tr><th>Level</th><th>Rule</th><th>Scope</th><th>Message</th><th>Citation</th></tr></thead>
    <tbody>${body}</tbody></table>`;
}

function showToast(msg) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(state._toastTimer);
  state._toastTimer = setTimeout(() => el.classList.add('hidden'), 3500);
}

function applyLiveState(fresh, targetScenario) {
  const prevGrantId = state.grantIdx !== null && LEDGER.grants[state.grantIdx] ? LEDGER.grants[state.grantIdx].grant_id : null;
  const prevPayee = state.payeeIdx !== null ? LEDGER.payees[state.payeeIdx] : null;
  LEDGER = fresh;
  const desired = targetScenario || state.scenario;
  state.scenario = LEDGER.scenarios.includes(desired) ? desired : (LEDGER.scenarios[0] || 'default');
  if (state.currency !== 'ALL' && !LEDGER.currencies.includes(state.currency)) {
    state.currency = LEDGER.currencies.length > 1 ? 'ALL' : (LEDGER.currencies[0] || 'USD');
  }
  if (state.fund !== 'ALL' && !LEDGER.funds.includes(state.fund)) state.fund = 'ALL';
  state.grantIdx = prevGrantId ? LEDGER.grants.findIndex(g => g.grant_id === prevGrantId) : null;
  if (state.grantIdx === -1) state.grantIdx = null;
  state.payeeIdx = prevPayee ? LEDGER.payees.indexOf(prevPayee) : null;
  if (state.payeeIdx === -1) state.payeeIdx = null;
  render();
}

async function refreshFromServer() {
  if (!LEDGER.live) return;
  try {
    const res = await fetch('/api/state', { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const fresh = await res.json();
    applyLiveState(fresh);
    showToast('Reloaded live SQLite state');
  } catch (err) {
    showToast('Refresh failed: ' + err.message);
  }
}

function downloadExport(kind) {
  if (!LEDGER.live) return;
  const qs = kind === 'beancount' ? '?scenario=' + encodeURIComponent(state.scenario) : '';
  window.location.href = '/api/export/' + kind + qs;
}

function populateDialogGrants(currency, selectedGrantId) {
  const allRows = getRows();
  const allocByGrant = LEDGER.grants.map(() => 0);
  for (const r of allRows) allocByGrant[r.grant_idx] += r.alloc_amt;
  const matching = [];
  const other = [];
  LEDGER.grants.forEach((g, i) => {
    const rem = g.award - allocByGrant[i];
    const label = `${g.name} (${g.grant_id} · ${g.currency} · ${fmtShort(rem, g.currency)} left · ${g.start_date.slice(0,7)}→${g.end_date.slice(0,7)})`;
    const opt = `<option value="${esc(g.grant_id)}"${g.grant_id === selectedGrantId ? ' selected' : ''}>${esc(label)}</option>`;
    if (!currency || g.currency === currency) matching.push(opt);
    else other.push(opt);
  });
  const html = matching.join('') + (other.length ? `<optgroup label="Other currencies">${other.join('')}</optgroup>` : '');
  document.getElementById('f-grant').innerHTML = html;
  document.getElementById('line-opts').innerHTML = LEDGER.lines.map(l => `<option value="${esc(l)}"></option>`).join('');
  document.getElementById('scenario-opts').innerHTML = LEDGER.scenarios.map(s => `<option value="${esc(s)}"></option>`).join('');
}

function openAssignIdx(idx) {
  if (!LEDGER.live || !LEDGER.writable) return;
  const u = state._unassigned[idx];
  if (!u) return;
  state._dialogMode = 'create';
  state._dialogTxId = u[0];
  state._dialogAllocId = null;
  document.getElementById('dlg-title').textContent = 'Assign Transaction to Grant';
  document.getElementById('dlg-meta').textContent = `${u[0]} · ${LEDGER.payees[u[6]]} · ${u[1] || u[11]} · Remaining ${fmtMoney(u[9], u[4])}`;
  document.getElementById('dlg-error').classList.add('hidden');
  const activeGrant = state.grantIdx !== null ? LEDGER.grants[state.grantIdx] : null;
  const preselectGrantId = activeGrant && activeGrant.currency === u[4] ? activeGrant.grant_id : '';
  populateDialogGrants(u[4], preselectGrantId);
  document.getElementById('f-amount').value = Number(u[9]).toFixed(2);
  document.getElementById('f-scenario').value = state.scenario;
  document.getElementById('f-line').value = u[7] === 'payroll_w2' ? 'Salaries + Benefits' : (u[7] === 'payroll_1099' ? 'Contractors' : 'Direct');
  document.getElementById('f-tier').value = 'direct';
  document.getElementById('f-cite').value = '';
  document.getElementById('f-note').value = '';
  const dlg = document.getElementById('alloc-dialog');
  if (dlg && dlg.showModal) dlg.showModal();
}

function openEditAlloc(allocId) {
  if (!LEDGER.live || !LEDGER.writable) return;
  const row = getRows().find(r => r.alloc_id === allocId);
  if (!row) return;
  state._dialogMode = 'edit';
  state._dialogTxId = row.tx_id;
  state._dialogAllocId = allocId;
  document.getElementById('dlg-title').textContent = `Edit Allocation #${allocId}`;
  document.getElementById('dlg-meta').textContent = `${row.tx_id} · ${row.payee} · ${row.service_date || row.month} · Tx ${fmtMoney(row.tx_amt, row.currency)}`;
  document.getElementById('dlg-error').classList.add('hidden');
  populateDialogGrants(row.currency, row.grant_id);
  document.getElementById('f-amount').value = Number(row.alloc_amt).toFixed(2);
  document.getElementById('f-scenario').value = state.scenario;
  document.getElementById('f-line').value = row.line;
  document.getElementById('f-tier').value = row.is_ind ? 'indirect' : 'direct';
  document.getElementById('f-cite').value = row.rule_cite || '';
  document.getElementById('f-note').value = row.note || '';
  const dlg = document.getElementById('alloc-dialog');
  if (dlg && dlg.showModal) dlg.showModal();
}

function closeAllocDialog() {
  const dlg = document.getElementById('alloc-dialog');
  if (dlg && dlg.close) dlg.close();
}

async function submitAllocForm(ev) {
  ev.preventDefault();
  if (!LEDGER.live || !LEDGER.writable) return;
  const errBox = document.getElementById('dlg-error');
  errBox.classList.add('hidden');
  const body = {
    tx_id: state._dialogTxId,
    grant_id: document.getElementById('f-grant').value,
    amount: document.getElementById('f-amount').value,
    scenario: document.getElementById('f-scenario').value.trim(),
    budget_line: document.getElementById('f-line').value.trim(),
    tier: document.getElementById('f-tier').value,
    rule_cite: document.getElementById('f-cite').value.trim(),
    note: document.getElementById('f-note').value.trim()
  };
  const isEdit = state._dialogMode === 'edit' && state._dialogAllocId;
  const url = isEdit ? `/api/allocations/${state._dialogAllocId}` : '/api/allocations';
  const method = isEdit ? 'PATCH' : 'POST';
  try {
    const res = await fetch(url, {
      method,
      headers: {
        'Content-Type': 'application/json',
        'X-GrantKit-Token': LEDGER.csrf_token || ''
      },
      body: JSON.stringify(body)
    });
    const data = await res.json();
    if (!res.ok) {
      errBox.textContent = data.error || ('Request failed (' + res.status + ')');
      errBox.classList.remove('hidden');
      return;
    }
    closeAllocDialog();
    applyLiveState(data.state, body.scenario);
    const ch = (LEDGER.data[state.scenario] || {}).checks || { errors: 0, warnings: 0 };
    showToast(`${isEdit ? 'Updated' : 'Saved'} allocation #${data.alloc_id} · ${ch.errors} err, ${ch.warnings} warn`);
  } catch (err) {
    errBox.textContent = err.message;
    errBox.classList.remove('hidden');
  }
}

async function deleteAlloc(allocId) {
  if (!LEDGER.live || !LEDGER.writable) return;
  if (typeof window !== 'undefined' && window.confirm && !window.confirm(`Delete allocation #${allocId}?`)) return;
  try {
    const res = await fetch(`/api/allocations/${allocId}`, {
      method: 'DELETE',
      headers: { 'X-GrantKit-Token': LEDGER.csrf_token || '' }
    });
    const data = await res.json();
    if (!res.ok) { showToast('Delete failed: ' + (data.error || res.status)); return; }
    applyLiveState(data.state);
    showToast(`Deleted allocation #${allocId}`);
  } catch (err) {
    showToast('Delete failed: ' + err.message);
  }
}

function render() {
  document.getElementById('page-title').textContent = LEDGER.title;
  const liveBar = document.getElementById('live-bar');
  if (liveBar) {
    liveBar.classList.toggle('hidden', !LEDGER.live);
    const badge = document.getElementById('live-badge');
    if (badge) {
      badge.textContent = LEDGER.writable ? 'Live SQLite (Editable)' : 'Live SQLite (Read-only)';
      badge.className = 'badge ' + (LEDGER.writable ? 'b-pass' : 'b-warn');
    }
  }
  document.getElementById('scenario-seg').innerHTML = LEDGER.scenarios.map((s, idx) =>
    `<button class="btn ${state.scenario === s ? 'active' : ''}" onclick="setScenarioIdx(${idx})">${esc(s)}</button>`
  ).join('');

  const curSeg = document.getElementById('currency-seg');
  if (LEDGER.currencies.length > 1) {
    curSeg.classList.remove('hidden');
    curSeg.innerHTML = ['ALL', ...LEDGER.currencies].map((c, idx) =>
      `<button class="btn ${state.currency === c ? 'active' : ''}" onclick="setCurrencyIdx(${idx})">${esc(c)}</button>`
    ).join('');
  } else curSeg.classList.add('hidden');

  const fundSeg = document.getElementById('fund-seg');
  if (LEDGER.funds.length > 1) {
    fundSeg.classList.remove('hidden');
    fundSeg.innerHTML = ['ALL', ...LEDGER.funds].map((f, idx) =>
      `<button class="btn ${state.fund === f ? 'active' : ''}" onclick="setFundIdx(${idx})">${esc(f)}</button>`
    ).join('');
  } else fundSeg.classList.add('hidden');

  document.getElementById('btn-unpaid').className = 'btn' + (state.unpaidOnly ? ' active' : '');
  document.querySelectorAll('#tab-seg button').forEach(b => {
    b.className = 'btn' + (b.dataset.tab === state.tab ? ' active' : '');
  });

  const ch = (LEDGER.data[state.scenario] || {}).checks || { errors: 0, warnings: 0, passed: 0 };
  document.getElementById('audit-pill').innerHTML =
    `<span class="badge ${ch.errors ? 'b-err' : 'b-pass'}">${ch.errors} err</span>` +
    `<span class="badge b-warn">${ch.warnings} warn</span>` +
    `<span class="badge b-pass">${ch.passed} pass</span>`;

  const allRows = getRows();
  const filtered = filterRows(allRows, false);
  renderCards(allRows);

  const chips = [];
  if (state.grantIdx !== null) chips.push(`<span class="chip">Grant: ${esc(LEDGER.grants[state.grantIdx].grant_id)} <button onclick="toggleGrant(${state.grantIdx})">&times;</button></span>`);
  if (state.month) chips.push(`<span class="chip">Month: ${esc(state.month)} <button onclick="clearMonth()">&times;</button></span>`);
  if (state.payeeIdx !== null) chips.push(`<span class="chip">Payee: ${esc(LEDGER.payees[state.payeeIdx])} <button onclick="clearPayee()">&times;</button></span>`);
  if (state.unpaidOnly) chips.push(`<span class="chip">Unpaid only <button onclick="toggleUnpaid()">&times;</button></span>`);
  document.getElementById('chips').innerHTML = chips.join('');
  const hasFilters = chips.length > 0 || state.search.trim().length > 0 || (LEDGER.currencies.length > 1 && state.currency !== 'ALL') || state.fund !== 'ALL';
  document.getElementById('btn-clear').classList.toggle('hidden', !hasFilters);

  const main = document.getElementById('main-panel');
  const drill = document.getElementById('drill-panel');
  if (state.tab === 'timeline') {
    main.innerHTML = renderTimeline(allRows, filtered);
    drill.classList.remove('hidden');
    drill.innerHTML = renderTxs(filtered, hasFilters ? 100 : 25);
  } else if (state.tab === 'payees') {
    main.innerHTML = renderPayees(filtered);
    drill.classList.toggle('hidden', !hasFilters);
    if (hasFilters) drill.innerHTML = renderTxs(filtered, 100);
  } else if (state.tab === 'lines') {
    main.innerHTML = renderLines(filtered);
    drill.classList.toggle('hidden', !hasFilters);
    if (hasFilters) drill.innerHTML = renderTxs(filtered, 100);
  } else if (state.tab === 'txs') {
    main.innerHTML = renderTxs(filtered, null);
    drill.classList.add('hidden');
  } else if (state.tab === 'unassigned') {
    main.innerHTML = renderUnassigned();
    drill.classList.add('hidden');
  } else {
    main.innerHTML = renderChecks();
    drill.classList.add('hidden');
  }
}

render();
</script>
</body>
</html>
"""


def _html_escape_title(title: str) -> str:
    return (
        title.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_html(
    conn: sqlite3.Connection,
    *,
    scenario: Optional[str] = None,
    title: str = "Grant Allocation Explorer",
    live: bool = False,
    writable: bool = False,
    csrf_token: str = "",
) -> str:
    """Render the self-contained HTML Grant Allocation Explorer as a string."""
    payload = build_viewer_payload(
        conn,
        scenario=scenario,
        title=title,
        live=live,
        writable=writable,
        csrf_token=csrf_token,
    )
    html = _HTML_TEMPLATE.replace(
        "__PAYLOAD__", _safe_json_for_script(payload)
    ).replace("__TITLE__", _html_escape_title(title))
    # Sanity check: ensure no unescaped closing script tag slipped into JSON
    if len(re.findall(r"</script>", html, re.IGNORECASE)) != 1:
        raise LedgerError("Failed to safely escape HTML script payload.")
    return html


def export_html(
    conn: sqlite3.Connection,
    out_path: Path,
    *,
    scenario: Optional[str] = None,
    title: str = "Grant Allocation Explorer",
    private: bool = True,
) -> Path:
    """Export a zero-dependency interactive HTML Grant Allocation Explorer."""
    html = render_html(
        conn,
        scenario=scenario,
        title=title,
        live=False,
        writable=False,
        csrf_token="",
    )

    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if private:
        fd = os.open(dest, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(html)
        os.chmod(dest, 0o600)
    else:
        dest.write_text(html, encoding="utf-8")
    return dest

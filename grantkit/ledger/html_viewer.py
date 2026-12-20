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


def _collect_viewer_payload(
    conn: sqlite3.Connection,
    *,
    scenario: Optional[str],
    title: str,
) -> dict[str, Any]:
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
            "grant_id": str(r["grant_id"]),
            "name": str(r["name"]),
            "funder": str(r["funder"]),
            "fund": str(r["fund"]),
            "start_date": str(r["start_date"]),
            "end_date": str(r["end_date"]),
            "award": round(int(r["award_cents"]) / 100.0, 2),
            "indirect_rate_bps": int(r["indirect_rate_bps"] or 0),
            "currency": str(r["currency"] or "USD").upper(),
            "status": str(r["status"]),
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
        if tid in excl_ids:
            continue
        payee_disp = _canonical_payee_label(str(r["payee"] or ""), payee_canon)
        tx_by_id[tid] = {
            "tx_id": tid,
            "source": str(r["source"] or ""),
            "fund": str(r["fund"] or ""),
            "service_date": str(r["service_date"] or ""),
            "service_month": str(r["service_month"] or ""),
            "paid_date": str(r["paid_date"] or ""),
            "status": str(r["status"] or "PAID").upper(),
            "tx_type": str(r["tx_type"] or ""),
            "payee": payee_disp,
            "description": str(r["description"] or r["account"] or ""),
            "cost_cents": int(r["cost_cents"]),
            "is_direct_cash": int(r["is_direct_cash"] or 0) == 1,
            "currency": str(r["currency"] or "USD").upper(),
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
                    str(ar["note"] or "")[:180],
                ]
            )

        unassigned_rows: list[list[Any]] = []
        unassigned_by_cur: dict[str, int] = defaultdict(int)
        for tid, tx in tx_by_id.items():
            if not tx["is_direct_cash"]:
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

    all_currencies: list[str] = sorted(
        {str(g["currency"]) for g in grants}
        | {str(tx["currency"]) for tx in tx_by_id.values()}
        or {"USD"}
    )
    all_funds: list[str] = sorted(
        {str(g["fund"]) for g in grants if g["fund"]}
        | {str(tx["fund"]) for tx in tx_by_id.values() if tx["fund"]}
    )

    return {
        "title": title,
        "scenarios": scenarios,
        "currencies": all_currencies,
        "funds": all_funds,
        "grants": grants,
        "payees": payees,
        "lines": lines,
        "data": scenario_data,
    }


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>__TITLE__</title>
<style>
  :root {
    --bg: #f8fafc; --card: #ffffff; --border: #e2e8f0; --fg: #0f172a;
    --muted: #64748b; --accent: #f1f5f9; --primary: #2563eb; --primary-fg: #ffffff;
    --success: #15803d; --warning: #b45309; --error: #b91c1c;
    --c0: #2563eb; --c1: #0d9488; --c2: #d97706; --c3: #7c3aed;
    --c4: #db2777; --c5: #059669; --c6: #ea580c; --c7: #4f46e5;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      --bg: #0b1120; --card: #111827; --border: #1f2937; --fg: #f8fafc;
      --muted: #94a3b8; --accent: #1e293b; --primary: #3b82f6; --primary-fg: #ffffff;
      --success: #4ade80; --warning: #fbbf24; --error: #f87171;
      --c0: #60a5fa; --c1: #2dd4bf; --c2: #fbbf24; --c3: #a78bfa;
      --c4: #f472b6; --c5: #34d399; --c6: #fb923c; --c7: #818cf8;
    }
  }
  :root[data-theme="dark"] {
    --bg: #0b1120; --card: #111827; --border: #1f2937; --fg: #f8fafc;
    --muted: #94a3b8; --accent: #1e293b; --primary: #3b82f6; --primary-fg: #ffffff;
    --success: #4ade80; --warning: #fbbf24; --error: #f87171;
    --c0: #60a5fa; --c1: #2dd4bf; --c2: #fbbf24; --c3: #a78bfa;
    --c4: #f472b6; --c5: #34d399; --c6: #fb923c; --c7: #818cf8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 0; background: var(--bg); color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 14px; line-height: 1.45;
  }
  .wrap { max-width: 1320px; margin: 0 auto; padding: 20px 16px 40px; }
  .header {
    display: flex; flex-wrap: wrap; justify-content: space-between;
    align-items: center; gap: 12px; padding-bottom: 14px;
    border-bottom: 1px solid var(--border); margin-bottom: 16px;
  }
  .header h1 { margin: 0; font-size: 20px; font-weight: 650; }
  .sub { font-size: 12px; color: var(--muted); margin-top: 3px; }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .seg {
    display: inline-flex; background: var(--card); border: 1px solid var(--border);
    border-radius: 8px; padding: 2px; gap: 2px;
  }
  button, select, input {
    font: inherit; font-size: 12px; color: var(--fg);
  }
  .btn {
    border: 1px solid var(--border); background: var(--card); border-radius: 8px;
    padding: 6px 10px; cursor: pointer; font-weight: 500;
  }
  .btn:hover { background: var(--accent); }
  .btn.active { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .seg .btn { border: none; background: transparent; padding: 5px 10px; border-radius: 6px; }
  .seg .btn.active { background: var(--primary); color: var(--primary-fg); }
  .search {
    border: 1px solid var(--border); background: var(--bg); border-radius: 8px;
    padding: 6px 10px; width: 240px; max-width: 100%;
  }
  .cards {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr));
    gap: 12px; margin-bottom: 16px;
  }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 14px; text-align: left; cursor: pointer; transition: border-color .15s;
  }
  .card:hover { border-color: var(--muted); }
  .card.active { border-color: var(--primary); box-shadow: 0 0 0 1px var(--primary); }
  .card-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-variant-numeric: tabular-nums; }
  .big { font-size: 19px; font-weight: 650; margin-top: 6px; }
  .bar-bg { height: 6px; border-radius: 99px; background: var(--accent); overflow: hidden; margin-top: 8px; }
  .bar-fg { height: 100%; border-radius: 99px; }
  .card-foot { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-top: 8px; }
  .toolbar {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 10px; background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: 10px 12px; margin-bottom: 14px;
  }
  .panel {
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 16px; margin-bottom: 16px; overflow-x: auto;
  }
  .panel h2 { margin: 0 0 4px; font-size: 15px; font-weight: 650; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .chip {
    display: inline-flex; align-items: center; gap: 5px; font-size: 12px;
    background: var(--accent); border-radius: 99px; padding: 3px 9px;
  }
  .chip button { border: none; background: transparent; cursor: pointer; padding: 0; color: var(--muted); }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th {
    text-align: left; color: var(--muted); font-weight: 600; padding: 8px 8px;
    border-bottom: 1px solid var(--border); white-space: nowrap;
  }
  th.num, td.num { text-align: right; }
  th.sortable { cursor: pointer; }
  td { padding: 7px 8px; border-top: 1px solid var(--border); vertical-align: middle; }
  tbody tr:hover { background: var(--accent); }
  .clickable { cursor: pointer; }
  .badge {
    display: inline-block; padding: 2px 6px; border-radius: 5px;
    font-size: 11px; font-weight: 600;
  }
  .b-pass { background: color-mix(in srgb, var(--success) 16%, transparent); color: var(--success); }
  .b-warn { background: color-mix(in srgb, var(--warning) 18%, transparent); color: var(--warning); }
  .b-err  { background: color-mix(in srgb, var(--error) 18%, transparent); color: var(--error); }
  .stack-bar { display: flex; height: 12px; width: 160px; background: var(--accent); border-radius: 4px; overflow: hidden; }
  .audit-pill {
    display: inline-flex; gap: 8px; align-items: center; padding: 5px 10px;
    border-radius: 8px; border: 1px solid var(--border); background: var(--card);
    cursor: pointer; font-size: 12px;
  }
  .hidden { display: none; }
</style>
</head>
<body>
<div class="wrap">
  <header class="header">
    <div>
      <h1 id="page-title">Grant Allocation Explorer</h1>
      <div class="sub">Generated by GrantKit Ledger · Click any grant card, month bar, or payee row to filter</div>
    </div>
    <div class="controls">
      <div id="scenario-seg" class="seg"></div>
      <div id="currency-seg" class="seg hidden"></div>
      <div id="fund-seg" class="seg hidden"></div>
      <button id="btn-unpaid" class="btn" onclick="toggleUnpaid()">Unpaid only</button>
      <button id="audit-pill" class="audit-pill" onclick="setTab('checks')"></button>
      <button class="btn" onclick="toggleTheme()" title="Toggle light/dark theme">Theme</button>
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
</div>

<script>
const LEDGER = __PAYLOAD__;
const COLORS = ['var(--c0)','var(--c1)','var(--c2)','var(--c3)','var(--c4)','var(--c5)','var(--c6)','var(--c7)'];
const SYM = { USD: '$', GBP: '\\u00a3', EUR: '\\u20ac', CAD: 'CA$', AUD: 'A$' };

const state = {
  scenario: LEDGER.scenarios[0] || 'default',
  currency: LEDGER.currencies.length > 1 ? 'ALL' : (LEDGER.currencies[0] || 'USD'),
  fund: 'ALL',
  tab: 'timeline',
  grantIdx: null,
  month: null,
  payee: null,
  unpaidOnly: false,
  search: '',
  sortCol: 'service_date',
  sortDir: -1
};

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtMoney(n, cur) {
  const c = (cur || 'USD').toUpperCase();
  const sym = SYM[c] || (c + ' ');
  const sign = n < 0 ? '-' : '';
  return sign + sym + Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtShort(n, cur) {
  const c = (cur || 'USD').toUpperCase();
  const sym = SYM[c] || (c + ' ');
  const sign = n < 0 ? '-' : '';
  const a = Math.abs(n);
  return sign + sym + (a >= 1000 ? (a/1000).toFixed(1) + 'k' : a.toFixed(0));
}
function gColor(i) { return COLORS[i % COLORS.length]; }
function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme');
  const next = cur === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
}
function setScenario(s) { state.scenario = s; render(); }
function setCurrency(c) { state.currency = c; state.grantIdx = null; render(); }
function setFund(f) { state.fund = f; state.grantIdx = null; render(); }
function setTab(t) { state.tab = t; render(); }
function toggleGrant(i) { state.grantIdx = state.grantIdx === i ? null : i; render(); }
function toggleMonth(m) { state.month = state.month === m ? null : m; render(); }
function togglePayee(p) { state.payee = state.payee === p ? null : p; render(); }
function toggleUnpaid() { state.unpaidOnly = !state.unpaidOnly; render(); }
function setSearch(v) { state.search = v; render(); }
function setSort(c) {
  if (state.sortCol === c) state.sortDir *= -1;
  else { state.sortCol = c; state.sortDir = (c === 'alloc_amt' || c === 'tx_amt') ? -1 : 1; }
  render();
}
function resetFilters() {
  state.grantIdx = null; state.month = null; state.payee = null;
  state.unpaidOnly = false; state.search = '';
  if (LEDGER.currencies.length > 1) state.currency = 'ALL';
  state.fund = 'ALL';
  document.getElementById('search').value = '';
  render();
}

function getRows() {
  const sc = LEDGER.data[state.scenario] || { allocs: [] };
  return sc.allocs.map(r => ({
    tx_id: r[0], service_date: r[1], month: (r[1] || '').slice(0, 7),
    paid_date: r[2], status: r[3], currency: r[4], fund: r[5],
    payee: LEDGER.payees[r[6]], grant_idx: r[7], grant_id: LEDGER.grants[r[7]].grant_id,
    line: LEDGER.lines[r[8]], tx_amt: r[9], alloc_amt: r[10],
    is_ind: r[11] === 1, rule_cite: r[12], note: r[13]
  }));
}

function filterRows(rows, ignoreMonth) {
  const q = state.search.trim().toLowerCase();
  return rows.filter(r => {
    if (state.currency !== 'ALL' && r.currency !== state.currency) return false;
    if (state.fund !== 'ALL' && r.fund !== state.fund) return false;
    if (state.grantIdx !== null && r.grant_idx !== state.grantIdx) return false;
    if (!ignoreMonth && state.month && r.month !== state.month) return false;
    if (state.payee && r.payee !== state.payee) return false;
    if (state.unpaidOnly && (r.status === 'PAID' || r.status === 'CLEARED' || r.status === 'SETTLED')) return false;
    if (q) {
      const hay = (r.tx_id + ' ' + r.payee + ' ' + r.grant_id + ' ' + r.line + ' ' + r.note).toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function renderCards(allRows) {
  const totals = LEDGER.grants.map(() => 0);
  const unpaid = LEDGER.grants.map(() => 0);
  for (const r of allRows) {
    totals[r.grant_idx] += r.alloc_amt;
    if (r.status !== 'PAID' && r.status !== 'CLEARED' && r.status !== 'SETTLED') unpaid[r.grant_idx] += r.alloc_amt;
  }
  const visible = LEDGER.grants
    .map((g, i) => ({ g, i, alloc: totals[i], unp: unpaid[i] }))
    .filter(x => (state.currency === 'ALL' || x.g.currency === state.currency) && (state.fund === 'ALL' || x.g.fund === state.fund));

  document.getElementById('grant-cards').innerHTML = visible.map(({ g, i, alloc, unp }) => {
    const pct = g.award > 0 ? Math.min(100, (alloc / g.award) * 100) : 0;
    const rem = Math.max(0, g.award - alloc);
    const active = state.grantIdx === i ? 'active' : '';
    const pctColor = pct >= 99.9 ? 'var(--success)' : (pct > 0 ? 'var(--warning)' : 'var(--muted)');
    return `<button class="card ${active}" onclick="toggleGrant(${i})">
      <div class="card-top">
        <span style="display:flex;align-items:center;gap:7px;min-width:0;">
          <span class="dot" style="background:${gColor(i)}"></span>
          <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(g.name)}</strong>
        </span>
        <span class="mono" style="color:${pctColor};font-weight:650;">${pct.toFixed(1)}%</span>
      </div>
      <div class="big mono">${fmtMoney(alloc, g.currency)} <span style="font-size:12px;font-weight:400;color:var(--muted);">/ ${fmtShort(g.award, g.currency)}</span></div>
      <div class="bar-bg"><div class="bar-fg" style="width:${pct}%;background:${gColor(i)}"></div></div>
      <div class="card-foot">
        <span>${esc(g.fund)} · ${esc(g.start_date.slice(0,7))} &rarr; ${esc(g.end_date.slice(0,7))}</span>
        <span class="mono" style="color:${unp > 0 ? 'var(--warning)' : 'var(--muted)'}">${unp > 0 ? fmtShort(unp, g.currency) + ' unpaid' : (rem > 0.01 ? fmtShort(rem, g.currency) + ' left' : '$0 left'.replace('$', SYM[g.currency] || (g.currency+' ')))}</span>
      </div>
    </button>`;
  }).join('');
}

function renderTimeline(allRows, filtered) {
  const base = filterRows(allRows, true);
  const currenciesPresent = [...new Set(base.map(r => r.currency))].sort();
  if (!currenciesPresent.length) {
    return '<h2>Monthly Grant Allocations</h2><p class="sub">No allocated transactions match the active filters.</p>';
  }
  return currenciesPresent.map(cur => {
    const cRows = base.filter(r => r.currency === cur);
    const months = [...new Set(cRows.map(r => r.month))].filter(Boolean).sort();
    const map = {};
    for (const m of months) map[m] = LEDGER.grants.map(() => 0);
    for (const r of cRows) if (r.alloc_amt > 0 && r.month) map[r.month][r.grant_idx] += r.alloc_amt;
    const maxVal = Math.max(100, ...months.map(m => map[m].reduce((a, b) => a + b, 0)));
    const W = Math.max(720, months.length * 36 + 80), H = 250, pL = 66, pR = 16, pT = 18, pB = 46;
    const plotW = W - pL - pR, plotH = H - pT - pB;
    const step = plotW / Math.max(1, months.length), barW = Math.max(14, step - 8);

    const ticks = [0, 0.25, 0.5, 0.75, 1].map(f => {
      const y = pT + plotH * (1 - f);
      return `<line x1="${pL}" y1="${y}" x2="${W-pR}" y2="${y}" stroke="var(--border)" stroke-dasharray="${f===0?'':'3,3'}" />
              <text x="${pL-8}" y="${y+4}" text-anchor="end" font-size="12" fill="var(--muted)">${esc(fmtShort(maxVal*f, cur))}</text>`;
    }).join('');

    const bars = months.map((m, mi) => {
      const x = pL + mi * step + (step - barW) / 2;
      const tot = map[m].reduce((a, b) => a + b, 0);
      const sel = state.month === m;
      let y = pT + plotH;
      const segs = map[m].map((v, gi) => {
        if (v <= 0) return '';
        const h = (v / maxVal) * plotH;
        y -= h;
        return `<rect x="${x}" y="${y}" width="${barW}" height="${Math.max(1, h)}" fill="${gColor(gi)}" opacity="${state.month && !sel ? 0.35 : 0.92}" rx="1.5">
          <title>${m} · ${esc(LEDGER.grants[gi].name)}: ${fmtMoney(v, cur)} (month ${fmtMoney(tot, cur)})</title>
        </rect>`;
      }).join('');
      return `<g class="clickable" onclick="toggleMonth('${m}')">
        <rect x="${x-3}" y="${pT}" width="${barW+6}" height="${plotH}" fill="${sel ? 'var(--accent)' : 'transparent'}" opacity="${sel ? 0.5 : 0}" rx="4"><title>${m}: ${fmtMoney(tot, cur)}</title></rect>
        ${segs}
        <text x="${x+barW/2}" y="${H-12}" text-anchor="middle" font-size="12" fill="${sel ? 'var(--fg)' : 'var(--muted)'}" font-weight="${sel ? 650 : 400}" transform="rotate(-35 ${x+barW/2} ${H-12})">${m.slice(2)}</text>
      </g>`;
    }).join('');

    const shownTot = filtered.filter(r => r.currency === cur).reduce((s, r) => s + r.alloc_amt, 0);
    return `<div style="margin-bottom:18px;">
      <h2>Monthly Grant Allocations (${esc(cur)})</h2>
      <div class="sub">Allocated shown: <strong class="mono">${fmtMoney(shownTot, cur)}</strong> · Click any bar to filter by service month</div>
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
    for (const u of sc.unassigned) {
      if (u[4] === cur) {
        const pn = LEDGER.payees[u[6]];
        unMap[pn] = (unMap[pn] || 0) + u[9];
      }
    }
    const map = {};
    for (const r of filtered) {
      if (r.currency !== cur) continue;
      if (!map[r.payee]) map[r.payee] = { payee: r.payee, byG: {}, tot: 0, cnt: 0 };
      map[r.payee].byG[r.grant_idx] = (map[r.payee].byG[r.grant_idx] || 0) + r.alloc_amt;
      map[r.payee].tot += r.alloc_amt;
      map[r.payee].cnt += 1;
    }
    const list = Object.values(map).sort((a, b) => b.tot - a.tot);
    const maxTot = Math.max(1, ...list.map(x => x.tot));
    const headCols = cGrants.map(x => `<th class="num">${esc(x.g.grant_id)}</th>`).join('');
    const body = list.map(x => {
      const segs = cGrants.map(({ i }) => {
        const v = x.byG[i] || 0;
        return v > 0 ? `<div style="width:${(v/maxTot)*100}%;background:${gColor(i)}" title="${esc(LEDGER.grants[i].name)}: ${fmtMoney(v, cur)}"></div>` : '';
      }).join('');
      const cols = cGrants.map(({ i }) => `<td class="num mono">${x.byG[i] ? fmtMoney(x.byG[i], cur) : '—'}</td>`).join('');
      const un = unMap[x.payee] || 0;
      const safeP = x.payee.replace(/\\\\/g, '\\\\\\\\').replace(/'/g, "\\\\'");
      return `<tr class="clickable" onclick="togglePayee('${safeP}')">
        <td><strong>${esc(x.payee)}</strong> <span style="color:var(--muted)">(${x.cnt})</span></td>
        <td><div class="stack-bar">${segs}</div></td>
        ${cols}
        <td class="num mono"><strong>${fmtMoney(x.tot, cur)}</strong></td>
        <td class="num mono" style="color:var(--muted)">${Math.abs(un) >= 0.01 ? fmtMoney(un, cur) : '—'}</td>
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
    if (r.status === 'PAID' || r.status === 'CLEARED' || r.status === 'SETTLED') map[k].paid += r.alloc_amt;
    else map[k].unpaid += r.alloc_amt;
    map[k].cnt += 1;
  }
  const list = Object.values(map).sort((a, b) => a.gi - b.gi || (b.paid + b.unpaid) - (a.paid + a.unpaid));
  const body = list.map(x => `<tr>
    <td style="white-space:nowrap;"><span class="dot" style="background:${gColor(x.gi)};margin-right:6px;"></span>${esc(LEDGER.grants[x.gi].grant_id)}</td>
    <td>${esc(x.line)} <span style="color:var(--muted)">(${x.cnt})</span></td>
    <td class="num mono">${fmtMoney(x.paid, x.cur)}</td>
    <td class="num mono" style="color:${x.unpaid > 0 ? 'var(--warning)' : 'var(--muted)'}">${x.unpaid > 0 ? fmtMoney(x.unpaid, x.cur) : '—'}</td>
    <td class="num mono"><strong>${fmtMoney(x.paid + x.unpaid, x.cur)}</strong></td>
  </tr>`).join('');
  return `<h2>Budget Lines by Grant</h2><div class="sub">${list.length} lines</div>
    <table style="margin-top:8px;"><thead><tr><th>Grant</th><th>Budget Line</th><th class="num">Paid</th><th class="num">Unpaid / Draft</th><th class="num">Total</th></tr></thead>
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
  const totStr = Object.entries(totalsByCur).map(([c, v]) => fmtMoney(v, c)).join(' + ') || '$0.00';

  const body = shown.map(r => {
    const pct = r.tx_amt ? Math.round((r.alloc_amt / r.tx_amt) * 100) : 100;
    const isPaid = r.status === 'PAID' || r.status === 'CLEARED' || r.status === 'SETTLED';
    return `<tr>
      <td class="mono" style="white-space:nowrap;">${esc(r.tx_id)}</td>
      <td class="mono" style="white-space:nowrap;">${esc(r.service_date)}</td>
      <td><span class="badge ${isPaid ? 'b-pass' : 'b-warn'}">${esc(r.status)}</span></td>
      <td style="white-space:nowrap;"><strong>${esc(r.payee)}</strong></td>
      <td style="white-space:nowrap;"><span class="dot" style="background:${gColor(r.grant_idx)};margin-right:5px;"></span>${esc(r.grant_id)}</td>
      <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(r.line)}">${esc(r.line)}</td>
      <td class="num mono" style="color:var(--muted)">${fmtMoney(r.tx_amt, r.currency)}</td>
      <td class="num mono"><strong>${fmtMoney(r.alloc_amt, r.currency)}</strong></td>
      <td class="num mono" style="color:var(--muted)">${pct}%</td>
      <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted);" title="${esc(r.note)}">${esc(r.note)}</td>
    </tr>`;
  }).join('');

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
    </tr></thead><tbody>${body || '<tr><td colspan="10" style="text-align:center;color:var(--muted);padding:18px;">No matching allocations</td></tr>'}</tbody></table>`;
}

function renderUnassigned() {
  const sc = LEDGER.data[state.scenario] || { unassigned: [], unassigned_totals: {} };
  const q = state.search.trim().toLowerCase();
  const rows = sc.unassigned.filter(u => {
    if (state.currency !== 'ALL' && u[4] !== state.currency) return false;
    if (state.fund !== 'ALL' && u[5] !== state.fund) return false;
    if (state.month && (u[1] || '').slice(0, 7) !== state.month) return false;
    const pn = LEDGER.payees[u[6]];
    if (state.payee && pn !== state.payee) return false;
    if (q && !(u[0] + ' ' + pn + ' ' + u[7] + ' ' + u[10]).toLowerCase().includes(q)) return false;
    return true;
  });
  const totByCur = {};
  for (const u of rows) totByCur[u[4]] = (totByCur[u[4]] || 0) + u[9];
  const totStr = Object.entries(totByCur).map(([c, v]) => fmtMoney(v, c)).join(' + ') || '$0.00';
  const body = rows.slice(0, 250).map(u => `<tr>
    <td class="mono" style="white-space:nowrap;">${esc(u[0])}</td>
    <td class="mono" style="white-space:nowrap;">${esc(u[1])}</td>
    <td>${esc(u[5])}</td>
    <td><strong>${esc(LEDGER.payees[u[6]])}</strong></td>
    <td>${esc(u[7])}</td>
    <td class="num mono" style="color:var(--muted)">${fmtMoney(u[8], u[4])}</td>
    <td class="num mono"><strong>${fmtMoney(u[9], u[4])}</strong></td>
    <td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted);" title="${esc(u[10])}">${esc(u[10])}</td>
  </tr>`).join('');
  return `<h2>Unassigned Direct-Cash Spend (${rows.length} rows · <span class="mono">${esc(totStr)}</span>)</h2>
    <div class="sub">Direct-cash expenses not yet assigned to any grant in scenario <strong>${esc(state.scenario)}</strong>${rows.length > 250 ? ' (showing top 250 by magnitude)' : ''}</div>
    <table style="margin-top:8px;"><thead><tr><th>Tx ID</th><th>Service Date</th><th>Fund</th><th>Payee</th><th>Type</th><th class="num">Tx Total</th><th class="num">Unassigned</th><th>Description</th></tr></thead>
    <tbody>${body || '<tr><td colspan="8" style="text-align:center;color:var(--muted);padding:18px;">No unassigned expenses matching filter</td></tr>'}</tbody></table>`;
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

function render() {
  document.getElementById('page-title').textContent = LEDGER.title;
  document.getElementById('scenario-seg').innerHTML = LEDGER.scenarios.map(s =>
    `<button class="btn ${state.scenario === s ? 'active' : ''}" onclick="setScenario('${esc(s)}')">${esc(s)}</button>`
  ).join('');

  const curSeg = document.getElementById('currency-seg');
  if (LEDGER.currencies.length > 1) {
    curSeg.classList.remove('hidden');
    curSeg.innerHTML = ['ALL', ...LEDGER.currencies].map(c =>
      `<button class="btn ${state.currency === c ? 'active' : ''}" onclick="setCurrency('${esc(c)}')">${esc(c)}</button>`
    ).join('');
  } else curSeg.classList.add('hidden');

  const fundSeg = document.getElementById('fund-seg');
  if (LEDGER.funds.length > 1) {
    fundSeg.classList.remove('hidden');
    fundSeg.innerHTML = ['ALL', ...LEDGER.funds].map(f =>
      `<button class="btn ${state.fund === f ? 'active' : ''}" onclick="setFund('${esc(f)}')">${esc(f)}</button>`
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
  if (state.month) chips.push(`<span class="chip">Month: ${esc(state.month)} <button onclick="toggleMonth('${esc(state.month)}')">&times;</button></span>`);
  if (state.payee) chips.push(`<span class="chip">Payee: ${esc(state.payee)} <button onclick="togglePayee('${state.payee.replace(/\\\\/g,'\\\\\\\\').replace(/'/g,"\\\\'")}')">&times;</button></span>`);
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


def export_html(
    conn: sqlite3.Connection,
    out_path: Path,
    *,
    scenario: Optional[str] = None,
    title: str = "Grant Allocation Explorer",
    private: bool = True,
) -> Path:
    """Export a zero-dependency interactive HTML Grant Allocation Explorer."""
    if not has_table(conn, "grants") or not has_table(conn, "transactions"):
        raise LedgerError(
            "Ledger database is missing required tables ('grants', 'transactions')."
        )
    payload = _collect_viewer_payload(conn, scenario=scenario, title=title)
    html = _HTML_TEMPLATE.replace(
        "__TITLE__", _html_escape_title(title)
    ).replace("__PAYLOAD__", _safe_json_for_script(payload))
    # Sanity check: ensure no unescaped closing script tag slipped into JSON
    if re.search(r"</script>", html, re.IGNORECASE):
        # Exactly one closing script tag is expected (the template's own)
        if len(re.findall(r"</script>", html, re.IGNORECASE)) != 1:
            raise LedgerError("Failed to safely escape HTML script payload.")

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

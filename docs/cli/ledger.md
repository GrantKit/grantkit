# ledger — post-award grant accounting

`grantkit ledger` compiles grant terms, raw accounting/payroll CSV exports,
auditable duplicate exclusions, and multi-scenario allocations into an exact
integer-cent SQLite ledger, checks 2 CFR 200 accounting invariants, produces
funder-safe reports, compares scenarios, and exports balanced double-entry
Beancount journals.

Like every GrantKit verb, `ledger` is local-first, offline, and requires zero
external runtime dependencies beyond GrantKit's core package. All monetary
values are stored and checked in exact integer cents (`Decimal` with
`ROUND_HALF_UP`).

## Subcommands

| Command | Description |
|---------|-------------|
| `grantkit ledger init [DB] [--private/--no-private]` | Initialize a new SQLite ledger database (`0600` owner-only by default). |
| `grantkit ledger build [CONFIG_PATH] [--output DB] [--private/--no-private] [--json] [--strict]` | Atomically compile a declarative `ledger.yaml` into SQLite and run all invariant checks. |
| `grantkit ledger import-grants GRANTS_YAML [--db DB] [--private/--no-private]` | Import/update grant terms and optional approved `budget_lines` from YAML. |
| `grantkit ledger import CSV_PATH --preset ... [--db DB] [--expected-total AMOUNT]` | Import transactions from `canonical`, `quickbooks`, `rippling`, or `opencollective` CSV with SHA-256 provenance and source tie-out (exits `1` on `--expected-total` mismatch; records `UNVERIFIED` when omitted). |
| `grantkit ledger allocate ALLOC_PATH [--db DB] [--scenario NAME] [--append]` | Import allocations from YAML or CSV (`amount`, `amount_cents`, `pct`, explicit indirect, or `auto_indirect`). Replaces touched scenario(s) idempotently unless `--append` is passed. |
| `grantkit ledger exclude TX_ID [--duplicate-of ID] [--reason TEXT]` | Record an auditable duplicate exclusion without deleting raw source rows. |
| `grantkit ledger check [--db DB] [--scenario NAME] [--json] [--strict]` | Run all ledger invariant checks and exit `1` on errors (or warnings under `--strict`). |
| `grantkit ledger status [--db DB] [--scenario NAME] [--json]` | Grant burn summary (award, direct, indirect, total allocated, remaining). |
| `grantkit ledger unassigned [--db DB] [--scenario NAME] [--json]` | Direct-cash spend vs allocated vs unassigned grouped by fund, period, and type. |
| `grantkit ledger grant GRANT_ID [--db DB] [--scenario NAME] [--json]` | Sanitized funder-safe aggregate summary by budget line (zero staff/vendor names; includes Budget vs Actual vs Variance when `budget_lines` are declared). |
| `grantkit ledger fte [--db DB] [--scenario NAME] [--start YYYY-MM] [--end YYYY-MM] [--json]` | Per-person payroll effort matrix (% allocated per grant and % free). |
| `grantkit ledger diff SCENARIO_A SCENARIO_B [--db DB] [--json]` | Exact dollar and percentage deltas by grant and budget line between two scenarios. |
| `grantkit ledger export-beancount OUT_PATH [--db DB] [--scenario NAME]` | Export a balanced double-entry Beancount journal (`0.00` balance per transaction; `0600` by default). |

## Declarative project workflow (`ledger.yaml`)

Define your ledger inputs once and rebuild deterministically:

```yaml
# ledger.yaml
ledger:
  name: "Example Nonprofit 2026 Closeout"
  db: "ledger.db"
  private: true

grants: "grants.yaml"

sources:
  - path: "payroll.csv"
    preset: "rippling"
    source: "rippling_q1"
    fund: "main"
    period: "2026-Q1"
    expected_total: "25000.00"
  - path: "qbo_gl.csv"
    preset: "quickbooks"
    source: "qbo_q1"
    fund: "main"
    period: "2026-Q1"
    expected_total: "12500.00"

dedup:
  - tx_id: "QB-qbo-q1-0001"
    duplicate_of: "RIP-rippling-q1-0001"
    reason: "QBO bank debit duplicates Rippling payroll detail"

allocations:
  - "allocations_baseline.yaml"
  - path: "allocations_revised.yaml"
    scenario: "revised"
```

### Grant definitions (`grants.yaml`)

Grants accept `indirect_rate` (e.g. `0.15` or `"15%"`) or `indirect_rate_bps`
(e.g. `1500`), `indirect_base` (`mtdc`, `tdc`, or `personnel`),
`pre_award_days`, `liquidation_days` (2 CFR 200.344(b)), `auto_indirect`, and
optional `budget_lines`:

```yaml
grants:
  - grant_id: "grant-alpha"
    name: "Open Modeling Initiative"
    funder: "Foundation Alpha"
    fund: "main"
    start_date: "2026-01-01"
    end_date: "2026-12-31"
    award: "120000.00"
    indirect_rate: 0.15
    indirect_base: "mtdc"
    pre_award_days: 90
    liquidation_days: 90
    auto_indirect: true
    budget_lines:
      Personnel:
        budget: "80000.00"
        variance_warn_pct: 10
      Equipment:
        budget: "15000.00"
        mtdc_excluded: true
```

### Allocations (`allocations.yaml` or `.csv`)

Each allocation specifies `tx_id`, `grant_id`, `budget_line`, and one of
`amount` (dollars), `amount_cents`, `pct` (0–100% of transaction cost), or
`auto_indirect: true`. Explicit indirect rows (`tier: indirect`) automatically
create a non-cash synthetic transaction `IND-<grant_id>-<scenario>`
(`is_direct_cash = 0`) so indirect costs appear in grant burn without
double-counting direct cash.

```yaml
scenario: "baseline"
allocations:
  - tx_id: "RIP-rippling-q1-0001"
    grant_id: "grant-alpha"
    budget_line: "Personnel"
    pct: 60
  - tx_id: "QB-qbo-q1-0002"
    grant_id: "grant-alpha"
    budget_line: "Equipment"
    amount: "5000.00"
    mtdc_excluded: true
```

## Audit invariants (`grantkit ledger check`)

Every invariant returns GrantKit's native `CheckItem` / `CheckResult`:

| Rule | Level | What it enforces |
|------|-------|------------------|
| `ledger_source_tieout` | error | Every imported CSV must tie out to its `expected_total` to the exact cent and match live `transactions` row counts and totals (`source_sha256` recorded for provenance; sources without `expected_total` are recorded as `UNVERIFIED`). |
| `ledger_no_overallocated_tx` | error | Enforces per-row sign bounds and cost ceilings on every `(tx_id, scenario)`: positive cash rows cannot carry negative allocations (no sign cancellation) or exceed `cost_cents`, refund rows must stay within `[cost_cents, 0]`, and zero-cost cash rows cannot carry non-zero allocations. |
| `ledger_excluded_tx_allocated` | error | A transaction recorded in `excluded_transactions` (dedup) cannot carry non-zero allocations (checked on `SUM(ABS(amount_cents)) > 0`). |
| `ledger_exclusion_chain` | error | Forbids chained or cyclic exclusions where `excluded_transactions.duplicate_of` points to another excluded transaction. |
| `ledger_person_month_cap` | error | Per `(normalized payee, service_month, currency, scenario)`, net allocated payroll cannot exceed `100.00%` of net payroll runs (`2 CFR 200.430(g)(1)(iii)` and `2 CFR 200.406` applicable credits). Voided paychecks and employer tax refunds reduce net payroll; credit refunds back to grants with negative allocations on the refund row. |
| `ledger_grant_award_cap` | error | Total allocated (direct + indirect) on `(grant_id, scenario)` cannot exceed `award_cents`. |
| `ledger_indirect_cap` | error | Indirect allocated on `(grant_id, scenario)` cannot exceed `floor(eligible_base * indirect_rate_bps / 10000) + $0.01`. Under `mtdc` (`2 CFR 200.414(f)`), rows marked `mtdc_excluded` on the budget line or allocation are excluded from the base. |
| `ledger_mtdc_exclusion_review` | warning | Under `indirect_base: mtdc` with a positive indirect rate, flags direct lines matching equipment, capital, participant support, space rental, or tuition that lack `mtdc_excluded: true`. |
| `ledger_window_compliance` | error (warning w/ `window_exception`) | Enforces `service_date` inside `[start_date - pre_award_days, end_date]` (`2 CFR 200.403(h)`) and `paid_date <= end_date + liquidation_days` (`2 CFR 200.344(b)`), including flagging missing dates. Generic `rule_cite` never bypasses window enforcement; an explicit `window_exception` downgrades error to a visible audit warning. |
| `ledger_fund_isolation` | error (warning w/ `fund_exception`) | Enforces `tx.fund == grant.fund` (including rejecting blank `tx.fund` against restricted grants) on allocated direct-cash rows; an explicit `fund_exception` downgrades error to a visible audit warning for documented cross-fund recharges. |
| `ledger_currency_match` | error | Enforces `tx.currency == grant.currency` on every allocated transaction so unconverted foreign amounts never mix into grant totals. |
| `ledger_cross_source_duplicates` | warning | Flags direct-cash transactions from different sources sharing the same normalized payee, exact positive cost, same currency, and `paid_date` or `service_date` within ±7 days unless resolved in `excluded_transactions`. |
| `ledger_unpaid_allocations` | warning | Flags allocated direct-cash transactions whose status is not `PAID`, `CLEARED`, or `SETTLED`. |
| `ledger_budget_line_variance` | warning | When a grant declares `budget_lines`, flags lines exceeding their approved budget (plus optional `variance_warn_pct`) and allocations to unbudgeted lines. |

### MTDC subaward threshold splitting (`2 CFR 200.1` / `200.414(f)`)

Under federal MTDC rules, only the first `$25,000` (or `$50,000` under the
2024 Uniform Guidance revision) of each subaward is includable in the MTDC
base; amounts above that threshold are excluded. Represent a subaward that
crosses the threshold as two allocation rows on the same transaction — the
eligible portion with `mtdc_excluded: false` and the excess portion with
`mtdc_excluded: true` — so `ledger_indirect_cap` and `auto_indirect` compute
the exact MTDC base automatically.

## Privacy and data boundary

Keep real accounting CSVs, SQLite ledger files, and exported Beancount journals
in private repositories or encrypted directories outside public repos. `init`,
`build`, `import-grants`, `import`, and `export-beancount` enforce `0600`
owner-only file permissions by default (override with `--no-private` when
needed), and `grantkit ledger grant <grant_id>` generates funder-facing
summaries with individual payee names excluded by design.

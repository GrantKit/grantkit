"""GrantKit post-award grant accounting and allocation audit ledger."""

from .checks import check_ledger, compute_grant_indirect_base, normalize_payee
from .cli import ledger_group
from .fava_ext import GrantKitLedgerExtension, build_fava_report
from .html_viewer import build_viewer_payload, export_html, render_html
from .importers import (
    VALID_PRESETS,
    build_ledger_from_yaml,
    import_allocations,
    import_allocations_data,
    import_exclusions,
    import_grants_data,
    import_grants_yaml,
    import_transactions_csv,
)
from .reports import (
    export_beancount,
    grant_burn_report,
    grant_category_summary,
    person_effort_matrix,
    render_beancount,
    scenario_diff,
    unassigned_report,
)
from .schema import (
    AllocationRow,
    ExcludedTransaction,
    GrantBudgetLine,
    GrantSpec,
    LedgerError,
    SourceTieout,
    TransactionRow,
    cents_to_dollars,
    dollars_to_cents,
    format_dollars,
    get_account_column,
    init_db,
    open_db,
    query_unassigned_for_scenario,
)
from .server import LedgerHTTPServer, create_ledger_server, serve_ledger

__all__ = [
    # Schema & money
    "LedgerError",
    "GrantSpec",
    "GrantBudgetLine",
    "TransactionRow",
    "AllocationRow",
    "SourceTieout",
    "ExcludedTransaction",
    "dollars_to_cents",
    "cents_to_dollars",
    "format_dollars",
    "init_db",
    "open_db",
    "get_account_column",
    "query_unassigned_for_scenario",
    # Importers & builder
    "VALID_PRESETS",
    "import_grants_yaml",
    "import_grants_data",
    "import_transactions_csv",
    "import_exclusions",
    "import_allocations",
    "import_allocations_data",
    "build_ledger_from_yaml",
    # Checks
    "check_ledger",
    "compute_grant_indirect_base",
    "normalize_payee",
    # Reports & export
    "grant_burn_report",
    "unassigned_report",
    "grant_category_summary",
    "person_effort_matrix",
    "scenario_diff",
    "export_beancount",
    "render_beancount",
    "export_html",
    "render_html",
    "build_viewer_payload",
    # Live viewer & Fava extension
    "LedgerHTTPServer",
    "create_ledger_server",
    "serve_ledger",
    "GrantKitLedgerExtension",
    "build_fava_report",
    # CLI
    "ledger_group",
]

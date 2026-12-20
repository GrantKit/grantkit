"""Local interactive HTTP server for browsing and editing GrantKit ledgers.

Uses only Python's standard library (``http.server`` + ``sqlite3``) with zero
extra dependencies. Binds to ``127.0.0.1`` by default, validates ``Host``
headers against DNS rebinding, enforces a per-process CSRF token on every
mutating endpoint, and runs live ``grantkit ledger check`` audit checks after
every change.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import socket
import sqlite3
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from .html_viewer import build_viewer_payload, render_html
from .importers import (
    VALID_ALLOCATION_TIERS,
    _apply_auto_indirect,
    _validate_allocation_amount_bounds,
)
from .reports import render_beancount
from .schema import LedgerError, dollars_to_cents, has_column, open_db

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_BODY_BYTES = 1_048_576
_ALLOC_ID_RE = re.compile(r"^/api/allocations/(\d+)$")


class LedgerHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server carrying ledger DB config and CSRF token."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        db_path: Path,
        title: str = "Grant Allocation Explorer",
        writable: bool = True,
        quiet: bool = False,
    ) -> None:
        bare_host = server_address[0].strip().strip("[]")
        if ":" in bare_host:
            self.address_family = socket.AF_INET6
        self.db_path = Path(db_path).resolve()
        self.title = title
        self.writable = bool(writable)
        self.quiet = bool(quiet)
        self.csrf_token = secrets.token_urlsafe(32) if self.writable else ""
        self.write_lock = threading.Lock()
        self.bound_host = bare_host
        super().__init__((bare_host, server_address[1]), LedgerRequestHandler)

    def open_conn(self) -> sqlite3.Connection:
        conn = open_db(self.db_path)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn


def _parse_host_without_port(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end > 0 else raw
    if ":" in raw:
        return raw.split(":", 1)[0]
    return raw


def _validate_str_field(
    body: dict[str, Any],
    field: str,
    *,
    required: bool = False,
    default: str = "",
) -> str:
    """Extract and validate a JSON string field without coercing null/non-strings."""
    if field not in body:
        if required:
            raise LedgerError(f"Field '{field}' is required.")
        return default
    val = body[field]
    if val is None:
        if required:
            raise LedgerError(f"Field '{field}' cannot be null.")
        return default
    if not isinstance(val, str):
        raise LedgerError(f"Field '{field}' must be a string.")
    cleaned = val.strip()
    if required and not cleaned:
        raise LedgerError(f"Field '{field}' cannot be empty.")
    return cleaned


def _refresh_auto_indirect_safe(
    conn: sqlite3.Connection, scenarios: set[str]
) -> None:
    """Refresh auto-indirect allocations when the schema supports auto_indirect."""
    clean_scens = {s for s in scenarios if s}
    if not clean_scens:
        return
    if has_column(conn, "grants", "auto_indirect") and has_column(
        conn, "grants", "indirect_base"
    ):
        _apply_auto_indirect(conn, clean_scens, {})


class LedgerRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler serving the GrantKit ledger UI and JSON API."""

    server: LedgerHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if not self.server.quiet:
            super().log_message(format, *args)

    def _allowed_hosts(self) -> set[str]:
        hosts = {"127.0.0.1", "localhost", "::1"}
        bound = self.server.bound_host.strip().lower().strip("[]")
        if bound:
            hosts.add(bound)
        return hosts

    def _check_host(self) -> bool:
        host = _parse_host_without_port(self.headers.get("Host", ""))
        if host not in self._allowed_hosts():
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": f"Rejected disallowed Host header: {host!r}"},
            )
            return False
        return True

    def _check_write_auth(self, *, require_json: bool = True) -> bool:
        if not self.server.writable:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Server is running in read-only mode."},
            )
            return False
        token = self.headers.get("X-GrantKit-Token", "")
        if not self.server.csrf_token or not hmac.compare_digest(
            token.encode("utf-8"), self.server.csrf_token.encode("utf-8")
        ):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Missing or invalid X-GrantKit-Token header."},
            )
            return False
        if require_json:
            ctype = (self.headers.get("Content-Type") or "").lower()
            if not ctype.startswith("application/json"):
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "Content-Type must be application/json."},
                )
                return False
        return True

    def _read_json_body(self) -> Optional[dict[str, Any]]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(
                HTTPStatus.LENGTH_REQUIRED,
                {"error": "Missing Content-Length header."},
            )
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Invalid Content-Length header."},
            )
            return None
        if length < 0:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Negative Content-Length header."},
            )
            return None
        if length > _MAX_BODY_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": "Request body exceeds 1 MiB limit."},
            )
            return None
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"Invalid JSON payload: {exc}"},
            )
            return None
        if not isinstance(parsed, dict):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "JSON payload must be an object."},
            )
            return None
        return parsed

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        *,
        disposition: Optional[str] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _fresh_state(self, conn: sqlite3.Connection) -> dict[str, Any]:
        return build_viewer_payload(
            conn,
            title=self.server.title,
            live=True,
            writable=self.server.writable,
            csrf_token=self.server.csrf_token,
        )

    def do_GET(self) -> None:
        if not self._check_host():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            conn = self.server.open_conn()
            try:
                html = render_html(
                    conn,
                    title=self.server.title,
                    live=True,
                    writable=self.server.writable,
                    csrf_token=self.server.csrf_token,
                )
            except (LedgerError, sqlite3.Error) as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
                )
                return
            finally:
                conn.close()
            self._send_bytes(
                HTTPStatus.OK,
                html.encode("utf-8"),
                "text/html; charset=utf-8",
            )
            return

        if path == "/api/state":
            conn = self.server.open_conn()
            try:
                payload = self._fresh_state(conn)
            except (LedgerError, sqlite3.Error) as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
                )
                return
            finally:
                conn.close()
            self._send_json(HTTPStatus.OK, payload)
            return

        if path == "/api/export/html":
            scen = qs.get("scenario", [None])[0] or None
            conn = self.server.open_conn()
            try:
                html = render_html(
                    conn,
                    scenario=scen,
                    title=self.server.title,
                    live=False,
                    writable=False,
                    csrf_token="",
                )
            except (LedgerError, sqlite3.Error) as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
                )
                return
            finally:
                conn.close()
            self._send_bytes(
                HTTPStatus.OK,
                html.encode("utf-8"),
                "text/html; charset=utf-8",
                disposition='attachment; filename="grant-explorer.html"',
            )
            return

        if path == "/api/export/beancount":
            scen = (qs.get("scenario", ["default"])[0] or "default").strip()
            conn = self.server.open_conn()
            try:
                bc = render_beancount(
                    conn,
                    scenario=scen,
                    title=self.server.title,
                    include_queries=True,
                )
            except (LedgerError, sqlite3.Error) as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
                )
                return
            finally:
                conn.close()
            self._send_bytes(
                HTTPStatus.OK,
                bc.encode("utf-8"),
                "text/plain; charset=utf-8",
                disposition='attachment; filename="grants-ledger.beancount"',
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self) -> None:
        if not self._check_host():
            return
        if urlparse(self.path).path != "/api/allocations":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return
        if not self._check_write_auth(require_json=True):
            return
        body = self._read_json_body()
        if body is None:
            return

        try:
            tx_id = _validate_str_field(body, "tx_id", required=True)
            grant_id = _validate_str_field(body, "grant_id", required=True)
            scenario = _validate_str_field(body, "scenario", required=True)
            budget_line = _validate_str_field(
                body, "budget_line", required=True
            )
            tier = (
                _validate_str_field(body, "tier", default="direct") or "direct"
            ).lower()
            if tier not in VALID_ALLOCATION_TIERS:
                raise LedgerError(
                    f"Invalid tier {tier!r}; must be one of "
                    f"{sorted(VALID_ALLOCATION_TIERS)}."
                )
            rule_cite = _validate_str_field(body, "rule_cite", default="")
            note = _validate_str_field(body, "note", default="")
            amount_cents = dollars_to_cents(body.get("amount", ""))
        except LedgerError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if amount_cents == 0:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Allocation amount cannot be 0.00."},
            )
            return

        with self.server.write_lock:
            conn = self.server.open_conn()
            try:
                tx_row = conn.execute(
                    "SELECT cost_cents, is_direct_cash FROM transactions WHERE tx_id = ?",
                    (tx_id,),
                ).fetchone()
                if not tx_row:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": f"Unknown transaction '{tx_id}'."},
                    )
                    return
                if not conn.execute(
                    "SELECT 1 FROM grants WHERE grant_id = ?", (grant_id,)
                ).fetchone():
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": f"Unknown grant '{grant_id}'."},
                    )
                    return
                _validate_allocation_amount_bounds(
                    idx=0,
                    tx_id=tx_id,
                    cost_cents=int(tx_row["cost_cents"]),
                    is_direct_cash=int(tx_row["is_direct_cash"] or 0) == 1,
                    amount_cents=amount_cents,
                )
                cur = conn.execute(
                    """
                    INSERT INTO allocations (
                        tx_id, grant_id, scenario, budget_line,
                        amount_cents, tier, rule_cite, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tx_id,
                        grant_id,
                        scenario,
                        budget_line,
                        amount_cents,
                        tier,
                        rule_cite,
                        note,
                    ),
                )
                new_id = int(cur.lastrowid or 0)
                _refresh_auto_indirect_safe(conn, {scenario})
                conn.commit()
                state = self._fresh_state(conn)
            except (LedgerError, sqlite3.Error) as exc:
                conn.rollback()
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            finally:
                conn.close()

        self._send_json(
            HTTPStatus.CREATED,
            {"ok": True, "alloc_id": new_id, "state": state},
        )

    def do_PATCH(self) -> None:
        if not self._check_host():
            return
        match = _ALLOC_ID_RE.match(urlparse(self.path).path)
        if not match:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return
        if not self._check_write_auth(require_json=True):
            return
        body = self._read_json_body()
        if body is None:
            return

        alloc_id = int(match.group(1))
        with self.server.write_lock:
            conn = self.server.open_conn()
            try:
                existing = conn.execute(
                    """
                    SELECT alloc_id, tx_id, grant_id, scenario, budget_line,
                           amount_cents, tier, rule_cite, note
                    FROM allocations
                    WHERE alloc_id = ?
                    """,
                    (alloc_id,),
                ).fetchone()
                if not existing:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": f"Allocation #{alloc_id} not found."},
                    )
                    return

                old_scenario = str(existing["scenario"])
                tx_id_existing = str(existing["tx_id"])
                try:
                    grant_id = (
                        _validate_str_field(body, "grant_id", required=True)
                        if "grant_id" in body
                        else str(existing["grant_id"])
                    )
                    scenario = (
                        _validate_str_field(body, "scenario", required=True)
                        if "scenario" in body
                        else old_scenario
                    )
                    budget_line = (
                        _validate_str_field(body, "budget_line", required=True)
                        if "budget_line" in body
                        else str(existing["budget_line"])
                    )
                    if "tier" in body:
                        tier = (
                            _validate_str_field(body, "tier", default="direct")
                            or "direct"
                        ).lower()
                    else:
                        tier = (
                            str(existing["tier"] or "direct").strip().lower()
                            or "direct"
                        )
                    if tier not in VALID_ALLOCATION_TIERS:
                        raise LedgerError(
                            f"Invalid tier {tier!r}; must be one of "
                            f"{sorted(VALID_ALLOCATION_TIERS)}."
                        )
                    rule_cite = (
                        _validate_str_field(body, "rule_cite", default="")
                        if "rule_cite" in body
                        else str(existing["rule_cite"] or "")
                    )
                    note = (
                        _validate_str_field(body, "note", default="")
                        if "note" in body
                        else str(existing["note"] or "")
                    )
                    amount_cents = (
                        dollars_to_cents(body["amount"])
                        if "amount" in body
                        else int(existing["amount_cents"])
                    )
                except LedgerError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": str(exc)}
                    )
                    return

                if amount_cents == 0:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Allocation amount cannot be 0.00."},
                    )
                    return
                if not conn.execute(
                    "SELECT 1 FROM grants WHERE grant_id = ?", (grant_id,)
                ).fetchone():
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": f"Unknown grant '{grant_id}'."},
                    )
                    return
                tx_row = conn.execute(
                    "SELECT cost_cents, is_direct_cash FROM transactions WHERE tx_id = ?",
                    (tx_id_existing,),
                ).fetchone()
                if tx_row:
                    _validate_allocation_amount_bounds(
                        idx=0,
                        tx_id=tx_id_existing,
                        cost_cents=int(tx_row["cost_cents"]),
                        is_direct_cash=int(tx_row["is_direct_cash"] or 0) == 1,
                        amount_cents=amount_cents,
                    )

                conn.execute(
                    """
                    UPDATE allocations
                    SET grant_id = ?, scenario = ?, budget_line = ?,
                        amount_cents = ?, tier = ?, rule_cite = ?, note = ?
                    WHERE alloc_id = ?
                    """,
                    (
                        grant_id,
                        scenario,
                        budget_line,
                        amount_cents,
                        tier,
                        rule_cite,
                        note,
                        alloc_id,
                    ),
                )
                _refresh_auto_indirect_safe(conn, {old_scenario, scenario})
                conn.commit()
                state = self._fresh_state(conn)
            except (LedgerError, sqlite3.Error) as exc:
                conn.rollback()
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            finally:
                conn.close()

        self._send_json(
            HTTPStatus.OK,
            {"ok": True, "alloc_id": alloc_id, "state": state},
        )

    def do_DELETE(self) -> None:
        if not self._check_host():
            return
        match = _ALLOC_ID_RE.match(urlparse(self.path).path)
        if not match:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return
        if not self._check_write_auth(require_json=False):
            return

        alloc_id = int(match.group(1))
        with self.server.write_lock:
            conn = self.server.open_conn()
            try:
                old_row = conn.execute(
                    "SELECT scenario FROM allocations WHERE alloc_id = ?",
                    (alloc_id,),
                ).fetchone()
                if not old_row:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": f"Allocation #{alloc_id} not found."},
                    )
                    return
                old_scenario = str(old_row["scenario"])
                conn.execute(
                    "DELETE FROM allocations WHERE alloc_id = ?", (alloc_id,)
                )
                _refresh_auto_indirect_safe(conn, {old_scenario})
                conn.commit()
                state = self._fresh_state(conn)
            except (LedgerError, sqlite3.Error) as exc:
                conn.rollback()
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            finally:
                conn.close()

        self._send_json(
            HTTPStatus.OK,
            {"ok": True, "deleted_id": alloc_id, "state": state},
        )


def create_ledger_server(
    db_path: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    title: str = "Grant Allocation Explorer",
    writable: bool = True,
    quiet: bool = False,
) -> LedgerHTTPServer:
    """Create and validate a local :class:`LedgerHTTPServer`."""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise LedgerError(f"Ledger database not found: {resolved}")
    norm_host = host.strip().lower().strip("[]")
    if writable and norm_host not in _LOOPBACK_HOSTS:
        raise LedgerError(
            f"Refusing to start writable ledger server on non-loopback host "
            f"'{host}'. Pass --read-only or bind 127.0.0.1."
        )
    # Fail fast if DB schema is invalid
    conn = open_db(resolved)
    try:
        build_viewer_payload(conn, title=title, live=False, writable=False)
    finally:
        conn.close()
    return LedgerHTTPServer(
        (host, port),
        db_path=resolved,
        title=title,
        writable=writable,
        quiet=quiet,
    )


def serve_ledger(
    db_path: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    title: str = "Grant Allocation Explorer",
    writable: bool = True,
    open_browser: bool = True,
    quiet: bool = False,
    on_start: Optional[Callable[[str], None]] = None,
) -> None:
    """Run the interactive local GrantKit ledger viewer until interrupted."""
    httpd = create_ledger_server(
        db_path,
        host=host,
        port=port,
        title=title,
        writable=writable,
        quiet=quiet,
    )
    actual_port = httpd.server_address[1]
    bare_host = httpd.bound_host
    display_host = f"[{bare_host}]" if ":" in bare_host else bare_host
    url = f"http://{display_host}:{actual_port}/"
    if on_start is not None:
        on_start(url)
    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
